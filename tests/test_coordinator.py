"""Tests for the National Grid coordinator."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from py_nationalgrid.exceptions import (
    CannotConnectError,
    InvalidAuthError,
    NationalGridError,
)

from custom_components.national_grid_us.const import (
    _LOGGER,
    CONF_SELECTED_ACCOUNTS,
    DOMAIN,
)
from custom_components.national_grid_us.coordinator import (
    _MAX_CONCURRENT_REQUESTS,
    NationalGridDataUpdateCoordinator,
    RefreshSchedule,
    refresh_schedule,
)

from .conftest import (
    MOCK_ACCOUNT_ID,
    MOCK_METER_KEY,
    MOCK_SERVICE_POINT,
    _mock_account_links,
    _mock_ami_usages,
    _mock_billing_account,
    _mock_bills,
    _mock_costs,
    _mock_electric_bill_history,
    _mock_gas_bill_history,
    _mock_usages,
)


def _make_coordinator(
    hass: HomeAssistant, api_mock: AsyncMock
) -> NationalGridDataUpdateCoordinator:
    """Create a coordinator with a mock API client and config entry."""
    mock_entry = MagicMock()
    mock_entry.entry_id = "test_entry_id"
    mock_entry.data = {CONF_SELECTED_ACCOUNTS: [MOCK_ACCOUNT_ID]}
    with (
        patch(
            "custom_components.national_grid_us.coordinator.async_create_clientsession",
        ),
        patch(
            "custom_components.national_grid_us.coordinator.NationalGridClient",
            return_value=api_mock,
        ),
    ):
        return NationalGridDataUpdateCoordinator(
            hass=hass,
            logger=_LOGGER,
            name=DOMAIN,
            update_interval=timedelta(hours=1),
            config_entry=mock_entry,
            username="test@example.com",
            password="password",
        )


def _make_api() -> AsyncMock:
    """Create a mock py_nationalgrid client."""
    api = AsyncMock()
    api.export_auth_state = MagicMock(return_value={"version": 1})
    api.restore_auth_state = AsyncMock(return_value=False)
    api.get_billing_account = AsyncMock(return_value=_mock_billing_account())
    api.get_energy_usages = AsyncMock(return_value=_mock_usages())
    api.get_energy_usage_costs = AsyncMock(return_value=_mock_costs())
    api.get_ami_energy_usages = AsyncMock(return_value=_mock_ami_usages())
    api.get_ami_energy_usages_15min = AsyncMock(return_value=_mock_ami_usages())
    api.get_linked_accounts = AsyncMock(return_value=_mock_account_links())
    api.get_interval_reads = AsyncMock(return_value=[])
    api.get_bills = AsyncMock(return_value=_mock_bills())
    api.get_electric_bill_history = AsyncMock(
        return_value=_mock_electric_bill_history()
    )
    api.get_gas_bill_history = AsyncMock(return_value=_mock_gas_bill_history())
    return api


async def test_coordinator_fetches_data(hass: HomeAssistant) -> None:
    """Test coordinator fetches and structures data correctly."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)

    data = await coordinator._async_update_data()

    assert MOCK_ACCOUNT_ID in data.accounts
    assert len(data.meters) == 2
    assert MOCK_ACCOUNT_ID in data.usages
    assert MOCK_ACCOUNT_ID in data.costs


async def test_coordinator_auth_error_raises(hass: HomeAssistant) -> None:
    """Test coordinator raises ConfigEntryAuthFailed on auth error."""
    api = _make_api()
    api.get_billing_account = AsyncMock(
        side_effect=InvalidAuthError("Bad creds"),
    )
    coordinator = _make_coordinator(hass, api)

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


async def test_coordinator_api_error_per_account(hass: HomeAssistant) -> None:
    """Test coordinator handles per-account API errors gracefully."""
    api = _make_api()
    api.get_billing_account = AsyncMock(
        side_effect=NationalGridError("Server error"),
    )
    coordinator = _make_coordinator(hass, api)

    # Per-account errors are caught and the account is skipped
    data = await coordinator._async_update_data()
    assert len(data.accounts) == 0
    assert len(data.meters) == 0


async def test_get_latest_usage(hass: HomeAssistant) -> None:
    """Test get_latest_usage filters by fuel type and returns most recent."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)

    # Populate coordinator data
    coordinator.data = await coordinator._async_update_data()

    # Electric usage (TOTAL_KWH)
    usage = coordinator.get_latest_usage(MOCK_ACCOUNT_ID, fuel_type="Electric")
    assert usage is not None
    assert usage["usageType"] == "TOTAL_KWH"
    assert usage["usageYearMonth"] == 202501

    # Gas usage (THERMS)
    usage = coordinator.get_latest_usage(MOCK_ACCOUNT_ID, fuel_type="Gas")
    assert usage is not None
    assert usage["usageType"] == "THERMS"

    # No filter
    usage = coordinator.get_latest_usage(MOCK_ACCOUNT_ID)
    assert usage is not None
    assert usage["usageYearMonth"] == 202501


async def test_get_latest_cost(hass: HomeAssistant) -> None:
    """Test get_latest_cost filters by fuel type."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)

    coordinator.data = await coordinator._async_update_data()

    cost = coordinator.get_latest_cost(MOCK_ACCOUNT_ID, fuel_type="Electric")
    assert cost is not None
    assert cost["fuelType"] == "ELECTRIC"

    cost = coordinator.get_latest_cost(MOCK_ACCOUNT_ID, fuel_type="Gas")
    assert cost is not None
    assert cost["fuelType"] == "GAS"


async def test_coordinator_logs_unavailable_on_failure(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test WARNING logged on first failure."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    # _fetch_all_data catches per-account errors, so we need to make
    # the coordinator's _fetch_all_data itself raise.
    coordinator._fetch_all_data = AsyncMock(
        side_effect=NationalGridError("Server down"),
    )

    with caplog.at_level(logging.WARNING), pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    assert "National Grid service unavailable" in caplog.text
    assert coordinator._previous_update_success is False


async def test_coordinator_logs_recovery(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test INFO logged on recovery after failure."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    # Simulate previous failure
    coordinator._previous_update_success = False

    with caplog.at_level(logging.INFO):
        await coordinator._async_update_data()

    assert "National Grid service recovered" in caplog.text
    assert coordinator._previous_update_success is True


async def test_coordinator_no_duplicate_unavailable_log(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test consecutive failures only log WARNING once."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator._fetch_all_data = AsyncMock(
        side_effect=NationalGridError("Server down"),
    )

    # First failure
    with caplog.at_level(logging.WARNING), pytest.raises(UpdateFailed):
        await coordinator._async_update_data()
    first_count = caplog.text.count("National Grid service unavailable")

    # Second failure
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()
    second_count = caplog.text.count("National Grid service unavailable")

    assert first_count == 1
    assert second_count == 1  # No additional log


async def test_get_all_usages(hass: HomeAssistant) -> None:
    """Test get_all_usages returns usages for account."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = await coordinator._async_update_data()

    usages = coordinator.get_all_usages(MOCK_ACCOUNT_ID)
    assert usages is not None
    assert len(usages) > 0


async def test_get_all_costs(hass: HomeAssistant) -> None:
    """Test get_all_costs returns costs for account."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = await coordinator._async_update_data()

    costs = coordinator.get_all_costs(MOCK_ACCOUNT_ID)
    assert costs is not None
    assert len(costs) > 0


async def test_get_latest_ami_usage(hass: HomeAssistant) -> None:
    """Test get_latest_ami_usage returns AMI data for service point."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = await coordinator._async_update_data()

    ami = coordinator.get_latest_ami_usage(MOCK_METER_KEY)
    assert ami is not None


async def test_fetch_usages_error_graceful(hass: HomeAssistant) -> None:
    """Test _fetch_all_data handles usages error gracefully."""
    api = _make_api()
    api.get_energy_usages = AsyncMock(
        side_effect=NationalGridError("usage fail"),
    )
    coordinator = _make_coordinator(hass, api)
    data = await coordinator._async_update_data()
    # Nothing to keep on the first refresh, so the account has no usages
    assert MOCK_ACCOUNT_ID not in data.usages


async def test_fetch_costs_error_graceful(hass: HomeAssistant) -> None:
    """Test _fetch_all_data handles costs error gracefully."""
    api = _make_api()
    api.get_energy_usage_costs = AsyncMock(
        side_effect=NationalGridError("cost fail"),
    )
    coordinator = _make_coordinator(hass, api)
    data = await coordinator._async_update_data()
    assert MOCK_ACCOUNT_ID not in data.costs


async def test_fetch_costs_no_region(hass: HomeAssistant) -> None:
    """Test _fetch_all_data handles missing region gracefully."""
    api = _make_api()
    billing = _mock_billing_account()
    billing["region"] = ""
    api.get_billing_account = AsyncMock(return_value=billing)
    coordinator = _make_coordinator(hass, api)
    data = await coordinator._async_update_data()
    assert data.costs[MOCK_ACCOUNT_ID] == []


async def test_fetch_ami_error_graceful(hass: HomeAssistant) -> None:
    """Test _fetch_all_data handles AMI error gracefully when both methods fail."""
    api = _make_api()
    api.get_ami_energy_usages = AsyncMock(side_effect=NationalGridError("ami fail"))
    api.get_ami_energy_usages_15min = AsyncMock(
        side_effect=NationalGridError("15min also fail"),
    )
    coordinator = _make_coordinator(hass, api)
    data = await coordinator._async_update_data()
    # AMI usages should not contain the service point that failed
    assert MOCK_SERVICE_POINT not in data.ami_usages


async def test_fetch_ami_error_incremental_pass2_still_runs(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test bulk AMI failure still provides recent 15-min data via Pass 2."""
    api = _make_api()
    api.get_ami_energy_usages = AsyncMock(
        side_effect=NationalGridError("incremental fail")
    )
    coordinator = _make_coordinator(hass, api)
    coordinator._is_first_refresh = False
    coordinator._startup_refresh = False

    with caplog.at_level(logging.DEBUG):
        data = await coordinator._async_update_data()

    # Pass 2 (recent 72 h) still ran and provided data
    assert MOCK_METER_KEY in data.ami_usages
    # 15-min was called with the recent ~3-day window, not a 50-day fallback
    call_kwargs = api.get_ami_energy_usages_15min.call_args
    days_back = (datetime.now(UTC).date() - call_kwargs.kwargs["date_from"]).days
    assert 2 <= days_back <= 4, f"Expected ~3-day recent window, got {days_back}"
    assert "Could not fetch bulk AMI for meter" in caplog.text


async def test_fetch_ami_falls_back_to_15min_on_primary_failure(
    hass: HomeAssistant,
) -> None:
    """Test first-refresh fallback: epoch-based 15-min call made, then Pass 2 runs."""
    from datetime import date as date_type

    api = _make_api()
    api.get_ami_energy_usages = AsyncMock(side_effect=NationalGridError("daily fail"))
    coordinator = _make_coordinator(hass, api)
    data = await coordinator._async_update_data()

    assert MOCK_METER_KEY in data.ami_usages

    # Two 15-min calls: one epoch-based fallback (Pass 1) + one recent 3-day (Pass 2)
    calls = api.get_ami_energy_usages_15min.call_args_list
    assert len(calls) >= 2, f"Expected ≥2 calls (fallback + recent), got {len(calls)}"
    # Fallback should use epoch (1970-01-01) as date_from, not a limited window
    date_froms = [c.kwargs["date_from"] for c in calls]
    assert any(d == date_type(1970, 1, 1) for d in date_froms), (
        f"Expected an epoch-based fallback call, got date_froms: {date_froms}"
    )


async def test_get_meter_data_none_when_no_data(hass: HomeAssistant) -> None:
    """Test get_meter_data returns None when data is None."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = None
    assert coordinator.get_meter_data("SP001") is None


async def test_get_latest_usage_none_when_no_data(hass: HomeAssistant) -> None:
    """Test get_latest_usage returns None when data is None."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = None
    assert coordinator.get_latest_usage("acct1") is None


async def test_get_latest_usage_none_when_no_usages(hass: HomeAssistant) -> None:
    """Test get_latest_usage returns None when account has no usages."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = await coordinator._async_update_data()
    assert coordinator.get_latest_usage("nonexistent_account") is None


async def test_get_latest_usage_filtered_empty(hass: HomeAssistant) -> None:
    """Test get_latest_usage returns None when fuel type filter matches nothing."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = await coordinator._async_update_data()
    assert coordinator.get_latest_usage(MOCK_ACCOUNT_ID, fuel_type="Solar") is None


async def test_get_latest_cost_none_when_no_data(hass: HomeAssistant) -> None:
    """Test get_latest_cost returns None when data is None."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = None
    assert coordinator.get_latest_cost("acct1") is None


async def test_get_latest_cost_none_when_no_costs(hass: HomeAssistant) -> None:
    """Test get_latest_cost returns None when account has no costs."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = await coordinator._async_update_data()
    assert coordinator.get_latest_cost("nonexistent_account") is None


async def test_get_latest_cost_filtered_empty(hass: HomeAssistant) -> None:
    """Test get_latest_cost returns None when fuel type filter matches nothing."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = await coordinator._async_update_data()
    assert coordinator.get_latest_cost(MOCK_ACCOUNT_ID, fuel_type="Solar") is None


async def test_get_latest_cost_uses_date_not_month_number(hass: HomeAssistant) -> None:
    """Test get_latest_cost sorts by date, not the month field.

    Regression: month is 1-12 only (not year-aware). December (month=12) must
    not be returned over a more recent January (month=1) from the next year.
    """
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = await coordinator._async_update_data()

    cost = coordinator.get_latest_cost(MOCK_ACCOUNT_ID, fuel_type="Electric")
    assert cost is not None
    assert cost["date"] == "2025-01-01"
    assert cost["amount"] == 120.50

    cost = coordinator.get_latest_cost(MOCK_ACCOUNT_ID, fuel_type="Gas")
    assert cost is not None
    assert cost["date"] == "2025-01-01"
    assert cost["amount"] == 45.00


async def test_get_all_usages_none_data(hass: HomeAssistant) -> None:
    """Test get_all_usages returns empty when data is None."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = None
    assert coordinator.get_all_usages("acct1") == []


async def test_get_all_usages_no_account(hass: HomeAssistant) -> None:
    """Test get_all_usages returns empty for unknown account."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = await coordinator._async_update_data()
    assert coordinator.get_all_usages("nonexistent") == []


async def test_get_all_usages_with_fuel_filter(hass: HomeAssistant) -> None:
    """Test get_all_usages filters by fuel type."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = await coordinator._async_update_data()
    gas_usages = coordinator.get_all_usages(MOCK_ACCOUNT_ID, fuel_type="Gas")
    assert all(u.get("usageType") == "THERMS" for u in gas_usages)


async def test_get_all_costs_none_data(hass: HomeAssistant) -> None:
    """Test get_all_costs returns empty when data is None."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = None
    assert coordinator.get_all_costs("acct1") == []


async def test_get_all_costs_no_account(hass: HomeAssistant) -> None:
    """Test get_all_costs returns empty for unknown account."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = await coordinator._async_update_data()
    assert coordinator.get_all_costs("nonexistent") == []


async def test_get_all_costs_with_fuel_filter(hass: HomeAssistant) -> None:
    """Test get_all_costs filters by fuel type."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = await coordinator._async_update_data()
    electric_costs = coordinator.get_all_costs(MOCK_ACCOUNT_ID, fuel_type="Electric")
    assert all(c.get("fuelType") == "ELECTRIC" for c in electric_costs)


async def test_get_latest_ami_usage_none_data(hass: HomeAssistant) -> None:
    """Test get_latest_ami_usage returns None when data is None."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = None
    assert coordinator.get_latest_ami_usage("SP001") is None


async def test_get_latest_ami_usage_no_readings(hass: HomeAssistant) -> None:
    """Test get_latest_ami_usage returns None when no readings exist."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = await coordinator._async_update_data()
    assert coordinator.get_latest_ami_usage("NONEXISTENT_SP") is None


async def test_get_current_bill_none_when_no_data(hass: HomeAssistant) -> None:
    """Test get_current_bill returns None when data is None."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = None
    assert coordinator.get_current_bill("acct1") is None


async def test_get_next_reading_date_none_when_no_data(hass: HomeAssistant) -> None:
    """Test get_next_reading_date returns None when data is None."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = None
    assert coordinator.get_next_reading_date("acct1") is None


# ---------------------------------------------------------------------------
# _async_setup tests
# ---------------------------------------------------------------------------


@patch("custom_components.national_grid_us.coordinator.Store")
async def test__async_setup_skips_first_refresh_when_done(
    mock_store_cls, hass: HomeAssistant
) -> None:
    """Test _async_setup sets _is_first_refresh=False when flag is persisted."""
    mock_store = AsyncMock()
    mock_store.async_load = AsyncMock(return_value={"initial_import_done": True})
    mock_store_cls.return_value = mock_store

    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    assert coordinator._is_first_refresh is True  # default

    await coordinator._async_setup()

    assert coordinator._is_first_refresh is False


@patch("custom_components.national_grid_us.coordinator.Store")
async def test__async_setup_allows_first_refresh_when_not_done(
    mock_store_cls, hass: HomeAssistant
) -> None:
    """Test _async_setup keeps _is_first_refresh=True when flag is absent."""
    mock_store = AsyncMock()
    mock_store.async_load = AsyncMock(return_value={})
    mock_store_cls.return_value = mock_store

    api = _make_api()
    coordinator = _make_coordinator(hass, api)

    await coordinator._async_setup()

    assert coordinator._is_first_refresh is True


@patch("custom_components.national_grid_us.coordinator.Store")
async def test__async_setup_allows_first_refresh_when_store_empty(
    mock_store_cls, hass: HomeAssistant
) -> None:
    """Test _async_setup keeps _is_first_refresh=True when store returns None."""
    mock_store = AsyncMock()
    mock_store.async_load = AsyncMock(return_value=None)
    mock_store_cls.return_value = mock_store

    api = _make_api()
    coordinator = _make_coordinator(hass, api)

    await coordinator._async_setup()

    assert coordinator._is_first_refresh is True


# ---------------------------------------------------------------------------
# async_force_refresh_meter tests
# ---------------------------------------------------------------------------


@patch(
    "custom_components.national_grid_us.statistics.async_import_meter_statistics",
    new_callable=AsyncMock,
)
async def test_async_force_refresh_meter_fetches_from_epoch(
    mock_import, hass: HomeAssistant
) -> None:
    """Test force refresh calls primary AMI method with epoch and imports stats."""
    from datetime import date

    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = await coordinator._async_update_data()

    await coordinator.async_force_refresh_meter(MOCK_METER_KEY)

    call_kwargs = api.get_ami_energy_usages.call_args
    date_from = call_kwargs.kwargs["date_from"]
    assert date_from == date(1970, 1, 1), f"Expected epoch, got {date_from}"

    # Statistics import should have been called for this service point
    mock_import.assert_called_once()
    _, kwargs = mock_import.call_args
    assert kwargs.get("force_import_all") is True


async def test_async_force_refresh_meter_no_data(hass: HomeAssistant) -> None:
    """Test force refresh is a no-op when coordinator has no data."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = None

    # Should not raise
    await coordinator.async_force_refresh_meter(MOCK_METER_KEY)
    # API should not have been called a second time
    api.get_ami_energy_usages.assert_not_called()


async def test_async_force_refresh_meter_unknown_sp(hass: HomeAssistant) -> None:
    """Test force refresh is a no-op for unknown service point."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = await coordinator._async_update_data()

    call_count_before = api.get_ami_energy_usages.call_count
    await coordinator.async_force_refresh_meter("UNKNOWN_SP")
    assert api.get_ami_energy_usages.call_count == call_count_before


# ---------------------------------------------------------------------------
# async_refresh_interval_only tests
# ---------------------------------------------------------------------------


async def test_async_refresh_interval_only_sets_and_clears_mode(
    hass: HomeAssistant,
) -> None:
    """Test interval-only mode flag is set during refresh and cleared after."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    mode_during_refresh = None

    original_fetch = coordinator._fetch_all_data

    async def _capture_mode(**_kwargs: object) -> object:
        nonlocal mode_during_refresh
        mode_during_refresh = coordinator._interval_only_mode
        return await original_fetch()

    coordinator._fetch_all_data = _capture_mode
    await coordinator.async_refresh_interval_only()

    assert mode_during_refresh is True
    assert coordinator._interval_only_mode is False


async def test_async_refresh_interval_only_skips_ami_fetch(
    hass: HomeAssistant,
) -> None:
    """Test interval-only refresh does not call get_ami_energy_usages."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator._is_first_refresh = False
    coordinator._startup_refresh = False
    await coordinator.async_refresh_interval_only()

    api.get_ami_energy_usages.assert_not_called()


async def test_async_refresh_interval_only_fetches_interval_reads(
    hass: HomeAssistant,
) -> None:
    """Test interval-only refresh still calls get_interval_reads."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator._is_first_refresh = False
    coordinator._startup_refresh = False
    await coordinator.async_refresh_interval_only()

    api.get_interval_reads.assert_called()


# ---------------------------------------------------------------------------
# async_refresh_full_with_clear tests
# ---------------------------------------------------------------------------


async def test_async_refresh_full_with_clear_sets_and_clears_mode(
    hass: HomeAssistant,
) -> None:
    """Test midnight refresh flag is set during refresh and cleared after."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    mode_during_refresh = None

    original_fetch = coordinator._fetch_all_data

    async def _capture_mode(**_kwargs: object) -> object:
        nonlocal mode_during_refresh
        mode_during_refresh = coordinator._is_midnight_refresh
        return await original_fetch()

    coordinator._fetch_all_data = _capture_mode
    await coordinator.async_refresh_full_with_clear()

    assert mode_during_refresh is True
    assert coordinator._is_midnight_refresh is False


async def test_async_refresh_full_with_clear_clears_pending_on_success(
    hass: HomeAssistant,
) -> None:
    """Test pending_full_refresh is cleared after a successful full refresh."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator._pending_full_refresh = True

    await coordinator.async_refresh_full_with_clear()

    assert coordinator._pending_full_refresh is False


async def test_async_refresh_full_with_clear_sets_pending_on_failure(
    hass: HomeAssistant,
) -> None:
    """Test pending_full_refresh is set when the full refresh fails."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator._fetch_all_data = AsyncMock(
        side_effect=NationalGridError("boom"),
    )

    await coordinator.async_refresh_full_with_clear()

    assert coordinator._pending_full_refresh is True


@patch("custom_components.national_grid_us.coordinator.Store")
async def test_async_refresh_full_with_clear_sets_pending_on_ami_error(
    mock_store_cls: MagicMock, hass: HomeAssistant
) -> None:
    """Test AMI errors during midnight refresh set pending retry and skip cache save."""
    mock_store = _store_with({"initial_import_done": True})
    mock_store_cls.return_value = mock_store

    api = _make_api()
    api.get_ami_energy_usages = AsyncMock(side_effect=NationalGridError("504 timeout"))
    api.get_ami_energy_usages_15min = AsyncMock(
        side_effect=NationalGridError("504 timeout")
    )
    coordinator = _make_coordinator(hass, api)
    await coordinator._async_setup()

    await coordinator.async_refresh_full_with_clear()

    assert coordinator.last_update_success is True
    assert coordinator.pending_full_refresh is True
    assert "billing_cache" not in coordinator._stored


@patch("custom_components.national_grid_us.coordinator.Store")
async def test_async_refresh_full_with_clear_sets_pending_on_empty_ami(
    mock_store_cls: MagicMock, hass: HomeAssistant
) -> None:
    """Test empty AMI responses (e.g. swallowed 504s) set retry and skip cache."""
    mock_store = _store_with({"initial_import_done": True})
    mock_store_cls.return_value = mock_store

    api = _make_api()
    api.get_ami_energy_usages = AsyncMock(return_value=[])
    api.get_ami_energy_usages_15min = AsyncMock(return_value=[])
    coordinator = _make_coordinator(hass, api)
    await coordinator._async_setup()

    await coordinator.async_refresh_full_with_clear()

    assert coordinator.pending_full_refresh is True
    assert "billing_cache" not in coordinator._stored


async def test_async_refresh_full_with_clear_sets_pending_on_account_error(
    hass: HomeAssistant,
) -> None:
    """Test per-account errors during midnight refresh set pending_full_refresh."""
    api = _make_api()
    api.get_billing_account = AsyncMock(side_effect=NationalGridError("504 timeout"))
    coordinator = _make_coordinator(hass, api)
    coordinator._is_first_refresh = False

    await coordinator.async_refresh_full_with_clear()

    assert coordinator.pending_full_refresh is True


@pytest.mark.parametrize(
    "method", ["get_energy_usages", "get_energy_usage_costs", "get_bills"]
)
async def test_async_refresh_full_with_clear_sets_pending_on_billing_error(
    hass: HomeAssistant, method: str
) -> None:
    """Test a failed usage, cost or bills fetch retries the full refresh."""
    api = _make_api()
    setattr(api, method, AsyncMock(side_effect=NationalGridError("504 timeout")))
    coordinator = _make_coordinator(hass, api)
    coordinator._is_first_refresh = False

    await coordinator.async_refresh_full_with_clear()

    assert coordinator.last_update_success is True
    assert coordinator.pending_full_refresh is True


@patch("custom_components.national_grid_us.coordinator.Store")
async def test_async_refresh_full_with_clear_recovers_after_ami_failure(
    mock_store_cls: MagicMock, hass: HomeAssistant
) -> None:
    """Test a subsequent healthy full refresh clears pending_full_refresh and caches."""
    mock_store = _store_with({"initial_import_done": True})
    mock_store_cls.return_value = mock_store

    api = _make_api()
    api.get_ami_energy_usages = AsyncMock(return_value=[])
    api.get_ami_energy_usages_15min = AsyncMock(return_value=[])
    coordinator = _make_coordinator(hass, api)
    await coordinator._async_setup()

    await coordinator.async_refresh_full_with_clear()
    assert coordinator.pending_full_refresh is True
    assert "billing_cache" not in coordinator._stored

    api.get_ami_energy_usages = AsyncMock(return_value=_mock_ami_usages())
    api.get_ami_energy_usages_15min = AsyncMock(return_value=_mock_ami_usages())

    await coordinator.async_refresh_full_with_clear()
    assert coordinator.pending_full_refresh is False
    assert "billing_cache" in coordinator._stored


async def test_async_refresh_full_with_clear_stops_retrying_after_cap(
    hass: HomeAssistant,
) -> None:
    """Test hourly retries stop after _MAX_FULL_REFRESH_RETRIES until next midnight."""
    from custom_components.national_grid_us.coordinator import (
        _MAX_FULL_REFRESH_RETRIES,
    )

    api = _make_api()
    api.get_ami_energy_usages = AsyncMock(return_value=[])
    api.get_ami_energy_usages_15min = AsyncMock(return_value=[])
    coordinator = _make_coordinator(hass, api)
    coordinator._is_first_refresh = False

    for _ in range(_MAX_FULL_REFRESH_RETRIES):
        await coordinator.async_refresh_full_with_clear()
        assert coordinator.pending_full_refresh is True

    # Next failure exceeds the cap and stops retrying until the next midnight cycle
    await coordinator.async_refresh_full_with_clear()
    assert coordinator.pending_full_refresh is False


# ---------------------------------------------------------------------------
# reset_to_first_refresh tests
# ---------------------------------------------------------------------------


@patch("custom_components.national_grid_us.coordinator.Store")
async def test_reset_to_first_refresh_sets_flag(
    mock_store_cls, hass: HomeAssistant
) -> None:
    """Test reset_to_first_refresh sets _is_first_refresh back to True."""
    mock_store = AsyncMock()
    mock_store.async_load = AsyncMock(return_value={"initial_import_done": True})
    mock_store.async_delay_save = MagicMock()
    mock_store_cls.return_value = mock_store

    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    await coordinator._async_setup()
    assert coordinator._is_first_refresh is False

    coordinator.reset_to_first_refresh()
    assert coordinator._is_first_refresh is True
    saved = mock_store.async_delay_save.call_args.args[0]()
    assert saved["initial_import_done"] is False


# ---------------------------------------------------------------------------
# _seed_from_previous tests
# ---------------------------------------------------------------------------


async def test_first_fetch_produces_populated_data(hass: HomeAssistant) -> None:
    """Test coordinator produces complete data on first fetch from no previous state."""
    from custom_components.national_grid_us.coordinator import (
        NationalGridCoordinatorData,
    )

    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = None

    data = await coordinator._async_update_data()
    assert isinstance(data, NationalGridCoordinatorData)
    assert MOCK_ACCOUNT_ID in data.accounts
    assert len(data.meters) == 2
    assert MOCK_ACCOUNT_ID in data.usages
    assert MOCK_ACCOUNT_ID in data.costs
    assert data.ami_usages
    assert data.interval_reads


# ---------------------------------------------------------------------------
# First refresh date window test
# ---------------------------------------------------------------------------


async def test_incremental_full_refresh_uses_7_day_window(
    hass: HomeAssistant,
) -> None:
    """Test non-first full refresh fetches AMI from today-7d (incremental window)."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator._is_first_refresh = False
    coordinator._startup_refresh = False

    await coordinator._async_update_data()

    call_kwargs = api.get_ami_energy_usages.call_args
    date_from = call_kwargs.kwargs["date_from"]
    days_back = (datetime.now(UTC).date() - date_from).days
    assert 6 <= days_back <= 8, f"Expected 7-day incremental window, got {days_back}"


async def test_incremental_full_refresh_anchors_to_stale_ami_last_hour(
    hass: HomeAssistant,
) -> None:
    """Test incremental AMI fetch reaches back to last covered hour when >7d behind."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator._is_first_refresh = False
    coordinator._startup_refresh = False

    stale_ami_hour = datetime.now(tz=UTC) - timedelta(days=14)
    with patch(
        "custom_components.national_grid_us.statistics.get_ami_last_covered_hour",
        AsyncMock(return_value=stale_ami_hour),
    ):
        await coordinator._async_update_data()

    date_from = api.get_ami_energy_usages.call_args.kwargs["date_from"]
    days_back = (datetime.now(UTC).date() - date_from).days
    assert 13 <= days_back <= 15, f"Expected ~14-day anchored window, got {days_back}"


async def test_incremental_full_refresh_caps_ami_lookback_at_45_days(
    hass: HomeAssistant,
) -> None:
    """Test incremental AMI lookback is capped at 45 days for very stale stats."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator._is_first_refresh = False
    coordinator._startup_refresh = False

    very_stale_ami_hour = datetime.now(tz=UTC) - timedelta(days=90)
    with patch(
        "custom_components.national_grid_us.statistics.get_ami_last_covered_hour",
        AsyncMock(return_value=very_stale_ami_hour),
    ):
        await coordinator._async_update_data()

    date_from = api.get_ami_energy_usages.call_args.kwargs["date_from"]
    days_back = (datetime.now(UTC).date() - date_from).days
    assert days_back == 45


def test_log_ami_results_no_dates(caplog: pytest.LogCaptureFixture) -> None:
    """Test _log_ami_results when readings exist but have no date field."""
    import logging

    from custom_components.national_grid_us.coordinator import (
        NationalGridDataUpdateCoordinator,
    )

    readings = [{"quantity": 5.0}]  # no "date" key
    with caplog.at_level(logging.DEBUG):
        NationalGridDataUpdateCoordinator._log_ami_results(readings, "SP_TEST")

    assert "1 AMI records for meter SP_TEST" in caplog.text


def test_log_ami_results_empty(caplog: pytest.LogCaptureFixture) -> None:
    """Test _log_ami_results when ami_data is an empty list."""
    import logging

    from custom_components.national_grid_us.coordinator import (
        NationalGridDataUpdateCoordinator,
    )

    with caplog.at_level(logging.DEBUG):
        NationalGridDataUpdateCoordinator._log_ami_results([], "SP_TEST")

    assert "No AMI records returned for meter SP_TEST" in caplog.text


async def test_interval_reads_skips_gas_meter(hass: HomeAssistant) -> None:
    """Test _fetch_interval_reads is skipped for AMI-capable Gas meters."""
    api = _make_api()
    gas_billing = {
        "billingAccountId": MOCK_ACCOUNT_ID,
        "region": "KEDNY",
        "premiseNumber": "PREM001",
        "meter": {
            "nodes": [
                {
                    "servicePointNumber": MOCK_SERVICE_POINT,
                    "meterNumber": "MTR001",
                    "meterPointNumber": "MPT001",
                    "fuelType": "Gas",
                    "hasAmiSmartMeter": True,
                }
            ],
        },
    }
    api.get_billing_account = AsyncMock(return_value=gas_billing)
    coordinator = _make_coordinator(hass, api)
    coordinator._is_first_refresh = False
    coordinator._startup_refresh = False

    await coordinator._async_update_data()

    api.get_interval_reads.assert_not_called()


async def test_interval_reads_log_without_starttime(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test _fetch_interval_reads logs when reads have no startTime."""
    import logging

    api = _make_api()
    api.get_interval_reads = AsyncMock(return_value=[{"value": 0.5}])
    coordinator = _make_coordinator(hass, api)
    coordinator._is_first_refresh = False
    coordinator._startup_refresh = False

    with caplog.at_level(logging.DEBUG):
        await coordinator._async_update_data()

    assert "Fetched 1 interval reads for meter" in caplog.text


async def test_ami_fetch_skips_meter_with_no_service_point(
    hass: HomeAssistant,
) -> None:
    """Test _fetch_ami_data skips AMI meters that have no servicePointNumber."""
    api = _make_api()
    billing = {
        "billingAccountId": MOCK_ACCOUNT_ID,
        "region": "KEDNY",
        "premiseNumber": "PREM001",
        "meter": {
            "nodes": [
                {
                    "servicePointNumber": "",
                    "meterNumber": "MTR001",
                    "fuelType": "Electric",
                    "hasAmiSmartMeter": True,
                }
            ],
        },
    }
    api.get_billing_account = AsyncMock(return_value=billing)
    coordinator = _make_coordinator(hass, api)
    coordinator._is_first_refresh = False
    coordinator._startup_refresh = False

    await coordinator._async_update_data()

    api.get_ami_energy_usages.assert_not_called()
    api.get_interval_reads.assert_not_called()


async def test_interval_reads_empty_response(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test _fetch_interval_reads logs when API returns empty list."""
    api = _make_api()
    api.get_interval_reads = AsyncMock(return_value=[])
    coordinator = _make_coordinator(hass, api)
    coordinator._is_first_refresh = False
    coordinator._startup_refresh = False

    with caplog.at_level(logging.DEBUG):
        await coordinator._async_update_data()

    assert "No interval reads returned for meter" in caplog.text


async def test_interval_reads_exception_is_logged(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test _fetch_interval_reads logs and swallows known API exceptions."""
    api = _make_api()
    api.get_interval_reads = AsyncMock(side_effect=CannotConnectError("timeout"))
    coordinator = _make_coordinator(hass, api)
    coordinator._is_first_refresh = False
    coordinator._startup_refresh = False

    with caplog.at_level(logging.DEBUG):
        await coordinator._async_update_data()

    assert "Could not fetch interval reads for meter" in caplog.text


async def test_interval_reads_widens_window_when_ami_behind(
    hass: HomeAssistant,
) -> None:
    """Test the interval-read window widens when AMI is several days behind."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator._is_first_refresh = False
    coordinator._startup_refresh = False

    old_ami_hour = datetime.now(tz=UTC) - timedelta(days=3)
    with patch(
        "custom_components.national_grid_us.statistics.get_ami_last_covered_hour",
        AsyncMock(return_value=old_ami_hour),
    ):
        await coordinator._async_update_data()

    start_dt = api.get_interval_reads.call_args.kwargs["start_datetime"]
    # Widened window should reach back well past the default 24h
    assert (datetime.now() - start_dt) > timedelta(hours=36)  # noqa: DTZ005


async def test_interval_reads_narrows_window_when_ami_is_current(
    hass: HomeAssistant,
) -> None:
    """Test the window anchors to AMI's last hour even when that's recent.

    Interval reads should always pick up exactly where Hourly left off, not
    just when Hourly is more than 24h behind — otherwise a still-current AMI
    series and a fixed 24h interval window can each end up requesting/
    reporting the same recent hours redundantly.
    """
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator._is_first_refresh = False
    coordinator._startup_refresh = False

    recent_ami_hour = datetime.now(tz=UTC) - timedelta(hours=2)
    with patch(
        "custom_components.national_grid_us.statistics.get_ami_last_covered_hour",
        AsyncMock(return_value=recent_ami_hour),
    ):
        await coordinator._async_update_data()

    start_dt = api.get_interval_reads.call_args.kwargs["start_datetime"]
    # Window should narrow to ~2h back, not stay at the default 24h
    assert (datetime.now() - start_dt) < timedelta(hours=6)  # noqa: DTZ005


async def test_interval_reads_window_capped_at_max_lookback(
    hass: HomeAssistant,
) -> None:
    """Test the widened window never exceeds _MAX_INTERVAL_LOOKBACK_DAYS."""
    from custom_components.national_grid_us.coordinator import (
        _MAX_INTERVAL_LOOKBACK_DAYS,
    )

    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator._is_first_refresh = False
    coordinator._startup_refresh = False

    very_old_ami_hour = datetime.now(tz=UTC) - timedelta(days=30)
    with patch(
        "custom_components.national_grid_us.statistics.get_ami_last_covered_hour",
        AsyncMock(return_value=very_old_ami_hour),
    ):
        await coordinator._async_update_data()

    start_dt = api.get_interval_reads.call_args.kwargs["start_datetime"]
    age = datetime.now() - start_dt  # noqa: DTZ005
    assert age <= timedelta(days=_MAX_INTERVAL_LOOKBACK_DAYS, hours=1)
    assert age >= timedelta(days=_MAX_INTERVAL_LOOKBACK_DAYS - 1)


async def test_interval_reads_widened_window_falls_back_on_error(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test a failed widened fetch retries with the default 24h window."""
    api = _make_api()
    api.get_interval_reads = AsyncMock(
        side_effect=[CannotConnectError("timeout"), [{"startTime": "x", "value": 1}]]
    )
    coordinator = _make_coordinator(hass, api)
    coordinator._is_first_refresh = False
    coordinator._startup_refresh = False

    old_ami_hour = datetime.now(tz=UTC) - timedelta(days=3)
    with (
        patch(
            "custom_components.national_grid_us.statistics.get_ami_last_covered_hour",
            AsyncMock(return_value=old_ami_hour),
        ),
        caplog.at_level(logging.INFO),
    ):
        data = await coordinator._async_update_data()

    assert api.get_interval_reads.call_count == 2
    assert "retrying with 24h fallback window" in caplog.text
    assert data.interval_reads[MOCK_METER_KEY] == [{"startTime": "x", "value": 1}]


async def test_interval_reads_widened_window_fallback_also_fails(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test both the widened fetch and the 24h fallback failing is logged."""
    api = _make_api()
    api.get_interval_reads = AsyncMock(
        side_effect=[
            CannotConnectError("timeout"),
            CannotConnectError("timeout again"),
        ]
    )
    coordinator = _make_coordinator(hass, api)
    coordinator._is_first_refresh = False
    coordinator._startup_refresh = False

    old_ami_hour = datetime.now(tz=UTC) - timedelta(days=3)
    with (
        patch(
            "custom_components.national_grid_us.statistics.get_ami_last_covered_hour",
            AsyncMock(return_value=old_ami_hour),
        ),
        caplog.at_level(logging.DEBUG),
    ):
        await coordinator._async_update_data()

    assert api.get_interval_reads.call_count == 2
    assert "Fallback interval-read fetch also failed" in caplog.text


async def test_first_refresh_ami_uses_epoch(hass: HomeAssistant) -> None:
    """Test first refresh calls primary AMI method with epoch as date_from."""
    from datetime import date

    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    assert coordinator._is_first_refresh is True

    await coordinator._async_update_data()

    call_kwargs = api.get_ami_energy_usages.call_args
    date_from = call_kwargs.kwargs["date_from"]
    assert date_from == date(1970, 1, 1), f"Expected epoch, got {date_from}"


async def test_coordinator_reading_dates_populated(hass: HomeAssistant) -> None:
    """Test reading_dates is populated from get_linked_accounts."""
    api = _make_api()
    api.get_linked_accounts = AsyncMock(
        return_value=_mock_account_links(
            account_id=MOCK_ACCOUNT_ID, next_reading_date="2025-06-01"
        )
    )
    coordinator = _make_coordinator(hass, api)

    coordinator.data = await coordinator._async_update_data()

    assert coordinator.data.reading_dates.get(MOCK_ACCOUNT_ID) == "2025-06-01"
    assert coordinator.get_next_reading_date(MOCK_ACCOUNT_ID) == "2025-06-01"


async def test_coordinator_reading_dates_none_value(hass: HomeAssistant) -> None:
    """Test reading_dates stores None when nextSchedReadingDate is absent."""
    api = _make_api()
    api.get_linked_accounts = AsyncMock(
        return_value=_mock_account_links(
            account_id=MOCK_ACCOUNT_ID, next_reading_date=None
        )
    )
    coordinator = _make_coordinator(hass, api)

    coordinator.data = await coordinator._async_update_data()

    assert coordinator.data.reading_dates.get(MOCK_ACCOUNT_ID) is None
    assert coordinator.get_next_reading_date(MOCK_ACCOUNT_ID) is None


async def test_coordinator_reading_dates_api_error_skipped(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test get_linked_accounts error is logged at DEBUG and not re-raised."""
    api = _make_api()
    api.get_linked_accounts = AsyncMock(side_effect=CannotConnectError("timeout"))
    coordinator = _make_coordinator(hass, api)

    with caplog.at_level(logging.DEBUG):
        coordinator.data = await coordinator._async_update_data()

    assert "Could not fetch next reading dates" in caplog.text
    assert coordinator.data.reading_dates == {}


async def test_seed_from_previous_preserves_reading_dates(
    hass: HomeAssistant,
) -> None:
    """Test reading_dates is preserved across incremental refreshes when API errors."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)

    coordinator.data = await coordinator._async_update_data()
    assert MOCK_ACCOUNT_ID in coordinator.data.reading_dates

    api.get_linked_accounts = AsyncMock(side_effect=CannotConnectError("timeout"))
    coordinator._is_first_refresh = False
    coordinator._startup_refresh = False
    data2 = await coordinator._async_update_data()

    assert MOCK_ACCOUNT_ID in data2.reading_dates


async def test_coordinator_bills_populated(hass: HomeAssistant) -> None:
    """Test bills are fetched and stored keyed by account_id."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)

    coordinator.data = await coordinator._async_update_data()

    bills = coordinator.data.bills.get(MOCK_ACCOUNT_ID, [])
    assert len(bills) == 2
    assert bills[0]["currentChargesAmount"] == 145.50
    assert bills[0]["dueDate"] == "2025-01-22"


async def test_coordinator_get_current_bill(hass: HomeAssistant) -> None:
    """Test get_current_bill returns the most recent (first) bill."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)

    coordinator.data = await coordinator._async_update_data()
    bill = coordinator.get_current_bill(MOCK_ACCOUNT_ID)

    assert bill is not None
    assert bill["currentChargesAmount"] == 145.50
    assert bill["status"] == "UNPAID"


async def test_coordinator_get_current_bill_no_bills(hass: HomeAssistant) -> None:
    """Test get_current_bill returns None when no bills available."""
    api = _make_api()
    api.get_bills = AsyncMock(return_value=[])
    coordinator = _make_coordinator(hass, api)

    coordinator.data = await coordinator._async_update_data()

    assert coordinator.get_current_bill(MOCK_ACCOUNT_ID) is None


async def test_coordinator_bills_error_skipped(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test bill fetch errors are logged and not re-raised."""
    api = _make_api()
    api.get_bills = AsyncMock(side_effect=CannotConnectError("timeout"))
    coordinator = _make_coordinator(hass, api)

    with caplog.at_level(logging.DEBUG):
        coordinator.data = await coordinator._async_update_data()

    assert "Could not fetch bills" in caplog.text
    assert coordinator.data.bills.get(MOCK_ACCOUNT_ID, []) == []


async def test_seed_from_previous_preserves_bills(hass: HomeAssistant) -> None:
    """Test bills are preserved across incremental refreshes when API errors."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)

    coordinator.data = await coordinator._async_update_data()
    assert MOCK_ACCOUNT_ID in coordinator.data.bills

    api.get_bills = AsyncMock(side_effect=CannotConnectError("timeout"))
    coordinator._is_first_refresh = False
    coordinator._startup_refresh = False
    data2 = await coordinator._async_update_data()

    assert MOCK_ACCOUNT_ID in data2.bills


async def test_seed_from_previous_preserves_usages_and_costs(
    hass: HomeAssistant,
) -> None:
    """Test a failed usage or cost fetch keeps the previous refresh's records."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = await coordinator._async_update_data()

    api.get_energy_usages = AsyncMock(side_effect=NationalGridError("504"))
    api.get_energy_usage_costs = AsyncMock(side_effect=NationalGridError("504"))
    coordinator._is_first_refresh = False
    coordinator._startup_refresh = False
    data2 = await coordinator._async_update_data()

    assert data2.usages[MOCK_ACCOUNT_ID] == _mock_usages()
    assert data2.costs[MOCK_ACCOUNT_ID] == _mock_costs()


# ---------------------------------------------------------------------------
# Bill history (_fetch_bill_history / get_latest_*_bill_record) tests
# ---------------------------------------------------------------------------


async def test_fetch_bill_history_electric(hass: HomeAssistant) -> None:
    """Test electric bill history is fetched and stored keyed by account_id."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)

    coordinator.data = await coordinator._async_update_data()

    records = coordinator.data.electric_bill_history.get(MOCK_ACCOUNT_ID, [])
    assert len(records) == 2
    assert records[0]["utilityCharges"] == 98.40
    assert records[0]["supplierCharges"] == 47.10
    assert records[0]["avgDailyUsage"] == 16.77
    # customerNumber must be coerced to str before the API call (model returns int)
    api.get_electric_bill_history.assert_called_once_with(MOCK_ACCOUNT_ID, "987654321")


async def test_fetch_bill_history_gas(hass: HomeAssistant) -> None:
    """Test gas bill history is fetched and stored keyed by account_id."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)

    coordinator.data = await coordinator._async_update_data()

    records = coordinator.data.gas_bill_history.get(MOCK_ACCOUNT_ID, [])
    assert len(records) == 1
    assert records[0]["utilityCharges"] == 28.80
    assert records[0]["avgDailyUsage"] == 1.03
    # customerNumber must be coerced to str before the API call (model returns int)
    api.get_gas_bill_history.assert_called_once_with(MOCK_ACCOUNT_ID, "987654321")


async def test_fetch_bill_history_electric_api_failure(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test electric bill history failure is logged as WARNING and does not raise."""
    api = _make_api()
    api.get_electric_bill_history = AsyncMock(
        side_effect=Exception("business portal unavailable")
    )
    coordinator = _make_coordinator(hass, api)

    with caplog.at_level(logging.WARNING):
        coordinator.data = await coordinator._async_update_data()

    assert "Failed to fetch electric bill history" in caplog.text
    assert coordinator.data.electric_bill_history.get(MOCK_ACCOUNT_ID) is None


async def test_fetch_bill_history_gas_api_failure(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test gas bill history failure is logged as WARNING and does not raise."""
    api = _make_api()
    api.get_gas_bill_history = AsyncMock(
        side_effect=Exception("business portal unavailable")
    )
    coordinator = _make_coordinator(hass, api)

    with caplog.at_level(logging.WARNING):
        coordinator.data = await coordinator._async_update_data()

    assert "Failed to fetch gas bill history" in caplog.text
    assert coordinator.data.gas_bill_history.get(MOCK_ACCOUNT_ID) is None


async def test_get_latest_electric_bill_record(hass: HomeAssistant) -> None:
    """Test get_latest_electric_bill_record returns the first (most recent) record."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = await coordinator._async_update_data()

    record = coordinator.get_latest_electric_bill_record(MOCK_ACCOUNT_ID)
    assert record is not None
    assert record["utilityCharges"] == 98.40


async def test_get_latest_electric_bill_record_empty(hass: HomeAssistant) -> None:
    """Test get_latest_electric_bill_record returns None when no history."""
    api = _make_api()
    api.get_electric_bill_history = AsyncMock(return_value=[])
    coordinator = _make_coordinator(hass, api)
    coordinator.data = await coordinator._async_update_data()

    assert coordinator.get_latest_electric_bill_record(MOCK_ACCOUNT_ID) is None


async def test_get_latest_gas_bill_record(hass: HomeAssistant) -> None:
    """Test get_latest_gas_bill_record returns the first (most recent) record."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = await coordinator._async_update_data()

    record = coordinator.get_latest_gas_bill_record(MOCK_ACCOUNT_ID)
    assert record is not None
    assert record["utilityCharges"] == 28.80


async def test_get_latest_electric_bill_record_none_data(hass: HomeAssistant) -> None:
    """Test get_latest_electric_bill_record returns None when data is None."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = None
    assert coordinator.get_latest_electric_bill_record(MOCK_ACCOUNT_ID) is None


async def test_get_latest_gas_bill_record_none_data(hass: HomeAssistant) -> None:
    """Test get_latest_gas_bill_record returns None when coordinator has no data."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = None
    assert coordinator.get_latest_gas_bill_record(MOCK_ACCOUNT_ID) is None


async def test_get_all_electric_bill_records_none_data(hass: HomeAssistant) -> None:
    """Test get_all_electric_bill_records returns empty list when data is None."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = None
    assert coordinator.get_all_electric_bill_records(MOCK_ACCOUNT_ID) == []


async def test_get_all_gas_bill_records_none_data(hass: HomeAssistant) -> None:
    """Test get_all_gas_bill_records returns empty list when data is None."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator.data = None
    assert coordinator.get_all_gas_bill_records(MOCK_ACCOUNT_ID) == []


async def test_fetch_bill_history_skipped_without_customer_number(
    hass: HomeAssistant,
) -> None:
    """Test bill history is not fetched when customerNumber is absent."""
    api = _make_api()
    billing = _mock_billing_account()
    del billing["customerNumber"]
    api.get_billing_account = AsyncMock(return_value=billing)
    coordinator = _make_coordinator(hass, api)

    coordinator.data = await coordinator._async_update_data()

    api.get_electric_bill_history.assert_not_called()
    api.get_gas_bill_history.assert_not_called()


async def test_fetch_bill_history_skipped_in_interval_only_mode(
    hass: HomeAssistant,
) -> None:
    """Test bill history is not fetched in interval-only mode."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    coordinator._is_first_refresh = False
    coordinator._startup_refresh = False
    await coordinator.async_refresh_interval_only()

    api.get_electric_bill_history.assert_not_called()
    api.get_gas_bill_history.assert_not_called()


async def test_fetch_bill_history_skipped_when_account_not_loaded(
    hass: HomeAssistant,
) -> None:
    """Test _fetch_bill_history is a no-op when account is not in accounts dict."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)

    await coordinator._fetch_bill_history({}, "nonexistent_account", {}, {})

    api.get_electric_bill_history.assert_not_called()
    api.get_gas_bill_history.assert_not_called()


async def test_seed_from_previous_preserves_bill_history(hass: HomeAssistant) -> None:
    """Test bill history is preserved across incremental refreshes when API errors."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)

    coordinator.data = await coordinator._async_update_data()
    assert MOCK_ACCOUNT_ID in coordinator.data.electric_bill_history

    api.get_electric_bill_history = AsyncMock(side_effect=Exception("portal down"))
    coordinator._is_first_refresh = False
    coordinator._startup_refresh = False
    data2 = await coordinator._async_update_data()

    assert MOCK_ACCOUNT_ID in data2.electric_bill_history


async def test_meters_with_same_service_point_on_different_accounts(
    hass: HomeAssistant,
) -> None:
    """Meters sharing a service point number on two accounts stay separate.

    National Grid assigns the same service point numbers (e.g. "200") on every
    billing account, so meters must be keyed by account + service point.
    """
    from .conftest import _mock_billing_account

    acct_a, acct_b = "1111111111", "2222222222"

    def billing(account_id: str) -> dict:
        account = _mock_billing_account(account_id)
        account["meter"]["nodes"] = [
            {
                "servicePointNumber": "200",
                "meterNumber": f"MTR-{account_id}",
                "meterPointNumber": f"MPT-{account_id}",
                "fuelType": "Electric",
                "hasAmiSmartMeter": True,
            }
        ]
        return account

    api = _make_api()
    api.get_billing_account = AsyncMock(side_effect=billing)
    coordinator = _make_coordinator(hass, api)
    coordinator.config_entry.data = {CONF_SELECTED_ACCOUNTS: [acct_a, acct_b]}

    data = await coordinator._async_update_data()
    coordinator.data = data

    assert set(data.meters) == {f"{acct_a}_200", f"{acct_b}_200"}
    assert set(data.ami_usages) == {f"{acct_a}_200", f"{acct_b}_200"}
    for acct in (acct_a, acct_b):
        meter_data = coordinator.get_meter_data(f"{acct}_200")
        assert meter_data is not None
        assert meter_data.account_id == acct
        assert meter_data.service_point == "200"
        assert meter_data.key == f"{acct}_200"
        assert coordinator.get_latest_ami_usage(f"{acct}_200") is not None


async def test_refresh_requests_overlap_within_the_limit(
    hass: HomeAssistant,
) -> None:
    """Test independent calls run together, never above the concurrency limit."""
    api = _make_api()
    in_flight = 0
    peak = 0

    def _tracked(mock: AsyncMock) -> AsyncMock:
        result = mock.return_value

        async def _call(*_args: object, **_kwargs: object) -> object:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.01)
            in_flight -= 1
            return result

        return AsyncMock(side_effect=_call)

    for name in (
        "get_billing_account",
        "get_energy_usages",
        "get_energy_usage_costs",
        "get_bills",
        "get_electric_bill_history",
        "get_gas_bill_history",
        "get_ami_energy_usages",
        "get_ami_energy_usages_15min",
        "get_interval_reads",
        "get_linked_accounts",
    ):
        setattr(api, name, _tracked(getattr(api, name)))
    coordinator = _make_coordinator(hass, api)

    await coordinator._async_update_data()

    assert 1 < peak <= _MAX_CONCURRENT_REQUESTS


async def test_refresh_finishes_other_fetches_before_raising(
    hass: HomeAssistant,
) -> None:
    """Test an unexpected error surfaces only after the other fetches finish."""
    api = _make_api()
    bills_done = False

    async def _slow_bills(*_args: object, **_kwargs: object) -> object:
        nonlocal bills_done
        await asyncio.sleep(0.01)
        bills_done = True
        return _mock_bills()

    api.get_energy_usages = AsyncMock(side_effect=RuntimeError("boom"))
    api.get_bills = AsyncMock(side_effect=_slow_bills)
    coordinator = _make_coordinator(hass, api)

    with pytest.raises(RuntimeError, match="boom"):
        await coordinator._async_update_data()

    assert bills_done


# ---------------------------------------------------------------------------
# Startup refresh and billing cache tests
# ---------------------------------------------------------------------------


def _store_with(data: dict | None) -> MagicMock:
    """Return a Store mock that loads the given data."""
    store = MagicMock()
    store.async_load = AsyncMock(return_value=data)
    store.async_save = AsyncMock()
    return store


def _billing_cache(fetched_at: datetime) -> dict:
    """Return a billing cache as a full refresh saves it."""
    return {
        "fetched_at": fetched_at.isoformat(),
        "bills": {MOCK_ACCOUNT_ID: _mock_bills()},
        "costs": {MOCK_ACCOUNT_ID: _mock_costs()},
        "electric_bill_history": {MOCK_ACCOUNT_ID: _mock_electric_bill_history()},
        "gas_bill_history": {MOCK_ACCOUNT_ID: _mock_gas_bill_history()},
        "reading_dates": {MOCK_ACCOUNT_ID: "2026-12-20"},
        "usages": {MOCK_ACCOUNT_ID: _mock_usages()},
    }


@patch("custom_components.national_grid_us.coordinator.Store")
async def test_startup_refresh_reuses_current_cache(
    mock_store_cls, hass: HomeAssistant
) -> None:
    """Test the first refresh after a restart skips billing and AMI calls."""
    mock_store_cls.return_value = _store_with(
        {
            "initial_import_done": True,
            "billing_cache": _billing_cache(dt_util.utcnow()),
        }
    )
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    await coordinator._async_setup()

    data = await coordinator._async_update_data()

    api.get_billing_account.assert_called_once()
    api.get_energy_usages.assert_not_called()
    api.get_bills.assert_not_called()
    api.get_electric_bill_history.assert_not_called()
    api.get_ami_energy_usages.assert_not_called()
    api.get_linked_accounts.assert_not_called()
    assert data.usages == {MOCK_ACCOUNT_ID: _mock_usages()}
    assert data.reading_dates == {MOCK_ACCOUNT_ID: "2026-12-20"}
    assert coordinator.needs_full_refresh is False
    assert coordinator._interval_only_mode is False


@patch("custom_components.national_grid_us.coordinator.Store")
async def test_startup_refresh_flags_stale_cache(
    mock_store_cls, hass: HomeAssistant
) -> None:
    """Test a cache from before the last daily refresh asks for a catch-up."""
    mock_store_cls.return_value = _store_with(
        {
            "initial_import_done": True,
            "billing_cache": _billing_cache(dt_util.utcnow() - timedelta(days=2)),
        }
    )
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    await coordinator._async_setup()

    data = await coordinator._async_update_data()

    api.get_energy_usages.assert_not_called()
    assert data.usages == {MOCK_ACCOUNT_ID: _mock_usages()}
    assert coordinator.needs_full_refresh is True


@patch("custom_components.national_grid_us.coordinator.Store")
async def test_startup_refresh_without_cache(
    mock_store_cls, hass: HomeAssistant
) -> None:
    """Test a restart with no cache still starts fast and asks for a catch-up."""
    mock_store_cls.return_value = _store_with({"initial_import_done": True})
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    await coordinator._async_setup()

    data = await coordinator._async_update_data()

    api.get_energy_usages.assert_not_called()
    assert data.usages == {}
    assert MOCK_ACCOUNT_ID in data.accounts
    assert coordinator.needs_full_refresh is True


@patch("custom_components.national_grid_us.coordinator.Store")
async def test_only_the_first_refresh_is_a_startup_refresh(
    mock_store_cls, hass: HomeAssistant
) -> None:
    """Test the refresh after the startup one fetches everything again."""
    mock_store_cls.return_value = _store_with(
        {
            "initial_import_done": True,
            "billing_cache": _billing_cache(dt_util.utcnow()),
        }
    )
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    await coordinator._async_setup()

    coordinator.data = await coordinator._async_update_data()
    await coordinator._async_update_data()

    api.get_energy_usages.assert_called_once()
    api.get_ami_energy_usages.assert_called()


@patch("custom_components.national_grid_us.coordinator.Store")
async def test_full_refresh_saves_billing_cache(
    mock_store_cls, hass: HomeAssistant
) -> None:
    """Test a full refresh saves its billing data for the next startup."""
    store = _store_with({"initial_import_done": True})
    mock_store_cls.return_value = store
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    await coordinator._async_setup()
    coordinator._startup_refresh = False

    await coordinator._async_update_data()

    store.async_delay_save.assert_called_once()
    saved = store.async_delay_save.call_args.args[0]()
    assert saved["initial_import_done"] is True
    cache = saved["billing_cache"]
    assert dt_util.parse_datetime(cache["fetched_at"]) is not None
    assert cache["usages"] == {MOCK_ACCOUNT_ID: _mock_usages()}
    assert cache["bills"] == {MOCK_ACCOUNT_ID: _mock_bills()}


@patch("custom_components.national_grid_us.coordinator.Store")
async def test_failed_usage_fetch_keeps_cached_usages(
    mock_store_cls, hass: HomeAssistant
) -> None:
    """Test a failed usage fetch after a restart keeps the cached usages."""
    store = _store_with(
        {
            "initial_import_done": True,
            "billing_cache": _billing_cache(dt_util.utcnow()),
        }
    )
    mock_store_cls.return_value = store
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    await coordinator._async_setup()
    coordinator.data = await coordinator._async_update_data()

    api.get_energy_usages = AsyncMock(side_effect=NationalGridError("504"))
    data = await coordinator._async_update_data()

    assert data.usages[MOCK_ACCOUNT_ID] == _mock_usages()
    # The incomplete refresh leaves the saved cache as it was.
    assert coordinator._full_refresh_incomplete is True
    store.async_delay_save.assert_not_called()
    cache = coordinator._stored["billing_cache"]
    assert cache["usages"] == {MOCK_ACCOUNT_ID: _mock_usages()}


@patch("custom_components.national_grid_us.coordinator.Store")
async def test_interval_only_refresh_does_not_save_cache(
    mock_store_cls, hass: HomeAssistant
) -> None:
    """Test an interval-only refresh leaves the billing cache alone."""
    store = _store_with({"initial_import_done": True})
    mock_store_cls.return_value = store
    api = _make_api()
    coordinator = _make_coordinator(hass, api)
    await coordinator._async_setup()
    coordinator._startup_refresh = False

    await coordinator.async_refresh_interval_only()

    store.async_delay_save.assert_not_called()


@pytest.mark.parametrize(
    ("local_now", "local_fetched", "current"),
    [
        # After 00:18 the cache must be from today's daily refresh or later.
        ("2026-12-07 09:00", "2026-12-07 00:20", True),
        ("2026-12-07 09:00", "2026-12-07 00:10", False),
        # Before 00:18 yesterday's daily refresh still counts.
        ("2026-12-07 00:10", "2026-12-06 00:30", True),
        ("2026-12-07 00:10", "2026-12-06 00:10", False),
    ],
)
async def test_billing_cache_current_follows_daily_refresh(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    local_now: str,
    local_fetched: str,
    current: bool,
) -> None:
    """Test the cache counts as current only after the latest 00:18 refresh."""
    tz = dt_util.get_default_time_zone()
    now = datetime.strptime(local_now, "%Y-%m-%d %H:%M").replace(tzinfo=tz)
    fetched = datetime.strptime(local_fetched, "%Y-%m-%d %H:%M").replace(tzinfo=tz)
    freezer.move_to(now)
    coordinator = _make_coordinator(hass, _make_api())
    coordinator.refresh_schedule = RefreshSchedule(0, 18, 0)
    coordinator._stored = {"billing_cache": {"fetched_at": fetched.isoformat()}}

    assert coordinator._billing_cache_current() is current


def test_refresh_schedule_is_stable_and_in_range() -> None:
    """Test each entry gets a fixed time inside the allowed windows."""
    schedules = {refresh_schedule(f"entry{i}") for i in range(300)}

    assert refresh_schedule("entry1") == refresh_schedule("entry1")
    assert {s.hour for s in schedules} == {2, 3, 4}
    assert {s.minute for s in schedules} == set(range(18, 28))
    assert all(0 <= s.second < 60 for s in schedules)
    # Spread out, not bunched on a few slots.
    assert len(schedules) > 200


@pytest.mark.parametrize(
    "stored",
    [{}, {"billing_cache": "nope"}, {"billing_cache": {"fetched_at": "garbage"}}],
)
async def test_billing_cache_current_rejects_bad_cache(
    hass: HomeAssistant, stored: dict
) -> None:
    """Test a missing or malformed cache is never current."""
    coordinator = _make_coordinator(hass, _make_api())
    coordinator._stored = stored

    assert coordinator._billing_cache_current() is False


# ---------------------------------------------------------------------------
# Saved sign-in tests
# ---------------------------------------------------------------------------

_SIGN_IN = {"version": 1, "access_token": "token", "expires_at": 1.0}


def _auth_store_with(data: dict | None) -> MagicMock:
    """Return a sign-in store mock that loads the given data."""
    store = MagicMock()
    store.async_load = AsyncMock(return_value=data)
    store.async_remove = AsyncMock()
    return store


async def _setup_with_sign_in(
    hass: HomeAssistant, api: AsyncMock, saved: dict | None
) -> tuple[NationalGridDataUpdateCoordinator, MagicMock]:
    """Run _async_setup with the given saved sign-in."""
    coordinator = _make_coordinator(hass, api)
    coordinator.config_entry.data = {
        CONF_SELECTED_ACCOUNTS: [MOCK_ACCOUNT_ID],
        "username": "test@example.com",
    }
    auth = _auth_store_with(saved)
    with (
        patch(
            "custom_components.national_grid_us.coordinator.Store",
            return_value=_store_with({}),
        ),
        patch(
            "custom_components.national_grid_us.coordinator.auth_store",
            return_value=auth,
        ),
    ):
        await coordinator._async_setup()
    return coordinator, auth


async def test_saved_sign_in_is_restored_for_same_username(
    hass: HomeAssistant,
) -> None:
    """Test the saved sign-in is handed to the client before the first refresh."""
    api = _make_api()
    api.restore_auth_state = AsyncMock(return_value=True)

    coordinator, _ = await _setup_with_sign_in(
        hass, api, {"username": "test@example.com", "state": _SIGN_IN}
    )

    api.restore_auth_state.assert_awaited_once_with(_SIGN_IN)
    assert coordinator._saved_auth_state == _SIGN_IN


@pytest.mark.parametrize(
    "saved",
    [
        None,
        {"username": "someone@else.com", "state": _SIGN_IN},
        {"username": "test@example.com", "state": "nope"},
    ],
)
async def test_saved_sign_in_is_ignored_when_not_usable(
    hass: HomeAssistant, saved: dict | None
) -> None:
    """Test a missing, foreign or malformed sign-in is never restored."""
    api = _make_api()

    await _setup_with_sign_in(hass, api, saved)

    api.restore_auth_state.assert_not_awaited()


async def test_refresh_saves_a_changed_sign_in(hass: HomeAssistant) -> None:
    """Test a refresh saves the sign-in once, and again only when it changes."""
    api = _make_api()
    api.export_auth_state = MagicMock(return_value=_SIGN_IN)
    coordinator, auth = await _setup_with_sign_in(hass, api, None)
    coordinator._is_first_refresh = False
    coordinator._startup_refresh = False

    await coordinator._async_update_data()
    await coordinator._async_update_data()

    auth.async_delay_save.assert_called_once()
    assert auth.async_delay_save.call_args.args[0]() == {
        "username": "test@example.com",
        "state": _SIGN_IN,
    }

    api.export_auth_state.return_value = {**_SIGN_IN, "access_token": "new"}
    await coordinator._async_update_data()
    assert auth.async_delay_save.call_count == 2


async def test_refresh_does_not_save_without_a_token(hass: HomeAssistant) -> None:
    """Test nothing is saved while the client holds no token."""
    api = _make_api()
    coordinator, auth = await _setup_with_sign_in(hass, api, None)
    coordinator._startup_refresh = False

    await coordinator._async_update_data()

    auth.async_delay_save.assert_not_called()


async def test_rejected_credentials_forget_the_sign_in(hass: HomeAssistant) -> None:
    """Test an auth failure deletes the saved sign-in."""
    api = _make_api()
    api.get_billing_account = AsyncMock(side_effect=InvalidAuthError("Bad creds"))
    coordinator, auth = await _setup_with_sign_in(hass, api, None)
    coordinator._startup_refresh = False

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()
    await hass.async_block_till_done()

    auth.async_remove.assert_awaited_once()
    assert coordinator._saved_auth_state is None


async def test_sign_in_helpers_without_setup(hass: HomeAssistant) -> None:
    """Test saving and forgetting do nothing before the store exists."""
    api = _make_api()
    coordinator = _make_coordinator(hass, api)

    coordinator._save_sign_in()
    coordinator._forget_sign_in()

    api.export_auth_state.assert_not_called()
