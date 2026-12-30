# Release notes

## v0.5.0b7 (prerelease)

- Learn switching gaps, observed run lengths and fan dissipation in Shadow.
- Compare delayed and continuous heat delivery and a separate passive loss fit on later observations.
- Show cumulative replay errors by heating phase on Performance.

## v0.5.0b6 (prerelease)

- Estimate sensible and latent heat exchange from door contacts in Shadow.
- Preserve strict scores and add practical forecast validation, thermal replay and exclusion counts.
- Compare door corrections on paired observations. No changes to automatic control or training.

## v0.5.0b5 (prerelease)

- Support a primary tracker per resident and keep clear occupancy reports valid between changes. Vacancy confirmation still requires 15 uninterrupted minutes.
- Restore measured outdoor temperature and humidity on the Conditions chart.
- Recognize the PJM Sensor 2.4.0 and 2.4.1 peak contracts and validate report age, timestamps and activation budgets.
- Preserve 30 days of Shadow scores by equipment and sensor configuration. Interrupted windows count as gaps. Exact legacy configurations migrate on load.
- Label provisional retail prices, hourly rollover and the late Chicago 11 PM quote. Withhold affected forecasts on unexpected price gaps.
- For the optional retail template, follow the README to preserve missing supply as null.

## v0.5.0b2 (prerelease)

- Added independent Shadow diagnostics for rare Stage 2 calls, learned price previews and daily economic replay. The final reported running average in minutes 55–59 estimates each hourly outcome.
- Added resident-specific work-zone time limits and preserved qualifying departures after short outings.
- Updated the daily dashboard and stabilized scrolling on mobile while live readings change.
- Expanded PJM Sensor setup and coverage guidance. See COMMISSIONING.md for evidence requirements.

- Added prospective Shadow temperature scoring, separate active and passive counts, missing-origin coverage and deadline checks.
- Added offline thermal studies and signed-price cooling replay with compressor timing, moisture and six-hour recovery checks.
- Added a Shadow cooling comparison using confirmed PJM supply and combined retail prices, verified weather timestamps, separate training and evaluation windows and correlated scenario draws. Insufficient evidence suppresses recommendations. Automatic demands are unchanged.

## v0.4.0

- Added a Chicago daily timeline, separate weather and humidity comparisons, and an idle heat-loss chart. Last known indoor readings stay visible with timestamps and age. Existing control freshness checks still apply.

## v0.3.1

- Added an opt-in ecobee Temperature OR runtime trigger. Projections preserve observed opening stages, split energy costs at the runtime threshold and label capacity-based estimates when a fitted large-call response is missing.

## v0.3.0

- Added optional guarded presence. Indoor occupancy, motion or a guest override cancels simulated vacancy even when the selected phones are away.
- Added local, opt-in return learning for each resident. Observe collects individual arrivals. Suggest supports weekday approvals for earlier Shadow recovery deadlines. Learning starts off and leaves Automatic demands unchanged.
- Added work-zone support for quiet stays of up to 12 hours, a private Recorder preview, and administrator controls to pause or forget observations.
- Added paired timing and thermal comparisons. Estimates depend on local history and do not establish measured savings.
- Includes the scheduled recovery, pricing and equipment accounting improvements from the v0.2.0 private trial. See the [upgrade and rollback instructions](README.md#upgrade-and-rollback) before upgrading from v0.1.5.

## v0.2.0 (private trial)

- Added opt-in scheduled recovery in Shadow, with resident or household return times and bounded occupied and away targets. Fresh vacancy, explicit Ready by, arrival cancellation, protected intervals and unavailable forecasts constrain every recommendation.
- Added a common-horizon comparison that accounts for recovery energy and tests nominal and conservative readiness, thermal equivalence and equipment timing before showing estimated savings.
- Separated HomeKit control and paired ecobee equipment evidence. Added provider identity and freshness diagnostics for the selected WeatherFlow and PJM Sensor inputs. Independent retail electricity and marginal gas pricing remain separate from peak mandates.
- Improved runtime accounting across startup, shutdown and restart. Energy remains visible when rates are incomplete. Signed electricity corrections preserve energy and tariff provenance. Detailed history compacts after 35 Chicago dates and retains up to 365 dates. The offline reconstruction view keeps inferred and imported intervals separate from observed accounting.
- Added experimental stage calibration, learned tariffs, and block-sampled scenario risk in Shadow. Their independent evidence and validation gates explain inactive states. Automatic retains the existing control and supervisor path.
- Used a local Linux validation matrix for Core 2026.2.0, 2026.2.3 and 2026.8.2. See the [upgrade and rollback instructions](README.md#upgrade-and-rollback) before upgrading from v0.1.5.

Synthetic replays and isolated service tests validate the comparison, rollback and command boundaries. Household savings, calibration gains and empirical reliability depend on local data and remain unmeasured.
