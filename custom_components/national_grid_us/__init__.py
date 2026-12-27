"""Custom integration to integrate National Grid US with Home Assistant.

For more details about this integration, please refer to
https://github.com/virtitnerd/ha_nationalgrid
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import probatio
from homeassistant.components.persistent_notification import (
    async_create as pn_create,
)
from homeassistant.components.recorder import get_instance as recorder_get_instance
from homeassistant.components.recorder.statistics import (
    async_update_statistics_metadata,
)
from homeassistant.const import (
    CONF_PASSWORD,
    CONF_USERNAME,
    Platform,
    UnitOfEnergy,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.util.unit_conversion import EnergyConverter
from sqlalchemy import text as sa_text

from .const import _LOGGER, DOMAIN
from .coordinator import (
    NationalGridDataUpdateCoordinator,
    auth_store,
)
from .statistics import async_import_all_statistics

if TYPE_CHECKING:  # pragma: no cover
    from datetime import datetime

    from homeassistant.core import HomeAssistant, ServiceCall

    from .data import NationalGridConfigEntry

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.SENSOR,
]

# Service names
SERVICE_FORCE_REFRESH = "force_full_refresh"

# Service schemas
SERVICE_FORCE_REFRESH_SCHEMA = probatio.Schema(
    {
        probatio.Optional("entry_id"): cv.string,
    }
)


async def async_migrate_entry(
    hass: HomeAssistant,
    config_entry: NationalGridConfigEntry,
) -> bool:
    """Migrate config entry to a newer version."""
    _LOGGER.debug(
        "Migrating config entry from version %s.%s",
        config_entry.version,
        config_entry.minor_version,
    )

    if config_entry.version > 2:  # noqa: PLR2004
        _LOGGER.error("Unknown config entry version: %s", config_entry.version)
        return False

    if config_entry.version == 1 or config_entry.minor_version < 2:  # noqa: PLR2004
        # One-time statistics fixes, run when upgrading from an older release:
        # the national_grid rename and the CCF to therm relabel.
        await _async_migrate_statistics_v1_to_v2(hass)
        await _async_migrate_gas_ccf_to_therm(hass)
        hass.config_entries.async_update_entry(config_entry, version=2, minor_version=2)
        _LOGGER.info("Migrated National Grid US config entry to version 2.2")

    return True


async def _async_migrate_statistics_v1_to_v2(hass: HomeAssistant) -> None:
    """Rename statistics from old national_grid domain to national_grid_us."""
    try:
        instance = recorder_get_instance(hass)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Recorder not available — skipping statistics migration")
        return

    # Subquery: the new national_grid_us:* IDs that would result from renaming old rows.
    # Any new rows with those IDs must be cleared first; the old national_grid:* rows
    # carry the full historical data while the new rows only cover the ~45-day API
    # window and will be re-imported on the next statistics cycle.
    _conflict_ids_subq = (
        "SELECT REPLACE(statistic_id, 'national_grid:', 'national_grid_us:') "
        "FROM statistics_meta WHERE source = 'national_grid'"
    )
    _DELETE_STATS_SQL = (  # noqa: N806
        "DELETE FROM statistics WHERE metadata_id IN "  # noqa: S608
        "(SELECT id FROM statistics_meta WHERE source = 'national_grid_us' "
        f"AND statistic_id IN ({_conflict_ids_subq}))"
    )
    _DELETE_SHORT_TERM_SQL = (  # noqa: N806
        "DELETE FROM statistics_short_term WHERE metadata_id IN "  # noqa: S608
        "(SELECT id FROM statistics_meta WHERE source = 'national_grid_us' "
        f"AND statistic_id IN ({_conflict_ids_subq}))"
    )
    _DELETE_META_SQL = (  # noqa: N806
        "DELETE FROM statistics_meta WHERE source = 'national_grid_us' "  # noqa: S608
        f"AND statistic_id IN ({_conflict_ids_subq})"
    )
    _UPDATE_SQL = (  # noqa: N806
        "UPDATE statistics_meta "
        "SET statistic_id = REPLACE("
        "statistic_id, 'national_grid:', 'national_grid_us:'), "
        "    source = 'national_grid_us' "
        "WHERE source = 'national_grid'"
    )

    def _rename() -> int:
        with instance.get_session() as session:
            session.execute(sa_text(_DELETE_STATS_SQL))
            session.execute(sa_text(_DELETE_SHORT_TERM_SQL))
            session.execute(sa_text(_DELETE_META_SQL))
            result = session.execute(sa_text(_UPDATE_SQL))
            session.commit()
            return result.rowcount  # type: ignore[attr-defined]

    try:
        count = await instance.async_add_executor_job(_rename)
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Statistics migration encountered an error: %s", err)
        return

    if count:
        _LOGGER.info(
            "Migrated %d long-term statistics from national_grid to national_grid_us",
            count,
        )


async def _async_migrate_gas_ccf_to_therm(hass: HomeAssistant) -> None:
    """Relabel gas statistics still marked CCF as therms, keeping their history.

    National Grid's gas usage has always been reported in therms
    (usageType: THERMS, totalTherms in bill history); this integration used
    to mislabel it as CCF because Home Assistant had no native therm unit.
    Only the metadata is wrong, so it is updated in place: the stat_id, sums and
    Energy Dashboard configuration all stay as they are. This is idempotent:
    no rows match after the first run.
    """
    try:
        instance = recorder_get_instance(hass)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Recorder not available — skipping gas unit migration")
        return

    _SELECT_STALE_SQL = (  # noqa: N806
        "SELECT statistic_id FROM statistics_meta "
        "WHERE source = 'national_grid_us' "
        "AND statistic_id LIKE 'national_grid_us:%_gas_hourly_usage' "
        "AND unit_of_measurement = 'CCF'"
    )

    def _find_stale() -> list[str]:
        with instance.get_session() as session:
            return [row[0] for row in session.execute(sa_text(_SELECT_STALE_SQL))]

    try:
        stale_ids = await instance.async_add_executor_job(_find_stale)
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Gas unit migration encountered an error: %s", err)
        return

    for statistic_id in stale_ids:
        async_update_statistics_metadata(
            hass,
            statistic_id,
            new_unit_class=EnergyConverter.UNIT_CLASS,
            new_unit_of_measurement=UnitOfEnergy.THERM,
        )
    if stale_ids:
        _LOGGER.info("Relabeled %d CCF gas statistic series as therms", len(stale_ids))


def _warn_if_old_component_present(hass: HomeAssistant) -> None:
    """Fire a persistent notification if the old national_grid folder still exists.

    HACS installs national_grid_us into a new folder but does not remove the old
    national_grid folder, which HA will attempt to load and may conflict.
    """
    old_path = Path(hass.config.path("custom_components", "national_grid"))
    if not old_path.is_dir():
        return
    _LOGGER.warning(
        "Old 'national_grid' custom component folder detected at %s. "
        "Remove it and restart Home Assistant to avoid conflicts.",
        str(old_path),
    )
    pn_create(
        hass,
        (
            "The old **national_grid** custom component folder still exists.\n\n"
            "HACS does not remove it automatically when upgrading to "
            "**national_grid_us**. Please:\n\n"
            "1. Delete `custom_components/national_grid/` from your config directory\n"
            "2. Restart Home Assistant\n\n"
            "Leaving both folders present can cause unexpected conflicts."
        ),
        title="Action required: remove old National Grid folder",
        notification_id="national_grid_us_stale_folder",
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NationalGridConfigEntry,
) -> bool:
    """Set up this integration using UI."""
    _warn_if_old_component_present(hass)

    coordinator = NationalGridDataUpdateCoordinator(
        hass=hass,
        logger=_LOGGER,
        name=DOMAIN,
        update_interval=None,  # We use time-based scheduling instead
        config_entry=entry,
        username=entry.data[CONF_USERNAME],
        password=entry.data[CONF_PASSWORD],
    )

    entry.runtime_data = coordinator

    await coordinator.async_config_entry_first_refresh()

    # Statistics imports run as background tasks: writing years of 15-min AMI
    # data can take tens of seconds, and neither setup nor Home Assistant's
    # startup should wait for it. The lock keeps imports from interleaving.
    async def _async_import_statistics() -> None:
        async with coordinator.import_lock:
            await async_import_all_statistics(hass, coordinator)

    def _start_import() -> None:
        coordinator.import_task = entry.async_create_background_task(
            hass, _async_import_statistics(), f"{DOMAIN} statistics import"
        )

    _start_import()

    # Pre-register Account devices so via_device_id links resolve correctly when
    # Meter entities from other platforms (binary_sensor, button) are registered.
    registry = dr.async_get(hass)
    for account_id in coordinator.data.accounts:
        registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, account_id)},
            name=f"National Grid {account_id}",
            manufacturer="National Grid",
            entry_type=dr.DeviceEntryType.SERVICE,
            configuration_url="https://myaccount.nationalgrid.com",
        )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Re-import statistics on each coordinator update.
    entry.async_on_unload(coordinator.async_add_listener(_start_import))

    # The startup refresh reused cached billing data; if that cache missed a
    # daily refresh, catch up without holding up setup.
    if coordinator.needs_full_refresh:
        coordinator.needs_full_refresh = False
        entry.async_create_background_task(
            hass,
            coordinator.async_refresh_full_with_clear(),
            f"{DOMAIN} catch-up refresh",
        )

    # Hourly at this entry's minute: the full refresh once a day at its hour,
    # interval reads otherwise, and a retry of a failed full refresh.
    schedule = coordinator.refresh_schedule
    _LOGGER.debug(
        "Refreshing hourly at :%02d:%02d, full refresh at %02d:%02d",
        schedule.minute,
        schedule.second,
        schedule.hour,
        schedule.minute,
    )

    def _scheduled_refresh(now: datetime) -> None:
        """Refresh data at scheduled time."""
        if now.hour == schedule.hour:
            _LOGGER.info("Daily full refresh triggered at %s", now)
            hass.add_job(coordinator.async_refresh_full_with_clear)
        elif coordinator.pending_full_refresh:
            _LOGGER.info("Retrying failed full refresh at %s", now)
            hass.add_job(coordinator.async_refresh_full_with_clear)
        else:
            _LOGGER.info(
                "Hourly refresh triggered at %s - fetching Interval data only",
                now,
            )
            hass.add_job(coordinator.async_refresh_interval_only)

    cancel_scheduled = async_track_time_change(
        hass,
        _scheduled_refresh,
        minute=schedule.minute,
        second=schedule.second,
    )
    entry.async_on_unload(cancel_scheduled)

    # Register services (only once, when first entry is set up)
    await _async_setup_services(hass)

    return True


async def _async_setup_services(hass: HomeAssistant) -> None:
    """Set up National Grid services."""

    async def handle_force_refresh(call: ServiceCall) -> None:
        """Handle the force_full_refresh service call."""
        entry_id = call.data.get("entry_id")

        # Get all National Grid config entries
        entries = hass.config_entries.async_entries(DOMAIN)

        if not entries:
            _LOGGER.warning("No National Grid integrations configured")
            return

        # Filter to specific entry if provided
        if entry_id:
            entries = [e for e in entries if e.entry_id == entry_id]
            if not entries:
                _LOGGER.warning(
                    "No National Grid integration found with entry_id: %s", entry_id
                )
                return

        for entry in entries:
            coordinator: NationalGridDataUpdateCoordinator = entry.runtime_data
            _LOGGER.info(
                "Force full refresh triggered for account: %s",
                entry.title,
            )

            # Reset to first refresh mode to get full historical data
            coordinator.reset_to_first_refresh()

            # Trigger an immediate refresh
            await coordinator.async_refresh()

            # The update listener already started the import; wait for it
            if coordinator.import_task is not None:
                await coordinator.import_task

            _LOGGER.info(
                "Force full refresh completed for account: %s",
                entry.title,
            )

    # Only register if not already registered
    if not hass.services.has_service(DOMAIN, SERVICE_FORCE_REFRESH):
        hass.services.async_register(
            DOMAIN,
            SERVICE_FORCE_REFRESH,
            handle_force_refresh,
            schema=SERVICE_FORCE_REFRESH_SCHEMA,
        )


async def async_unload_entry(
    hass: HomeAssistant,
    entry: NationalGridConfigEntry,
) -> bool:
    """Handle removal of an entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok and not any(
        e.entry_id != entry.entry_id for e in hass.config_entries.async_entries(DOMAIN)
    ):
        hass.services.async_remove(DOMAIN, SERVICE_FORCE_REFRESH)
    return unload_ok


async def async_remove_entry(
    hass: HomeAssistant,
    entry: NationalGridConfigEntry,
) -> None:
    """Delete the entry's saved sign-in and cached data when it is removed."""
    await auth_store(hass, entry.entry_id).async_remove()
    await Store(hass, 1, f"{DOMAIN}.{entry.entry_id}").async_remove()
