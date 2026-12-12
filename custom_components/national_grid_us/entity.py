"""NationalGridEntity class."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import ATTRIBUTION, DOMAIN
from .coordinator import NationalGridDataUpdateCoordinator

if TYPE_CHECKING:  # pragma: no cover
    from py_nationalgrid.models import BillingAccount, Meter


class NationalGridEntity(CoordinatorEntity[NationalGridDataUpdateCoordinator]):
    """Base entity class for National Grid integration."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: NationalGridDataUpdateCoordinator,
        meter_key: str,
    ) -> None:
        """Initialize the entity.

        ``meter_key`` is the coordinator key (account id + service point), since
        service point numbers repeat across billing accounts.
        """
        super().__init__(coordinator)
        self._meter_key = meter_key
        meter_data = coordinator.get_meter_data(meter_key)
        self._service_point_number = (
            meter_data.service_point if meter_data else meter_key
        )
        self._attr_device_info = self._build_device_info()

    def _build_device_info(self) -> DeviceInfo:
        """Build device info for this meter."""
        meter_data = self.coordinator.get_meter_data(self._meter_key)

        if meter_data is None:
            return DeviceInfo(
                identifiers={(DOMAIN, self._service_point_number)},
                serial_number=self._service_point_number,
                name=f"Meter {self._service_point_number}",
                manufacturer="National Grid",
            )

        meter: Meter = meter_data.meter
        billing_account: BillingAccount = meter_data.billing_account

        meter_number = str(meter.get("meterNumber", "")) or self._service_point_number
        fuel_type = str(meter.get("fuelType", ""))
        has_ami = bool(meter.get("hasAmiSmartMeter", False))
        is_smart = bool(meter.get("isSmartMeter", False))

        # Build device name — account_id + service_point ensures uniqueness across
        # multiple accounts (where SP numbers like 100/200 repeat).
        account_id = meter_data.account_id
        name = (
            f"{fuel_type.title()} Meter {account_id}-{self._service_point_number}"
            if fuel_type
            else f"Meter {account_id}-{self._service_point_number}"
        )

        # Determine model based on meter capabilities
        if has_ami:
            model = "AMI Smart Meter"
        elif is_smart:
            model = "Smart Meter"
        else:
            model = "Standard Meter"

        # Add fuel type to model if available
        if fuel_type:
            model = f"{fuel_type.title()} {model}"

        # Extract address and account info from billing account
        service_address = ""
        if billing_account:
            addr_info = billing_account.get("serviceAddress", {})
            service_address = str(addr_info.get("serviceAddressCompressed", ""))

        # Build configuration URL with account info if available
        config_url = "https://myaccount.nationalgrid.com"

        # Extract suggested area from service address (first part before comma)
        suggested_area: str | None = None
        if service_address:
            parts = service_address.split(",")
            if len(parts) >= 2:  # noqa: PLR2004
                suggested_area = parts[0].strip().title()

        # DeviceInfo is a dataclass on HA 2026.12+, so set every field at construction.
        via: dict[str, str] = {}
        if (account_device_id := self._account_device_id(account_id)) is not None:
            via["via_device_id"] = account_device_id
        return DeviceInfo(
            identifiers={(DOMAIN, f"{account_id}_{self._service_point_number}")},
            serial_number=meter_number,
            name=name,
            manufacturer="National Grid",
            model=model,
            configuration_url=config_url,
            suggested_area=suggested_area,
            **via,
        )

    def _account_device_id(self, account_id: str) -> str | None:
        """Return the registry id of the account device this meter links to.

        The account device is pre-registered in ``async_setup_entry`` before the
        platforms load, so its registry id is available here. Without it the meter
        device is left unlinked.
        """
        hass = getattr(self.coordinator, "hass", None)
        if not isinstance(hass, HomeAssistant):
            return None
        account_device = dr.async_get(hass).async_get_device_by_identifier(
            (DOMAIN, account_id), self.coordinator.config_entry.entry_id
        )
        return account_device.id if account_device is not None else None

    @property
    def account_id(self) -> str | None:
        """Return the account ID for this meter."""
        meter_data = self.coordinator.get_meter_data(self._meter_key)
        return meter_data.account_id if meter_data else None

    @property
    def meter(self) -> Meter | None:
        """Return the meter data."""
        meter_data = self.coordinator.get_meter_data(self._meter_key)
        return meter_data.meter if meter_data else None

    @property
    def billing_account(self) -> BillingAccount | None:
        """Return the billing account data."""
        meter_data = self.coordinator.get_meter_data(self._meter_key)
        return meter_data.billing_account if meter_data else None


class NationalGridAccountEntity(CoordinatorEntity[NationalGridDataUpdateCoordinator]):
    """Base entity class for account-level National Grid entities."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: NationalGridDataUpdateCoordinator,
        account_id: str,
    ) -> None:
        """Initialize the account entity."""
        super().__init__(coordinator)
        self._account_id = account_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, account_id)},
            name=f"National Grid {account_id}",
            manufacturer="National Grid",
            entry_type=DeviceEntryType.SERVICE,
            configuration_url="https://myaccount.nationalgrid.com",
        )
