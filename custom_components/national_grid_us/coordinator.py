"""DataUpdateCoordinator for national_grid."""

from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple

from homeassistant.const import CONF_USERNAME
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from py_nationalgrid import NationalGridClient, NationalGridConfig, create_cookie_jar
from py_nationalgrid.exceptions import (
    CannotConnectError,
    InvalidAuthError,
    NationalGridError,
    RetryExhaustedError,
)

from .const import _LOGGER, CONF_SELECTED_ACCOUNTS, DOMAIN

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable

    from homeassistant.core import HomeAssistant
    from py_nationalgrid.models import (
        AmiEnergyUsage,
        Bill,
        BillingAccount,
        ElectricBillRecord,
        EnergyUsage,
        EnergyUsageCost,
        GasBillRecord,
        IntervalRead,
        Meter,
    )

    from .data import NationalGridConfigEntry

# Truncate datetime strings to "YYYY-MM-DDTHH:MM" for log readability
_DATETIME_LOG_LEN = 16

# Cap how far back an interval-read fetch will reach to bridge an AMI gap,
# even if AMI hasn't published in longer than this (safety bound on payload
# size / request duration).
_MAX_INTERVAL_LOOKBACK_DAYS = 7

# Default and maximum lookback for incremental AMI refreshes. Incremental
# refreshes always reach back at least 7 days, or further to the last hour
# already recorded in statistics if AMI fell behind, capped at National
# Grid's ~45-day hot-storage window.
_DEFAULT_AMI_LOOKBACK_DAYS = 7
_MAX_AMI_LOOKBACK_DAYS = 45

# Maximum hourly retries after a failed or incomplete midnight full refresh
# before waiting for the next midnight cycle (avoids retrying every hour all
# day for a newly installed meter that genuinely has no AMI data yet).
_MAX_FULL_REFRESH_RETRIES = 6

# Each install refreshes at its own fixed time so they don't all hit National
# Grid at once: hourly between :18 and :27 (readings land by about :17), and the
# daily full refresh in the 02, 03 or 04 hour.
_REFRESH_MINUTE_BASE = 18
_REFRESH_MINUTE_SPREAD = 10
_DAILY_REFRESH_HOURS = (2, 3, 4)


class RefreshSchedule(NamedTuple):
    """Local time of an entry's refreshes: daily full at hour, hourly at minute."""

    hour: int
    minute: int
    second: int


def refresh_schedule(entry_id: str) -> RefreshSchedule:
    """Return the fixed refresh time derived from a config entry ID."""
    n = int.from_bytes(hashlib.sha256(entry_id.encode()).digest()[:8], "big")
    hour = _DAILY_REFRESH_HOURS[n % len(_DAILY_REFRESH_HOURS)]
    n //= len(_DAILY_REFRESH_HOURS)
    minute = _REFRESH_MINUTE_BASE + n % _REFRESH_MINUTE_SPREAD
    second = (n // _REFRESH_MINUTE_SPREAD) % 60
    return RefreshSchedule(hour, minute, second)


# Store key of the billing data saved by the last full refresh, and how long
# to wait before writing it, so several changes collapse into one write.
_BILLING_CACHE_KEY = "billing_cache"
_STORE_SAVE_DELAY = 10


def auth_store(hass: HomeAssistant, entry_id: str) -> Store:
    """Return the private store holding an entry's saved sign-in.

    It holds bearer tokens and SSO cookies (never the password), so it is
    written with owner-only file permissions, like the config entries file.
    """
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.auth", private=True)


# Requests in flight at once during a refresh. The independent calls of a
# refresh run concurrently to keep startup short; this keeps the burst polite.
_MAX_CONCURRENT_REQUESTS = 4


async def _gather(*aws: Awaitable[None]) -> None:
    """Run awaitables concurrently, let all finish, then raise the first error."""
    results = await asyncio.gather(*aws, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result


def meter_key(account_id: str, service_point: str) -> str:
    """Return the coordinator key for a meter.

    Service point numbers are only unique within a billing account (National
    Grid commonly assigns "100"/"200" on every account), so meters are keyed
    by account and service point together.
    """
    return f"{account_id}_{service_point}"


@dataclass
class MeterData:
    """Data for a single meter."""

    meter: Meter
    account_id: str
    billing_account: BillingAccount
    service_point: str = ""

    def __post_init__(self) -> None:
        """Default the service point from the meter payload."""
        if not self.service_point:
            self.service_point = str(self.meter.get("servicePointNumber") or "")

    @property
    def key(self) -> str:
        """Return the coordinator key for this meter."""
        return meter_key(self.account_id, self.service_point)


@dataclass
class NationalGridCoordinatorData:
    """Data returned by the coordinator."""

    accounts: dict[str, BillingAccount]
    ami_usages: dict[str, list[AmiEnergyUsage]] = field(default_factory=dict)
    bills: dict[str, list[Bill]] = field(default_factory=dict)
    costs: dict[str, list[EnergyUsageCost]] = field(default_factory=dict)
    interval_reads: dict[str, list[IntervalRead]] = field(default_factory=dict)
    meters: dict[str, MeterData] = field(default_factory=dict)
    reading_dates: dict[str, str | None] = field(default_factory=dict)
    usages: dict[str, list[EnergyUsage]] = field(default_factory=dict)
    electric_bill_history: dict[str, list[ElectricBillRecord]] = field(
        default_factory=dict
    )
    gas_bill_history: dict[str, list[GasBillRecord]] = field(default_factory=dict)
    is_first_refresh: bool = False
    # Midnight refresh: force full hourly import + clear/reimport interval stats
    is_midnight_refresh: bool = False


class NationalGridDataUpdateCoordinator(
    DataUpdateCoordinator[NationalGridCoordinatorData]
):
    """Class to manage fetching data from the API."""

    config_entry: NationalGridConfigEntry

    def __init__(  # noqa: PLR0913
        self,
        hass: HomeAssistant,
        logger: logging.Logger,
        name: str,
        update_interval: timedelta | None,
        config_entry: NationalGridConfigEntry,
        username: str,
        password: str,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            logger,
            name=name,
            update_interval=update_interval,
            config_entry=config_entry,
        )
        session = async_create_clientsession(hass, cookie_jar=create_cookie_jar())
        self.api = NationalGridClient(
            config=NationalGridConfig(username=username, password=password),
            session=session,
        )
        self.refresh_schedule = refresh_schedule(config_entry.entry_id)
        self._previous_update_success = True
        self._is_first_refresh = True
        self.import_task: asyncio.Task[None] | None = None
        self._interval_only_mode = False  # When True, only fetch interval reads
        self._is_midnight_refresh = False  # When True, force full hourly import
        self._pending_full_refresh = False  # Retry flag for failed full refreshes
        self._full_refresh_incomplete = False  # Set when a full refresh misses data
        self._full_refresh_retries = 0  # Consecutive hourly retries since midnight
        self._store: Store | None = None  # Initialised in _async_setup()
        self._stored: dict[str, Any] = {}  # Mirror of what the store holds
        self._auth_store: Store | None = None  # Initialised in _async_setup()
        self._saved_auth_state: dict[str, Any] | None = None
        self._request_slots = asyncio.Semaphore(_MAX_CONCURRENT_REQUESTS)
        self.import_lock = asyncio.Lock()  # One statistics import at a time
        # The first refresh after setup reuses cached billing data (see _async_setup)
        self._startup_refresh = True
        # Set when that startup refresh found no current cache; setup then starts
        # a full refresh in the background
        self.needs_full_refresh = False

    async def _async_setup(self) -> None:
        """Load persisted state and configure initial refresh mode.

        Called automatically by HA before the first data fetch.
        Reads from HA storage so that a completed initial import is not
        re-run on every Home Assistant restart, and so the first refresh can
        reuse the billing data saved by the last full refresh.
        """
        self._store = Store(self.hass, 1, f"{DOMAIN}.{self.config_entry.entry_id}")
        self._stored = await self._store.async_load() or {}
        if self._stored.get("initial_import_done", False):
            self._is_first_refresh = False
            _LOGGER.debug("Skipping full first-refresh — initial import already done")
        await self._async_restore_sign_in()

    async def _async_restore_sign_in(self) -> None:
        """Reuse the sign-in saved by the last run, if it is for this username."""
        self._auth_store = auth_store(self.hass, self.config_entry.entry_id)
        saved = await self._auth_store.async_load()
        if not isinstance(saved, dict) or saved.get(
            "username"
        ) != self.config_entry.data.get(CONF_USERNAME):
            return
        state = saved.get("state")
        if isinstance(state, dict) and await self.api.restore_auth_state(state):
            self._saved_auth_state = state
            _LOGGER.debug("Reusing the saved National Grid sign-in")

    def _save_sign_in(self) -> None:
        """Save the current sign-in when it changed, so a restart can reuse it."""
        if self._auth_store is None:
            return
        state = self.api.export_auth_state()
        if not state.get("access_token") or state == self._saved_auth_state:
            return
        self._saved_auth_state = state
        saved = {"username": self.config_entry.data.get(CONF_USERNAME), "state": state}
        self._auth_store.async_delay_save(lambda: saved, _STORE_SAVE_DELAY)

    def _forget_sign_in(self) -> None:
        """Drop the saved sign-in after National Grid rejected the credentials."""
        if self._auth_store is None:
            return
        self._saved_auth_state = None
        self.hass.async_create_task(self._auth_store.async_remove())

    def _billing_cache_current(self) -> bool:
        """Return whether the cached billing data is from the latest daily refresh."""
        cache = self._stored.get(_BILLING_CACHE_KEY)
        if not isinstance(cache, dict):
            return False
        fetched_at = dt_util.parse_datetime(str(cache.get("fetched_at", "")))
        if fetched_at is None:
            return False
        now = dt_util.now()
        schedule = self.refresh_schedule
        last_slot = now.replace(
            hour=schedule.hour,
            minute=schedule.minute,
            second=schedule.second,
            microsecond=0,
        )
        if now < last_slot:
            last_slot -= timedelta(days=1)
        return fetched_at >= last_slot

    def _save_billing_cache(self, billing: dict[str, dict[str, Any]]) -> None:
        """Save the billing data of a full refresh for the next startup."""
        if self._store is None:
            return
        self._stored[_BILLING_CACHE_KEY] = {
            "fetched_at": dt_util.utcnow().isoformat(),
            **billing,
        }
        self._store.async_delay_save(lambda: self._stored, _STORE_SAVE_DELAY)

    async def async_refresh_interval_only(self) -> None:
        """Refresh only interval data (skip AMI data)."""
        self._interval_only_mode = True
        try:
            await self.async_refresh()
        finally:
            self._interval_only_mode = False

    @property
    def pending_full_refresh(self) -> bool:
        """Whether a full refresh needs to be retried."""
        return self._pending_full_refresh

    async def async_refresh_full_with_clear(self) -> None:
        """Daily full refresh: fetch all data + import statistics.

        If the refresh fails, sets a pending flag so the next scheduled
        interval retries a full refresh instead of interval-only.
        """
        was_retry = self._pending_full_refresh
        self._is_midnight_refresh = True
        try:
            await self.async_refresh()
        finally:
            self._is_midnight_refresh = False

        if self.last_update_success and not self._full_refresh_incomplete:
            self._pending_full_refresh = False
            self._full_refresh_retries = 0
        else:
            self._full_refresh_retries = (
                self._full_refresh_retries + 1 if was_retry else 1
            )
            reason = (
                "failed" if not self.last_update_success else "returned incomplete data"
            )
            if self._full_refresh_retries <= _MAX_FULL_REFRESH_RETRIES:
                self._pending_full_refresh = True
                _LOGGER.warning(
                    "Full refresh %s — will retry at next scheduled interval (%s/%s)",
                    reason,
                    self._full_refresh_retries,
                    _MAX_FULL_REFRESH_RETRIES,
                )
            else:
                self._pending_full_refresh = False
                _LOGGER.warning(
                    "Full refresh %s after %s retries — waiting for next daily refresh",
                    reason,
                    _MAX_FULL_REFRESH_RETRIES,
                )

    async def _async_update_data(self) -> NationalGridCoordinatorData:
        """Update data via library."""
        # After a restart, fetch only what entities need and reuse the cached
        # billing data; a missed daily refresh is caught up in the background.
        startup = (
            self._startup_refresh
            and not self._is_first_refresh
            and not self._interval_only_mode
            and not self._is_midnight_refresh
        )
        self._startup_refresh = False
        if startup:
            self.needs_full_refresh = not self._billing_cache_current()
            self._interval_only_mode = True
        mode = "interval-only" if self._interval_only_mode else "full"
        try:
            data = await self._fetch_all_data(startup=startup)
        except InvalidAuthError as exception:
            _LOGGER.error(
                "Authentication failed during %s refresh: %s", mode, exception
            )
            self._forget_sign_in()
            raise ConfigEntryAuthFailed(exception) from exception
        except (
            CannotConnectError,
            RetryExhaustedError,
            NationalGridError,
        ) as exception:
            _LOGGER.warning("National Grid %s refresh failed: %s", mode, exception)
            if self._previous_update_success:
                _LOGGER.warning("National Grid service unavailable: %s", exception)
            self._previous_update_success = False
            raise UpdateFailed(exception) from exception
        finally:
            if startup:
                self._interval_only_mode = False

        if not self._previous_update_success:
            _LOGGER.info("National Grid service recovered")
        self._previous_update_success = True
        self._save_sign_in()
        return data

    async def _fetch_all_data(  # noqa: PLR0912, PLR0915
        self, *, startup: bool = False
    ) -> NationalGridCoordinatorData:
        """Fetch all data from the API."""
        selected_accounts: list[str] = self.config_entry.data.get(
            CONF_SELECTED_ACCOUNTS, []
        )

        started = time.monotonic()
        if self._interval_only_mode:
            _LOGGER.info("Interval-only refresh started")
        else:
            self._full_refresh_incomplete = False
            _LOGGER.info(
                "Full refresh started for %s account(s)", len(selected_accounts)
            )

        if self._is_first_refresh:
            _LOGGER.info("First refresh - fetching AMI from epoch via primary endpoint")

        if self._is_midnight_refresh:
            _LOGGER.info("Daily full refresh - will force full hourly import")

        # Seed each accumulator dict from previous data to preserve stale data
        # on per-account errors.  Build NationalGridCoordinatorData at the end.
        prev = self.data
        # A startup refresh skips the billing calls, so seed them from the cache.
        cache: dict[str, Any] = (
            self._stored.get(_BILLING_CACHE_KEY) or {} if startup and not prev else {}
        )
        if cache:
            _LOGGER.info(
                "Startup refresh - reusing billing data saved at %s",
                cache.get("fetched_at"),
            )

        def _seed(name: str) -> dict:
            if prev:
                return dict(getattr(prev, name))
            return dict(cache.get(name) or {})

        accounts = dict(prev.accounts) if prev else {}
        ami_usages = dict(prev.ami_usages) if prev else {}
        bills = _seed("bills")
        costs = _seed("costs")
        electric_bill_history = _seed("electric_bill_history")
        gas_bill_history = _seed("gas_bill_history")
        interval_reads = dict(prev.interval_reads) if prev else {}
        meters = dict(prev.meters) if prev else {}
        reading_dates = _seed("reading_dates")
        usages = _seed("usages")

        # Calculate from_month for usage query.
        # On first refresh: get up to 465 days of history
        # On subsequent refreshes: only get last 12 months
        today = datetime.now(tz=UTC).date()
        if self._is_first_refresh:
            # Go back ~465 days (15 months)
            from_date = today - timedelta(days=465)
            from_month = from_date.year * 100 + from_date.month
        else:
            # Normal operation: 12 months back
            from_month = (today.year - 1) * 100 + today.month

        if not self._interval_only_mode:
            _LOGGER.debug("Fetching usages from month: %s", from_month)

        # Accounts are independent, so fetch them concurrently. Every account
        # writes only under its own keys in the shared dicts.
        # The next reading dates are one call for all accounts, so they run
        # alongside the per-account fetches.
        results, _ = await asyncio.gather(
            asyncio.gather(
                *(
                    self._fetch_account_data(
                        account_id,
                        today,
                        from_month,
                        accounts,
                        meters,
                        usages,
                        costs,
                        bills,
                        electric_bill_history,
                        gas_bill_history,
                        ami_usages,
                        interval_reads,
                    )
                    for account_id in selected_accounts
                ),
                return_exceptions=True,
            ),
            self._fetch_reading_dates(selected_accounts, reading_dates),
        )
        for account_id, result in zip(selected_accounts, results, strict=True):
            if isinstance(result, InvalidAuthError):
                # Re-raise auth errors to trigger reauth flow.
                raise result
            if isinstance(
                result, (CannotConnectError, RetryExhaustedError, NationalGridError)
            ):
                if not self._interval_only_mode:
                    self._full_refresh_incomplete = True
                _LOGGER.warning(
                    "Error fetching data for account %s: %s", account_id, result
                )
            elif isinstance(result, BaseException):
                raise result

        # Log completion at INFO level with summary
        if self._interval_only_mode:
            interval_count = sum(len(r) for r in interval_reads.values())
            _LOGGER.info(
                "Interval-only refresh complete in %.1fs: %s interval reads fetched",
                time.monotonic() - started,
                interval_count,
            )
        else:
            ami_count = sum(len(a) for a in ami_usages.values())
            interval_count = sum(len(r) for r in interval_reads.values())
            _LOGGER.info(
                "Full refresh complete in %.1fs: %s AMI 15-min records,"
                " %s interval reads fetched",
                time.monotonic() - started,
                ami_count,
                interval_count,
            )
            if not self._full_refresh_incomplete:
                self._save_billing_cache(
                    {
                        "bills": bills,
                        "costs": costs,
                        "electric_bill_history": electric_bill_history,
                        "gas_bill_history": gas_bill_history,
                        "reading_dates": reading_dates,
                        "usages": usages,
                    }
                )

        # After first successful refresh, mark as complete and persist so
        # subsequent HA restarts skip the slow epoch→today AMI fetch.
        was_first_refresh = self._is_first_refresh
        if was_first_refresh:
            self._is_first_refresh = False
            _LOGGER.info("First refresh complete - switching to incremental updates")
            if self._store is not None:
                self._stored["initial_import_done"] = True
                self._store.async_delay_save(lambda: self._stored, _STORE_SAVE_DELAY)

        return NationalGridCoordinatorData(
            accounts=accounts,
            ami_usages=ami_usages,
            bills=bills,
            costs=costs,
            electric_bill_history=electric_bill_history,
            gas_bill_history=gas_bill_history,
            interval_reads=interval_reads,
            meters=meters,
            reading_dates=reading_dates,
            usages=usages,
            is_first_refresh=was_first_refresh,
            is_midnight_refresh=self._is_midnight_refresh,
        )

    async def _fetch_reading_dates(
        self, selected_accounts: list[str], reading_dates: dict[str, str | None]
    ) -> None:
        """Fetch the next scheduled reading date of each selected account."""
        if self._interval_only_mode:
            return
        try:
            async with self._request_slots:
                account_links = await self.api.get_linked_accounts()
        except (CannotConnectError, RetryExhaustedError, NationalGridError) as err:
            _LOGGER.debug("Could not fetch next reading dates: %s", err)
            return
        for link in account_links:
            acct_id = link.get("billingAccountId", "")
            if acct_id in selected_accounts:
                billing = link.get("billingAccount") or {}
                reading_dates[acct_id] = billing.get("nextSchedReadingDate")

    async def _fetch_account_data(  # noqa: PLR0913
        self,
        account_id: str,
        today: date,
        from_month: int,
        accounts: dict,
        meters: dict,
        usages: dict,
        costs: dict,
        bills: dict,
        electric_bill_history: dict,
        gas_bill_history: dict,
        ami_usages: dict,
        interval_reads: dict,
    ) -> None:
        """Fetch billing, usage, cost, and AMI data for a single account."""
        # Fetch billing account info (always needed for premise number).
        _LOGGER.debug("Fetching billing account: %s", account_id)
        async with self._request_slots:
            billing_account = await self.api.get_billing_account(account_id)
        accounts[account_id] = billing_account
        _LOGGER.debug(
            "Billing account %s: region=%s, meters=%s",
            account_id,
            billing_account.get("region"),
            len(billing_account.get("meter", {}).get("nodes", [])),
        )

        # Extract meters from the billing account.
        meter_nodes = billing_account.get("meter", {}).get("nodes", [])
        for meter in meter_nodes:
            service_point = str(meter.get("servicePointNumber") or "")
            if service_point:
                meters[meter_key(account_id, service_point)] = MeterData(
                    meter=meter,
                    account_id=account_id,
                    billing_account=billing_account,
                    service_point=service_point,
                )
                _LOGGER.debug(
                    "Found meter: service_point=%s, fuel_type=%s",
                    service_point,
                    meter.get("fuelType"),
                )

        async def _fetch_billing_data() -> None:
            """Fetch usage, cost and bill data, which do not depend on each other."""

            # A failed fetch returns None: keep the previous data and retry.
            async def _usages() -> None:
                result = await self._fetch_usages(account_id, from_month)
                if result is None:
                    self._full_refresh_incomplete = True
                else:
                    usages[account_id] = result

            async def _costs() -> None:
                # company_code is the region from the billing account.
                result = await self._fetch_costs(account_id, today, billing_account)
                if result is None:
                    self._full_refresh_incomplete = True
                else:
                    costs[account_id] = result

            async def _bills() -> None:
                result = await self._fetch_bills(account_id)
                if result is None:
                    self._full_refresh_incomplete = True
                else:
                    bills[account_id] = result

            await _gather(
                _usages(),
                _costs(),
                _bills(),
                # Business portal bill history (utility/supplier charge breakdown).
                self._fetch_bill_history(
                    accounts, account_id, electric_bill_history, gas_bill_history
                ),
            )

        # The billing data and the AMI data are independent, so fetch them
        # together. Usage/cost/bill fetching is skipped in interval-only mode.
        # AMI: in interval-only mode the slow GraphQL fetch is skipped and only
        # the interval reads run; in full mode both run.
        await _gather(
            self._fetch_ami_data(
                account_id,
                billing_account,
                meter_nodes,
                today,
                ami_usages,
                interval_reads,
                is_first_refresh=self._is_first_refresh,
            ),
            *([] if self._interval_only_mode else [_fetch_billing_data()]),
        )

    async def _fetch_usages(
        self, account_id: str, from_month: int
    ) -> list[EnergyUsage] | None:
        """Fetch energy usage records for an account.

        Args:
            account_id: Account ID to query.
            from_month: Start month in YYYYMM format.

        Returns:
            List of energy usage records, or None if the fetch failed.

        """
        try:
            async with self._request_slots:
                account_usages = await self.api.get_energy_usages(
                    account_number=account_id,
                    from_month=from_month,
                )
            _LOGGER.debug(
                "Fetched %s usage records for account %s",
                len(account_usages),
                account_id,
            )
        except (
            CannotConnectError,
            RetryExhaustedError,
            NationalGridError,
            ValueError,
        ) as err:
            _LOGGER.warning(
                "Could not fetch energy usages for account %s, keeping previous"
                " data: %s",
                account_id,
                err,
            )
            return None
        else:
            return account_usages

    async def _fetch_costs(
        self,
        account_id: str,
        today: date,
        billing_account: BillingAccount,
    ) -> list[EnergyUsageCost] | None:
        """Fetch energy cost records for an account; None if the fetch failed."""
        try:
            region = billing_account.get("region", "")
            if not region:
                _LOGGER.debug("No region for account %s, skipping costs", account_id)
                return []
            async with self._request_slots:
                account_costs = await self.api.get_energy_usage_costs(
                    account_number=account_id,
                    query_date=today,
                    company_code=region,
                )
            _LOGGER.debug(
                "Fetched %s cost records for account %s",
                len(account_costs),
                account_id,
            )
        except (
            CannotConnectError,
            RetryExhaustedError,
            NationalGridError,
            ValueError,
        ) as err:
            _LOGGER.warning(
                "Could not fetch energy costs for account %s, keeping previous"
                " data: %s",
                account_id,
                err,
            )
            return None
        else:
            return account_costs

    async def _fetch_bills(self, account_id: str) -> list[Bill] | None:
        """Fetch bill history for an account; None if the fetch failed."""
        try:
            async with self._request_slots:
                bills = await self.api.get_bills(account_id)
            _LOGGER.debug("Fetched %s bills for account %s", len(bills), account_id)
        except (
            CannotConnectError,
            RetryExhaustedError,
            NationalGridError,
            ValueError,
        ) as err:
            _LOGGER.warning(
                "Could not fetch bills for account %s, keeping previous data: %s",
                account_id,
                err,
            )
            return None
        else:
            return bills

    async def _fetch_bill_history(
        self,
        accounts: dict,
        account_id: str,
        electric_bill_history: dict,
        gas_bill_history: dict,
    ) -> None:
        """Fetch per-period bill history from the business portal for an account.

        Calls get_electric_bill_history / get_gas_bill_history based on the
        fuelTypes reported by the billing account. Failures are logged as
        warnings and the history dict for that fuel type is left unchanged
        (preserving stale data from the previous refresh).
        """
        billing_account = accounts.get(account_id)
        if not billing_account:
            return
        customer_number = billing_account.get("customerNumber")
        if customer_number is None:
            _LOGGER.warning(
                "Account %s has no customerNumber — skipping bill history fetch",
                account_id,
            )
            return
        customer_number = str(customer_number)
        fuel_types = [
            str(ft.get("type", "")).upper()
            for ft in billing_account.get("fuelTypes", [])
        ]

        if "ELECTRIC" in fuel_types:
            try:
                async with self._request_slots:
                    electric_bill_history[
                        account_id
                    ] = await self.api.get_electric_bill_history(
                        account_id, customer_number
                    )
                _LOGGER.debug(
                    "Fetched %s electric bill history records for account %s",
                    len(electric_bill_history[account_id]),
                    account_id,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Failed to fetch electric bill history for account %s: %s",
                    account_id,
                    err,
                )

        if "GAS" in fuel_types:
            try:
                async with self._request_slots:
                    gas_bill_history[account_id] = await self.api.get_gas_bill_history(
                        account_id, customer_number
                    )
                _LOGGER.debug(
                    "Fetched %s gas bill history records for account %s",
                    len(gas_bill_history[account_id]),
                    account_id,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Failed to fetch gas bill history for account %s: %s",
                    account_id,
                    err,
                )

    async def _fetch_ami_data(  # noqa: PLR0913
        self,
        account_id: str,
        billing_account: BillingAccount,
        meter_nodes: list[Meter],
        today: date,
        ami_usages: dict[str, list[AmiEnergyUsage]],
        interval_reads: dict[str, list[IntervalRead]],
        *,
        is_first_refresh: bool = False,
    ) -> None:
        """Fetch AMI and interval read data for all AMI-capable meters in an account.

        In full mode: fetches both AMI 15-min (GraphQL) and interval reads (REST).
        In interval-only mode: skips the slow AMI GraphQL fetch; interval reads only.
        Interval reads are always fetched for electric meters regardless of mode.
        """
        premise_number = str(billing_account.get("premiseNumber", ""))
        fetches: list[Awaitable[None]] = []
        for meter in meter_nodes:
            if not meter.get("hasAmiSmartMeter"):
                continue
            sp = str(meter.get("servicePointNumber", ""))
            if not sp:
                continue

            # Skip AMI fetch in interval-only mode
            # (AMI data only updates once daily around midnight)
            if not self._interval_only_mode:
                fetches.append(
                    self._fetch_ami_graphql_data(
                        meter,
                        premise_number,
                        sp,
                        today,
                        ami_usages,
                        account_id=account_id,
                        key=meter_key(account_id, sp),
                        is_first_refresh=is_first_refresh,
                    )
                )

            # Always fetch interval reads for electric meters (fast REST endpoint)
            fetches.append(
                self._fetch_interval_reads(
                    meter, premise_number, sp, account_id, interval_reads
                )
            )

        # Meters, and the two kinds of reads of one meter, are independent.
        await _gather(*fetches)

    async def _fetch_interval_reads(
        self,
        meter: Meter,
        premise_number: str,
        sp: str,
        account_id: str,
        interval_reads: dict[str, list[IntervalRead]],
    ) -> None:
        """Fetch interval reads for a single electric meter.

        Uses the nrtEnergyUsages GraphQL endpoint (same source as the NG web
        portal's Real-Time Usage view). The window always starts right where
        the AMI hourly stat's coverage ends, so interval reads pick up
        seamlessly from Hourly with no gap and no overlap (capped at
        _MAX_INTERVAL_LOOKBACK_DAYS back, in case AMI has been down a long
        time). Falls back to a 24h window — matching the portal's own
        default — only when AMI has no stats yet (e.g. a fresh install).

        Gas meters are skipped.
        """
        # Interval reads are for electric meters only.
        fuel_type = str(meter.get("fuelType", ""))
        if fuel_type == "Gas":
            return

        # Naive local time intentionally — the NG API expects the same local
        # (no-offset) format the web portal sends, not UTC.
        default_start = datetime.now() - timedelta(hours=24)  # noqa: DTZ005
        start_dt = default_start

        from .statistics import get_ami_last_covered_hour  # noqa: PLC0415

        ami_last_hour = await get_ami_last_covered_hour(self.hass, sp, account_id)
        if ami_last_hour is not None:
            ami_last_hour_local = ami_last_hour.astimezone().replace(tzinfo=None)
            max_lookback = datetime.now() - timedelta(  # noqa: DTZ005
                days=_MAX_INTERVAL_LOOKBACK_DAYS
            )
            start_dt = max(ami_last_hour_local, max_lookback)

        try:
            async with self._request_slots:
                reads = await self.api.get_interval_reads(
                    premise_number=premise_number,
                    service_point_number=sp,
                    start_datetime=start_dt,
                )
        except (
            CannotConnectError,
            RetryExhaustedError,
            NationalGridError,
        ) as err:
            if start_dt == default_start:
                _LOGGER.debug(
                    "Could not fetch interval reads for meter %s: %s", sp, err
                )
                return
            _LOGGER.info(
                "AMI-anchored interval-read window (from %s) failed for meter %s:"
                " %s — retrying with 24h fallback window",
                start_dt,
                sp,
                err,
            )
            try:
                async with self._request_slots:
                    reads = await self.api.get_interval_reads(
                        premise_number=premise_number,
                        service_point_number=sp,
                        start_datetime=default_start,
                    )
            except (
                CannotConnectError,
                RetryExhaustedError,
                NationalGridError,
            ) as err2:
                _LOGGER.debug(
                    "Fallback interval-read fetch also failed for meter %s: %s",
                    sp,
                    err2,
                )
                return

        interval_reads[meter_key(account_id, sp)] = reads

        if reads:
            times = [r.get("startTime") for r in reads if r.get("startTime")]
            if times:
                min_t = min(times)
                max_t = max(times)
                _LOGGER.debug(
                    "Fetched %s interval reads for meter %s (range: %s to %s)",
                    len(reads),
                    sp,
                    min_t[:_DATETIME_LOG_LEN]
                    if len(min_t) > _DATETIME_LOG_LEN
                    else min_t,
                    max_t[:_DATETIME_LOG_LEN]
                    if len(max_t) > _DATETIME_LOG_LEN
                    else max_t,
                )
            else:
                _LOGGER.debug("Fetched %s interval reads for meter %s", len(reads), sp)
        else:
            _LOGGER.debug("No interval reads returned for meter %s", sp)

    async def _resolve_incremental_ami_start(
        self, sp: str, account_id: str, fuel_type: str, today: date
    ) -> date:
        """Compute the start date for an incremental AMI fetch.

        Always reaches back at least _DEFAULT_AMI_LOOKBACK_DAYS, and extends
        further back to the last hour covered by recorded AMI statistics when
        publishing or previous refreshes fell behind (capped at
        _MAX_AMI_LOOKBACK_DAYS).
        """
        default_from = today - timedelta(days=_DEFAULT_AMI_LOOKBACK_DAYS)
        if not account_id:
            return default_from

        from .statistics import get_ami_last_covered_hour  # noqa: PLC0415

        ami_last_hour = await get_ami_last_covered_hour(
            self.hass,
            sp,
            account_id,
            is_gas=fuel_type == "Gas",
        )
        if ami_last_hour is None:
            return default_from

        ami_last_date = ami_last_hour.astimezone().date()
        max_lookback = today - timedelta(days=_MAX_AMI_LOOKBACK_DAYS)
        return min(default_from, max(ami_last_date, max_lookback))

    async def _fetch_ami_graphql_data(  # noqa: PLR0913
        self,
        meter: Meter,
        premise_number: str,
        sp: str,
        today: date,
        ami_usages: dict[str, list[AmiEnergyUsage]],
        *,
        account_id: str = "",
        key: str,
        is_first_refresh: bool = False,
    ) -> None:
        """Fetch AMI data for a single meter using a two-pass strategy.

        ``key`` is the coordinator meter key (see ``meter_key``) the results
        are stored under.

        Pass 1 — bulk history via get_ami_energy_usages() (daily/hourly endpoint):
          First refresh: epoch → today-4d (inclusive)
          Incremental:   min(today-7d, last covered AMI date, clamped to 45d)
                         → today-4d (inclusive)
          Falls back to get_ami_energy_usages_15min() over the same range if
          the primary fails entirely on first refresh.

        Pass 2 — recent 72 h via get_ami_energy_usages_15min():
          Always fetches today-3d → today at 15-min granularity so the most
          recent data is at full resolution. Errors are logged and skipped.

        The API includes both date bounds. Keep the ranges disjoint before
        concatenating them: statistics.py sums records into hourly buckets
        and cannot distinguish overlapping hourly and 15-minute readings.
        """
        meter_kwargs = {
            "meter_number": str(meter.get("meterNumber", "")),
            "premise_number": premise_number,
            "service_point_number": sp,
            "meter_point_number": str(meter.get("meterPointNumber", "")),
            "fuel_type": str(meter.get("fuelType", "")),
        }

        cutoff = today - timedelta(days=3)  # 72-hour boundary
        bulk_end = cutoff - timedelta(days=1)

        if is_first_refresh:
            date_from = date(1970, 1, 1)
            _LOGGER.info(
                "First refresh: fetching AMI epoch→%s (hourly) + %s→%s (15-min)"
                " for meter %s",
                bulk_end,
                cutoff,
                today,
                sp,
            )
        else:
            date_from = await self._resolve_incremental_ami_start(
                sp, account_id, meter_kwargs["fuel_type"], today
            )
            _LOGGER.debug(
                "Incremental: fetching AMI %s→%s (hourly) + %s→%s (15-min)"
                " for meter %s",
                date_from,
                bulk_end,
                cutoff,
                today,
                sp,
            )

        # Pass 1: bulk history (hourly records)
        ami_failed = False
        bulk_data: list[AmiEnergyUsage] = []
        try:
            async with self._request_slots:
                bulk_data = await self.api.get_ami_energy_usages(
                    date_from=date_from,
                    date_to=bulk_end,
                    **meter_kwargs,  # type: ignore[arg-type]
                )
        except (
            CannotConnectError,
            RetryExhaustedError,
            NationalGridError,
        ) as err:
            if is_first_refresh:
                # Primary method failed; retry the same range at 15-min resolution.
                _LOGGER.warning(
                    "Primary AMI fetch failed for meter %s: %s"
                    " — retrying the same range at 15-min resolution",
                    sp,
                    err,
                )
                try:
                    async with self._request_slots:
                        bulk_data = await self.api.get_ami_energy_usages_15min(
                            date_from=date_from,
                            date_to=bulk_end,
                            **meter_kwargs,  # type: ignore[arg-type]
                        )
                except (
                    CannotConnectError,
                    RetryExhaustedError,
                    NationalGridError,
                ) as err2:
                    ami_failed = True
                    _LOGGER.debug(
                        "Could not fetch bulk AMI for meter %s"
                        " (both methods failed): %s",
                        sp,
                        err2,
                    )
            else:
                ami_failed = True
                _LOGGER.debug("Could not fetch bulk AMI for meter %s: %s", sp, err)

        # Pass 2: recent 72 h at 15-min resolution
        recent_data: list[AmiEnergyUsage] = []
        try:
            async with self._request_slots:
                recent_data = await self.api.get_ami_energy_usages_15min(
                    date_from=cutoff,
                    date_to=today,
                    **meter_kwargs,  # type: ignore[arg-type]
                )
        except (
            CannotConnectError,
            RetryExhaustedError,
            NationalGridError,
        ) as err:
            ami_failed = True
            _LOGGER.debug("Could not fetch recent 15-min AMI for meter %s: %s", sp, err)

        combined = bulk_data + recent_data
        if combined:
            ami_usages[key] = combined
            self._log_ami_results(combined, sp)
        else:
            ami_failed = True

        if ami_failed:
            self._full_refresh_incomplete = True

    @staticmethod
    def _log_ami_results(ami_data: list[AmiEnergyUsage], sp: str) -> None:
        """Log AMI data results with date range info."""
        if ami_data:
            dates = [r.get("date") for r in ami_data if r.get("date")]
            if dates:
                _LOGGER.info(
                    "Fetched %s AMI records for meter %s (date range: %s to %s)",
                    len(ami_data),
                    sp,
                    min(dates),
                    max(dates),
                )
            else:
                _LOGGER.debug(
                    "Fetched %s AMI records for meter %s",
                    len(ami_data),
                    sp,
                )
        else:
            _LOGGER.debug(
                "No AMI records returned for meter %s",
                sp,
            )

    def get_meter_data(self, key: str) -> MeterData | None:
        """Get meter data by meter key (see ``meter_key``)."""
        if self.data is None:
            return None
        return self.data.meters.get(key)

    def get_current_bill(self, account_id: str) -> Bill | None:
        """Return the most recent bill for an account (bills are newest-first)."""
        if self.data is None:
            return None
        bills = self.data.bills.get(account_id, [])
        return bills[0] if bills else None

    def get_next_reading_date(self, account_id: str) -> str | None:
        """Get the next scheduled reading date for an account."""
        if self.data is None:
            return None
        return self.data.reading_dates.get(account_id)

    def get_latest_usage(
        self, account_id: str, fuel_type: str | None = None
    ) -> EnergyUsage | None:
        """Get the most recent energy usage for an account."""
        if self.data is None:
            return None
        account_usages = self.data.usages.get(account_id, [])
        if not account_usages:
            return None

        # Filter by fuel type if specified.
        # Map meter fuel type to usage type: Electric->KWH, Gas->THERMS.
        filtered = account_usages
        if fuel_type:
            usage_type_map = {
                "Electric": "TOTAL_KWH",
                "Gas": "THERMS",
            }
            usage_type = usage_type_map.get(fuel_type, fuel_type.upper())
            filtered = [u for u in account_usages if u.get("usageType") == usage_type]
            _LOGGER.debug(
                "Filtering usages: fuel_type=%s -> usage_type=%s, found %s matches",
                fuel_type,
                usage_type,
                len(filtered),
            )

        if not filtered:
            return None

        # Return most recent (highest usageYearMonth).
        return max(filtered, key=lambda u: u.get("usageYearMonth", 0))

    def get_latest_cost(
        self, account_id: str, fuel_type: str | None = None
    ) -> EnergyUsageCost | None:
        """Get the most recent energy cost for an account."""
        if self.data is None:
            return None
        account_costs = self.data.costs.get(account_id, [])
        if not account_costs:
            return None

        # Filter by fuel type if specified.
        # Cost records use fuelType field which may be "ELECTRIC" or "GAS" (uppercase).
        filtered = account_costs
        if fuel_type:
            # Try exact match first, then uppercase match.
            filtered = [
                c
                for c in account_costs
                if c.get("fuelType") == fuel_type
                or c.get("fuelType") == fuel_type.upper()
            ]

        if not filtered:
            return None

        # Return most recent by date (month is 1-12 only, not year-aware).
        return max(filtered, key=lambda c: c.get("date", ""))

    def get_all_usages(
        self, account_id: str, fuel_type: str | None = None
    ) -> list[EnergyUsage]:
        """Get all energy usages for an account, filtered by fuel type."""
        if self.data is None:
            return []
        account_usages = self.data.usages.get(account_id, [])
        if not account_usages:
            return []

        # Filter by fuel type if specified.
        if fuel_type:
            usage_type_map = {
                "Electric": "TOTAL_KWH",
                "Gas": "THERMS",
            }
            usage_type = usage_type_map.get(fuel_type, fuel_type.upper())
            return [u for u in account_usages if u.get("usageType") == usage_type]

        return list(account_usages)

    def get_all_costs(
        self, account_id: str, fuel_type: str | None = None
    ) -> list[EnergyUsageCost]:
        """Get all energy costs for an account, filtered by fuel type."""
        if self.data is None:
            return []
        account_costs = self.data.costs.get(account_id, [])
        if not account_costs:
            return []

        # Filter by fuel type if specified.
        if fuel_type:
            return [
                c
                for c in account_costs
                if c.get("fuelType") == fuel_type
                or c.get("fuelType") == fuel_type.upper()
            ]

        return list(account_costs)

    def get_latest_ami_usage(self, key: str) -> AmiEnergyUsage | None:
        """Get the most recent AMI usage reading for a meter key."""
        if self.data is None:
            return None
        readings = self.data.ami_usages.get(key, [])
        if not readings:
            return None
        return max(readings, key=lambda r: r.get("date", ""))

    def get_latest_electric_bill_record(
        self, account_id: str
    ) -> ElectricBillRecord | None:
        """Return the most recent electric bill history record for an account."""
        if self.data is None:
            return None
        records = self.data.electric_bill_history.get(account_id, [])
        return records[0] if records else None

    def get_latest_gas_bill_record(self, account_id: str) -> GasBillRecord | None:
        """Return the most recent gas bill history record for an account."""
        if self.data is None:
            return None
        records = self.data.gas_bill_history.get(account_id, [])
        return records[0] if records else None

    def get_all_electric_bill_records(
        self, account_id: str
    ) -> list[ElectricBillRecord]:
        """Return all electric bill history records for an account (newest-first)."""
        if self.data is None:
            return []
        return list(self.data.electric_bill_history.get(account_id, []))

    def get_all_gas_bill_records(self, account_id: str) -> list[GasBillRecord]:
        """Return all gas bill history records for an account (newest-first)."""
        if self.data is None:
            return []
        return list(self.data.gas_bill_history.get(account_id, []))

    def reset_to_first_refresh(self) -> None:
        """Reset the coordinator to perform a full historical data import.

        This sets the first refresh flag to True, which will cause the next
        refresh to fetch full historical data instead of just recent incremental
        data. Useful for recovering from data gaps or re-importing statistics.
        Also clears the persisted storage flag so the next HA restart also
        performs a full import.
        """
        _LOGGER.info(
            "Resetting coordinator to first refresh mode for full historical import"
        )
        self._is_first_refresh = True
        if self._store is not None:
            self._stored["initial_import_done"] = False
            self._store.async_delay_save(lambda: self._stored, _STORE_SAVE_DELAY)

    async def async_force_refresh_meter(self, key: str) -> None:
        """Fetch full AMI history for one meter and re-import its statistics.

        Used by the Force Refresh button entity. Fetches from epoch (as if it
        were a first refresh) for just the given service point, then re-imports
        that meter's statistics with force_import_all=True.
        """
        if self.data is None:
            _LOGGER.warning(
                "Force refresh: coordinator has no data yet for meter %s", key
            )
            return
        meter_data = self.get_meter_data(key)
        if meter_data is None:
            _LOGGER.warning(
                "Force refresh: meter %s not found in coordinator data", key
            )
            return
        service_point = meter_data.service_point

        today = datetime.now(tz=UTC).date()
        premise_number = str(meter_data.billing_account.get("premiseNumber", ""))

        _LOGGER.info("Force refresh triggered for meter %s", service_point)
        await self._fetch_ami_graphql_data(
            meter=meter_data.meter,
            premise_number=premise_number,
            sp=service_point,
            today=today,
            ami_usages=self.data.ami_usages,
            account_id=meter_data.account_id,
            key=key,
            is_first_refresh=True,
        )

        # Import stats for just this meter (deferred import avoids circular import
        # at module level; statistics.py imports coordinator only under TYPE_CHECKING)
        from .statistics import async_import_meter_statistics  # noqa: PLC0415

        async with self.import_lock:
            await async_import_meter_statistics(
                self.hass, self, key, force_import_all=True
            )
