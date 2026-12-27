<p align="center">
  <img src="custom_components/national_grid_us/brand/icon.png" alt="National Grid US" width="96">
</p>

# National Grid US Integration

[![GitHub Release](https://img.shields.io/github/v/release/virtitnerd/ha_nationalgrid?style=flat-square)](https://github.com/virtitnerd/ha_nationalgrid/releases)
[![Downloads](https://img.shields.io/github/downloads/virtitnerd/ha_nationalgrid/total?style=flat-square)](https://github.com/virtitnerd/ha_nationalgrid/releases)
[![License](https://img.shields.io/github/license/virtitnerd/ha_nationalgrid?style=flat-square)](LICENSE)
[![Last Commit](https://img.shields.io/github/last-commit/virtitnerd/ha_nationalgrid?style=flat-square)](https://github.com/virtitnerd/ha_nationalgrid/commits/main)

A [Home Assistant](https://www.home-assistant.io/) integration for [National Grid](https://www.nationalgridus.com/) US accounts. It brings your bills, usage and smart meter data into Home Assistant, including hourly electricity, gas and cost history for the Energy dashboard. It uses the [py-nationalgrid](https://github.com/virtitnerd/py-nationalgrid) library.

This is an unofficial integration. It is not affiliated with or endorsed by National Grid, and National Grid's name and logo belong to their owners.

<!-- ha-marketplace:exclude-start -->

## Installation

Requires **Home Assistant 2026.11.0 or later**.

1. [![Open your Home Assistant instance and show this repository in the Marketplace.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=virtitnerd&repository=ha_nationalgrid&category=integration) Add the repository to the Marketplace and install **National Grid US**.
2. [![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=national_grid_us) Set it up with your National Grid login.

Without the buttons: open **Settings > Marketplace**, choose **Add from link**, enter `https://github.com/virtitnerd/ha_nationalgrid` and install it. Turn on the repository's **Pre-release** switch if you want betas.

To install manually instead, copy `custom_components/national_grid_us` into your `config/custom_components/` folder and restart Home Assistant.

<!-- ha-marketplace:exclude-end -->

## Setup

1. Go to **Settings > Devices & Services > Add Integration** and search for **National Grid**.
2. Sign in with your National Grid online account.
3. Pick the billing accounts to monitor.

To change the accounts later, choose **Reconfigure** from the integration's menu. If your password changes, Home Assistant asks you to sign in again.

The first setup imports all the smart meter history National Grid has for your meters, which can take a few minutes. It runs in the background, and later restarts take a few seconds.

## What you get

Each billing account is a device, with a device for each of its meters.

| Device  | Entities |
| ------- | -------- |
| Account | **Current Bill** (with due date, statement date and status), **Next Reading Date** |
| Meter   | **Last Billing Usage**, **Last Billing Cost**, **Last Bill Delivery Charges**, **Last Bill Supply Charges**, **Last Bill Avg Daily Usage**, **Avg Cost per Unit** (last three bills), **Smart Meter**, **Force Refresh** button |

Electricity is in kWh and gas in therms.

## Energy dashboard

The integration adds long-term statistics you can pick in **Settings > Dashboards > Energy**. They are named `national_grid_us:{account}_{service point}_...`, and the account and service point numbers are on the meter's device page.

**Smart meters**

| Statistic | Use it as |
| --------- | --------- |
| `..._electric_hourly_usage` | Grid consumption |
| `..._electric_interval_usage` | Grid consumption, as a second source |
| `..._electric_return_hourly_usage` and `..._electric_interval_return_usage` | Return to grid (solar) |
| `..._gas_hourly_usage` | Gas consumption |
| `..._electric_hourly_cost`, `..._electric_interval_cost`, `..._gas_hourly_cost` | Cost of the matching usage statistic |

National Grid takes a day or two to publish verified hourly readings. The `interval` statistics fill that gap with near-real-time readings and pick up exactly where the hourly ones stop, so add both as separate sources. Nothing is counted twice.

**Meters without a smart meter** get `..._billed_usage` and `..._billed_cost` statistics instead, built from about two years of bills. Each bill is spread evenly across its days, so the totals match your bills but daily values are estimates.

### Smart meter cost

The Energy dashboard can't apply a price to these statistics, so the integration provides cost statistics. Edit a consumption source, choose **Use an entity tracking the total costs**, and pick the matching `_cost` statistic.

Each hour is priced at the average rate of the bill that covers it (total charges divided by billed usage). Hours since your last bill use the average of your last three bills and are repriced when the next bill arrives. Each billing period adds up to its bill, but hourly values are estimates because fixed charges are spread across all usage.

There's no cost statistic for:

- Net-metered (solar) electric meters, because National Grid bills them on net usage.
- An account with more than one smart meter of the same fuel, because bills are per account.
- A meter with no bills yet.

## Updates

The integration refreshes once an hour, at a fixed minute between :18 and :27 that is picked per install, so installs don't all call National Grid at the same moment.

- **Once a day, between 02:18 and 04:27:** everything: bills, usage, costs and the last few days of smart meter readings, so late or corrected readings are picked up.
- **Every other hour:** near-real-time electric readings only.

The debug log shows this install's times at startup. Restarts reuse the data from the last daily refresh and your saved sign-in, so they don't download everything again. The sign-in is kept in Home Assistant's private storage and removed with the integration.

## Force refresh

If statistics have gaps, press **Force Refresh** on the meter's device, or call the action below for all meters (or one entry with `entry_id`). It re-imports the full smart meter history.

```yaml
action: national_grid_us.force_full_refresh
data: {}
```

## Troubleshooting

- **Statistics don't show up in the Energy dashboard yet:** the first import runs in the background after setup. Wait a few minutes, and check the log for `Statistics import complete`.
- **Recent hours are missing:** National Grid sometimes publishes readings late. They're filled in on a later refresh.
- **Something else:** turn on debug logging, then open an issue with the log and the integration's diagnostics (**Download diagnostics** on the integration page, with passwords and tokens removed).

```yaml
logger:
  logs:
    custom_components.national_grid_us: debug
    py_nationalgrid: debug
```

To remove the integration, delete it from **Settings > Devices & Services**.

## Credits

Originally based on [ryanmorash/ha_nationalgrid](https://github.com/ryanmorash/ha_nationalgrid) (archived). If you still have that one installed, remove it first. Thanks to everyone who has contributed fixes and reports.
