# HVAC Manager

HVAC Manager is a single Home Assistant custom integration for one ecobee thermostat, the existing BESH + DTOU sensors, Nicor Rate 1, and summer PJM/ComEd peak declarations. It starts in **shadow**. It observes and plans in that mode while the thermostat keeps its existing behavior.

## Install

1. Publish this directory as the root of a GitHub repository. In Home Assistant 2026.11 or later, use **Marketplace → Add from link** and select the integration. On older versions, add the repository in HACS as an **Integration**. Use the published repository URL for the manifest documentation and issue tracker if the repository name or owner differs.
2. For a manual install, copy `custom_components/hvac_manager/` from this directory into Home Assistant's `config/custom_components/`. Load the integration at the next scheduled Home Assistant restart.
3. Open **Settings → Devices & services → Add integration → HVAC Manager**. Select the existing thermostat and primary temperature sensor, then supply available humidity, doors, WeatherFlow, price, and peak entities. Open **HVAC Manager** in the sidebar. The optional dashboard card type is `custom:hvac-manager-card`.

The integration owns its config entry, storage, six sensors, mode selector, panel and card asset. Removal deletes the entry's owned storage and unregisters the panel and card URL from the frontend. Other configurations and existing source entities remain available.

If Plotly Graph Card is already installed as a Lovelace resource, use `custom:hvac-manager-plotly-card` for aligned, interactive charts of the live snapshot. The card falls back to bundled charts if Plotly is unavailable. If a browser keeps loading an older manager asset after an update, add `/hvac_manager_assets/hvac-manager.js?v=<release-or-build>` as a JavaScript module in Dashboard Resources. Change the query value to load a new asset version.

## Commissioning

Observe one ordinary day in shadow and inspect the dashboard's input quality, plan availability and thermostat action. Use **Configure → Equipment** for verified stage gas **input** ratings, total stage electrical draw, AC draw, stage rules, and native cycle settings. Unknown stages, runtime energy, rates, and thermal response are shown as incomplete or estimated.

In **Configure → Inputs**, the optional **Ecobee heating stage source** reads the ecobee climate entity's `equipment_running` attribute for observed furnace runtime. Keep the thermostat control entity selected separately. When the two entities disagree or the equipment report is stale, the affected heating time is recorded as stage unknown. The planner still uses the configured staging rules for future cycles.

The dashboard shows the median observed indoor warming rate in °F/hour by verified furnace stage for the past 30 days. Each qualifying stretch skips seven minutes after first observing the stage, then measures at least ten minutes of continuous heating with indoor and outdoor readings and known closed doors. The saved records include the measurement window, start and end temperatures, mean outdoor temperature, and observation count. This measures room recovery under observed conditions.

The indoor humidity input expires 90 minutes after its last Home Assistant report. Thermostat humidity sensors can report less often when the reading holds steady. The indoor temperature input has a separate 15-minute freshness limit.

Use **Configure → Policy and commissioning** to record confirmed thermostat ownership and peak readiness. Review native schedules, Smart Recovery/eco, finite hold behavior, HomeKit target-before-mode acknowledgement, fan Auto and minimum circulation. Resolve competing thermostat writers through the reviewed deployment configuration. The selector requires ownership verification before it accepts Automatic. A separately authorized command/acknowledgement check is needed for live commissioning. After restart or reconnection, a thermostat found Off with no matching command or parent context requires explicit resume.

During mandatory June–September curtailment, temperature protection is suspended. An explicit release applies only to the selected billing hour. Manual Off requires explicit resume. A Home Assistant outage after the manager turns the thermostat Off can leave it Off until Home Assistant comes back or the user intervenes. Successful Off and fan Auto commands establish intended state; fan or accessory draw requires telemetry to verify.

### Provider contracts

Nicor documents are read to the end of the response within the 15-second request timeout and 4 MiB limit. A failed component keeps its prior rate and repair issue. The 0.1.2 upgrade retries a cache with failed downloads once immediately and then returns to the daily schedule.

For a new installation, use **Configure → Tariff** to enter the applicable municipal tax, utility fund fraction, and state tax. Enter zero for a component that does not apply. Gas-cost estimates need all three values as well as the downloaded riders. An existing installation keeps its cached rates and tariff overrides. Review the municipal rate when the local tariff changes.

- **PJM Sensor 2.3.1.** Both peak entities publish HA state reports on a five-minute poll and at dispatch boundaries. The source checks for a recent load update before asserting its active flag and can retain older attributes after an error. It exposes no last-success timestamp. HVAC Manager labels HA report freshness separately, expires it after 30 minutes, and requires an active decision attributable to the current billing hour inside the source's activation budget. The provider's predicted and locked times are occurrence times or hour starts. Other providers can use the hour-ending settings. An already committed billing hour stays protected through its recorded end. Both inspected sensors have a 60-minute daily cap that can suppress a later detection after the budget is exhausted. Resolve that source limitation before enabling mandatory peak control.
- **WeatherFlow Cloud.** HA's hourly forecast action returns a dated curve without its upstream issue time. Use the explicit issue time when supplied, with the six-hour limit. Otherwise require a successful HA retrieval within 60 minutes and a fresh weather entity report within 30 minutes. This is receipt-based evidence. When the curve starts at the next hour, a fresh current observation supplies the remainder of the current hour. An unavailable entity, failed refresh, expired receipt, or missing interval limits or suspends predictive planning.
- **Ready-by.** The nominal and slower trajectories must both be within 1°F at the deadline and stay there for the next 15 minutes for the dashboard to report success. A forecast that runs out before the check completes leaves readiness unverified. Mandatory peaks remain Off.

Electricity estimates use the configured combined rate, with the same marginal value for imports and displaced exports. Hourly costs retain provisional provenance unless a matching finalized component is available. Gas costs exclude fixed charges and include a qualified state-tax estimate. The dated ledger exposes retained rates, accepted rates, and overrides. Predictive preparation remains gated by usable forecast/model data and equipment evidence.

The redacted September–October 2026 bill reconciles to $40.48, including $23.45 in fixed charges. Its blended marginal estimate is about $0.67–$0.68 per therm, plus furnace electricity. The $0.3459 distribution component starts November 16, 2026. Before that date a retained $0.2444 bill component is an estimate where a verified intervening rate is unavailable.

## Validate locally

An orderly Home Assistant shutdown saves the control state, learning, model, observation history, and rates before completion. Completed fits and committed preference changes are saved promptly. The manager schedules a new plan from fresh inputs after restart. An abrupt power loss can lose observations since the last successful checkpoint, normally up to 15 minutes.

Use the standard HA custom integration fixtures on Linux and Python 3.13 with `pytest-homeassistant-custom-component==0.13.316`, `home-assistant-frontend==20260128.6`, and the dependencies pinned in the manifest. Run `python -m pytest` from this directory, followed by `ruff check`, `ruff format --check`, and `node --check custom_components/hvac_manager/frontend/hvac-manager.js`. The repository config pins lint to syntax, Pyflakes, and import ordering. Use HA Core 2026.2.3's `python -m script.hassfest --integration-path <absolute-integration-directory>` for manifest, service, and translation validation. The sanitized heating capture exercises the response path. It lacks contemporaneous forecasts and an independently validated heating model, so historical accuracy and savings remain unverified.
