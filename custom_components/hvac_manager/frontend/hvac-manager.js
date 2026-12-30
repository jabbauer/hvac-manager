const chicago = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/Chicago", month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
});
const labelTime = (value) => value ? chicago.format(new Date(value)) : "Unavailable";
const fixed = (value, places = 1) => value == null ? "Unavailable" : Number(value).toFixed(places);
const shadowStatuses = {
  occupied: "Home or guest detected", pending_vacancy: "Confirming vacancy",
  unknown_return: "Return time unavailable", missed_return: "Missed return · occupied comfort",
  unavailable: "Required data unavailable", constrained: "Blocked by an existing constraint",
  pending_search: "Evaluating recovery schedules", frozen: "Evidence uncertain · last proposal held",
  partial_search: "Partial search", evaluated: "Comparison complete",
};
const readable = value => value?.replaceAll("_", " ");

function shadowRecoveryRows(shadow) {
  const result = shadow.result;
  const comparison = result?.comparison;
  const selected = comparison?.candidates?.find(row => row.name === comparison.chosen);
  const reference = comparison?.candidates?.find(row => row.name === "reference");
  const schedule = result?.selected;
  const deadline = shadow.deadline;
  const verified = (value) => value ? "Verified in simulation" : "Outside tolerance or unverified";
  const pair = (rows, format) => rows?.map(format).join(" / ") ?? "Unavailable";
  const temperature = value => value == null ? "Unavailable" : `${fixed(value)} °F`;
  const rows = [
    ["Status", comparison?.disposition === "staging_unverified" ? "Staging sensitivity unresolved" :
      shadow.status === "frozen" && !result ? "Evidence uncertain · proposal unavailable" :
      shadowStatuses[shadow.status] ?? readable(shadow.status)],
    ["Occupancy evidence", [shadow.presence?.quality, shadow.presence?.reason].filter(Boolean).join(" · ")],
    ["Effective deadline", deadline ? `${labelTime(deadline.time)} · ${deadline.source}` : "Unavailable"],
    ...(deadline?.adjustment ? [["Clock adjustment", deadline.adjustment]] : []),
    ...(shadow.earlier_arrivals?.length ? [["Earlier scheduled arrivals", shadow.earlier_arrivals.map(row => labelTime(row.time)).join(", ")]] : []),
    ["Occupied / away targets", pair([shadow.occupied_target, shadow.away_target], temperature)],
    ...(shadow.constraints?.length ? [["Constraints", shadow.constraints.map(readable).join(", ")]] : []),
    ["Input provenance", [shadow.provenance?.weather?.provenance, shadow.provenance?.weather?.reason,
      shadow.provenance?.stage_source?.reason, shadow.provenance?.retail, shadow.provenance?.gas].filter(Boolean).join(" · ") || "Unavailable"],
  ];
  if (!comparison) {
    if (shadow.suppression_reason) rows.push(["Estimated savings", shadow.suppression_reason]);
    return rows;
  }
  if (comparison.disposition === "staging_unverified") return rows.concat([
    ["Recovery decision", "Occupied reference retained"],
    ["Proposal and savings", shadow.suppression_reason || "Staging sensitivity is unresolved."],
  ]);
  return rows.concat([
    ["Proposed strategy", schedule ? `${schedule.strategy} · ${temperature(schedule.setback)} setback` : "Occupied baseline"],
    ["Proposed recovery start", schedule ? labelTime(schedule.start) : "Occupied baseline"],
    ["Nominal / conservative arrival", pair(selected?.arrival_temperatures, temperature)],
    ["Nominal / conservative ETA", pair(selected?.eta, labelTime)],
    ["Deadline plus 15 minutes · nominal / conservative", pair(selected ?
      [selected.nominal_ready, selected.conservative_ready] : null, verified)],
    ["Terminal air / mass difference", pair(selected ? [selected.terminal_air, selected.terminal_slow] : null, temperature)],
    ["Conservative terminal air / mass difference", pair(selected ?
      [selected.conservative_terminal_air, selected.conservative_terminal_slow] : null, temperature)],
    ["Common comparison through", labelTime(comparison.horizon)],
    ["Predicted stage runtime", Object.entries(selected?.stage_minutes ?? {}).map(
      ([stage, value]) => `${stage} · ${fixed(value, 0)} min`).join(", ") || "Unavailable"],
    ...(selected?.stage_cost_range ? [["Cost range during unverified stages", pair(selected.stage_cost_range, money)]] : []),
    ["Electricity / gas", pair(selected?.energy ?
      [selected.energy.electric_cost, selected.energy.gas_cost] : null, money)],
    ["Reference / proposed estimated expenditure", pair([reference?.cost, selected?.cost], money)],
    ["Estimated savings", shadow.economic_valid !== false && selected?.savings != null && schedule ? money(selected.savings) :
      shadow.suppression_reason || selected?.reasons?.map(readable).join(", ") || (schedule ? "Comparison unavailable" :
        comparison.partial ? "No savings verified in the evaluated schedules" : "No lower-cost comparable schedule")],
    ["Search", `${comparison.evaluated ?? 0} / ${comparison.eligible ?? 0} schedules evaluated · ${comparison.partial ? "partial" : "complete"}`],
  ]);
}

function experimentRows({calibration, prices, staging, risk}) {
  const status = row => [row?.status, row?.reason].filter(Boolean).map(readable).join(" · ") || "Unavailable";
  const rows = [
    ["Stage calibration", [status(calibration), calibration?.approach].filter(Boolean).join(" · ")],
    ["Recorded heating calls", calibration?.recorded_calls ?? 0],
    ["Independent training calls · Stage 1 / Stage 2", [1, 2].map(stage => calibration?.training_calls?.[stage] ?? "—").join(" / ")],
    ["Learned prices", status(prices)],
    ["Price evidence", `${prices?.hours ?? 0} hourly records · ${prices?.held_out_days ?? 0} held-out days · ${prices?.replayed_days ?? 0} simulated days`],
    ["Scenario risk", status(risk)],
    ["Last independent validation", calibration?.checked ? new Date(calibration.checked * 1000).toLocaleString() : "Pending"],
    ["Hourly average outcomes", `${prices?.close_hours ?? "—"} labeled hours · ${prices?.episodes ?? "—"} saved replay days`],
    ["Forecast trial", readable(prices?.forecast_status ?? "pending")],
    ...(prices?.preview_mae ? [["Trial MAE · decay / learned", ["decay","learned"].map(k=>fixed(prices.preview_mae[k]*100,2)).join(" / ")+" ¢/kWh"]] : []),
  ];
  if (calibration?.verified_calls) rows.splice(2, 0, ["Verified recorded calls · Stage 1 / Stage 2",
    [1, 2].map(stage => calibration.verified_calls[stage] ?? 0).join(" / ")]);
  if (prices?.preview_curve?.length) rows.push(["Trial forecast · observation only", prices.preview_curve.map(x=>"+"+x.hours+"h "+fixed(x.price*100,2)+" ¢/kWh").join(" · ")]);
  const cold = calibration?.cold_stage_2;
  if (cold) rows.push(["Cold-weather Stage 2", [fixed(cold.gap,1)+" °F gap", cold.training+" training", (cold.holdout ?? "—")+" holdout", readable(cold.reason ?? "pending")].join(" · ")]);
  if (calibration?.rare_stage_2) rows.push(["Stage 2", "Limited evidence · Shadow only"]);
  if (calibration?.applicability) rows.push(["Applicable indoor–outdoor gap", `${calibration.applicability.map(gap => fixed(gap)).join(" to ")} °F`]);
  for (const [stage, state] of Object.entries(calibration?.stage_status ?? {})) {
    const calls = calibration.holdout_stage_calls?.[stage];
    rows.push([`Stage ${stage} eligibility`, [readable(state), calls != null ? `${calls} eligible holdout calls` : null].filter(Boolean).join(" · ")]);
  }
  for (const [approach, cohorts] of Object.entries(calibration?.validation ?? {})) {
    for (const stage of [1, 2]) {
      const score = cohorts[stage];
      if (score) rows.push([`${readable(approach)} · Stage ${stage}`,
        `${score.calls} calls · MAE ${fixed(score.mae, 2)} °F · bias ${fixed(score.bias, 2)} °F · ${fixed(score.coverage * 100, 0)}% conservative coverage · ${score.deadline_misses} deadline misses`]);
    }
  }
  if (prices?.mae) {
    const methods = ["decay", "day_ahead", "learned"];
    rows.push(["Forecast MAE · decay / day-ahead / learned", methods.map(method => `${fixed(prices.mae[method] * 100, 2)} ¢/kWh`).join(" / ")]);
    if (prices.realized_cost) rows.push(["Replayed cost · decay / day-ahead / learned",
      methods.map(method => money(prices.realized_cost[method])).join(" / ")]);
  }
  if (staging?.status !== "inactive" && staging) {
    rows.push(["Staging sensitivity", status(staging)]);
    for (const trial of staging.outcomes ?? []) {
      if (!trial.rule) continue;
      const choice = trial.chosen === "reference" ? "Occupied reference" : trial.chosen;
      rows.push([`${readable(trial.rule)} · reverse ${trial.reverse ?? "unverified"}`,
        [trial.partial ? "Incomplete" : choice, trial.readiness_changed ? "Deadline readiness changed" : null].filter(Boolean).join(" · ")]);
    }
  }
  if (risk?.requested) rows.push(["Scenario support", `${risk.completed} / ${risk.requested} common scenarios · ${risk.blocks} aligned residual blocks`]);
  if (risk?.holdout_start != null) rows.push(["Scenario holdout begins", `${labelTime(ms(risk.holdout_start))} Chicago`]);
  for (const [name, score] of Object.entries(risk?.candidates ?? {})) {
    const candidate = name === "reference" ? "Occupied reference" : name;
    const success = score.successes != null ? ` (${score.successes} / ${risk.completed})` : "";
    rows.push([`${name === risk.selected ? "Selected · " : ""}${candidate}`, `Nominal ${money(score.nominal_cost)} · mean ${money(score.mean_cost)} · worst decile ${money(score.worst_decile_cost)} · downside ${money(score.downside)} · risk score ${money(score.risk_score)} · ${fixed(score.success * 100, 0)}% success${success}`]);
    if (score.success_95) rows.push([`${candidate} · 95% success interval`, score.success_95.map(value => `${fixed(value * 100, 0)}%`).join(" to ")]);
  }
  return rows;
}

const money = (value) => value == null ? "Unavailable" : new Intl.NumberFormat("en-US", {
  style: "currency", currency: "USD",
}).format(value);
const escape = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
}[c]));
const ms = (value) => typeof value === "number" ? value * 1000 : Date.parse(value);
const list = (entries) => entries.map(([key, value]) =>
  `<dt>${escape(key)}</dt><dd>${escape(value)}</dd>`).join("");
const series = (rows, time, value) => rows.map((row) => [ms(row[time]), row[value]]);

const returnModes = {off: "Off", observe: "Observe", suggest: "Suggest"};
const weekdays = {mon: "Monday", tue: "Tuesday", wed: "Wednesday", thu: "Thursday",
  fri: "Friday", sat: "Saturday", sun: "Sunday"};
const returnReasons = {
  awaiting_fresh_report: "Waiting for a fresh phone report",
  fresh_home: "Fresh home report",
  fresh_away: "Fresh away report",
  unchanged_at_work: "Unchanged at work",
  tracker_report_stale: "Phone report exceeds the configured age limit",
  work_exception_expired: "Work observation exceeded 12 hours",
  resident_unavailable: "Resident presence is unavailable",
  shared_tracker: "Shared phone cannot be attributed to this resident",
  insufficient_dates: "Fewer than eight qualifying return dates",
  low_effective_sample: "Evidence is concentrated in a few dates",
  insufficient_recent_dates: "Fewer than two qualifying dates in the past 35 days",
  unresolved_coverage: "Unresolved observations could skew the estimate",
  long_absence_weight: "Too many similar absences extended past 36 hours",
  wide_window: "The return window exceeds 150 minutes",
  schedule_shift: "The most recent returns changed by more than an hour",
  deadline_elapsed: "The proposed ready-by time already passed",
  horizon_elapsed: "The absence exceeded the 36-hour planner window",
  insufficient_baseline: "No paired baseline outcomes",
  insufficient_returns: "Fewer than six prospective returns",
  low_coverage: "Fewer than 70% of prospective returns had a forecast",
  insufficient_gain: "Prospective loss improved by less than 10%",
  thermal_evidence_missing: "Paired thermal evidence is incomplete",
  arrival_discomfort: "The learned policy increased simulated discomfort",
};
const returnReason = (value) => returnReasons[value] ?? readable(value);

function returnLearningHtml(status, message, busy, openResidents) {
  if (!status && !message) return "";
  if (!status) return `<p role="status">${escape(message)}</p>`;
  const button = (action, label, fields = {}, disabled = false) =>
    `<button type="button" data-action="return_learning" data-command="${action}" ${Object.entries(fields)
      .map(([key, value]) => `data-${key}="${escape(value)}"`).join(" ")}${busy || disabled ? " disabled" : ""}>${escape(label)}</button>`;
  const residentHtml = (row) => {
    const forecast = row.forecast;
    const day = weekdays[row.weekday];
    const accuracy = row.validation?.[row.weekday];
    const schedule = Object.entries(row.schedule ?? {}).map(([weekday, time]) => {
      const fields = {resident: row.resident, weekday};
      const approval = row.approvals?.includes(weekday) ?
        button("ignore", `Ignore ${weekdays[weekday]}`, fields) :
        status.mode === "suggest" && row.validation?.[weekday]?.eligible ?
          button("approve", `Approve ${weekdays[weekday]} in Shadow`, fields) : "";
      return `<tr><td>${weekdays[weekday]}</td><td>${time ? escape(time.slice(0, 5)) : "No saved time"}</td>
        <td>${approval}</td></tr>`;
    });
    const rows = [
      ["Evidence", returnReason(row.evidence)],
      ["Observed / provisional / rejected / eligible", [row.observed, row.provisional, row.rejected, row.eligible].join(" / ")],
      ["Last observation", labelTime(row.last_observation)],
      ...(forecast?.q50 ? [
        ["Typical return", labelTime(forecast.q50)],
        ["Empirical Q10–Q90 window", `${labelTime(forecast.q10)} – ${labelTime(forecast.q90)}`],
      ] : []),
      ...(row.rejected ? [["Interrupted observations", Object.entries(row.rejected_reasons ?? {})
        .map(([reason, count]) => `${returnReason(reason)} (${count})`).join(" · ")]] : []),
      ...(day ? [[`Saved schedule · ${day}`, row.fixed_deadline ? labelTime(row.fixed_deadline) : "No saved time"]] : []),
      ["Proposed ready by", forecast?.deadline ? labelTime(forecast.deadline) :
        forecast?.reason ? returnReason(forecast.reason) : "Awaiting a confirmed absence"],
      ...(forecast ? [
        ["Forecast evidence", `${forecast.dates} dates · ±${forecast.cohort_minutes ?? 0} min departure cohort · ${forecast.unresolved_dates} unresolved`],
        ...(forecast.dst_adjustments?.length ? [["Clock adjustment", forecast.dst_adjustments.join(" · ")]] : []),
      ] : []),
      ...(accuracy ? [
        ["Prospective coverage", `${accuracy.samples} returns · ${fixed(accuracy.coverage * 100, 0)}% with a forecast`],
        ...(accuracy.loss == null ? [] : [["Mean timing loss · learned / baseline",
          `${fixed(accuracy.loss)} / ${fixed(accuracy.baseline_loss)}`]]),
        ...(accuracy.mae == null ? [] : [["Mean absolute timing error · learned / baseline",
          `${fixed(accuracy.mae)} / ${fixed(accuracy.baseline_mae)} min`]]),
        ["Shadow validation", accuracy.eligible ? "Eligible for approval" : returnReason(accuracy.reason)],
      ] : []),
    ];
    return `<div class="return-resident"><h3>${escape(row.name ?? "Stored resident")}</h3><dl>${list(rows)}</dl>
      ${schedule.length ? `<details data-resident="${escape(row.resident)}"${openResidents.has(row.resident) ? " open" : ""}>
        <summary>Weekly schedule and approvals</summary><div class="scroll"><table>
        <thead><tr><th>Day</th><th>Saved time (Chicago)</th><th>Approval</th></tr></thead>
        <tbody>${schedule.join("")}</tbody></table></div></details>` : ""}
      ${button("forget", "Forget resident history", {resident: row.resident})}</div>`;
  };
  return `<section><h2>Return learning</h2>
    <p>${escape(returnModes[status.mode])} · ${status.enabled ? "Collecting local observations" : "Collection paused"}</p>
    <p class="muted">${status.can_observe ? "Approved times can advance a saved deadline or fill a blank day in Shadow."
      : "Choose residents in the integration’s Return learning options to start observation."}</p>
    ${button("mode", "Observe", {mode: "observe"}, !status.can_observe || status.mode === "observe")}
    ${button("mode", "Suggest", {mode: "suggest"}, !status.can_observe || status.mode === "suggest")}
    ${button("pause", "Pause", {}, status.mode === "off")}
    ${button("replay", "Preview Recorder history", {}, !status.enabled || status.replayed)}
    ${status.residents.length ? button("reset", "Reset all return history") : ""}
    ${status.residents.map(residentHtml).join("")}
    <p role="status">${escape(message)}</p></section>`;
}


const HOUR = 3600000;
const localHour = new Intl.DateTimeFormat("en-US", {timeZone:"America/Chicago", hourCycle:"h23", hour:"2-digit"});
const clockHour = new Intl.DateTimeFormat("en-US", {timeZone:"America/Chicago", hour:"numeric", timeZoneName:"short"});
const numeric = Number.isFinite;
function dayBounds(now) {
  let start = Math.floor(now/HOUR)*HOUR;
  while (+localHour.format(start)) start -= HOUR;
  let end = start + 23*HOUR;
  while (+localHour.format(end)) end += HOUR;
  return [start,end];
}


function indoorReading(data,key) {
  const air = key === "air", name = air ? "indoor" : "humidity";
  const {actual,dashboard,history} = data;
  const quality = actual.quality?.[name];
  const old = history?.findLast(r => numeric(r[key]));
  const [stamp,value] = dashboard?.last?.[key] ?? [old?.time,old?.[key]];
  const v = actual[name] ?? value;
  if (!numeric(v)) return {value:"Unavailable", report:"No reading"};
  const age = Math.max(0,Math.floor((ms(actual.now)-ms(stamp))/60000));
  const when = numeric(age) ? `${labelTime(ms(stamp))} (${age} min ago)` : "Report time unknown";
  const stale = actual[name]==null || (quality && quality !== "fresh");
  return {
    value:`${fixed(v)} ${air ? "°F" : "% RH"}`,
    report:when + (stale ? ` · last known, ${quality==="fresh" ? "invalid" : quality || "missing"}` : ""),
    stale:!!stale
  };
}

function lastReading(data,key) {
  const reading = indoorReading(data,key);
  return `${reading.value} · ${reading.report}`;
}

function projectionLabel(day) {
  if (!day.ahead.length) return "unavailable";
  let end = day.at;
  for (const [a,b] of day.ahead.map(day.span)) {
    if (Math.abs(a-end)>1e-6 || b<=a) return "partial";
    end=b;
  }
  return end===day.n ? "to midnight" : `to ${chicago.format(new Date(day.start+end*HOUR)).split(", ").pop()}`;
}

function dailyData(data) {
  const {dashboard = {},actual,history,forecast,totals,plan} = data;
  const now = ms(actual.now), [start,end] = dayBounds(now);
  const hour = t => (ms(t)-start)/HOUR;
  const at = hour(actual.now), n = (end-start)/HOUR;
  const length = (a,b) => Math.max(0,Math.min(b,n)-Math.max(a,0));
  const steps = (ms(plan?.valid_until) > now ? plan.steps : []) ?? [];
  const ahead = steps.filter(r => hour(r.end)>at && hour(r.start)<n);
  const span = (r) => [Math.max(at,hour(r.start)),Math.min(n,hour(r.end))];
  const blocks = (rows,key,scale=1) => rows.flatMap(r => {
    const [a,b] = span(r), v = key(r);
    return b>a && numeric(v) ? [[a,v*scale],[b,v*scale],null] : [];
  });
  const segments = key => {
    const series = dashboard.series?.[key] ?? [];
    return series.flatMap(([stamp,v],i) => {
      const a = Math.max(0,hour(stamp)), b = Math.min(at,i+1<series.length ? hour(series[i+1][0]) : at);
      return v!=null && b>a ? [[a,b,v]] : [];
    });
  };
  const observed = key => {
    if (dashboard.series?.[key]?.length)
      return segments(key).flatMap(([a,b,v]) => [[a,v],[b,v],null]);
    return history.flatMap((r,i) => [
      ...(i && r.time-history[i-1].time > 480 ? [null] : []),
      numeric(r[key]) ? [hour(r.time),r[key]] : null]);
  };
  const actions = segments("action");
  const predicted = ahead.flatMap(r => {
    const [a,b] = span(r), tail = Math.min(b,hour(r.start)+(r.fan_tail_minutes || 0)/60);
    const action = r.action ?? (r.runtime ? (r.demand.mode==="cool" ? "cooling" : "heating") : "idle");
    return tail>a ? [[a,tail,"fan"],[tail,b,action]] : [[a,b,action]];
  });
  const quotes = new Map((dashboard.quotes ?? []).map(([t,v]) => [hour(t),v]));
  for (const r of forecast) if (numeric(r.da)) quotes.set(hour(r.start),r.da);
  const rates = Object.entries(totals.electricity_hours ?? {}).flatMap(([t,r]) =>
    numeric(r.rate) && hour(t)>=0 && hour(t)<at ? [[hour(t),Math.min(hour(t)+1,at),100*r.rate,r.source]] : []);
  const costs = ahead.map(r => {
    const [a,b] = span(r);
    return numeric(r.cost) ? r.cost * length(a,b)/(hour(r.end)-hour(r.start)) : null;
  });
  const total = costs.length && costs.every(numeric) ? costs.reduce((a,b)=>a+b,0) : null;
  const wind = {"mph":1,"mi/h":1,"km/h":1/1.609344,"m/s":2.23693629,"kn":1.15077945,"kt":1.15077945}[dashboard.wind_unit];
  const forecastRows = forecast.filter(r=>hour(r.start)>=at && hour(r.start)<n);
  return {at,n,start,actions,predicted,observed,rates,quotes,total,ahead,span,hour,
    expected:blocks(forecast,r=>r.price,100),
    dayAhead:Array.from(quotes,([x,v])=>[x+0.5,100*v]),
    target:blocks(ahead,r=>r.demand.target),
    projected:key=>ahead.map(r=>numeric(r[key]) ? [hour(r.end),r[key]] : null),
    weather:key=>blocks(forecastRows,r=>numeric(r[key]) ? r[key]*(key==="wind" ? wind : 1) : null)};
}

const dayStyle = `
main {
  --ink:light-dark(#16334a,#eef6ff); --muted:light-dark(#526a7e,#bbccdd);
  --paper:light-dark(#fff,#1b2530); --page:light-dark(#eff4f8,#121b24);
  --line:light-dark(#dae4ec,#354654); --tint:light-dark(#eef6fc,#20384e);
  --blue:light-dark(#006dc7,#71bdff); --green:light-dark(#008477,#58d8bf);
  --purple:light-dark(#7942c8,#c1a2ff); --heat:light-dark(#bd580d,#ffaf62);
  --gray:light-dark(#55728e,#a2b8ca);
  color:var(--ink); background:var(--page); font:14px/1.42 "Segoe UI",Arial,sans-serif;
  font-variant-numeric:tabular-nums; padding:0 0 15px; border-radius:14px;
  container-type:inline-size; overflow:clip; overflow-wrap:anywhere;
}
main * {box-sizing:border-box}
main h1,main h2 {font:600 17px/1.32 "Segoe UI",Arial,sans-serif}
main h3 {font-size:14px}
main section,main form,main .banner,main>details {
  border:1px solid var(--line); border-radius:15px; background:var(--paper); padding:18px; margin:0;
}
main>details,#charts section,main .banner {margin:11px 15px 0}
main>details {padding:0}
main>details>summary {padding:15px 18px;cursor:pointer;font-weight:600;color:var(--ink)}
main>details>summary::marker {color:var(--blue)}
main>details>div {padding:0 12px 12px}
main>details section,main>details form {border-radius:10px;padding:12px;margin:0 0 10px}
main>details .grid {gap:0 10px}
main>details:not(#plot-options):has(>div:empty),#return-options:not(:has(section)),main .message:empty {display:none}
main .message {margin:10px 15px}
main .banner {border-left:5px solid var(--heat)}
main .fault {border-color:var(--error-color,#ce3232)}
main dt,main .muted {color:var(--muted)}
main dd {margin:0}
main td,main th {border-color:var(--line)}
main button,main input,main select {
  color:var(--ink);background:var(--paper);border:1px solid var(--line);border-radius:7px;
}
main button {color:var(--blue);font-weight:500}
main :focus-visible {outline:2px solid var(--blue);outline-offset:2px}
main button:hover,main summary:hover {color:var(--blue);background:var(--tint)}
#charts header {background:var(--paper);border-bottom:1px solid var(--line);padding:15px 20px 0}
#charts .top,#charts .title,#charts nav,#charts .strip,#charts .readout,#charts .key,#charts .heading {
  display:flex;align-items:center;flex-wrap:wrap;gap:6px 16px;
}
#charts .top,#charts .heading,#charts .readout {justify-content:space-between}
#charts .title {gap:8px}
#charts h1,#charts h2 {margin:0}
#charts .logo {width:21px;height:21px;color:var(--blue)}
#charts .badge {padding:4px 9px;font:600 12px/1.4 "Segoe UI",Arial,sans-serif;color:var(--green);
  background:color-mix(in srgb,var(--green) 10%,transparent);border-radius:20px}
#charts nav {margin-top:10px}
#charts button {margin:0;border:0;background:transparent;color:var(--muted);padding:11px 3px;border-radius:0;border-bottom:3px solid transparent}
#charts button[aria-pressed=true] {color:var(--blue);border-color:currentColor;font-weight:600}
#charts section {margin-top:16px}
#charts .heading {margin:14px 0 3px;gap:5px}
#charts .strip {margin:12px 0 6px;gap:14px 36px}
#charts .strip b {display:block;font-size:24px;font-weight:500;letter-spacing:-.6px;line-height:1.35}
#charts small,#charts .key,#charts .note {color:var(--muted);font-size:12px}
#charts .readout {background:var(--tint);padding:10px 12px;border-radius:9px;font-size:13px;margin-top:12px}
#charts .readout span:first-child {font-weight:600;color:var(--blue)}
#charts .key {gap:5px 12px}
#charts i {display:inline-block;width:16px;vertical-align:middle;margin-right:4px;border-top:3px solid}
#charts .twins {display:grid;gap:12px 24px;grid-template-columns:repeat(auto-fit,minmax(min(100%,380px),1fr))}
#charts .graph {min-width:0}
#charts .score-grid {display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,255px),1fr));gap:12px;margin:16px 0}
#charts .score-grid article {border-radius:12px;border:1px solid var(--line);padding:12px}
#charts .score-grid h3 {margin:0}
#charts .score-line {display:grid;grid-template-columns:76px 1fr 60px;align-items:center;gap:7px;font-size:12px;margin:12px 0}
#charts .score-line div {background:var(--tint)}
#charts .score-line b {display:block;height:9px;border-radius:3px}
#charts .score-line strong {text-align:right}
#charts .scoreboard>h3 {margin-top:22px}
@container(max-width:390px){#charts nav {gap:4px} #charts nav button {font-size:12px;padding-inline:1px}}
#charts svg {touch-action:pan-y;overflow:visible}
#charts [data-plot] {cursor:crosshair}
#charts text {fill:var(--muted);font-size:11px}
#charts label {display:flex;align-items:center;margin:10px 0;gap:12px;color:var(--muted);font-size:13px}
#charts input {flex:1;min-width:50px;accent-color:var(--blue)}
#charts .note {line-height:1.55;margin:7px 0 0}
#charts label + .note {min-height:2lh}
@container(max-width:580px){
  #charts header {padding:12px 10px 0}
  #charts section,main .banner,main>details {margin:9px 9px 0}
  #charts section,main>details>summary {padding:12px}
  #charts .strip {gap:9px 19px}
  #charts .strip b {font-size:20px}
  #charts .strip>div {flex:1 1 107px}
  #charts nav {gap:8px}
  #charts nav button {font-size:13px}
  #charts .readout {gap:6px 12px}
  main>details>div {padding:0 6px 6px}
}
@media(pointer:coarse){main button,main input,main select,main summary{min-height:44px}}
`;

const paint = color => `var(--${color})`;


// Keep live nodes in expanded disclosures. Replacing a whole panel loses the
// browser's scroll anchor, the focused control and horizontal table offsets.
function updateRows(container, html) {
  if (!container.firstChild) {
    container.innerHTML = html;
    return;
  }
  const template = document.createElement("template");
  template.innerHTML = html;

  function sync(parent, source) {
    const incoming = Array.from(source.childNodes);
    for (const [index,next] of incoming.entries()) {
      const current = parent.childNodes[index];
      if (!current) {
        parent.append(next);
      } else if (!current.isEqualNode(next)) {
        if (current.nodeName !== next.nodeName) {
          current.replaceWith(next);
        } else if (next.nodeType === Node.TEXT_NODE) {
          current.data = next.data;
        } else if (next.nodeType === Node.ELEMENT_NODE) {
          // A button whose action or resident changed is a different control.
          const changed = current.attributes.length !== next.attributes.length ||
            Array.from(next.attributes).some(attr=>current.getAttribute(attr.name)!==attr.value);
          if (changed || next.tagName === "BUTTON") current.replaceWith(next);
          else sync(current,next);
        }
      }
    }
    while (parent.childNodes.length > incoming.length) parent.lastChild.remove();
  }
  sync(container,template.content);
}

// A plan may be withdrawn and recomputed in consecutive messages. Keep the
// current hour's inspector from shrinking while still withdrawing old values.
function updateInspector(node, html, hour) {
  const width = node.clientWidth;
  const key = `${hour}:${width}`;
  if (node.dataset.sizeKey !== key) {
    node.style.minHeight = "";
    node.dataset.sizeKey = key;
  } else {
    const height = node.getBoundingClientRect().height;
    if (height) node.style.minHeight = `${height}px`;
  }
  updateRows(node,html);
}


function plotHeight(graph) {
  return graph.equipment ? 68 : graph.loss ? 298 : 142;
}

// A width read on an empty chart forces layout and clamps the parent scroll
// position. Retain the chart slots, inspector and controls on live updates.
function refreshDayLayout(container, layout, html) {
  if (container.dataset.layout !== layout || !container.firstElementChild) {
    container.innerHTML = html;
    container.dataset.layout = layout;
    return;
  }
  const template = document.createElement("template");
  template.innerHTML = html;
  const next = template.content;
  const scores = next.querySelector(".scoreboard");
  if (scores) {
    updateRows(container.querySelector(".scoreboard"), scores.innerHTML);
    container.querySelector("header small").textContent = next.querySelector("header small").textContent;
    container.querySelector("header .badge").textContent = next.querySelector("header .badge").textContent;
    return;
  }
  const slots = "header .badge, header small, section .top, .strip, .note, .heading";
  const current = container.querySelectorAll(slots);
  next.querySelectorAll(slots).forEach((node,i) => {
    if (!current[i].isEqualNode(node)) current[i].replaceWith(node);
  });
  for (const button of container.querySelectorAll("[data-ref]")) {
    const match = next.querySelector(`[data-ref="${button.dataset.ref}"]`);
    button.setAttribute("aria-pressed",match.getAttribute("aria-pressed"));
  }
  const slider = container.querySelector("input");
  if (slider) slider.max = next.querySelector("input").max;
}


function dayGraph(node, graph, day, select) {
  const {series=[],equipment=false,loss=false,rates=[],title} = graph;
  const W = Math.max(165,node.clientWidth), H = plotHeight(graph);
  const L=37, R=W-10, T=12, B=H-28;
  const points = series.flatMap(s=>s.rows).filter(p=>p && (loss || (p[0]>=0 && p[0]<=day.n)));
  const values = points.map(p=>p[1]).concat(rates.map(r=>r[2]));
  if (rates.length || loss || graph.zero) values.push(0);
  if (!values.length) values.push(0,1);
  const gap = Math.max(...values)-Math.min(...values);
  const unit = [0.1,0.2,0.5,1,2,5,10,20,50,100].find(v=>v>=gap/(loss?6:4)) ?? 200;
  const min = Math.floor(Math.min(...values)/unit)*unit;
  const max = Math.max(min+unit,Math.ceil(Math.max(...values)/unit)*unit);
  const low = loss ? Math.floor(Math.min(...points.map(p=>p[0]))) : 0;
  const high = loss ? Math.max(low+1,Math.ceil(Math.max(...points.map(p=>p[0])))) : day.n;
  const x = v=>L+(v-low)*(R-L)/(high-low), y=v=>B-(B-T)*(v-min)/(max-min);
  const rect = (a,b,top,h,c,opacity=1)=>`<rect x="${x(a)}" y="${top}" width="${Math.max(0,x(b)-x(a))}" height="${h}" fill="${c}" opacity="${opacity}"/>`;
  let svg = loss ? "" : rect(day.at,day.n,T,B-T,paint("tint"));
  if (!loss) {
    svg+=rect(day.selected,day.selected+1,T,B-T,paint("blue"),.09);
    for(const [a,b] of day.peaks) svg+=rect(a,b,T,B-T,paint("heat"),.13);
  }
  if (!equipment) for(let k=0;k<=Math.round((max-min)/unit);k++){
    const v=min+k*unit;
    svg+=`<path d="M${L} ${y(v)}H${R}" stroke="var(--line)"/><text x="${L-6}" y="${y(v)+4}" text-anchor="end">${+v.toFixed(2)}</text>`;
  }
  const tick = loss ? Math.max(1,Math.ceil((high-low)*55/(R-L))) : W<355?6:W<620?4:3;
  for(let i=low;i<high;i+=tick){
    if(x(i)>R-19) break;
    const t=loss?`${i}°`:clockHour.format(day.start+i*HOUR).split(" ").slice(0,2).join(" ");
    svg+=`<text x="${x(i)}" y="${H-7}" text-anchor="middle">${t}</text>`;
  }
  if (equipment) {
    const tone={idle:"line",off:"line",heating:"heat",cooling:"blue",fan:"gray"};
    for(const rows of [day.actions,day.predicted]) for(const [a,b,v] of rows) {
      const color=paint(tone[v]||"purple"), planned=rows===day.predicted;
      svg+=rect(a,b,T+5,B-T-10,color,planned?.55:1);
      if(planned) svg+=rect(a,b,T+5,3,color);
    }
  }
  for(const [a,b,v] of rates) svg+=rect(a,b,Math.min(y(v),y(0)),Math.max(1,Math.abs(y(v)-y(0))),paint("green"),.85);
  for(const {rows,color,dash,dots} of series){
    let path="",prev=null;
    for(const [index,p] of rows.entries()) {
      // Connect step edges only where adjacent intervals share a boundary.
      if(!p && prev && rows[index+1]?.[0]===prev[0]) continue;
      if(!p || p[0]<low || p[0]>high){prev=null;continue;}
      const [a,v]=p;
      if(dots) svg+=`<circle cx="${x(a)}" cy="${y(v)}" r="3" fill="${paint(color)}" opacity="${loss?.38:1}"><title>${escape(loss?`${a} °F outside · ${p[2]} °F inside · ${v} °F/h`: `${v.toFixed(2)} ¢/kWh`)}</title></circle>`;
      else path+=`${prev?"L":"M"}${x(a).toFixed(2)},${y(v).toFixed(2)}`;
      prev=p;
    }
    if(path) svg+=`<path d="${path}" stroke="${paint(color)}" stroke-width="2" fill="none" ${dash?'stroke-dasharray="5 3"':""}/>`;
  }
  if(!loss) svg+=`<path d="M${x(day.at)} 4V${B}" stroke="currentColor" stroke-dasharray="2 3"/>`;
  if(!equipment && !points.length && !rates.length) svg+=`<text x="${(L+R)/2}" y="${H/2}" text-anchor="middle">No data available</text>`;
  node.innerHTML=`<svg role="img" aria-label="${escape(title)}" style="height:${H}px" viewBox="0 0 ${W} ${H}">${svg}</svg>`;
  if(!loss) node.onclick=e=>select(Math.max(0,Math.min(day.n-1,Math.floor((e.clientX-node.getBoundingClientRect().left-L)*day.n/(R-L)))));
}


function coolingPanel(study) {
  if(!study || study.status==="inactive") return "";
  const reasons={
    missing_weather_history:"Weather forecast issue or receipt time unavailable.",
    missing_quote:"Verified supply and retail prices must cover the full recovery period.",
    missing_cooling_target:"Set an occupied cooling target to compare schedules.",
    insufficient_scenarios:"Waiting for aligned weather, price and thermal history.",
    insufficient_model_or_equipment:"Cooling, humidity or equipment evidence is incomplete.",
    budget:"Search stopped at its time limit. No schedule selected.",
    reference:"No tested change improved on the reference across the required scenarios.",
    no_common_saving:"No qualifying saving at both simulation resolutions.",
    comfort_or_protection:"A comfort request or protection takes priority."
  };
  const a=study.selected,b=study.reference;
  const title="<h3>Cooling study · Shadow</h3>"+(numeric(study.peak_kwh)?
    `<p class="note">Mandatory protection displaces an estimated ${fixed(study.peak_kwh,2)} kWh during declared hours. Excludes rebound and capacity credits.</p>`:"");
  if(study.status!=="precool" || !a || !b)
    return title+`<p class="note">${escape(reasons[study.status]??readable(study.status))}</p>`;
  return title+`<dl>${list([
    ["Event signals",(study.reasons??[]).map(s=>({price:"Retail price",protected:"Mandatory protection",predicted:"Forecast only"})[s]).filter(Boolean).join(" · ")||"Unavailable"],
    ["Start preparation",labelTime(a.effective_start)],
    ["Lower target by",fixed(a.offset_f)+" °F"],
    ["Event",labelTime(study.event_start)+" – "+labelTime(study.event_end)],
    ["Recovery through",labelTime(study.recovery_end)],
    ["Compressor runtime · full period",fixed(a.runtime_minutes,0)+" min"],
    ["Nominal cost",money(a.nominal_cost)],
    ["Estimated price shifting",money(b.mean_cost-a.mean_cost)],
    ["Mandatory peak credit","Unpriced"],
    ["Expected recovery cost",money(a.recovery_cost)],
    ["Worst tenth above mean",money(a.downside)],
    ["Comfort checks",a.successes+" of "+study.draws]
  ])}</dl><p class="note">Both schedules honor mandatory protection. Estimated energy costs include recovery. Scenario counts describe simulations only.</p>`;
}

function recoveryScores(scores) {
  if(!scores?.["0"]) return "";
  return `<h3>Latest recovery check</h3><dl>${list(["0","15"].map(k=>{
    const s=scores[k];
    return [k==="0"?"At deadline":"15 min later",s.status==="matched"?
      fixed(s.predicted)+" °F predicted · "+fixed(s.actual)+" °F observed":readable(s.status)];
  }))}</dl>`;
}

function shadowAccuracy(data) {
  const s=data.shadow_accuracy;
  if(!s?.practical || !s.replay) return "";
  const d=s.doors??{};
  const errors={restart:"restarted or changed settings",mode:"left Shadow",sampling:"sampling gap",temperature:"temperature missing or late",contact:"contact unavailable",action:"missing action",weather:"outdoor data missing",extended:"door open too long",stage:"stage unknown",model:"model unsupported",capacity:"missing rating or heat gain",impact:"large thermal impact",timing:"different timing",energy:"different heat input"};
  const deg=v=>numeric(v)?fixed(v,2)+" °F":"—";
  const fit=s.adaptation??{}, cycles=fit.cycles??{};
  const names={startup:"Startup",heating:"Established heat",residual:"Residual heat",transition:"Transition",passive:"Passive",other:"Unclassified"};
  const scores=Object.entries(fit.scores??{}).map(([key,values])=>`<p class="note">${escape(key)} · ${values.map(deg).join(" / ")}</p>`).join("");
  const group=(title,description,rows,replay)=>`<h3>${title}</h3><p class="note">${description}</p>
    <div class="score-grid">${rows.map(r=>{
      const excluded=Object.entries(r.excluded??{}).map(([k,v])=>Number(v)+" "+(errors[k]??"other")).join(" · ");
      return `<article><div class="top"><h3>${Number(r.minutes)} min</h3><small>${Number(r.matched)} scored · ${Number(r.pending)} pending</small></div>
        ${r.matched?`<strong>MAE ${deg(r.absolute)}</strong><p class="note">Bias ${deg(r.signed)} · Unchanged ${deg(r.persistence)}</p>
        <small>${Number(r.active)} active · ${Number(r.door)} with door exposure · ${Number(r.inferred)} with estimated startup</small>`:"<p>Waiting for eligible windows.</p>"}
        ${replay&&r.phase_count?`<p class="note">Mean contribution per window · ${Number(r.phase_count)} replays · bias / absolute</p>${Object.entries(r.phases??{}).map(([k,v])=>`<p class="note">${names[k]??"Other"} · ${deg(v.bias)} / ${deg(v.absolute)}</p>`).join("")}`:""}
        ${replay&&r.door?`<p class="note">Door windows only · MAE ${fixed(r.raw,3)} → ${fixed(r.adjusted,3)} °F with adjustment. Mean modeled impact ${fixed(r.impact,3)} °F.</p>`:""}
        ${excluded?`<p class="note">Excluded · ${escape(excluded)}</p>`:""}
      </article>`;
    }).join("")}</div>`;
  return `<h3>Shadow heating calibration</h3>
    <p>${escape(fit.status??"Collecting observations")} · ${escape(fit.winner??"baseline")}</p>
    <p class="note">Observed starts / stops · ${Number(cycles.start_count??0)} / ${Number(cycles.stop_count??0)} · median gaps from target ${deg(cycles.start)} / ${deg(cycles.stop)}. Shortest call ${numeric(cycles.shortest_call)?fixed(cycles.shortest_call,1)+" min":"—"} · fan ${numeric(cycles.fan_median_minutes)?fixed(cycles.fan_median_minutes,1)+" min":"—"}.</p>
    <p class="note">${cycles.switch?"Learned switching gaps "+cycles.switch.map(deg).join(" / "):"Configured switching thresholds"} · ${Number(fit.passive??0)} passive intervals after 10 minutes off.</p>
    ${scores?`<p>Validation error · 30 / 60 / 180 min · ${fit.counts.map(Number).join(" / ")} windows</p><p class="note">Delay is 5 min. Tau gives the continuous response time in minutes. Passive fits heat loss separately.</p>${scores}`:""}
    <h3>Door exchange today</h3>
    <p>${fixed(d.seconds??0,1)} contact-seconds · ${fixed(d.loss??0,0)} BTU lost · ${fixed(d.gain??0,0)} BTU gained</p>
    <p class="note">Observed Shadow intervals only. Buoyancy estimate at ${Number(d.width)} × ${Number(d.height)} in per opening, ${Number(d.efficiency)}% furnace efficiency. Separate net latent exchange ${fixed(d.latent??0,0)} BTU for known humidity. Wind and unmonitored doors are excluded.
    ${d.unknown||d.unpriced||d.missing_rh?"Some contact or weather data was unavailable.":""}</p>
    ${group("Practical forecast","Original prediction with limited timing and heat-input differences. Brief door openings allowed.",s.practical,false)}
    ${group("Thermal replay","Frozen model with observed weather and equipment. Main score excludes the experimental door adjustment. The paired comparison below uses only door windows. New series start with beta 6.",s.replay,true)}`;
}

function performancePanel(data) {
  const rows=data.performance ?? [];
  const error=v=>numeric(v)?`${fixed(v,2)} °F`:"—";
  const scale=Math.max(0.1,...rows.flatMap(r=>[r.absolute??0,r.persistence??0]));
  const bar=(name,v,color)=>`<div class="score-line"><span>${name}</span>
    <div><b style="width:${numeric(v)?100*v/scale:0}%;background:var(--${color})"></b></div>
    <strong>${error(v)}</strong></div>`;
  const cards=rows.map(r=>{
    const completed=r.matched+r.gap+r.unverified+r.different;
    return `<article>
      <div class="top"><h3>${r.minutes} min</h3><small>${r.matched} of ${completed} matched</small></div>
      ${r.matched ? `${bar("Forecast",r.absolute,"blue")}${bar("Unchanged",r.persistence,"gray")}
        <small>Bias ${error(r.signed)}</small>` : "<p>Waiting for matched operation.</p>"}
      ${numeric(r.eligible)?`<p class="note">${r.active} active · ${r.passive} passive · ${r.unissued} without a forecast so far out of ${r.eligible} observed Shadow quarters</p>`:""}
      <p class="note">${r.pending} pending · ${r.different} different operation · ${r.unverified} unverified stage · ${r.gap} incomplete</p>
    </article>`;
  }).join("");
  return `<div class="scoreboard">
    <div class="top"><h2>Indoor forecast accuracy</h2><small>Shadow · Last 30 Chicago dates</small></div>
    <p class="note">Strict forecast · Mean absolute error in °F. Shorter bars are better. “Unchanged” predicts the starting temperature throughout. Positive bias means the forecast was too warm.</p>
    ${rows.length?`<div class="score-grid">${cards}</div>`:"<p>Performance measurements unavailable on this backend.</p>"}
    ${data.performance_archived?.length ? `<p class="note">Current equipment and sensors only. Other configurations retained separately · ${data.performance_archived.map(n=>Number(n)+" quarters").join(", ")}.</p>` : ""}
    <p class="note">One plan per quarter hour at most. We compare only windows with verified heating stages and at most one minute of different equipment operation. Missing data, open or unknown doors and interruptions are excluded. Overlapping windows share observations.</p>
    ${shadowAccuracy(data)}
    ${recoveryScores(data.recovery_scores)}
    ${coolingPanel(data.cooling_study)}
    <h3>Evidence and operating costs</h3>
    <dl>${list([
      ["Verified calls · stages 1 / 2",[1,2].map(k=>data.shadow_experiments?.calibration?.verified_calls?.[k]??"—").join(" / ")],
      ["Today's estimated cost",numeric(data.totals.cost)?money(data.totals.cost):
        numeric(data.totals.known?.cost)?`${money(data.totals.known.cost)} · partial`:"Unavailable"],
      ["Recovery",data.shadow_recovery?.status?readable(data.shadow_recovery.status):"Unavailable"],
      ["Scenario risk",data.shadow_experiments?.risk?.status?readable(data.shadow_experiments.risk.status):"Unavailable"]
    ])}</dl>
    <p class="note">Observed costs are estimates. Shadow proposals do not establish realized savings.</p>
  </div>`;
}


function dayPanel(view,container) {
  const data=view.data, d=dailyData(data), {dashboard={},actual}=data;
  const {n,at,start,observed,weather,projected}=d;
  d.peaks=data.peaks.filter(p=>!p.released).map(p=>[Math.max(0,d.hour(p.protect_from)),Math.min(n,d.hour(p.end))]).filter(([a,b])=>b>a);
  if(view.dayStart!==start) {view.dayStart=start;view.selected=null;}
  d.selected=view.selected ?? Math.floor(at);
  const page=view.pageName ?? "Today", loss=page==="Heat loss", ref=view.reference ?? 69;
  const graphs=[], line=(label,color,rows,dash=false,dots=false)=>({label,color,rows,dash,dots});
  const graph=(title,series,options={})=>{
    const i=graphs.push({title,series,...options})-1;
    const keys=options.keys ?? series;
    return `<div class="graph"><div class="heading"><strong>${title}</strong><div class="key">${keys.map(({label,color,dash})=>`<span><i style="border-color:${paint(color)};border-top-style:${dash?"dashed":"solid"}"></i>${label}</span>`).join("")}</div></div><div data-plot="${i}" style="height:${plotHeight(options)}px"></div></div>`;
  };
  const runtime=(rows,a,b,action)=>rows.reduce((sum,[s,e,k])=>sum+(!action||k===action?Math.max(0,Math.min(b,e)-Math.max(a,s))*60:0),0);
  const duration=m=>`${Math.floor(Math.round(m)/60)}h ${Math.round(m)%60}m`;
  const cool=actual.thermostat.mode==="cool", action=cool?"cooling":"heating", verb=cool?"cool":"heat";
  const before=runtime(d.actions,0,at), after=runtime(d.predicted,at,n);

  const air=indoorReading(data,"air"), rh=indoorReading(data,"rh");
  const stamp=`<p class="note">Last reported · Room ${escape(air.report)} &nbsp; / &nbsp; Humidity ${escape(rh.report)}</p>`;
  const range=projectionLabel(d);
  const scenario=data.mode==="shadow"?"Shadow":"Planned";
  const capital=s=>s.charAt(0).toUpperCase()+s.slice(1);
  const nowBadge=`<span class="badge">Now · ${escape(actual.thermostat.action ?? "unavailable")}</span>`;
  const metric=(label,value)=>`<div><small>${escape(label)}</small><b>${escape(value)}</b></div>`;
  const stats=`<div class="strip">
    ${metric(air.stale?"Indoor · last known":"Indoor",air.value)}
    ${metric(rh.stale?"Humidity · last known":"Humidity",rh.value)}
    ${metric(`${capital(verb)} so far`,before?duration(runtime(d.actions,0,at,action)):"—")}
    ${metric(`${scenario} ${verb} ${range}`,after?duration(runtime(d.predicted,at,n,action)):"—")}
    ${metric(`${scenario} cost ${range}`,numeric(d.total)?`$${fixed(d.total,2)}`:"—")}
  </div>${stamp}`;
  const inspect=`<div class="readout" aria-live="polite"></div>`;
  let body="";
  if(page==="Today"){
    body=`<div class="top"><h2>${cool?"Cooling":"Heating"} plan</h2>${nowBadge}</div>${stats}${inspect}`+
      graph("Indoor temperature · °F",[line("Room","blue",observed("air")),line("Target","purple",observed("target")),
        line("Predicted","blue",projected("temperature"),true),line("Planned target","purple",d.target,true)])+
      graph("Equipment",[],{equipment:true,keys:[line("Heat","heat"),line("Cool","blue"),line("Fan","gray"),line("Idle / off","line"),line("Planned","heat",[],true)]})+
      graph("Electricity · ¢/kWh",[line("Expected","blue",d.expected,true),line("Day-ahead","purple",d.dayAhead,false,true)],
        {rates:d.rates,keys:[line("Observed estimate","green"),line("Expected","blue",[],true),line("Day-ahead •","purple")]});
  } else if(page==="Performance"){
    body=performancePanel(data);
  } else if(loss){
    const dots=dashboard.loss ?? [], curve=dashboard.curves?.[ref] ?? [];
    body=`<h2>Heat loss while idle · °F/h</h2>Indoor reference ${[67,69,71].map(t=>`<button data-ref="${t}" aria-pressed="${ref===t}">${t} °F</button>`).join("")}
    ${dots.length?graph("Outdoor temperature · °F",[line(`${dots.length} idle periods`,"blue",dots,false,true),...(curve.length?[line("Learned rate","heat",curve)]:[])],{loss:true}):"<p>Waiting for continuous idle measurements.</p>"}
    <p class="note">Last 30 days, up to 400 idle periods. Positive values mean cooling. Each point uses the last 10–60 minutes after skipping the first interval. ${curve.length?"The line holds building mass at the selected room temperature and assumes no solar gain. Points use actual room temperatures.":"No learned heating curve available."}</p>`;
  } else {
    const compare=(title,key,rows)=>graph(title,[line("Observed","blue",observed(key)),line("Forecast","green",rows,true)]);
    body=`<div class="top"><h2>Conditions</h2>${nowBadge}</div>${stamp}`+inspect+`<div class="twins">`+compare("Indoor · °F","air",projected("temperature"))+compare("Outdoor · °F","outdoor",weather("temperature"))+
      compare("Indoor humidity · %","rh",projected("humidity"))+compare("Outdoor humidity · %","outdoor_rh",weather("humidity"))+
      compare("Wind · mph","wind",weather("wind"))+graph("Rain · previous hour, mm",[line("Observed","blue",observed("rain"))],{zero:true})+
      graph("Precipitation probability · %",[line("Forecast","green",weather("precipitation"),true)],{zero:true})+`</div>`;
  }

  const focused=view.shadowRoot.activeElement;
  const restore=focused?.dataset?.page ? `[data-page="${focused.dataset.page}"]` :
    focused?.dataset?.ref ? `[data-ref="${focused.dataset.ref}"]` :
    focused?.type==="range" && container.contains(focused) ? 'input[type="range"]' : null;
  const header=`<header>
    <div class="top">
      <div class="title">
        <svg aria-hidden="true" viewBox="0 0 24 24" class="logo"><path d="M9 14V5a3 3 0 016 0v9a5 5 0 11-6 0Z M12 8v10" fill="none" stroke="currentColor" stroke-width="2"/><circle cx="12" cy="18" r="2" fill="currentColor"/></svg>
        <h1>HVAC Manager</h1><span class="badge">${escape(capital(data.mode))}</span>
      </div>
      <small>${labelTime(ms(actual.now))} · Chicago</small>
    </div>
    <nav aria-label="HVAC views">${["Today","Conditions","Heat loss","Performance"].map(p=>`<button type="button" data-page="${p}" aria-pressed="${page===p}">${p}</button>`).join("")}</nav>
  </header>`;
  refreshDayLayout(container, `${page}-${graphs.length}`, `${header}
    <section>${body}${loss||page==="Performance"?"":`<label>Hour <input type="range" min="0" max="${n-1}" value="${d.selected}"><output></output></label>
    ${page==="Today" && actual?.quality?.running ? `<p class="note">Retail · ${escape(actual.quality.running)}. Day-ahead · ${escape(actual.quality.day_ahead)}.</p>` : ""}
    <p class="note">Shaded area shows projections. ${d.peaks.length?"Orange marks peak protection. ":""}${after?"":"No current equipment plan. "}${page==="Today"?`Equipment coverage · ${duration(before)} observed, ${duration(after)} planned. Targets are model values. Past prices are combined estimates and may be provisional. Day-ahead dots show available quotes.`:"HomeKit readings hold until changed. Gaps indicate missing data. Weather forecasts start next hour."}</p>`}</section>`);
  if (restore && !container.contains(focused)) container.querySelector(restore)?.focus({preventScroll:true});
  const redraw=()=>dayPanel(view,container);
  container.querySelectorAll("[data-page]").forEach(b=>b.onclick=()=>{view.pageName=b.dataset.page;redraw();});
  container.querySelectorAll("[data-ref]").forEach(b=>b.onclick=()=>{view.reference=+b.dataset.ref;redraw();});
  const slider=container.querySelector("input");
  function draw(){
    if(slider){
      const h=d.selected, label=clockHour.format(start+h*HOUR);
      slider.value=h;
      slider.setAttribute("aria-valuetext",label);
      container.querySelector("output").textContent=label;
      const items=[label], rate=d.rates.find(r=>r[0]===h);
      const sample=rows=>rows.find((p,i)=>p && p[0]<h && rows[i+1]?.[0]>h)?.[1] ??
        rows.find((p,i)=>p && p[0]>=h && p[0]<h+1 && (p[0]!==h || rows[i+1]!==null))?.[1];
      const add=(name,v,u,places=1)=>{if(numeric(v)) items.push(`${name} ${fixed(v,places)}${u}`);};
      if(page==="Today"){
        for(const [name,rows] of [["Observed",d.actions],["Planned",d.predicted]]){
          if(runtime(rows,h,h+1)) add(name,runtime(rows,h,h+1,action),` min ${verb}`,0);
          else if (rows===d.predicted && h+1>at) items.push(`Planned ${verb} unavailable`);
        }
        add("Target",sample(observed("target")),"°F");
        const target=sample(d.target);
        if (numeric(target)) add("Planned target",target,"°F");
        else if (h+1>at) items.push("Planned target unavailable");
        if(rate) add(rate[3]||"Observed",rate[2],"¢",2);
        add("Expected",sample(d.expected),"¢",2);
        add("Day-ahead",d.quotes.get(h)*100,"¢",2);
      } else {
        for(const g of graphs) for(const s of g.series) add(`${g.title.split(" ·")[0]} ${s.label.toLowerCase()}`,sample(s.rows),g.title.startsWith("Rain ") ? " mm in prior hour" : g.title.startsWith("Wind ") ? " mph" : g.title.split(" · ")[1]);
      }
      if(items.length===1) items.push("No data for this hour");
      updateInspector(container.querySelector(".readout"),items.map(v=>`<span>${escape(v)}</span>`).join(""),h);
    }
    graphs.forEach((g,i)=>dayGraph(container.querySelector(`[data-plot="${i}"]`),g,d,select));
  }
  function select(h){view.selected=d.selected=h;draw();}
  if(slider) slider.oninput=()=>select(+slider.value);
  draw();
  view.dayResize?.disconnect();
  let width=container.clientWidth;
  view.dayResize=new ResizeObserver(()=>{
    if (width===container.clientWidth) return;
    width=container.clientWidth;
    draw();
  });
  view.dayResize.observe(container);
}


const styles = `
  :host { display:block; color:var(--primary-text-color,#222); }
  main { max-width:1280px; margin:auto; padding:clamp(12px,3vw,28px); box-sizing:border-box; }
  h1,h2,h3,p { margin:0 0 10px; }
  h1 { font-size:1.65rem; } h2 { font-size:1.16rem; } h3 { font-size:1rem; }
  .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,290px),1fr)); gap:12px; }
  section, form, .banner { padding:14px; background:var(--card-background-color,#fff);
    border:1px solid var(--divider-color,#ccc); border-radius:10px; margin-bottom:12px; min-width:0; }
  .banner { border-left:5px solid var(--warning-color,#c76d00); font-weight:600; }
  .fault { border-color:var(--error-color,#c32d2d); }
  dl { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1fr); margin:0; gap:5px 12px; }
  dd { margin:0; overflow-wrap:anywhere; } dt,.muted { color:var(--secondary-text-color,#555); }
  svg { width:100%; height:115px; display:block; }
  .legend,.timeline { display:flex; flex-wrap:wrap; gap:5px 13px; margin:5px 0; font-size:.85rem; }
  .legend i { display:inline-block; width:9px; height:9px; border-radius:50%; margin-right:4px; }
  .scroll { overflow:auto; } table { border-collapse:collapse; width:100%; }
  td,th { text-align:left; padding:6px; border-bottom:1px solid var(--divider-color,#ddd); }
  input,select,button { font:inherit; color:inherit; background:var(--secondary-background-color,#eee);
    border:1px solid var(--divider-color,#aaa); border-radius:5px; padding:7px; max-width:100%; box-sizing:border-box; }
  label { display:grid; gap:4px; margin:0 0 8px; }
  button { cursor:pointer; margin:4px 4px 4px 0; }
  button:disabled { cursor:default; opacity:.55; }
  .message { min-height:1.2em; margin-top:8px; }
  .return-resident { border-top:1px solid var(--divider-color,#ccc); padding-top:12px; margin-top:12px; }
  plotly-graph { display:block; min-width:0; }
  .chart-key { font-size:.85rem; margin-bottom:12px; }
`;

function plot(title, data, timeRange, peaks, hold) {
  const width = 720, height = 108;
  const [first, last] = timeRange;
  const all = data.flatMap((line) => line.values.map((p) => p[1])).filter(Number.isFinite);
  if (!all.length) return `<h3>${title}</h3><p class="muted">No usable measurements or forecast.</p>`;
  const min = Math.min(...all), max = Math.max(...all);
  const x = (t) => Math.max(0, Math.min(width, (t - first) / (last - first) * width));
  const y = (v) => 7 + (max === min ? .5 : (max - v) / (max - min)) * (height - 14);
  const span = (a, b, color) => `<rect x="${x(a)}" width="${Math.max(0,x(b)-x(a))}" height="${height}"
      fill="${color}" opacity=".18"/>`;
  const shades = peaks.filter((p) => !p.released).map((p) =>
    span(ms(p.start), ms(p.end), "#e79138")).join("") +
    (hold ? span(ms(hold.started), ms(hold.end), "#488dd5") : "");
  const lines = data.map(({values, color}) => {
    let pen = "M", path = "";
    for (const [t, v] of values) {
      if (!Number.isFinite(t) || !Number.isFinite(v)) { pen = "M"; continue; }
      path += `${pen}${x(t).toFixed(1)},${y(v).toFixed(1)} `;
      pen = "L";
    }
    return `<path d="${path}" fill="none" stroke="${color}" stroke-width="2"
      vector-effect="non-scaling-stroke"/>`;
  }).join("");
  return `<h3>${title}</h3><div class="legend">${data.map(({name,color}) =>
    `<span><i style="background:${color}"></i>${name}</span>`).join("")}</div>
    <svg viewBox="0 0 ${width} ${height}" preserveAspectRatio="none" role="img" aria-label="${title}">
      ${shades}${lines}
    </svg><div class="timeline"><span>${labelTime(first)}</span><span>${labelTime(last)} Chicago</span>
      <span>Range ${fixed(min)} to ${fixed(max)}</span></div>`;
}

const actionLabels = ["Idle / off", "Fan", "Heat", "Cool"];
const actionCodes = {off: 0, idle: 0, fan: 1, heating: 2, cooling: 3};
const level = (mode) => mode === "heat" ? 2 : mode === "cool" ? 3 : null;
const pct = ([t, value]) => [t, value == null ? null : value * 100];

function chartData({actual, forecast, history, peaks, plan, rates}) {
  const now = ms(actual.now), steps = plan?.steps ?? [];
  const h = (key) => series(history, "time", key);
  const f = (key) => series(forecast, "start", key);
  const p = (key) => series(steps, "end", key);
  const line = (name, color, values, style = {}) => ({name, color, values, ...style});
  const target = (key) => steps.map(s => [ms(s.start), s.demand[key]]);
  const dates = [Math.min(now, ms(history[0]?.time ?? actual.now)),
    Math.max(now + 3600000, ms(forecast.at(-1)?.end ?? actual.now), ms(steps.at(-1)?.end ?? actual.now))];
  return {
    now, dates, peaks, hold: actual.hold,
    groups: [
      {title: "Temperature (°F)", unit: "°F", domain: [.76, 1], lines: [
        line("Indoor measured", "#5085d8", h("air")),
        line("Outdoor measured", "#b86c47", h("outdoor")),
        line("Outdoor forecast", "#b86c47", f("temperature"), {dash: "dash"}),
        line("Outdoor dew point", "#0287a0", f("dew_point"), {dash: "dot", hidden: true}),
        line("Observed target", "#9960a4", h("target"), {step: true}),
        line("Indoor predicted", "#258566", p("temperature"), {dash: "dash"}),
        line("Planned target / low", "#53719d", steps.map(s => [ms(s.start), s.demand.target ?? s.demand.low]), {dash: "dot", step: true}),
        line("Planned high", "#835829", target("high"), {dash: "dot", step: true}),
      ]},
      {title: "Relative humidity (%)", unit: "% RH", domain: [.58, .72], lines: [
        line("Indoor humidity", "#5085d8", h("rh")),
        line("Outdoor humidity forecast", "#b86c47", f("humidity"), {dash: "dash"}),
        line("Indoor humidity predicted", "#258566", p("humidity"), {dash: "dash"}),
      ]},
      {title: "Combined electricity (¢/kWh)", unit: "¢/kWh", domain: [.39, .54], lines: [
        line("Day-ahead price", "#5085d8", f("da").map(pct), {step: true}),
        line("Expected price", "#b86c47", f("price").map(pct), {dash: "dash", step: true}),
        line("Running average", "#258566", rates.current_running == null ? [] :
          [[now - 60000, rates.current_running * 100], [now, rates.current_running * 100]], {marker: true}),
      ]},
      {title: "Equipment action", unit: "", domain: [.19, .35], labels: actionLabels, lines: [
        line("Observed action", "#5085d8", history.map(r => [ms(r.time), actionCodes[r.action] ?? null]), {step: true}),
        line("Planned action", "#b86c47", steps.map(s => [ms(s.start), s.runtime ? level(s.demand.mode) : 0]), {dash: "dash", step: true}),
      ]},
      {title: "Precipitation and wind", unit: "%", domain: [0, .15], lines: [
        line("Precipitation forecast", "#5085d8", f("precipitation"), {dash: "dash"}),
        line("Wind forecast", "#b86c47", f("wind"), {dash: "dash", axis: "y6", unit: "mph"}),
      ]},
    ],
  };
}

function plotlyData({now, dates, peaks, hold, groups}) {
  const date = t => new Date(t);
  const span = (a, b, fillcolor) => ({type: "rect", xref: "x", yref: "paper",
    x0: date(a), x1: date(b), y0: 0, y1: 1, fillcolor, line: {width: 0}, layer: "below"});
  const shapes = peaks.filter(p => !p.released).map(p => span(ms(p.protect_from ?? p.start), ms(p.end), "rgba(231,145,56,.16)"));
  if (hold && Number.isFinite(ms(hold.started)) && Number.isFinite(ms(hold.end))) {
    shapes.push(span(ms(hold.started), ms(hold.end), "rgba(72,141,213,.16)"));
  }
  shapes.push({type: "line", xref: "x", yref: "paper", x0: date(now), x1: date(now),
    y0: 0, y1: 1, line: {color: "#888", dash: "dot", width: 1}});
  const traces = groups.flatMap(g => g.lines.map(({values}) => {
    const valid = values.filter(([time]) => Number.isFinite(time));
    return {x: valid.map(([t]) => date(t)), y: valid.map(([, v]) => Number.isFinite(v) ? v : null),
      show: valid.some(([, v]) => Number.isFinite(v))};
  }));
  const duration = ms => `${Math.ceil(ms / 60000)}m`;
  return {traces, shapes, span: duration(dates[1] - dates[0]), ahead: duration(dates[1] - now)};
}

function plotlyConfig(groups) {
  const axes = {}, entities = [];
  groups.forEach(({title, unit, domain, labels, lines}, i) => {
    const n = i + 1;
    const axis = n === 1 ? "y" : `y${n}`;
    const axisTitle = unit === "%" ? "Precip. (%)" : unit || title;
    axes[n === 1 ? "yaxis" : `yaxis${n}`] = {domain, title: {text: axisTitle, font: {size: 11}},
      fixedrange: true, nticks: 4, automargin: true, ...(unit === "%" ? {range: [0, 100]} : {}),
      ...(labels ? {range: [-.25, 3.25], tickvals: [0, 1, 2, 3], ticktext: labels} : {})};
    for (const line of lines) {
      const path = `hass.hvacManagerChart.traces[${entities.length}]`;
      entities.push({entity: "", name: line.name, yaxis: line.axis ?? axis, type: "scatter",
        mode: line.marker ? "lines+markers" : "lines", connectgaps: false,
        line: {color: line.color, width: 2, dash: line.dash ?? "solid", shape: line.step ? "hv" : "linear"},
        marker: {size: 6, color: line.color},
        x: `$ex ${path}.x`, y: `$ex ${path}.y`, showlegend: `$ex ${path}.show`,
        ...(line.hidden ? {visible: "legendonly"} : {}),
        hovertemplate: labels ? "%{text}<extra>%{fullData.name}</extra>" :
          `%{y:.1f} ${line.unit ?? unit}<extra>%{fullData.name}</extra>`,
        ...(labels ? {text: `$ex ${path}.y.map(value => ${JSON.stringify(labels)}[value] ?? '')`} : {})});
    }
  });
  return {type: "custom:plotly-graph", raw_plotly_config: true, time_zone: "America/Chicago",
    refresh_interval: 20, hours_to_show: "$ex hass.hvacManagerChart.span",
    time_offset: "$ex hass.hvacManagerChart.ahead", entities,
    layout: {height: 780, margin: {t: 14, l: 70, r: 56, b: 125}, uirevision: "hvac-manager",
      hovermode: "x unified", dragmode: "zoom", xaxis: {anchor: "y5", tickformat: "%b %-d<br>%-I %p"},
      ...axes, yaxis6: {overlaying: "y5", side: "right", fixedrange: true, showgrid: false,
        nticks: 4, title: {text: "Wind (mph)", font: {size: 11}}},
      shapes: "$ex hass.hvacManagerChart.shapes", legend: {orientation: "h", y: -.10, x: 0, font: {size: 10}}},
    config: {displaylogo: false, scrollZoom: false, modeBarButtonsToRemove: ["lasso2d", "select2d", "zoomIn2d", "zoomOut2d"]}};
}

class HVACManagerView extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({mode: "open"});
    this.shadowRoot.innerHTML = `<style>${styles}${dayStyle}</style><main>
      <div id="alerts" aria-live="polite">Connecting to Home Assistant…</div>
      <div id="charts"></div>
      <details><summary>Thermostat, costs and recovery</summary><div id="data"></div></details>
      <details><summary>Controls · Hold, ready by and resume</summary><div id="actions"></div></details>
      <p class="message" role="status"></p>
      <details id="return-options"><summary>Return learning</summary><div id="return-learning"></div></details>
      <details><summary>Peak intervals, inputs and rates</summary><div id="details"></div></details>
      <details id="plot-options" hidden><summary>Detailed charts · Plotly</summary><div id="legacy"></div></details>
    </main>`;
    const extra = this.shadowRoot.querySelector("#plot-options");
    extra.ontoggle = () => {
      if (extra.open && this.data) this.renderCharts(chartData(this.data));
    };
    this.addEventListener("touchmove",()=>this.startSwipe(),{passive:true});
    this.shadowRoot.addEventListener("submit", (event) => this.submit(event));
    this.shadowRoot.addEventListener("click", (event) => this.click(event));
  }


  // Keep passive listeners through touch momentum, including parent HA shadow
  // roots. Never write to the scroll offset or cancel the user's gesture.
  startSwipe() {
    if (!this.swipeListeners) {
      this.swipeListeners = new AbortController();
      const options = {passive:true, signal:this.swipeListeners.signal};
      const extend = () => this.extendSwipe();
      for (let node=this; node; node=node.parentNode ?? node.host) {
        node.addEventListener("scroll",extend,options);
      }
      this.addEventListener("touchend",extend,options);
      this.addEventListener("touchcancel",extend,options);
    }
    this.extendSwipe();
  }

  extendSwipe() {
    clearTimeout(this.swipeTimer);
    this.swipeTimer = setTimeout(()=>this.endSwipe(),350);
  }

  endSwipe() {
    clearTimeout(this.swipeTimer);
    this.swipeListeners?.abort();
    this.swipeListeners = null;
    const pending = this.pendingView;
    this.pendingView = false;
    if (!this.isConnected || !this.data) return;
    if (pending) this.render();
    else if (this.chartPending && this.shadowRoot.querySelector("#charts").getBoundingClientRect().bottom>0) {
      this.chartPending = false;
      dayPanel(this,this.shadowRoot.querySelector("#charts"));
    }
  }

  receiveSnapshot(data) {
    const previous = this.data;
    this.data = data;
    const urgent = data.mode!=="shadow" || previous?.mode!==data.mode ||
      data.fault!==previous?.fault || data.manual_off!==previous?.manual_off ||
      data.owned_pause!==previous?.owned_pause || data.pending ||
      data.plan?.violations?.[2]>0 || data.peaks.some(p=>!p.released &&
        ms(p.protect_from)<=ms(data.actual.now) && ms(data.actual.now)<ms(p.end));
    this.pendingView = !!this.swipeListeners && !urgent;
    if (!this.pendingView) this.render();
  }


  connectedCallback() {
    const charts = this.shadowRoot.querySelector("#charts");
    // The companion app scrolls inside a nested view. Rebuilding charts above
    // that view can shift the expanded sections under the user's finger.
    this.chartObserver = new IntersectionObserver(entries => {
      if (this.swipeListeners || !this.isConnected || !entries.at(-1).isIntersecting || !this.chartPending) return;
      this.chartPending = false;
      if (this.data) dayPanel(this, charts);
    });
    this.chartObserver.observe(charts);
    this.connect();
  }

  disconnectedCallback() {
    this.endSwipe();
    this.generation = (this.generation || 0) + 1;
    this.unsubscribe?.();
    this.unsubscribe = null;
    this.connected = false;
    this.chartObserver?.disconnect();
    this.chartPending = false;
    this.dayResize?.disconnect();
    this.returnStatus = null;
    this.returnMessage = "";
    this.returnUpdateAt = null;
    this.returnBusy = false;
  }

  set hass(value) {
    if (this.ha?.user?.is_admin && !value?.user?.is_admin) {
      this.returnStatus = null;
      this.returnMessage = "";
      this.returnUpdateAt = null;
      this.returnBusy = false;
      this.renderReturnLearning();
    }
    this.ha = value;
    this.shadowRoot.querySelector("main").style?.setProperty("color-scheme", value.themes?.darkMode ? "dark" : "light");
    this.connect();
  }
  set panel(value) { this.entryId = value?.config?.entry_id; }
  setConfig(config) {
    this.entryId = config.entry_id;
    this.chartEngine = config.chart_engine;
    if (this.data) this.render();
  }
  getCardSize() { return 10; }
  getGridOptions() { return {columns: 12, rows: "auto", min_columns: 6}; }

  async connect() {
    if (!this.ha || !this.isConnected || this.connected) return;
    this.connected = true;
    const generation = this.generation || 0;
    const msg = {type: "hvac_manager/subscribe"};
    if (this.entryId) msg.entry_id = this.entryId;
    try {
      const unsubscribe = await this.ha.connection.subscribeMessage((data) => {
        if ((this.generation || 0) !== generation) return;
        if (data.schema_version !== 1 || data.unavailable) {
          this.data = null;
          this.formKey = null;
          this.shadowRoot.querySelector("#alerts").textContent = data.unavailable ?
            "HVAC Manager is temporarily unavailable." : "HVAC Manager view version is unsupported.";
          this.shadowRoot.querySelector("#data").replaceChildren();
          this.shadowRoot.querySelector("#plot-options").hidden = true;
          this.returnStatus = null;
          this.returnUpdateAt = null;
          this.returnBusy = false;
          this.renderReturnLearning();
          this.clearCharts();
          this.shadowRoot.querySelector("#details").replaceChildren();
          this.shadowRoot.querySelector("#actions").replaceChildren();
          return;
        }
        this.receiveSnapshot(data);
        if (this.ha.user?.is_admin && (!this.returnUpdateAt || Date.now() - this.returnUpdateAt >= 60000)) {
          this.requestReturnLearning("status");
        }
      }, msg);
      if ((this.generation || 0) !== generation) unsubscribe();
      else this.unsubscribe = unsubscribe;
    } catch (error) {
      if ((this.generation || 0) !== generation) return;
      this.shadowRoot.querySelector("#alerts").textContent = error.message;
      this.data = null;
      this.formKey = null;
      this.clearCharts();
      this.shadowRoot.querySelector("#plot-options").hidden = true;
      for (const id of ["#data", "#details", "#actions", "#return-learning"]) {
        this.shadowRoot.querySelector(id).replaceChildren();
      }
      this.connected = false;
    }
  }

  async service(name, data = {}) {
    if (!this.data) return;
    const feedback = this.shadowRoot.querySelector(".message");
    try {
      await this.ha.callService("hvac_manager", name, {...data, entry_id: this.data.entry_id});
      feedback.textContent = "Request sent.";
    } catch (error) {
      feedback.textContent = error.message;
    }
  }

  renderReturnLearning() {
    const container = this.shadowRoot.querySelector("#return-learning");
    const openResidents = new Set(Array.from(container.querySelectorAll?.("details[open]") ?? [],
      (details) => details.dataset.resident));
    updateRows(container,returnLearningHtml(
      this.returnStatus, this.returnMessage ?? "", this.returnBusy, openResidents));
  }

  async requestReturnLearning(action, options = {}) {
    if (!this.data || !this.ha?.user?.is_admin || !this.ha.callWS || this.returnBusy) return;
    const request = this.returnRequest = (this.returnRequest ?? 0) + 1;
    const generation = this.generation;
    const entry = this.data.entry_id;
    const current = () => request === this.returnRequest && generation === this.generation &&
      this.ha?.user?.is_admin && this.data?.entry_id === entry;
    this.returnUpdateAt = Date.now();
    if (action !== "status") {
      this.returnBusy = true;
      this.returnMessage = action === "replay" ? "Reading Recorder history…" : "Saving…";
      this.renderReturnLearning();
    }
    try {
      const result = await this.ha.callWS({type: "hvac_manager/return_learning", entry_id: entry, action, ...options});
      if (!current()) return;
      this.returnStatus = result;
      this.returnMessage = action === "status" ? "" : action === "replay" ? "Recorder preview added." : "Saved.";
    } catch (error) {
      if (!current()) return;
      this.returnMessage = error.message;
    }
    this.returnBusy = false;
    this.renderReturnLearning();
  }

  submit(event) {
    event.preventDefault();
    const form = event.composedPath()[0];
    const fields = new FormData(form);
    const target = Number(fields.get("target"));
    if (form.id === "hold") {
      const duration = fields.get("duration");
      this.service("set_hold", {target, tag: fields.get("tag"), ...(duration ? {duration: Number(duration)} : {})});
    } else if (form.id === "ready") {
      const input = fields.get("time");
      const due = new Date(input);
      if (Number.isNaN(due.valueOf())) return;
      this.service("set_ready_by", {target, time: due.toISOString()});
    }
  }

  click(event) {
    const button = event.composedPath().find((node) => node instanceof HTMLButtonElement && node.dataset.action);
    if (!button) return;
    const {action, id} = button.dataset;
    if (action === "return_learning") {
      const {command, mode, resident, weekday} = button.dataset;
      if (["forget", "reset"].includes(command) &&
          !window.confirm(command === "forget" ? "Forget this resident’s return history and approvals?"
            : "Reset all return history and approvals?")) return;
      this.requestReturnLearning(command, {
        ...(mode ? {mode} : {}), ...(resident ? {resident} : {}), ...(weekday ? {weekday} : {}),
      });
    } else if (action === "release_peak") {
      if (window.confirm("Release this mandatory peak interval for its remaining time?")) {
        this.service(action, {event_id: id});
      }
    } else if (action === "undo_learning") {
      if (id !== "reset" || window.confirm("Reset all learned comfort preferences?")) {
        this.service(action, {change_id: id});
      }
    } else if (action === "resume") {
      const mode = this.shadowRoot.querySelector("#resume-mode");
      this.service("resume", mode ? {release_manual_off: true, mode: mode.value} : {});
    }
  }

  clearCharts() {
    this.pendingView = false;
    this.chartPending = false;
    this.shadowRoot.querySelector("#charts")?.replaceChildren();
    this.dayResize?.disconnect();
    this.shadowRoot.querySelector("#legacy").replaceChildren();
    this.plotly = null;
  }

  renderCharts(data) {
    const charts = this.shadowRoot.querySelector("#charts");
    if (charts.firstElementChild && charts.getBoundingClientRect().bottom < 0) {
      this.chartPending = true;
      this.dayResize?.disconnect();
    } else {
      this.chartPending = false;
      dayPanel(this,charts);
    }
    const container = this.shadowRoot.querySelector("#legacy");
    const extra = this.shadowRoot.querySelector("#plot-options");
    extra.hidden = this.chartEngine !== "plotly" || this.plotlyFailed === true || !customElements.get("plotly-graph");
    if (this.chartEngine === "plotly" && !this.plotlyFailed) {
      if (!extra.open && !extra.hidden) return;
      if (customElements.get("plotly-graph")) {
        const hass = {...this.ha, hvacManagerChart: plotlyData(data)};
        if (this.plotly) {
          this.plotly.hass = hass;
          return;
        }
        const card = document.createElement("plotly-graph");
        this.plotly = card;
        card.hass = hass;
        Promise.resolve().then(() => card.setConfig(plotlyConfig(data.groups))).catch(() => {
          if (this.plotly !== card) return;
          this.plotlyFailed = true;
          this.clearCharts();
          if (this.data) this.renderCharts(chartData(this.data));
        });
        container.innerHTML = `<section><h2>Measured and forecast conditions</h2>
          <p class="muted chart-key">Chicago time. The vertical marker shows now. Blue shading marks a hold and amber marks a protected peak interval. Drag to zoom. Click a legend item to toggle its series.</p></section>`;
        container.firstElementChild.append(card);
        return;
      }
      if (!this.waitingForPlotly) {
        this.waitingForPlotly = true;
        customElements.whenDefined("plotly-graph").then(() => {
          if (this.isConnected && this.data) this.renderCharts(chartData(this.data));
        });
      }
    }
    this.plotly = null;
    container.replaceChildren();
  }

  render() {
    const {actual, mode, status, fault, forecast, peaks, plan, model, totals, rates, presence,
      commissioning, learning, stage_recovery: stageRecovery,
      providers, shadow_recovery: shadow, shadow_experiments: experiments,
      manual_off: manualOff} = this.data;
    const now = ms(actual.now);
    const ac = actual.thermostat;
    const active = peaks.some((p) => !p.released && ms(p.protect_from) <= now && now < ms(p.end));
    const steps = plan?.steps ?? [];
    const electricity = steps.length && steps.every(s => s.electric_cost != null) ?
      steps.reduce((total,s) => total + s.electric_cost,0) : null;
    const gas = steps.length && steps.every(s => s.gas_cost != null) ?
      steps.reduce((total,s) => total + s.gas_cost,0) : null;
    const rateRows = [...rates.gas, ...rates.gas_future].map((r) => `<tr>
      <td>${escape(r.component.replaceAll("_"," "))}</td><td>${escape(r.rate)} ${escape(r.unit)}</td>
      <td>${escape(r.effective_from)}</td><td>${escape(r.verification_status)}
      ${r.retrieved_at ? " · " + labelTime(r.retrieved_at) : ""}</td></tr>`).join("");
    const forecastRows = forecast.slice(0,24).filter(f => f.condition || f.price != null ||
      f.precipitation != null || f.wind != null).map((row) => `<tr><td>${labelTime(row.start)}</td>
      <td>${escape(row.condition ?? "Unavailable")}</td><td>${fixed(row.precipitation)} %</td>
      <td>${fixed(row.wind)} mph</td><td>${fixed(row.price == null ? null : row.price*100)} ¢/kWh</td>
      <td>${escape(row.price_quality)}</td></tr>`).join("");
    const eventRows = peaks.map((p) => `<p>${labelTime(p.start)} to ${labelTime(p.end)}
      · ${escape(p.sources.join(", "))}${p.late ? " · Declared after stop lead" : ""}${p.released ? " · Released" : ""}
      ${!p.released && ms(p.protect_from) <= now && now < ms(p.end) ?
        `<button data-action="release_peak" data-id="${escape(p.id)}">Release this hour</button>` : ""}</p>`).join("");
    const learned = Object.entries(learning.preferences).map(([key,pref]) => {
      const change = learning.changes.filter((c) => c.key === key).at(-1);
      const dates = pref.evidence.map((e) => e.day).join(", ");
      const deadline = pref.ready_minute == null ? "Unavailable" :
        `${String(Math.floor(pref.ready_minute/60)).padStart(2,"0")}:${String(pref.ready_minute%60).padStart(2,"0")}`;
      return `<p>${escape(key.replaceAll("/", " · "))} · ${fixed(pref.boundary)} °F · Ready by ${deadline} Chicago
        · Evidence ${escape(dates)} · Added estimated cost ${money(pref.added_cost)}
        ${change ? `<button data-action="undo_learning" data-id="${escape(change.id)}">Undo</button>` : ""}</p>`;
    }).join("");
    const upcoming = steps[0];
    const priced = (key, format) => totals[key] == null && totals.known?.[key] != null ?
      `${format(totals.known[key])} (partial)` : format(totals[key]);
    const coverageRows = [["electric", "Electricity", "kWh"], ["gas", "Gas", "therms"]]
      .flatMap(([fuel, name, unit]) => {
        const coverage = totals.coverage?.[fuel];
        if (!coverage) return [];
        return [
          ...(coverage.unpriced_energy > 0 ? [[`${name} without a rate`,
            `${fixed(coverage.unpriced_energy, 3)} ${unit}`]] : []),
          ...(coverage.unknown_minutes > 0 ? [[`${name} with unknown usage`,
            `${fixed(coverage.unknown_minutes)} min`]] : []),
        ];
      });
    const plannedCost = (amount) => manualOff ? "Manual Off" : money(amount);
    const readiness = actual.ready ? plan?.readiness ?? "Awaiting plan" : "No Ready by request";
    const recoveryRows = [1, 2].map((stage) => {
      const stats = stageRecovery?.[stage];
      if (!stats) return [`Stage ${stage} observed warming`, "No qualifying data"];
      const [low, high] = stats.outdoor_mean_range;
      const outdoors = low === high ? fixed(low) : `${fixed(low)}–${fixed(high)}`;
      return [`Stage ${stage} observed warming`,
        `${fixed(stats.median_rise_per_hour)} °F/h median · ${stats.windows} ${stats.windows === 1 ? "window" : "windows"} · ${outdoors} °F outdoors`];
    });
    updateRows(this.shadowRoot.querySelector("#alerts"), `
      ${manualOff ? '<div class="banner" role="alert">Manual Off is active. Open Controls to resume.</div>' : ""}
      ${this.data.owned_pause ? '<div class="banner">HVAC Manager has paused operation.</div>' : ""}
      ${fault ? `<div class="banner fault" role="alert">${escape(fault)}</div>` : ""}
      ${active ? `<div class="banner" role="alert">Mandatory peak · temperature protection is suspended during
        mandatory curtailment. ${mode === "automatic" && commissioning.peak_verified ?
          "Off is requested." : "Peak control is inactive in the current commissioning state."}</div>` : ""}
      ${plan?.violations?.[2] > 0 ? `<div class="banner" role="alert">
        A planned peak is predicted to exceed the 65–86 °F outer range.</div>` : ""}
    `);
    updateRows(this.shadowRoot.querySelector("#data"), `
      <div class="grid"><section><h2>Thermostat</h2><dl>${list([
        ["Controller", mode + " · " + status], ["Actual mode / action", `${ac.mode} / ${ac.action ?? "unavailable"}`],
        ...(presence && presence.state !== "disabled" ? [
          ["Household presence (observation only)", `${presence.state} · ${presence.reason}`],
        ] : []),
        ["Indoor", lastReading(this.data,"air")],
        ["Humidity", lastReading(this.data,"rh")],
        ["Target", ac.target != null ? `${fixed(ac.target)} °F` :
          ac.low != null && ac.high != null ? `${fixed(ac.low)}–${fixed(ac.high)} °F` : "Unavailable"],
        ["Fan", ac.fan ?? "Unavailable"], ["Manual Off", manualOff ? "Explicit resume required" : "Clear"],
        ["Pending command", this.data.pending?.demand.mode ?? "None"],
        ["Last acknowledged", this.data.acknowledged?.demand.mode ?? "Unavailable"],
        ["First planned step", upcoming ? upcoming.demand.mode + " · " + upcoming.demand.reason : "Unavailable"],
        ["Hold ends", actual.hold ? labelTime(actual.hold.end) : "No hold"],
      ])}</dl><p class="muted">Circulation and accessory draw are unverified.${commissioning.fan_auto_available ? "" :
        " Fan Auto availability is unverified."}</p></section>
      <section><h2>Estimated cost</h2><dl>${list([
        ["Today / plan remainder", `${priced("cost", money)} / ${plannedCost(plan?.cost)}`],
        ["Electricity at configured rates", `${priced("electric", money)} / ${plannedCost(electricity)}`],
        ["Furnace gas", `${priced("gas", money)} / ${plannedCost(gas)}`],
        ["Observed-action estimate", `${priced("kwh", v => fixed(v,2) + " kWh")} · ${priced("therms", v => fixed(v,2) + " therms")}`],
        ...coverageRows,
        ...(totals.assumed_blower_power_minutes > 0 ? [
          ["Blower run-on", `${fixed(totals.assumed_blower_power_minutes)} min · estimated power`],
        ] : []),
        ["Marginal gas", rates.gas_price == null ? "Unavailable" : money(rates.gas_price) + "/therm"],
        ["Price tier", actual.tier],
        ["Current / expected hourly price", [rates.current_running,rates.current_expected]
          .map(v => fixed(v == null ? null : v*100)).join(" / ") + " ¢/kWh"],
        ["Comparable baseline", plannedCost(plan?.baseline)],
      ])}</dl><p class="muted">${escape(totals.quality)}. ${manualOff ? "Planning is paused by Manual Off." : escape(plan?.quality ?? "")}</p></section>
      <section><h2>Readiness and confidence</h2><dl>${list([
        ["Requested ready by", actual.ready ? labelTime(actual.ready.time) : "No request"],
        ...(actual.ready ? [
          ["Nominal / slower recovery", labelTime(plan?.nominal) + " / " + labelTime(plan?.conservative)],
          ["Readiness exposure", plan?.readiness_error == null ? "Unavailable" : fixed(plan.readiness_error) + " °F·min predicted"],
        ] : []),
        ["Readiness", readiness], ["Heating response", model.heating ? "Fitted estimate" : "Unverified"],
        ["Cooling response", model.cooling ? "Fitted estimate" : "Unverified"], ["Moisture model", model.moisture],
        ["Held-out error", Object.entries(model.errors).map(([k,v]) => k+" "+fixed(v,2)+" °F").join(", ") || "Unavailable"],
        ["Peak outer-bound exposure", plan ? fixed(plan.violations[2]) + " °F·min predicted" : "Unavailable"],
        ["Observed temperature exposure", fixed(totals.temperature_degree_minutes) + " °F·min"],
        ["Observed above 60% RH", fixed(totals.humid_minutes) + " min"],
        ["Observed action time", Object.entries(totals.minutes ?? {}).map(([k,v]) => k+" "+fixed(v)+" min").join(", ") || "Unavailable"],
        ["Heating stage time", Object.entries(totals.stages ?? {}).map(([k,v]) => k+" "+fixed(v)+" min").join(", ") || "Unavailable"],
        ...(totals.estimated_stage1_minutes > 0 ? [
          ["Stage 1 time estimated at startup", fixed(totals.estimated_stage1_minutes) + " min"],
        ] : []),
        ...recoveryRows,
      ])}</dl></section>
      ${shadow && shadow.status !== "disabled" ? `<section><h2>Shadow recovery</h2>
        <p class="muted">Hypothetical schedules and model estimates</p>
        <dl>${list(shadowRecoveryRows(shadow))}</dl></section>` : ""}
      ${experiments ? `<section><h2>Shadow validation</h2><dl>${list(experimentRows(experiments))}</dl></section>` : ""}
      </div>`);
    this.renderCharts(chartData(this.data));
    const details = this.shadowRoot.querySelector("#details");
    updateRows(details, `
      <div class="grid"><section><h2>Peak intervals</h2>${eventRows || "<p>No declared intervals.</p>"}
        ${Object.entries(totals.events ?? {}).map(([id, phases]) => `<p>${labelTime(id)} ·
          ${Object.entries(phases).map(([name,value]) => escape(name) + " " + money(value)).join(" · ")}</p>`).join("")}
        ${commissioning.peak_verified ? "" : "<p>Verify provider reports and resolve any upstream cap that can suppress a later billing hour before enabling peak control.</p>"}
      </section><section><h2>Input quality</h2><dl>${list(Object.entries(actual.quality))}</dl>
      ${Object.keys(providers ?? {}).length ? `<h3>Selected providers</h3><dl>${list(Object.entries(providers).map(
        ([key, row]) => [({thermostat: "Control", stage_source: "Heating stage", weather: "Hourly weather", pjm: "PJM", comed: "ComEd"})[key] ?? key,
          [row.state, row.provenance, row.reason, row.age_seconds == null ? null : `${fixed(row.age_seconds / 60, 0)} min since HA report`,
            row.upstream_age_seconds == null ? null : `${fixed(row.upstream_age_seconds / 60, 0)} min since provider update`,
            row.limitation].filter(Boolean).join(" · ")]
      ))}</dl>` : ""}
      ${commissioning.masked_price ? "<p>Raw supply is missing for a combined price slot. Repair the upstream template.</p>" : ""}
      ${commissioning.run_on_verified ? "" : "<p>Provisional ten-minute peak stop lead.</p>"}
      </section></div>
      <section><h2>Learned comfort</h2>${learned || "<p>No preferences learned yet.</p>"}
        ${learned ? '<button data-action="undo_learning" data-id="reset">Reset learning</button>' : ""}</section>
      <section><h2>Nicor marginal components</h2><div class="scroll"><table>
        <thead><tr><th>Component</th><th>Rate</th><th>Effective</th><th>Verification</th></tr></thead>
        <tbody>${rateRows}</tbody></table></div></section>
      <section><h2>Hourly forecast</h2><div class="scroll"><table>
        <thead><tr><th>Chicago</th><th>Weather</th><th>Precipitation</th><th>Wind</th><th>Combined</th><th>Quality</th></tr></thead>
        <tbody>${forecastRows}</tbody></table></div></section>`);
    const actions = this.shadowRoot.querySelector("#actions");
    const formKey = JSON.stringify([manualOff, ac.modes]);
    if (formKey === this.formKey) return;
    this.formKey = formKey;
    actions.innerHTML = `<div class="grid"><form id="hold"><h2>Temperature hold</h2>
      <label>Target (°F)<input name="target" type="number" step="0.1" min="45" max="95" required></label>
      <label>Minutes (optional)<input name="duration" type="number" min="5" max="1440"></label>
      <label>Preference<select name="tag"><option value="temporary">Temporary</option><option value="learn">Learn</option></select></label>
      <button>Set hold</button></form><form id="ready"><h2>Ready by</h2>
      <label>Target (°F)<input name="target" type="number" step="0.1" min="45" max="95" required></label>
      <label>Date and time in your device timezone<input name="time" type="datetime-local" required></label>
      <button>Set readiness</button></form><section><h2>Resume</h2>
      ${manualOff ? `<label>Thermostat mode<select id="resume-mode">
        ${ac.modes.filter(m => ["heat","cool","heat_cool","auto"].includes(m))
          .map(m => `<option value="${escape(m)}">${escape(m)}</option>`).join("")}</select></label>` : ""}
      <button data-action="resume">${manualOff ? "Release Manual Off and resume" : "Clear hold and resume"}</button>
      </section></div>`;
  }
}

if (!customElements.get("hvac-manager-panel")) {
  customElements.define("hvac-manager-panel", HVACManagerView);
  customElements.define("hvac-manager-card", class extends HVACManagerView {});
  window.customCards = window.customCards || [];
  window.customCards.push({type: "hvac-manager-card", name: "HVAC Manager", description: "HVAC Manager dashboard"});
}

// Register even if a browser loaded a cached copy of the standard card first.
if (!customElements.get("hvac-manager-plotly-card")) {
  customElements.define("hvac-manager-plotly-card", class extends HVACManagerView {
    setConfig(config) { super.setConfig({...config, chart_engine: "plotly"}); }
  });
  window.customCards = window.customCards || [];
  window.customCards.push({type: "hvac-manager-plotly-card", name: "HVAC Manager (Plotly)",
    description: "HVAC Manager dashboard with interactive charts"});
}
