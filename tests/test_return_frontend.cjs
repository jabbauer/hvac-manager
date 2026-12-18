const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const elements = new Map();
class HTMLButtonElement {
  constructor(dataset) { this.dataset = dataset; }
}
const window = {confirm: () => false};
vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../custom_components/hvac_manager/frontend/hvac-manager.js"), "utf8"), {
  HTMLElement: class {}, HTMLButtonElement, window,
  customElements: {get: name => elements.get(name), define: (name, element) => elements.set(name, element)},
});

const resident = {
  resident: "synthetic", name: "Synthetic <label>", weekday: "mon",
  observed: 12, provisional: 2, rejected: 1, eligible: 8,
  evidence: "unchanged_at_work", rejected_reasons: {tracker_report_stale: 1},
  last_observation: "2032-01-06T16:00:00Z",
  schedule: {mon: "18:00:00", tue: null, wed: "18:00:00"},
  approvals: ["wed"], fixed_deadline: "2032-01-07T00:00:00Z",
  validation: {
    mon: {eligible: false, reason: "low_coverage", samples: 8, coverage: 0.625},
    tue: {eligible: true, samples: 8, coverage: 1},
  },
  forecast: {
    q10: "2032-01-06T22:00:00Z", q50: "2032-01-06T23:00:00Z", q90: "2032-01-07T00:00:00Z",
    deadline: "2032-01-06T22:30:00Z", dates: 8, cohort_minutes: 90, unresolved_dates: 1,
  },
};

for (const name of ["hvac-manager-panel", "hvac-manager-card"]) {
  test(`${name} renders protected forecasts, approvals, and suppressed outcomes`, async () => {
    const element = Object.create(elements.get(name).prototype);
    const sent = [];
    const container = {innerHTML: ""};
    element.shadowRoot = {querySelector: () => container};
    element.data = {entry_id: "fixture-entry"};
    let state = {mode: "off", enabled: false, can_observe: true, replayed: false, residents: []};
    const callWS = async (message) => { sent.push(message); return state; };
    element.ha = {user: {is_admin: false}, callWS};
    await element.requestReturnLearning("status");
    assert.equal(sent.length, 0);
    assert.equal(container.innerHTML, "");
    element.ha.user.is_admin = true;
    await element.requestReturnLearning("status");
    assert.match(container.innerHTML, /Off · Collection paused/);
    assert.doesNotMatch(container.innerHTML, /Typical return/);

    state = {...state, mode: "observe", enabled: true, residents: [resident]};
    await element.requestReturnLearning("mode", {mode: "observe"});
    assert.match(container.innerHTML, /Observe · Collecting local observations/);
    assert.match(container.innerHTML, /Synthetic &lt;label&gt;/);
    assert.match(container.innerHTML, /Typical return.*Empirical Q10–Q90 window/s);
    assert.match(container.innerHTML, /Unchanged at work.*Phone report exceeds the configured age limit/s);
    assert.ok(container.innerHTML.includes("Observed / provisional / rejected / eligible</dt><dd>12 / 2 / 1 / 8"));
    assert.match(container.innerHTML, /Saved schedule · Monday.*Proposed ready by/s);
    assert.match(container.innerHTML, /Fewer than 70% of prospective returns had a forecast/);
    assert.doesNotMatch(container.innerHTML, /Approve Tuesday in Shadow/);

    state = {...state, mode: "suggest", residents: [{...resident,
      forecast: {...resident.forecast, deadline: null, reason: "wide_window"}}]};
    await element.requestReturnLearning("mode", {mode: "suggest"});
    assert.match(container.innerHTML, /The return window exceeds 150 minutes/);
    assert.ok(container.innerHTML.includes("Tuesday</td><td>No saved time"));
    assert.match(container.innerHTML, /Approve Tuesday in Shadow/);
    assert.match(container.innerHTML, /Ignore Wednesday/);
    assert.doesNotMatch(container.innerHTML, /Approve Monday/);

    const click = (dataset) => element.click({composedPath: () => [new HTMLButtonElement({
      action: "return_learning", ...dataset,
    })]});
    click({command: "approve", resident: "synthetic", weekday: "tue"});
    assert.equal(sent.at(-1).weekday, "tue");
    assert.equal(sent.at(-1).resident, "synthetic");
    assert.equal(sent.at(-1).entry_id, "fixture-entry");
    await new Promise(setImmediate);
    click({command: "forget", resident: "synthetic"});
    assert.equal(sent.at(-1).action, "approve");
    window.confirm = () => true;
    click({command: "forget", resident: "synthetic"});
    assert.equal(sent.at(-1).action, "forget");
    window.confirm = () => false;
    await new Promise(setImmediate);
    element.hass = {user: {is_admin: false}, callWS};
    assert.equal(container.innerHTML, "");
  });
}
