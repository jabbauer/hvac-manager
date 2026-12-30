# HVAC Manager 0.5.0b7 • Shadow commissioning

### Retrospective check

One home, Nov 24–Dec 9, 2026 UTC for fitting and Dec 10–17 UTC for evaluation. Reconstructed 70°F forecasts hold outdoor temperature at its initial value. Replay uses observed conditions and actions. Assumptions include 52,000 and 80,000 BTU/h inputs, 95% efficiency and 12 × 80 inch openings. Historical reports used maximum ages of 15 minutes for room temperature and equipment action, 30 for outdoor temperature and 10 for stage. Prior live plans were unavailable.

| Minutes | Strict | Practical | Replay | Replay MAE °F | Unchanged °F | Door pairs | Base → adjusted MAE °F |
|---|---:|---:|---:|---:|---:|---:|---:|
| 30 | 11 | 29 | 384 | 0.351 | 0.457 | 62 | 0.4728 → 0.4736 |
| 60 | 2 | 5 | 249 | 0.402 | 0.397 | 65 | 0.5407 → 0.5415 |
| 180 | 0 | 0 | 70 | 0.476 | 0.288 | 36 | 0.6566 → 0.6577 |

All 70 three-hour replays included estimated startup. Door correction did not improve paired MAE. Longer replays did not outperform unchanged temperature. Keep the correction diagnostic and investigate the negative bias. Summer latent exchange was checked synthetically only.

This local candidate adds measurement and simulation only. A passing lab run does not authorize installation, publication or thermostat control.

## Before any installation

- [ ] Confirm database maintenance has finished before considering a Home Assistant restart. Obtain separate deployment approval and schedule an idle window.
- [ ] Verify the archive matches the reported commit. Back up the complete Home Assistant configuration, including hidden storage and the current integration directory. Retain the exact working frontend resource URL.
- [ ] Confirm Shadow mode, the selected HomeKit thermostat and temperature sensor, paired ecobee, WeatherFlow, PJM Sensor and combined retail inputs. Keep return learning opt-in. No alternate provider activates on loss of a selected source.
- [ ] Check effective compressor minimum on and off times, blower clearance, measured or rated compressor kW and occupied cooling target. Leave unknown inputs unavailable. Do not invent issue timestamps or substitute raw supply for retail prices.

## After a separately approved installation

- [ ] Confirm the loaded version, refresh the frontend resource and verify the mode remains Shadow. Check for zero climate writes. Compare existing demand, dashboard alerts and thermostat controls with the pre-install snapshot.
- [ ] Inspect Performance after 30, 60 and 180 minutes. Compare active and passive counts separately. Check incomplete and unverified windows, forecast coverage, and the matched deadline and 15-minute follow-up when a natural recovery occurs.
- [ ] Verify PJM raw and combined hours align. Optimized polling affects a narrow warning deadline only. Missing delivery, unverified provider data or lost weather timestamps must suppress affected estimates.
- [ ] On a cooling day, confirm the comparison includes six hours after the event. Verify at least 18 of 20 successful draws and zero protection violations. Compare energy displaced during mandatory hours separately from estimated retail savings. No capacity credit is assumed.
- [ ] Track actual summer runtime, dedicated power, paired indoor/outdoor RH, weather issues and price availability before considering any control change. Winter results cannot validate cooling.

## Rollback

If controls change, service calls appear or protection regresses, suspend commissioning. Under separate maintenance authorization, stop Core, restore the exact prior component directory and matching pre-install storage together, then start Core. A complete backup restore also reverts unrelated changes. Verify the prior version, dashboard resource, Shadow state, history and peak latches before resuming observation.

## High-fire recovery study (simulation proposal only)

Use total incremental energy cost over a common horizon. At every rate boundary and stage transition accumulate

    cost = sum(gas_usd_per_therm * gas_input_btuh[stage] * hours / 100000
             + electricity_usd_per_kwh * electric_kw[stage] * hours)

Include blower-only intervals and residual heat after shutdown. Use input ratings for gas and measured net temperature response for comfort. A comparison requires matching start states, usable signed prices, a common readiness deadline, equal terminal air and building mass within the comparison tolerance, and no added violations. Missing rates or unknown staging with material economic impact must suppress savings.

Compare occupied reference, normal direct recovery, gradual recovery and a simulated high-fire request. For the last candidate, compute one temporary setpoint at the start from the current local indoor reading plus 5°F, rounded to thermostat resolution. Never ratchet it up. Reject it when it exceeds comfort or equipment limits, the staging rules are unknown or the differential fails to clear the configured threshold. Stage transitions remain thermostat decisions. Compare the expected path with a delayed or absent transition. Track actual stage separately from commanded target.

Keep the intended comfort target independent of the temporary request. Restore the intended target when the predicted peak including sensor lag and residual heat reaches that target, or earlier if the measured temperature reaches it. Model cancellation on a hold, manual override, presence change, door, stale measurement, loss of control or peak protection. Reject any strategy relying on a successful second command for safety. A future implementation would need thermostat-local expiry, restart reconciliation, ownership checks and verified rollback. This integration issues no temporary high-fire request.
