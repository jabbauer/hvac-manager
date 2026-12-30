# HVAC Manager

HVAC Manager is a Home Assistant custom integration for one thermostat. It supports HomeKit control, paired ecobee equipment reporting, a selected WeatherFlow forecast, PJM Sensor peak decisions, combined electricity rates and Nicor Rate 1 marginal gas costs. New installations start in **Shadow**, which observes and plans without issuing thermostat commands.

## Adaptive heating in Shadow

Performance shows the nightly comparison of the existing model, five-minute delay and continuous delivery with 2, 5 and 8 minute time constants. Separate passive candidates estimate indoor–outdoor loss after ten minutes without heat. Replays break errors into startup, established heating, residual heat, transition and passive intervals. The phase follows the interval start. Unknown starting phases remain unclassified until a transition.

The daily fit uses up to 30 days of local observations. It trains on the first 70% and compares overlapping windows from the remaining 30%. It requires 60 passive samples, 12 windows per horizon and 12 heated hour windows. A replacement must reduce summed mean absolute error by over 5% and stay within 0.01°F of baseline or better at each horizon. Estimates expire after 48 hours. Thermal delay never shifts fuel accounting.

Stable-target transitions are checked against later equipment states. Learned switching gaps require at least 20 starts and stops spanning two days, 1,800 monitoring samples and at least ten later transitions. The error must improve by over two percentage points and stay at or below 20%. Manual and imported equipment thresholds take priority. A repeatedly observed minimum can lengthen the generic simulated runtime. It cannot establish the device setting. All new estimates affect Shadow simulations only.

## What to connect

Start in **Shadow**. Setup requires a HomeKit thermostat and a primary indoor temperature sensor. Those two inputs let you inspect current conditions. A complete forecast, cost comparison or peak response needs additional evidence. Leave unavailable optional fields blank, including prefilled examples that do not exist in your installation.

| What you want | What to connect |
| --- | --- |
| See measured temperature and equipment action | Select the local HomeKit Device climate entity as **Thermostat** and its room sensor in °F or °C as **Primary indoor temperature**. |
| Plan against outdoor conditions | Select one WeatherFlow weather entity that supports hourly forecasts. Forecast gaps can pause planning until that source recovers. |
| Compare hourly costs and anticipate peaks | Set up [PJM Sensor and electricity prices](#pjm-sensor-and-electricity-prices). Supply, retail prices and peak declarations have different roles. |
| Estimate furnace runtime and fuel costs | Pair the ecobee climate entity for stage evidence, enter verified equipment ratings and review the Nicor rate components. |
| Simulate a return from away | Configure presence and scheduled recovery. Learning individual arrival times requires a separate opt-in. |

The supported deployment uses Chicago civil time, ComEd electricity and Nicor gas. Sources are selected explicitly. An unavailable source does not trigger a switch to another integration.

## Install

Requires Home Assistant Core 2026.2.0 or later.

1. In HACS, add `jabbauer/hvac-manager` as an **Integration** custom repository and select a published version. For a manual install, copy the release's entire `custom_components/hvac_manager/` directory to `config/custom_components/hvac_manager/`. Restart Home Assistant after installation.
2. Open **Settings → Devices & services → Add integration → HVAC Manager**. Select the thermostat for control, primary indoor temperature and available humidity, door, forecast, price and peak inputs. Set up paired ecobee equipment reporting under **Configure → Inputs**.
3. Open **HVAC Manager** in the sidebar to review entity selection, freshness, actual thermostat operation and Shadow estimates. The optional dashboard card type is `custom:hvac-manager-card`.

The integration owns its config entry, storage, six sensors, mode selector, panel and frontend resource registration. Entry removal deletes the entry's owned storage and unregisters its panel and frontend resource. A Home Assistant restart clears the static file registration. Existing source entities and other integrations remain available.

## PJM Sensor and electricity prices

[PJM Sensor](https://github.com/jabbauer/PJM_Sensor) is a separate Home Assistant integration. HVAC Manager reads its existing entities. It does not install PJM Sensor, manage its API key or require its dashboard. Without PJM Sensor you can still observe the thermostat, but you lose its regional peak signals and the default ComEd supply validation.

1. Add `https://github.com/jabbauer/PJM_Sensor` as an **Integration** custom repository in HACS. Install a release compatible with your Home Assistant version and follow its restart instructions.
2. In **Settings → Devices & services → Add integration → PJM Sensor**, choose the ComEd zone and enable the two coincident peak predictions and the ComEd day-ahead hourly LMP. If PJM Sensor is already installed, review its selections under **Configure**. Keep any PJM subscription key there.
3. In **HVAC Manager → Configure → Inputs**, match the roles below. Entity IDs are examples. Check the source integration, region and units in Home Assistant, especially after renaming an entity or changing zones.

| HVAC Manager field | Example entity | Source and purpose |
| --- | --- | --- |
| PJM peak sensor | `sensor.coincident_peak_prediction_pjm_rto` | PJM Sensor. Regional RTO prediction and active peak decision. |
| ComEd peak sensor | `sensor.coincident_peak_prediction_comed` | PJM Sensor. Separate ComEd prediction and active peak decision. Select a distinct entity for each region. |
| Raw day-ahead coverage sensor | `sensor.comed_day_ahead_hourly_lmp` | PJM Sensor. Dated ComEd supply in **$/MWh**. The default selection expects ComEd node `33092371`, hourly rows and a retrieval timestamp. |
| Combined day-ahead electricity price | `sensor.ac_da_all_in_today` | Local retail template. Hourly supply plus applicable delivery charges in **¢/kWh**. Used for planning. |
| Combined running-hour electricity price | `sensor.net_hourly_average` | Local retail sensor. Current billing-hour average including delivery in **¢/kWh**. Used for current cost estimates. |
| Optional ComEd five-minute sensor | `sensor.comed_five_minute_price` | A compatible five-minute source with timestamped `prices` rows. Helps establish how many intervals have been published. Leave blank if unavailable. |

**You supply the two combined retail sensors.** Installing PJM Sensor alone does not create them. For example, $50/MWh equals 5¢/kWh for supply alone. Add the applicable delivery charge once. The default entity pair checks the specific delivery schedule [below](#day-ahead-coverage). Verify that it matches your tariff before using the estimates. A raw LMP in either combined field would have the wrong units and omit delivery.

**Verify in Shadow.** Open the HVAC Manager panel and check that the two peak sources are recognized separately. Check today's day-ahead dots against the combined quote for the same Chicago hour. Inspect **Settings → System → Repairs** for missing or mismatched intervals. If dots are missing, check the raw sensor's `lmp_day`, `hourly_prices` and `as_of`, then the combined sensor's delivery date and hourly values. A missing quote is never a zero price. A fresh running average can still have an unknown five-minute sample count.

### Day-ahead coverage

For the default ComEd pair, the manager requires a dated PJM supply row and a matching combined quote. Supply is in dollars per MWh. The local combined template uses cents per kWh. Its existing delivery adders are 4.401 from 06:00, 11.654 from 13:00, 4.117 from 19:00 and 3.291 from 21:00 until 06:00 Chicago time. Validation reproduces the four-decimal supply and three-decimal template rounding. Changes to this tariff need a matching validator update. No replacement retail price is generated. Legacy configurations without the dated source keep the previous decoding path.

When the current running average has yet to arrive, the first 15 minutes use a verified day-ahead quote if available. A lost live average or a delay beyond that grace period leaves the affected price unavailable. The last qualifying five-minute average remains a provisional hourly outcome. A pending or delayed final hour can use a labeled historical estimate. An unexpected or overdue gap blocks that estimate.

For an all-in hourly template, use `float(none)` on the raw supply and guard the entire sum. For example, with `lmp` in dollars per MWh and `delivery` in cents per kWh, use `{{ ((lmp / 10) + delivery) | round(3) if is_number(lmp) else none }}`. Apply the check to each hour. Zero and negative LMPs are valid. Verify the source date before using the curve.

Chicago 11 PM begins the next Eastern day. With all earlier prices verified, the sole missing final hour is pending before 1 PM, delayed until 2 PM and overdue thereafter. These are local warning thresholds. [PJM Manual 11, section 2.3.1](https://www.pjm.com/-/media/DotCom/documents/manuals/m11.ashx) describes market timing. It does not guarantee availability in [Data Miner](https://dataminer2.pjm.com/feed/da_hrl_lmps/definition).

An incomplete curve with no successful retrieval for more than 12 minutes, a current or interior gap, malformed input or an offline provider can raise a repair earlier. Allow up to six minutes for midnight synchronization or a combined template update. Unverified quotes are excluded immediately. Check both selected entities and their delivery dates in Repairs. The issue clears on recovery. A historical estimate can still appear as an estimate. Zero and negative prices remain valid. Each repeated fall hour requires its own dated combined value.

For companion dashboard developers, the optional WebSocket request field `price_coverage: true` on `hvac_manager/get_snapshot` adds a versioned object only for authorized readers of the selected sources. Existing clients retain their payload. Deploy the backend before the Electric Rates card. Revert the card first if needed. There are no new PJM requests or sensors.

### Optional PJM polling coordination

HVAC Manager recognizes version 1 of the local PJM day-ahead polling contract. Compatibility polling remains the default. A matching healthy Chicago curve missing only the future 11 PM slot may wait up to 30 minutes between probes before 11 AM. The deadline is independently capped at 11 AM plus seven minutes of grace. Missing or mismatched metadata keeps the existing twelve-minute rule. Failed probes cannot extend freshness. No prices or equipment commands are generated by the scheduling contract.

If your PJM Sensor version offers optimized polling, install the compatible HVAC Manager build first. Switch PJM back to compatibility polling before rolling HVAC Manager back. For release validation, observe seven complete delivery days before relying on optimized polling.

## Optional configuration

Open **Settings → Devices & services → HVAC Manager → Configure**. Each option can be reviewed independently. Keep Shadow active while checking that the inputs describe the same home and equipment.

| Menu | When to use it | What to verify |
| --- | --- | --- |
| **Inputs** | Add indoor humidity, WeatherFlow, up to two door contacts or the paired ecobee stage source. | Use percent for humidity. Verify door open and closed states. The ecobee cloud entity reports stages while HomeKit remains the control endpoint. |
| **Equipment** | Estimate consumption and simulate equipment timing. | Use furnace gas **input** in BTU/h and total electrical draw in kW for each stage. Leave unknown ratings blank. Verify staging, cycle limits and blower run-on on the thermostat. |
| **Dated Nicor override** | Complete gas estimates or correct a dated component. | Enter the effective date, municipal and state tax rates, and utility fund fraction as separate entries. Use zero only when the component genuinely does not apply. |
| **Household presence** | Detect who is home and protect guests during a simulated vacancy. | Select residents and exclude devices left at home. Guarded mode combines phone and indoor evidence. It works with return learning off. |
| **Scheduled recovery (Shadow)** | Compare occupied and away targets against explicit return deadlines. | Enter local return times for applicable days. A blank day supplies no scheduled deadline. |
| **Return learning (Shadow)** | Learn arrival patterns locally for selected residents. | **Off** is the default. **Observe** records arrivals. **Suggest** enables review of proposed deadlines. Selecting a resident for presence alone does not enroll them. |
| **Policy and commissioning** | Review comfort limits, price thresholds, hold duration and verification flags. | Confirm ownership and peak behavior separately. Leave verification flags clear until the corresponding checks are complete. |

For a Lovelace dashboard, add a manual card. The bundled charts work without Grid Watch or Plotly.

```yaml
type: custom:hvac-manager-card
```

## Daily timeline

**Today** uses the Chicago calendar day. Tap a chart or move the hour slider to inspect observed and planned operation. Heat and cooling minutes exclude blower run-on. Costs cover only the visible portion of the current plan. Shading separates the forward simulation from recorded activity. Observed electricity bars show the available combined rate estimates, including provisional hours. Day-ahead dots are omitted where the source lacks a valid quote.

**Conditions** separates room and outdoor readings. A HomeKit sensor can report only on change. The last known value, time and age remain visible even when control rejects the reading. The time is the Home Assistant report time or, for recovered history, the recorded state time. Missing intervals stay blank. Wind is in mph. The paired WeatherFlow rolling hour rain total and future precipitation probability use separate scales.

**Heat loss** compares the idle model at a selected indoor temperature with continuous idle periods from the past 30 days. It shows net cooling per hour, including the effects of unmeasured internal gains. Changing the indoor reference changes only the chart.

The panel reads up to 26 hours of Recorder history at startup and collects changes while running. Without Recorder, coverage starts as data arrives. No dashboard observation or selection is used to train the model or command equipment.

The sidebar and both card types share the Grid Watch layout. The mode badge and current equipment action show live status. Shadow runtime and cost cover the remaining simulation through the time shown. Expand the sections below the charts for controls, costs, return learning when authorized, and input diagnostics.

If Plotly Graph Card is already installed as a Lovelace resource, use `custom:hvac-manager-plotly-card` and expand **Detailed charts · Plotly** for aligned, interactive charts of the live snapshot. The card falls back to bundled charts if Plotly is unavailable. If a browser keeps loading an older manager asset after an update, add `/hvac_manager_assets/hvac-manager.js?v=<release-or-build>` as a JavaScript module in Dashboard Resources. Change the query value to load a new asset version.

### Performance (development branch)

The **Performance** tab compares the original Shadow plan with subsequent indoor readings over approximately 30, 60 and 180 minutes. Each forecast uses the nearest simulated endpoint within 2½ minutes of its stated horizon. The unchanged-temperature baseline uses the same observation windows. Positive bias means the model predicted a warmer room than measured.

Only the first usable plan per UTC quarter hour is sampled. A later replan cannot replace its predictions. The observation must arrive within one minute after the endpoint. A cumulative equipment mismatch over one minute, unverified heating stages, open or unknown doors, observation gaps over two minutes or leaving Shadow prevent scoring. Overlapping forecasts share observations. A small matched subset can overrepresent idle operation, especially when cloud stage reports lag local heating calls.

The existing history store retains daily aggregates for 30 Chicago dates. Saved unfinished forecasts count as interrupted after a restart. Existing history cannot populate the tab retroactively. The scores do not train the model, change equipment commands or establish realized savings.

### Offline cooling experiment

The development-only `cooling_replay.replay` function has no Home Assistant service or live planning hook. It compares a fixed occupied target with up to 32 precooling schedules on nominal and conservative paths. It requires a designated event and as-of timestamps for all prices, with six hours of post-event coverage. The example tests use synthetic weather, equipment and pricing. They do not establish the home's cooling capacity, electrical draw, dehumidification or achievable savings.

Run `python -m pytest tests/test_performance.py tests/test_cooling_replay.py` in the integration test environment. Use `node --test tests/test_daily_frontend.cjs` for the tab's empty, partial and zero-error states.

## Commissioning

**Configure → Household presence** offers phone, occupancy, either-source and guarded modes. Choose residents and exclude linked devices that should leave their presence unchanged. Motion can confirm someone is home. A quiet motion sensor cannot confirm vacancy. A guest override cancels a Shadow away proposal immediately, as does home evidence.

Select a primary tracker on a resident’s device screen to use that phone for individual departures and return learning. Other included devices can still signal home and prevent household vacancy. A missing or stale primary cannot prove phone-based absence. With no primary, all included trackers must supply usable away reports. Changing the tracked source starts a new learning generation.

The phone age limit applies to away reports from trackers. An available occupancy sensor can remain clear for hours without sending a new event. A missing, unknown, unavailable or restored-only sensor cannot establish a clear room. In either-source mode, all selected occupancy sensors must be clear to confirm vacancy through sensors alone. Allow 15 uninterrupted minutes after the last room clears. Restarting or reloading starts the observation period again.

### Scheduled recovery and diagnostics

Choose **Guarded** when people can be home without a tracked phone. Select the resident phones and at least one occupancy sensor. A home report, guest override, indoor occupancy or motion cancels vacancy immediately. Every selected resident must be away with fresh evidence and all selected indoor sensors must remain clear for 15 minutes. Missing signals interrupt confirmation. In either-source mode clear rooms can establish vacancy independently of the phones.

Under **Configure → Scheduled recovery (Shadow)**, opt in and set bounded occupied and away targets for heating and cooling. Enter weekday return times for selected residents, or a household return schedule in occupancy-only mode. Civil times use America/Chicago, with daylight-saving adjustments shown in the dashboard.

Fifteen continuous minutes of fresh vacancy evidence are required before considering an away plan. An uncertain reading holds the current proposal for up to five minutes without deepening the setback or delaying recovery. Continued uncertainty, an unknown return, or a restart keeps occupied policy until vacancy is confirmed again. A missed return allows 30 minutes of occupied comfort before fresh vacancy confirmation is required.

An explicit **Ready by** deadline takes priority over a scheduled return and survives arrivals. An earlier conflicting arrival is shown in diagnostics. Existing learned readiness can inform occupied planning. It cannot authorize an away setback. Manual Off, protected peak intervals, manual holds, equipment timing and door protection retain priority.

The panel and card distinguish actual thermostat readings from the proposed start, strategy, arrival temperatures, stage runtime, and nominal or conservative readiness estimates. A comparison requires applicable weather through the common horizon. Savings also require complete signed electricity and gas coverage, comparable comfort and terminal temperatures, and sufficiently certain equipment usage. Unsupported stage transitions, incomplete prices and some weather or presence changes can withdraw estimated savings or the proposal. A partial search shows its evaluated count and may retain the occupied reference. All amounts are estimates.

Scheduled recovery, stage calibration, learned-price experiments and scenario ranking remain in **Shadow**. They issue no climate commands and do not select Automatic demands. The separate calibration model requires verified post-warm-up stage exposure, at least twelve independent Stage 1 training calls or two for a limited Stage 2 residual fit within 10°F of the modeled temperature gap, and at least 10% held-out MAE improvement without additional deadline misses. Unsupported stages retain the existing model. Learned pricing keeps existing residual decay until all four horizons have enough as-of training pairs and fourteen mature matched local days improve forecast error and simulated expenditure without extra misses. Scenario ranking uses a separately held-out set of jointly available weather, thermal and price residuals. It requires sufficient aligned four-hour blocks, a comparable shortlist, nominal and conservative readiness and at least 90% scenario success. The shared ten-second worker budget can leave risk unavailable while the completed deterministic comparison remains usable. The dashboard reports the support and reasons.

### Heating targets and independent diagnostics

When scheduled recovery is enabled, normal heating uses its occupied target (default 70°F) in both the main planner and the supervisor. Only confirmed vacancy selects the configured away temperature. Occupancy, guests and uncertain evidence retain occupied comfort. Check these targets before using Automatic. Holds, safety bounds, extreme rates, doors and peak protection retain their own rules. Predicted arrivals cannot command the thermostat.

The Shadow worker checks stored observations at startup, after 24 hours, after five new complete calls or after a newly completed high-fire call. A cold-weather diagnostic also evaluates the median starting gap of verified Stage 2 calls. Each training call gets one vote after simulating heat losses from outdoor air and building mass. With 2–11 high-fire calls only a bounded residual adjustment is eligible. Two prior votes shrink it toward the training model. One later independently scored call with at least ten minutes of verified exposure can support an experimental estimate if stage error improves by 10%, overall error does not increase and neither deadline metric worsens. Stage 1 still requires three validation calls. Automatic never consumes these experimental adjustments.

Shadow reads up to 30 days of Recorder history for the configured combined running rate. The last numeric hourly average reported in minutes 55–59 becomes an estimated outcome after the hour closes. Keep signed values and the source timestamp. An unchanged value without a report in that window leaves a gap. Outcomes do not alter billed amounts. No PJM settlement feed is required. Missing day-ahead quotes cannot become forecast training pairs.

After 30 earlier training pairs per horizon the card compares a trial forecast against decay on three completed local dates. This preview never affects control. Once per local day the worker attempts to save an as-issued economic comparison even when occupied. It retries hourly until comparable schedules are available. Historical prices alone cannot reconstruct past decisions. The 14-day gate above governs use in recovery simulations.

A configured work zone can support an unchanged report for 1–16 hours from entry (12 by default). Choose a limit covering the longest regular shift. Select the residents who need that limit. Everyone else keeps 12 hours. Leaving the resident override list empty applies the limit to all observed residents. This affects individual learning only. Short outings under 15 minutes stay visible as rejected evidence and no longer displace a later qualifying departure. A five-minute stable return is still required.

Observe one ordinary day in shadow and inspect the dashboard's input quality, plan availability and thermostat action. Use **Configure → Equipment** for verified stage gas **input** ratings, total stage electrical draw, AC draw, stage rules, and native cycle settings. Unknown stages, runtime energy, rates, and thermal response are shown as incomplete or estimated.

In **Configure → Inputs**, the optional **Ecobee heating stage source** reads the ecobee climate entity's `equipment_running` attribute for observed furnace runtime. Keep the thermostat control entity selected separately. When the two entities disagree or the equipment report is stale, the affected heating time is recorded as stage unknown. The planner still uses the configured staging rules for future cycles.

In **Configure → Equipment**, use the ecobee form to select **Temperature OR runtime** only if both triggers are active on the thermostat. For example, with 4 °F and 120 minutes, a projected call enters Stage 2 as soon as either the heating setpoint exceeds room temperature by at least 4 °F or Stage 1 reaches 120 continuous minutes. With reverse staging off it stays there until the call ends. Existing installations keep their selection. This setting does not reprogram ecobee.

If the combined forecast lacks a fitted large-call response, it estimates that response from the small-call coefficient times the ratio of Stage 2 to Stage 1 gas input, assuming equal efficiency. The forecast labels this estimate. It never counts as observed runtime or training data.

**Configure → Equipment** shows ecobee Thresholds when the selected thermostat or heating-stage source belongs to Home Assistant's Ecobee integration. This also supports a HomeKit thermostat for control with an Ecobee entity for stage reports. HVAC Manager reads compressor off time, heat and cool dissipation times, and minimum heat/cool separation from that integration's existing cache when available. The form shows the reported values, and optional manual entries override them. Use the thermostat screen for the remaining thresholds and select the active Stage 2 trigger only when verified. Heat Dissipation Time estimates heating fan run-on. Peak protection still uses the independent verified maximum run-on or its conservative fallback. Other thermostats use the generic equipment form.

The dashboard shows the median observed indoor warming rate in °F/hour by verified furnace stage for the past 30 days. Each qualifying stretch skips seven minutes after first observing the stage, then measures at least ten minutes of continuous heating with indoor and outdoor readings and known closed doors. The saved records include the measurement window, start and end temperatures, mean outdoor temperature, and observation count. This measures room recovery under observed conditions.

When the thermostat reports a new heating call while ecobee still reports idle, HVAC Manager waits up to five minutes for a stage report. A stage 1 confirmation during the continuous call lets it count the opening minutes as estimated stage 1 runtime. A stage 2 first report, an interrupted call, or a missing report leaves the opening stage unknown. Warming-rate measurements use verified stage reports.

The dashboard shows estimated energy even when the applicable tariff rate is missing. Partial costs cover the usage that can be priced. Heating blower run-on uses estimated electrical power. A finalized electricity supply correction can revise the configured combined rate for its billing hour while preserving the original delivery component and energy totals.

Accounting records downtime as unknown coverage and resumes from the last saved UTC boundary. When declared peaks overlap, the cost view assigns each interval once, prioritizing the peak itself, then its protection lead time, then the nearest preparation or recovery window. Conflicting supply revisions without a reliable order leave affected electricity usage unpriced.

The indoor humidity input expires 90 minutes after its last Home Assistant report. Thermostat humidity sensors can report less often when the reading holds steady. The indoor temperature input has a separate 15-minute freshness limit.

Use **Configure → Policy and commissioning** to record confirmed thermostat ownership and peak readiness. Review native schedules, Smart Recovery/eco, finite hold behavior, HomeKit target-before-mode acknowledgement, fan Auto and minimum circulation. Resolve competing thermostat writers through the reviewed deployment configuration. The selector requires ownership verification before it accepts Automatic. A separately authorized command/acknowledgement check is needed for live commissioning. After restart or reconnection, a thermostat found Off with no matching command or parent context requires explicit resume.

During mandatory June–September curtailment, temperature protection is suspended. An explicit release applies only to the selected billing hour. Manual Off requires explicit resume. A Home Assistant outage after the manager turns the thermostat Off can leave it Off until Home Assistant comes back or the user intervenes. Successful Off and fan Auto commands establish intended state; fan or accessory draw requires telemetry to verify.

### Provider contracts

Nicor documents are read to the end of the response within the 15-second request timeout and 4 MiB limit. A failed component keeps its prior rate and repair issue. The 0.1.2 upgrade retries a cache with failed downloads once immediately and then returns to the daily schedule.

For a new installation, use **Configure → Dated Nicor override** to enter the applicable municipal tax, utility fund fraction, and state tax. Enter zero for a component that does not apply. Gas-cost estimates need all three values as well as the downloaded riders. An existing installation keeps its cached rates and tariff overrides. Review the municipal rate when the local tariff changes.

- **PJM Sensor 2.3.1, 2.4.0b1, 2.4.0 and 2.4.1.** Both peak entities publish HA state reports on a five-minute poll and at dispatch boundaries. The source checks for a recent load update before asserting its active flag and can retain older attributes after an error. It exposes no last-success timestamp. HVAC Manager labels HA report freshness separately, expires it after 30 minutes, and requires an active decision attributable to the current billing hour inside the source's activation budget. The provider's predicted and locked times are occurrence times or hour starts. Other providers can use the hour-ending settings. Valid pre-activation forecasts can establish protection while budget remains. Malformed or exhausted activation budgets suspend new active and predicted commitments. Previously latched billing hours stay protected through their recorded end, subject to an explicit release.
- **WeatherFlow.** Select one WeatherFlow entity with hourly forecast support. An explicit issue timestamp is valid for six hours. When absent, the hourly action must have succeeded within 60 minutes and the entity must have reported within 30 minutes. A fresh observation can bridge the current hour if the next hour is usable. Conflicting rows, gaps and failed refreshes suspend predictive planning until the same selected source recovers. A previously configured NWS entity contributes condition and precipitation metadata only. There is no weather failover, source racing or automatic switching. Any future provider alternatives would be selected by capability.
- **HomeKit and ecobee.** Select the HomeKit climate entity for control and the paired ecobee climate entity for stage evidence. Stage reporting and threshold import require a matching registered device or serial number. A missing or ambiguous match leaves stage evidence unavailable while HomeKit control retains its own selection.
- **Ready-by.** The nominal and slower trajectories must both be within 1°F at the deadline and stay there for the next 15 minutes for the dashboard to report success. A forecast that runs out before the check completes leaves readiness unverified. Mandatory peaks remain Off.

Electricity estimates use the configured combined rate, with the same marginal value for imports and displaced exports. Hourly costs retain provisional provenance unless a matching finalized component is available. Gas costs exclude fixed charges and include a qualified state-tax estimate. The dated ledger exposes retained rates, accepted rates, and overrides. Predictive preparation remains gated by usable forecast/model data and equipment evidence.

### Historical accounting and local reconstruction

The history keeps detailed accounting for 35 Chicago dates and compact daily accounting for up to 365 dates including today. Electricity corrections retain their 30-day acceptance window. Compacted days retain energy, cost, reporting coverage, stage amounts, event totals and correction provenance.

The model observation history retains up to 30 days or 9,000 records, with seven daily snapshots. The displayed verified stage summary uses 30 days. Shadow's independent call archive uses 90 days and at most 2,000 calls. The tariff and joint-residual evidence archives use 90 days. Coverage and provenance are retained separately from estimated cost.

The reconstruction ledger uses the same 365 Chicago dates as the observed accounting. Imported source records remain available in the reconstruction Store for audit, including after their dates leave the active view. Observed coverage continues to take precedence throughout the active window.

For an offline reconstruction, prepare a local copy of the history and reconstruction Stores. Run `python -m custom_components.hvac_manager.reconstruction input.json --history history.json --store reconstruction.json` from the repository root with the integration dependencies installed. Inspect the dry-run output before adding `--apply` to atomically replace the local reconstruction Store copy. Reconstructed costs remain separate in storage and are omitted from the dashboard.

The input is a JSON object with `schema: 1`, a source `namespace`, `units` of `{"runtime":"min","electricity":"kWh","gas":"therm","currency":"USD"}`, and ordered `intervals`. Each interval includes a stable `id`, offset-aware `start` and `end`, string `stage` of `"1"`, `"2"` or `"unknown"`, `evidence` of `"timestamped"` or `"estimated"`, and numeric `minutes`, `kwh`, `therms`, `electric` and `gas`. Set `uniform` only when measurement and rates support proportional allocation across a fully covered interval. An intentional revision supplies the prior interval hash in `replaces`. The output records disputed and unallocated coverage and retains a manifest for repeat checks.

## Learning resident returns in Shadow

Return learning starts off. In **Configure → Return learning (Shadow)**, opt in individual residents already configured under Household presence. Check the excluded devices first. Observe collects each person's return independently even when someone else stays home. A fresh work-zone entry following a confirmed home stay can bridge up to 12 hours of silence. Cached startup state cannot start the exception. Household vacancy retains its configured phone age limit.

The estimate uses previous departures on the same Chicago weekday within 90 minutes, expanding to 180 minutes if necessary. Each date gets one vote with a 42-day half-life. The median describes typical arrival. The proposed ready-by time rounds the lower quartile down to 15 minutes, giving late readiness three times the weight of premature readiness. The existing optimizer chooses the recovery start. Sparse, inconsistent or shifting history can prevent a forecast.

After eight qualifying dates, prospective comparisons require at least six separate validation dates, 70% coverage and a 10% reduction in timing loss without more late arrivals or worse simulated comfort. Missing comparable thermal evidence blocks approval. A separate economic check requires settled prices and non-increasing modeled cost. Simulated costs do not establish actual savings. Restart discards open validation snapshots.

In Suggest mode, approve each resident and weekday separately to allow an earlier simulated deadline or fill an empty day. A saved schedule remains intact and explicit Ready by requests take precedence. No learned return can establish vacancy or change Automatic demands.

Observations are stored locally for up to 180 days and 500 closed episodes per resident. Home Assistant administrators can request one provisional Recorder import. Imported rows cannot establish verified returns. Forget removes local learning history for the selected resident. Recorder history and backups have separate retention policies.

## Upgrade and rollback

Before upgrading from v0.1.5, create and download a Home Assistant backup that includes the configuration directory and any media needed for your installation. For a manual backup, stop Home Assistant and save the complete `config/.storage` directory and the existing `config/custom_components/hvac_manager` directory. In particular, keep the config entry, registries and the `hvac_manager.<entry_id>.control`, `.history`, `.rates`, and optional `.heating_backfill` Store files from the same backup. Keep the backup private.

Upgrade the existing entry through HACS or replace the entire integration directory while Home Assistant is stopped. Keep the saved entity selections, options and Stores in place. On startup the new code reads the existing Store format and adds the accounting boundary, detailed and compact accounting, return occurrence and Shadow evidence fields as applicable. Check the integration version, frontend asset, saved selections, mode, freshness and protection status after restart. An upgraded installation retains its configured control mode.

To roll back to v0.1.5, stop Home Assistant. Replace the entire integration directory with `custom_components/hvac_manager/` from the v0.1.5 release. Restore the pre-upgrade backup from the same version, including the original `.storage` content, or use Home Assistant's full backup restore to restore both together. Restore the backup directory as a complete set so Stores created during the upgrade are removed along with the upgraded data. Start Home Assistant, reload the browser, and verify the integration version, entry, existing mode, saved history, and peak status. A full backup restore also reverts other changes made after the backup. Preserve a separate copy of the upgraded data if needed for private diagnostics. The v0.1.5 code should be paired with its pre-upgrade Stores.

## Shadow forecast evidence

The Performance tab compares each frozen forecast with a second prediction that the room stays at its initial temperature. Read the matched count and active share before interpreting the errors. A passive match contains no matched compressor or burner operation. Cooling uses the observed action. Heating requires the paired ecobee stage, so cloud delay can exclude short calls disproportionately.

Each observed UTC quarter with a finite Shadow indoor reading counts once. Missing forecasts appear separately at 30, 60 and 180 minutes. The current quarter can still acquire its first forecast. Offline periods are outside the denominator. A restart marks saved in-flight windows incomplete. The local history keeps model versions by origin, a fingerprint of configuration and 30 Chicago dates. Changed settings start a fresh cohort. The snapshot exposes meteorological seasons in `performance_seasons`.

## Cooling study in Shadow

The [commissioning checklist](COMMISSIONING.md) covers source checks, observation and rollback. The study runs only in Shadow with a cooling target, available equipment evidence and no competing hold or return deadline. It uses confirmed day-ahead retail and raw PJM pairs. A current WeatherFlow observation may cover the remainder of the current hour. Future forecast hours require both issue and receipt timestamps. A WeatherFlow installation exposing only retrieval time will show a suppression reason.

The worker fits a separate response model using source-matched observations from before the residual holdout. It tests the highest-priority upcoming event, favors mandatory protection, and ranks at most three jointly eligible changes against occupied cooling. It draws 20 shared weather, thermal and price paths using four-hour blocks from at least 14 local dates. Each draw uses both nominal and conservative simulation. A candidate needs 18 comfortable draws, equivalent terminal conditions, no higher paired path cost and no timing or protection violations. The score adds one quarter of the difference between the worst-decile mean and the overall mean to the overall mean. The five-second job limit includes queue time. Superseded results cannot restore a withdrawn estimate.

The panel shows the simulation's runtime and cost. Mandatory displacement estimates gross compressor kWh in protected hours against an uncurtailed simulation. This quantity excludes rebound. Both sides of the price-shifting comparison include protection and recovery. No capacity or transmission credit is assigned. The separate recovery check uses matching equipment operation at the actual deadline and 15 minutes later. Revisions cannot rewrite an issued path. That check expires after a day or on restart.

## Offline cooling experiments

Run from the repository root with the Home Assistant test dependencies installed. The example has invented conditions and prices. Neither command connects to Home Assistant.

```sh
python -m custom_components.hvac_manager.cooling_lab report tests/synthetic_summer.json
python -m custom_components.hvac_manager.cooling_lab import-rollups sensor.example_temperature sensor.example_humidity F ../recorder.json > ../hourly.private.json
```

The import reads the result object from Recorder statistics_during_period with hourly start and end in epoch milliseconds and mean values. Specify F or C. Output drops entity IDs and includes UTC boundaries, relative humidity in percent and quality. Unknown availability remains null. Keep both files outside Git. These hourly observations cannot establish compressor runtime or forecast availability.

For a frozen scenario, copy the [synthetic case](tests/synthetic_summer.json) outside Git. Set kind to `as_of` only with verified decision-time evidence. Use explicit timestamp offsets. Supply the elapsed minutes of the current continuous action, effective minimum on and off times in minutes, verified blower allowance, fixed electrical draw in kW and comfort limits. Only set unrestricted true when doors are closed and no holds, readiness requests or manual overrides apply. Use hourly signed supply and delivery in dollars per kWh. The availability time must cover both components. Include weather issue and retrieval times. Each declaration needs declared, protect_from, start and end timestamps and may include released. A future release cannot remove current protection.

The lab tests up to 32 schedules against occupied cooling with six hours of recovery. Each solver reports costs in dollars, recovery kWh, starts, runtime in minutes and rejection reasons. The common choice maximizes the least saving across nominal and conservative paths at both one-minute and five-minute resolution. A schedule must pass both solvers, including timing, humidity, equivalent terminal state and the five-minute cost floor. An unavailable reference suppresses the comparison. These are conditional estimates with fixed power and assumed thermal response. They do not establish household savings, scenario probabilities or permission to control equipment.

## Offline thermal study

Run `python -m custom_components.hvac_manager.thermal_lab ../intervals.private.json` in the same environment. Keep observations outside Git. Supply an object with `cutoffs` (at least two increasing offset-aware Chicago midnights), optional `assumed_kw`, and `intervals` in time order. The first cutoff ends training. Subsequent dates divide independent reporting periods. See [generated examples](tests/test_thermal_lab.py).

Each disjoint 10 to 30 minute interval needs offset-aware start and end times, initial air, final air and outside temperatures in °F (`air`, `final`, `outside`), wind in mph, true `closed` and `continuous` flags and mode idle, small, large, cool or fan. Derive these flags from complete contact and equipment history. Active calls require original `call_start` and `call_end` across all stages. Heating requires continuous `stage_since` and `stage_quality` of Ecobee stage 1 or Ecobee stage 2. Discard mixed and uncertain intervals before importing. The lab excludes the first seven minutes of each verified stage and whole calls straddling a cutoff.

Optional predictors are delayed WeatherFlow irradiance in W/m² (`lag_solar`, `solar_source` set to weatherflow), CO₂ in ppm (`co2`) and PM2.5 in µg/m³ (`pm`). Include the original availability timestamp for each with the suffix `_available`. Use only values available at the interval start. Supply `rh`, `outside_rh`, `final_rh` in percent for moisture analysis. Dedicated compressor readings require `kw` with `power_source` set to compressor_meter. Missing model results are null.

The envelope estimates hourly room response using temperature differences, wind and a slow state with a training-selected time constant. Furnace and compressor offsets are incremental room rates in °F/hour. The lab refits the existing regression on matched intervals. Errors are prediction minus observation, in °F, kW or RH points. Humidity comparisons use the measured endpoint temperature to isolate moisture dynamics. Exposure hours weight endpoint classifications by interval duration. Improvement in two later blocks is a screening result only. No coefficients are installed.

## Validate locally

An orderly Home Assistant shutdown saves the control state, learning, model, observation history, and rates before completion. Completed fits and committed preference changes are saved promptly. The manager schedules a new plan from fresh inputs after restart. An abrupt power loss can lose observations since the last successful checkpoint, normally up to 15 minutes.

The local Linux validation environment covers Core 2026.2.0 and 2026.2.3 on Python 3.13, plus Core 2026.8.2 on Python 3.14. Fetch the public v0.1.5 tag and set `HVAC_MANAGER_LEGACY_REF=v0.1.5` to include the isolated upgrade and rollback test. Run `python -m pytest`, `ruff check .`, `ruff format --check .`, `node --check custom_components/hvac_manager/frontend/hvac-manager.js`, and `node --test tests/test_shadow_frontend.cjs tests/test_return_frontend.cjs tests/test_daily_frontend.cjs`.

Read the [release notes](CHANGELOG.md) for changes and validation scope.

### Door exchange and Shadow performance

Open **HVAC → Performance**. Strict scores continue across the upgrade. Practical and replay scores begin with new forecasts. Quarter-hour windows overlap, so they are not independent trials.

- **Strict** requires verified equipment timing within one minute in total and continuously closed contacts.
- **Practical** compares the original prediction with the measured endpoint. At 30, 60 and 180 minutes it allows 3, 5 and 10 minutes of different equipment operation. Heating input must agree within 10% of planned BTU or one minute of Stage 1 input, whichever is larger.
- **Thermal replay** freezes the initial model and runs it against observed weather and equipment. Subsequent room temperatures never reset the simulation. The main score uses the existing model. A separate paired comparison measures the effect of door corrections on exactly the same windows. Replay cannot establish forecast accuracy or realized savings.

The new tracks can estimate the start of a continuous heating call if local heating begins before ecobee responds and Stage 1 confirms within five minutes. A Stage 2 confirmation cannot qualify. Missing contacts, sampling gaps over 120 seconds and endpoints more than 60 seconds late are excluded. The limits are 30 seconds continuously open and 60, 90 or 180 cumulative contact-seconds by horizon. Modeled disturbances of 0.50°F or more are excluded. Counts show one primary reason per exclusion.

Under **Options → Policy**, set effective opening width and height in inches and estimated furnace efficiency. Both contacts share the defaults of 12 × 80 inches and 95%. Different settings separate scoring histories. The buoyancy estimate uses one-way flow with a discharge coefficient of 0.65, air density of 1.2 kg/m³ and a neutral plane at mid-height. Wind and unmonitored doors remain unknown. The daily totals count each observed contact-second once. Latent exchange uses available humidity ratios at standard pressure and stays separate from sensible heat. The experimental replay converts sensible BTU to °F using rated Stage 1 input times efficiency divided by fitted Stage 1 gain per hour. No door correction feeds control, billing or model training.
