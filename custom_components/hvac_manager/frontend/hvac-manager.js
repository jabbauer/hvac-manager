const chicago = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/Chicago", month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
});
const labelTime = (value) => value ? chicago.format(new Date(value)) : "Unavailable";
const fixed = (value, places = 1) => value == null ? "Unavailable" : Number(value).toFixed(places);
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
    this.shadowRoot.innerHTML = `<style>${styles}</style><main><h1>HVAC Manager</h1>
      <div id="data" aria-live="off">Connecting to Home Assistant…</div>
      <div id="charts"></div><div id="details"></div>
      <div id="actions"></div><p class="message" role="status"></p></main>`;
    this.shadowRoot.addEventListener("submit", (event) => this.submit(event));
    this.shadowRoot.addEventListener("click", (event) => this.click(event));
  }

  connectedCallback() { this.connect(); }

  disconnectedCallback() {
    this.generation = (this.generation || 0) + 1;
    this.unsubscribe?.();
    this.unsubscribe = null;
    this.connected = false;
  }

  set hass(value) { this.ha = value; this.connect(); }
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
        if (data.schema_version !== 1) {
          this.shadowRoot.querySelector("#data").textContent = "HVAC Manager view version is unsupported.";
          return;
        }
        if (data.unavailable) {
          this.data = null;
          this.formKey = null;
          this.shadowRoot.querySelector("#data").textContent = "HVAC Manager is temporarily unavailable.";
          this.clearCharts();
          this.shadowRoot.querySelector("#details").replaceChildren();
          this.shadowRoot.querySelector("#actions").replaceChildren();
          return;
        }
        this.data = data;
        this.render();
      }, msg);
      if ((this.generation || 0) !== generation) unsubscribe();
      else this.unsubscribe = unsubscribe;
    } catch (error) {
      if ((this.generation || 0) !== generation) return;
      this.shadowRoot.querySelector("#data").textContent = error.message;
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
    if (action === "release_peak") {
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
    this.shadowRoot.querySelector("#charts").replaceChildren();
    this.plotly = null;
  }

  renderCharts(data) {
    const container = this.shadowRoot.querySelector("#charts");
    if (this.chartEngine === "plotly" && !this.plotlyFailed) {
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
    container.innerHTML = `<section><h2>Measured and forecast conditions</h2>${data.groups.map(({title, lines}) =>
      plot(title, lines, data.dates, data.peaks, data.hold)).join("")}</section>`;
  }

  render() {
    const {actual, mode, status, fault, forecast, peaks, plan, model, totals, rates,
      commissioning, learning, stage_recovery: stageRecovery, heating_backfill: backfill,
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
    const backfillRows = Object.entries(backfill ?? {}).sort(([a], [b]) => b.localeCompare(a))
      .map(([day, row]) => [row.through?.slice(11, 16) !== "00:00" && row.through ?
        `${day} through ${row.through.slice(11, 16)}` : day,
        `${fixed(row.minutes)} min · ${fixed(row.kwh, 2)} kWh · ${fixed(row.therms, 2)} therms · ${money(row.cost)}`]);
    this.shadowRoot.querySelector("#data").innerHTML = `
      ${fault ? `<div class="banner fault" role="alert">${escape(fault)}</div>` : ""}
      ${active ? `<div class="banner" role="alert">Mandatory peak · temperature protection is suspended during
        mandatory curtailment. ${mode === "automatic" && commissioning.peak_verified ?
          "Off is requested." : "Peak control is inactive in the current commissioning state."}</div>` : ""}
      ${plan?.violations?.[2] > 0 ? `<div class="banner" role="alert">
        A planned peak is predicted to exceed the 65–86 °F outer range.</div>` : ""}
      <div class="grid"><section><h2>Thermostat</h2><dl>${list([
        ["Controller", mode + " · " + status], ["Actual mode / action", `${ac.mode} / ${ac.action ?? "unavailable"}`],
        ["Indoor", `${fixed(actual.indoor)} °F · ${fixed(actual.humidity)} % RH`],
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
        ...recoveryRows,
      ])}</dl></section>
      ${backfillRows.length ? `<section><h2>Reconstructed heating costs</h2><dl>${list(backfillRows)}</dl>
        <p class="muted">Historical heating estimates. Each total covers the imported runtime for that date.</p></section>` : ""}
      </div>`;
    this.renderCharts(chartData(this.data));
    this.shadowRoot.querySelector("#details").innerHTML = `
      <div class="grid"><section><h2>Peak intervals</h2>${eventRows || "<p>No declared intervals.</p>"}
        ${Object.entries(totals.events ?? {}).map(([id, phases]) => `<p>${labelTime(id)} ·
          ${Object.entries(phases).map(([name,value]) => escape(name) + " " + money(value)).join(" · ")}</p>`).join("")}
        ${commissioning.peak_verified ? "" : "<p>Verify provider reports and resolve any upstream cap that can suppress a later billing hour before enabling peak control.</p>"}
      </section><section><h2>Input quality</h2><dl>${list(Object.entries(actual.quality))}</dl>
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
        <tbody>${forecastRows}</tbody></table></div></section>`;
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
