"""Add config flow for national_grid."""

from __future__ import annotations

from typing import Any

import probatio
from homeassistant import config_entries
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from py_nationalgrid import NationalGridClient, NationalGridConfig, create_cookie_jar
from py_nationalgrid.exceptions import (
    CannotConnectError,
    InvalidAuthError,
    NationalGridError,
)
from slugify import slugify

from .const import _LOGGER, CONF_SELECTED_ACCOUNTS, DOMAIN


class NationalGridFlowHandler(config_entries.ConfigFlow, domain=DOMAIN):
    """Config flow for national_grid."""

    VERSION = 2
    MINOR_VERSION = 2

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._username: str | None = None
        self._password: str | None = None
        self._accounts: list[dict[str, str]] = []

    async def async_step_user(
        self,
        user_input: dict | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Handle a flow initialized by the user."""
        _errors: dict[str, str] = {}
        if user_input is not None:
            self._username = user_input[CONF_USERNAME]
            self._password = user_input[CONF_PASSWORD]

            try:
                self._accounts = await self._fetch_accounts(
                    username=self._username,
                    password=self._password,
                )
            except InvalidAuthError:
                _errors["base"] = "invalid_auth"
            except CannotConnectError:
                _errors["base"] = "cannot_connect"
            except NationalGridError, ValueError:
                _LOGGER.exception("Unexpected error")
                _errors["base"] = "unknown"
            else:
                if not self._accounts:
                    _LOGGER.error("Login succeeded but no accounts returned")
                    return self.async_abort(reason="no_accounts_found")
                await self.async_set_unique_id(slugify(self._username))
                self._abort_if_unique_id_configured()

                # Another login can share a billing account; entity unique IDs
                # are per account, so each account may only be in one entry.
                configured = {
                    account_id
                    for entry in self._async_current_entries(include_ignore=False)
                    for account_id in entry.data.get(CONF_SELECTED_ACCOUNTS, [])
                }
                self._accounts = [
                    account
                    for account in self._accounts
                    if account["billingAccountId"] not in configured
                ]
                if not self._accounts:
                    return self.async_abort(reason="already_configured")
                if len(self._accounts) == 1:
                    return self._async_create_accounts_entry(
                        [self._accounts[0]["billingAccountId"]]
                    )

                return await self.async_step_select_accounts()

        return self.async_show_form(
            step_id="user",
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        CONF_USERNAME,
                        default=(user_input or {}).get(
                            CONF_USERNAME, probatio.UNDEFINED
                        ),
                    ): selector.TextSelector(
                        selector.TextSelectorConfig(
                            type=selector.TextSelectorType.TEXT,
                        ),
                    ),
                    probatio.Required(CONF_PASSWORD): selector.TextSelector(
                        selector.TextSelectorConfig(
                            type=selector.TextSelectorType.PASSWORD,
                        ),
                    ),
                },
            ),
            errors=_errors,
        )

    async def async_step_select_accounts(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Handle the account selection step."""
        if user_input is not None:
            selected = user_input.get(CONF_SELECTED_ACCOUNTS, [])
            if not selected:
                return self.async_show_form(
                    step_id="select_accounts",
                    data_schema=self._get_account_selection_schema(),
                    errors={"base": "no_accounts_selected"},
                )

            return self._async_create_accounts_entry(selected)

        return self.async_show_form(
            step_id="select_accounts",
            data_schema=self._get_account_selection_schema(),
            errors={},
        )

    def _async_create_accounts_entry(
        self, selected: list[str]
    ) -> config_entries.ConfigFlowResult:
        """Create the config entry for the selected billing accounts."""
        return self.async_create_entry(
            title=self._username or "",
            data={
                CONF_USERNAME: self._username,
                CONF_PASSWORD: self._password,
                CONF_SELECTED_ACCOUNTS: selected,
            },
        )

    async def async_step_reconfigure(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Handle reconfiguration — let the user update their account selection."""
        reconfigure_entry = self._get_reconfigure_entry()
        _errors: dict[str, str] = {}

        if not self._accounts:
            try:
                self._accounts = await self._fetch_accounts(
                    username=reconfigure_entry.data[CONF_USERNAME],
                    password=reconfigure_entry.data[CONF_PASSWORD],
                )
            except InvalidAuthError:
                _errors["base"] = "invalid_auth"
            except CannotConnectError:
                _errors["base"] = "cannot_connect"
            except NationalGridError, ValueError:
                _LOGGER.exception("Unexpected error")
                _errors["base"] = "unknown"
            else:
                if not self._accounts:
                    _LOGGER.error(
                        "Reconfigure: login succeeded but no accounts returned"
                    )
                    return self.async_abort(reason="no_accounts_found")

        current_selection = reconfigure_entry.data.get(CONF_SELECTED_ACCOUNTS, [])

        if not _errors and user_input is not None:
            selected = user_input.get(CONF_SELECTED_ACCOUNTS, [])
            if not selected:
                _errors["base"] = "no_accounts_selected"
            else:
                return self.async_update_reload_and_abort(
                    reconfigure_entry,
                    data={**reconfigure_entry.data, CONF_SELECTED_ACCOUNTS: selected},
                )

        schema = (
            self._get_account_selection_schema(current_selection=current_selection)
            if self._accounts
            else probatio.Schema({})
        )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=schema,
            errors=_errors,
        )

    async def async_step_reauth(
        self,
        entry_data: dict[str, Any],
    ) -> config_entries.ConfigFlowResult:
        """Handle re-authentication."""
        self._username = entry_data.get(CONF_USERNAME)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Handle re-authentication confirmation."""
        _errors: dict[str, str] = {}
        if user_input is not None:
            username = user_input[CONF_USERNAME]
            password = user_input[CONF_PASSWORD]

            try:
                await self._fetch_accounts(
                    username=username,
                    password=password,
                )
            except InvalidAuthError:
                _errors["base"] = "invalid_auth"
            except CannotConnectError:
                _errors["base"] = "cannot_connect"
            except NationalGridError, ValueError:
                _LOGGER.exception("Unexpected error")
                _errors["base"] = "unknown"
            else:
                reauth_entry = self._get_reauth_entry()
                return self.async_update_reload_and_abort(
                    reauth_entry,
                    data={
                        **reauth_entry.data,
                        CONF_USERNAME: username,
                        CONF_PASSWORD: password,
                    },
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        CONF_USERNAME,
                        default=self._username or probatio.UNDEFINED,
                    ): selector.TextSelector(
                        selector.TextSelectorConfig(
                            type=selector.TextSelectorType.TEXT,
                        ),
                    ),
                    probatio.Required(CONF_PASSWORD): selector.TextSelector(
                        selector.TextSelectorConfig(
                            type=selector.TextSelectorType.PASSWORD,
                        ),
                    ),
                },
            ),
            errors=_errors,
        )

    def _get_account_selection_schema(
        self, current_selection: list[str] | None = None
    ) -> probatio.Schema:
        """Get the schema for account selection, optionally pre-filling a selection."""
        account_options = []
        for account in self._accounts:
            label = f"Account {account['billingAccountId']}"
            if address := account.get("serviceAddressCompressed"):
                label = f"{label} — {address}"
            account_options.append(
                selector.SelectOptionDict(
                    value=account["billingAccountId"],
                    label=label,
                )
            )

        field = (
            probatio.Required(CONF_SELECTED_ACCOUNTS, default=current_selection)
            if current_selection
            else probatio.Required(CONF_SELECTED_ACCOUNTS)
        )

        return probatio.Schema(
            {
                field: selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=account_options,
                        multiple=True,
                        mode=selector.SelectSelectorMode.LIST,
                    ),
                ),
            }
        )

    async def _fetch_accounts(
        self, username: str, password: str
    ) -> list[dict[str, str]]:
        """Fetch linked accounts from the API, enriched with service addresses."""
        session = async_create_clientsession(self.hass, cookie_jar=create_cookie_jar())
        client = NationalGridClient(
            config=NationalGridConfig(username=username, password=password),
            session=session,
        )
        async with client:
            accounts = await client.get_linked_accounts()
            result = []
            for account in accounts:
                account_dict: dict[str, str] = dict(account.items())  # type: ignore[arg-type]
                account_dict["serviceAddressCompressed"] = ""
                # The address only labels the account, so a failed lookup
                # degrades to the bare ID.
                try:
                    billing = await client.get_billing_account(
                        account["billingAccountId"]
                    )
                except (CannotConnectError, NationalGridError, ValueError) as err:
                    _LOGGER.debug(
                        "Could not fetch service address for account %s: %s",
                        account["billingAccountId"],
                        err,
                    )
                else:
                    account_dict["serviceAddressCompressed"] = (
                        billing.get("serviceAddress", {}).get(
                            "serviceAddressCompressed", ""
                        )
                        or ""
                    )
                result.append(account_dict)
            return result
