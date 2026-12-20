# HVAC Manager 0.5.0b1 • Shadow commissioning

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
