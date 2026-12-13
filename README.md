<p align="center">
  <img src="custom_components/national_grid_us/brand/icon.png" alt="National Grid US" width="96">
</p>

# National Grid US Integration

[![GitHub Release](https://img.shields.io/github/v/release/virtitnerd/ha_nationalgrid?style=flat-square)](https://github.com/virtitnerd/ha_nationalgrid/releases)
[![Downloads](https://img.shields.io/github/downloads/virtitnerd/ha_nationalgrid/total?style=flat-square)](https://github.com/virtitnerd/ha_nationalgrid/releases)
[![License](https://img.shields.io/github/license/virtitnerd/ha_nationalgrid?style=flat-square)](LICENSE)
[![Last Commit](https://img.shields.io/github/last-commit/virtitnerd/ha_nationalgrid?style=flat-square)](https://github.com/virtitnerd/ha_nationalgrid/commits/main)

A custom [Home Assistant](https://www.home-assistant.io/) integration that provides energy usage, cost, billing, and 15-minute AMI meter data from [National Grid](https://www.nationalgridus.com/) utility accounts. It uses the [py-nationalgrid](https://github.com/virtitnerd/py-nationalgrid) library to communicate with National Grid's API.

This is an unofficial integration. It is not affiliated with or endorsed by National Grid, and National Grid's name and logo belong to their owners.

<!-- ha-marketplace:exclude-start -->

## Quick Install

Requires **Home Assistant 2026.11.0 or later**. Two buttons, in order:

1. [![Open your Home Assistant instance and show this repository in the Marketplace.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=virtitnerd&repository=ha_nationalgrid&category=integration) Add it to the Marketplace and install it.
2. [![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=national_grid_us) Set it up with your National Grid login.

The buttons open your own Home Assistant. The first time, [My Home Assistant](https://my.home-assistant.io/) asks for your instance address. Steps without the buttons are under [Installation](#installation).
<!-- ha-marketplace:exclude-end -->

## Features

- **Account & Meter Device Hierarchy**: Account devices appear as parent devices in HA; each meter device is linked via "Connected via" to its account
- **Energy Usage & Cost Sensors**: Monthly billing usage and costs for electric and gas meters
- **Current Bill Sensor**: Current billing period charges with due date, statement date, and status as attributes
- **Next Reading Date**: Diagnostic sensor showing the next scheduled meter read date per account
- **Smart Meter Detection**: Identifies meters with AMI (Advanced Metering Infrastructure) capabilities
- **15-Minute AMI Statistics**: Imports granular energy data into Home Assistant's Energy Dashboard
- **Solar / Return Support**: Separate statistics for grid consumption and energy returned to the grid
- **Historical Data Import**: On first setup, imports all available AMI data (as far back as National Grid retains for your meter)
- **Fast Restarts**: After the initial import, HA restarts skip the historical fetch and load in seconds
- **Per-Meter Force Refresh**: Button entity on each meter device to re-import its full history on demand
- **Force Refresh Service**: Manually trigger a full historical data refresh for all meters
- **Reconfigure Support**: Change your monitored account selection at any time without re-entering credentials
- **Diagnostics**: Full support for HA's "Download Diagnostics" with all sensitive data redacted

## Installation

> **Migrating from the original integration?** Uninstall `ryanmorash/ha_nationalgrid` from the Marketplace (HACS) and remove the integration entry from **Settings > Devices & Services** before installing this one. Both use the same domain (`national_grid`), so they cannot coexist.

> **Upgrading from an earlier version of this integration?** Statistics IDs now include the account ID prefix (e.g., `national_grid_us:1234567890_SP001_electric_hourly_usage`). If you had the old format (`national_grid_us:SP001_electric_hourly_usage`) configured in the Energy Dashboard, you will need to update those references after upgrading. See [Long-Term Statistics](#long-term-statistics) for the new format.

> **Gas is now reported in therms, not CCF.** Requires **Home Assistant 2026.11.0 or later**, because the Energy dashboard shows a therm gas source in therms only from the 2026.11 frontend. National Grid's own API has always reported gas usage in therms (`totalTherms`, `usageType: THERMS`); this integration previously mislabeled it as CCF because Home Assistant had no native therm unit. The underlying numbers are unchanged, only the unit label and device class (now `energy`, not `gas`). On the first startup after upgrading, existing CCF-labeled gas statistics are relabeled as therms in place, so their history and your Energy dashboard setup are kept.

<!-- ha-marketplace:exclude-start -->

### Marketplace (Recommended)

HACS is built into Home Assistant 2026.11 as the **Marketplace**, so there is nothing separate to install. If you already used HACS, your installed projects and custom repositories carried over when you updated.

[![Open your Home Assistant instance and open this repository in the Marketplace.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=virtitnerd&repository=ha_nationalgrid&category=integration)

1. In Home Assistant, open **Settings > Marketplace** and accept the community-projects notice.
2. Select **Add from link** and enter `https://github.com/virtitnerd/ha_nationalgrid`. Custom repositories need a GitHub connection through device sign-in, which only reads public information.
3. Find **National Grid** and install it. A first install goes straight to the setup flow without a restart; later updates do need a restart.

Releases are published as GitHub releases, so you can also pick an earlier version from the repository's menu in the Marketplace. Turn on the repository's **Pre-release** switch if you want betas.

### Manual Installation

1. Download the `custom_components/national_grid_us` folder from this repository.
2. Copy the `national_grid_us` folder into your Home Assistant `config/custom_components/` directory.
3. Restart Home Assistant.

<!-- ha-marketplace:exclude-end -->

## Configuration

Configuration is done entirely through the Home Assistant UI.

1. Open **Settings > Devices & Services > Add Integration**, or use [this link](https://my.home-assistant.io/redirect/config_flow_start/?domain=national_grid_us) to start the setup directly.
2. Search for **National Grid**.
3. Enter your National Grid account **username** and **password**.
4. Select which billing accounts to monitor from the list of accounts linked to your login.

### Reconfiguring Account Selection

To change which accounts are monitored after initial setup:

1. Go to **Settings > Devices & Services**.
2. Find the **National Grid** integration entry.
3. Click the three-dot menu and select **Reconfigure**.
4. Select or deselect accounts as needed.

### Configuration Parameters

| Parameter         | Description                                              |
| ----------------- | -------------------------------------------------------- |
| Username          | Your National Grid online account email or username      |
| Password          | Your National Grid online account password               |
| Selected Accounts | Which linked billing accounts to monitor                 |

## Removal

1. Go to **Settings > Devices & Services**.
2. Find the **National Grid** integration entry.
3. Click the three-dot menu and select **Delete**.
4. Optionally, remove the `custom_components/national_grid_us` folder and restart Home Assistant.

## Devices & Entities

The integration uses a two-level device hierarchy:

```
National Grid {account_id}          ← Account device (one per billing account)
  ├── sensor: Current Bill
  ├── sensor: Next Reading Date
  └── Electric Meter {account_id}-{sp}   ← Meter device (one per service point)
        ├── sensor: Last Billing Usage
        ├── sensor: Last Billing Cost
        ├── sensor: Avg Cost per Unit
        ├── binary_sensor: Smart Meter
        └── button: Force Refresh
```

### Account Device Sensors

These sensors live on the account device and reflect account-level data.

| Entity            | Description                                            | Unit | Device Class | Category   |
| ----------------- | ------------------------------------------------------ | ---- | ------------ | ---------- |
| Current Bill      | Current billing period charges                         | USD  | Monetary     | —          |
| Next Reading Date | Next scheduled meter read date for this account        | —    | Date         | Diagnostic |

**Current Bill attributes:**

| Attribute        | Description                                    |
| ---------------- | ---------------------------------------------- |
| `due_date`       | Payment due date                               |
| `statement_date` | Date the bill was issued                       |
| `status`         | Bill status (e.g., `PAID`, `UNPAID`)           |
| `total_due`      | Total amount due including any prior balance   |

### Meter Device Sensors

| Entity             | Description                                                          | Unit                       | Device Class |
| ------------------ | -------------------------------------------------------------------- | -------------------------- | ------------ |
| Last Billing Usage | Most recent monthly billing usage                                    | kWh (electric) / thm (gas) | Energy       |
| Last Billing Cost  | Most recent monthly billing cost                                     | USD                        | Monetary     |
| Avg Cost per Unit  | Blended rate over the last 3 billing cycles (total cost ÷ total usage) | USD/kWh (electric) / USD/thm (gas) | Monetary |

### Binary Sensors

| Entity      | Description                             | Category   |
| ----------- | --------------------------------------- | ---------- |
| Smart Meter | Whether the meter is an AMI smart meter | Diagnostic |

### Buttons

| Entity        | Description                                              | Category   |
| ------------- | -------------------------------------------------------- | ---------- |
| Force Refresh | Re-import full AMI history for this meter on demand      | Diagnostic |

### Device Information

Each **meter device** includes:

| Field         | Description                                                      |
| ------------- | ---------------------------------------------------------------- |
| Name          | Fuel type + account and service point (e.g., `Electric Meter 1234567890-SP001`) |
| Model         | Meter type (AMI Smart Meter, Smart Meter, or Standard Meter)     |
| Serial Number | Meter number                                                     |
| Connected via | The parent account device                                        |

## Data Updates

The integration refreshes data at the **18th minute of every hour**.

### First Setup

On first setup, the integration imports full historical data:

- All available 15-minute AMI data (as far back as National Grid retains for your meter)
- 15 months of billing usage data
- Current billing period cost data
- Bill history

This initial fetch takes 1–2 minutes per meter. Subsequent HA restarts skip this step and load in seconds.

### Midnight Refresh (00:18)

A full data fetch including:

- Billing account information and meter details
- Energy usage records for the last 15 months
- Energy cost records for the current billing period
- Bill history
- AMI 15-minute data for the last 7 days (catches newly available and backfilled readings)
- Next scheduled reading date per account

### Hourly Refresh (01:18 – 23:18)

A fast incremental fetch of near-real-time interval reads for electric meters:

- Interval reads (nrtEnergyUsages GraphQL endpoint) always start right where the AMI hourly stat's coverage ends, so the two series pick up from each other seamlessly with no gap and no overlap — capped at 7 days back as a safety bound. Falls back to a 24h window, matching the NG web portal's own default, only when AMI has no stats yet (e.g. a fresh install) or when the AMI-anchored request fails.
- Interval statistics are **cleared and reimported** on every hourly refresh so provisional data never accumulates

## Long-Term Statistics

All readings are aggregated into hourly buckets before being stored, as required by Home Assistant's recorder.

The integration maintains **two separate stat series** per electric meter:

- **Hourly AMI stats** — verified/settled data from the AMI GraphQL endpoint. Grows permanently; only new readings are appended.
- **Interval stats** — near-real-time data from the interval-reads endpoint. Cleared and reimported on every refresh, starting at the hour after the last hour AMI has already published (or yesterday midnight UTC when AMI has no stats yet). This joins the two series with no gap and no overlap.

Statistics IDs include the account ID and service point to ensure uniqueness across accounts.

### Electric Meters

| Statistic ID                                                          | Description                              | Window   |
| --------------------------------------------------------------------- | ---------------------------------------- | -------- |
| `national_grid_us:{account_id}_{sp}_electric_hourly_usage`               | Consumption — verified AMI data (kWh)    | All available history |
| `national_grid_us:{account_id}_{sp}_electric_return_hourly_usage`        | Return to grid / solar — verified (kWh)  | All available history |
| `national_grid_us:{account_id}_{sp}_electric_interval_usage`             | Consumption — near real-time (kWh)       | ~2 days  |
| `national_grid_us:{account_id}_{sp}_electric_interval_return_usage`      | Return to grid / solar — real-time (kWh) | ~2 days  |
| `national_grid_us:{account_id}_{sp}_electric_hourly_cost`                | Cost of `..._electric_hourly_usage` (USD) | All available history |
| `national_grid_us:{account_id}_{sp}_electric_interval_cost`              | Cost of `..._electric_interval_usage` (USD) | ~2 days |

### Gas Meters

| Statistic ID                                       | Description           | Window   |
| -------------------------------------------------- | --------------------- | -------- |
| `national_grid_us:{account_id}_{sp}_gas_hourly_usage` | Gas consumption (thm) | All available history |
| `national_grid_us:{account_id}_{sp}_gas_hourly_cost`  | Cost of `..._gas_hourly_usage` (USD) | All available history |

### Smart Meter Cost

The Energy dashboard can't apply a static or entity price to external statistics, so each smart-meter consumption series gets a matching `_cost` series. Each hour's usage is multiplied by the blended rate of the bill whose billing period covers it (total charges ÷ billed usage). Hours after your newest bill are priced at the blended rate of your last three bills (the same figure as the **Avg Cost per Unit** sensor) and are repriced once their bill arrives: every refresh rewrites the last 75 days. The first time a cost series is created, including on an existing install, all of the meter's usage history is priced.

- This is a blended rate, not a tariff model. Fixed charges are spread across every kWh or therm, so hourly values are estimates; each billing period's total matches the bill.
- Return to grid / solar is not priced, and meters that export to the grid (net-metered solar) get no cost series at all: their billed kWh may be net of export, which would make the rate far too high.
- Cost is skipped for an account with more than one smart meter of the same fuel, since National Grid reports bill history per account.
- No cost series is created until at least one bill is available.

### Meters Without a Smart Meter

Meters whose **Smart Meter** binary sensor is off have no hourly data. For these, billed usage and cost from your bill history (about two years) are imported instead, spread evenly across each billing period's days. Bill totals are exact; daily values are estimates.

| Statistic ID                                              | Description                 |
| --------------------------------------------------------- | --------------------------- |
| `national_grid_us:{account_id}_{sp}_electric_billed_usage` | Billed consumption (kWh)    |
| `national_grid_us:{account_id}_{sp}_electric_billed_cost`  | Billed cost (USD)           |
| `national_grid_us:{account_id}_{sp}_gas_billed_usage`      | Billed consumption (therms) |
| `national_grid_us:{account_id}_{sp}_gas_billed_cost`       | Billed cost (USD)           |

Use the cost statistic with **Use an entity tracking the total costs**. Billed statistics are skipped for an account with more than one non-smart meter of the same fuel, since National Grid reports bill history per account.

> **Note**: `{account_id}` is your billing account number and `{sp}` is your meter's service point number. Both can be found in the device info for your meter in Home Assistant (e.g., `national_grid_us:1234567890_SP001_electric_hourly_usage`).

### Energy Dashboard Setup

> **Finding your IDs**: Your `{account_id}` and `{sp}` (service point number) can be found in **Settings > Devices & Services > National Grid**, then click your meter device and look under **Device info**.

1. Go to **Settings > Dashboards > Energy**
2. Under **Electricity grid**, click **Add consumption** and search for your stat ID — add each one separately:
   - `national_grid_us:{account_id}_{sp}_electric_hourly_usage` — verified AMI data (history beyond 2 days)
   - `national_grid_us:{account_id}_{sp}_electric_interval_usage` — near real-time data (last ~2 days)
   - If you have solar/return-to-grid, also add `national_grid_us:{account_id}_{sp}_electric_return_hourly_usage` under **Return to grid**
3. Under **Gas consumption**, click **Add gas source** and add:
   - `national_grid_us:{account_id}_{sp}_gas_hourly_usage`
4. To track cost, edit each consumption source, choose **Use an entity tracking the total costs**, and select its matching `_cost` statistic (for example `..._electric_hourly_cost` for `..._electric_hourly_usage`). See [Smart Meter Cost](#smart-meter-cost).

> **Why two electricity sources?** National Grid takes 1–2 days to finalize and publish verified AMI readings. The interval stat bridges that gap with near-real-time data. The integration ensures there is no overlap between them — together they give you a complete, continuous picture with no double-counting.

## Services

### `national_grid_us.force_full_refresh`

Triggers a full historical AMI re-import for all meters (or a specific integration entry). Equivalent to pressing the **Force Refresh** button on every meter device simultaneously.

**Service Data:**

| Field      | Required | Description                                                                                                          |
| ---------- | -------- | -------------------------------------------------------------------------------------------------------------------- |
| `entry_id` | No       | Config entry ID of a specific integration to refresh. If not provided, all National Grid integrations are refreshed. |

**Example automation:**

```yaml
service: national_grid_us.force_full_refresh
data: {}
```

## Troubleshooting

### Missing Historical Data

If you notice gaps in your statistics:

1. Press the **Force Refresh** button on the affected meter device (found under Diagnostic entities), or call the `national_grid_us.force_full_refresh` service.
2. Wait for completion (check logs for "Statistics import complete").
3. Note: The AMI API's data availability window depends on National Grid's retention policy.

### Slow First Startup

The first setup imports all available AMI history for each meter — how far back this goes depends on what National Grid retains for your specific meter. This is normal and typically takes 1–2 minutes per meter, but may take longer if the integration falls back to the 15-minute endpoint. All subsequent HA restarts complete in seconds because the initial import state is persisted.

### Statistics Not Showing in Energy Dashboard

If you upgraded from an earlier version, the statistics ID format changed to include the account ID prefix. Update your Energy Dashboard entries to the new format:

- Old: `national_grid_us:{sp}_electric_hourly_usage`
- New: `national_grid_us:{account_id}_{sp}_electric_hourly_usage`

### Logs

Enable debug logging for detailed information:

```yaml
logger:
  default: info
  logs:
    custom_components.national_grid_us: debug
    py_nationalgrid: debug
```

## Credits

Originally based on [ryanmorash/ha_nationalgrid](https://github.com/ryanmorash/ha_nationalgrid) (archived). It now uses the actively maintained [py-nationalgrid](https://github.com/virtitnerd/py-nationalgrid) library and is built around National Grid's 15-minute AMI data endpoint. Thanks to everyone who has contributed fixes and reports.
