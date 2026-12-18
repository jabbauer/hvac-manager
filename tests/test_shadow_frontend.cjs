const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const bundle = path.join(__dirname, "../custom_components/hvac_manager/frontend/hvac-manager.js");
const elements = new Map();
vm.runInNewContext(fs.readFileSync(bundle, "utf8"), {
  HTMLElement: class {},
  window: {},
  customElements: {get: name => elements.get(name), define: (name, type) => elements.set(name, type)},
});

const now = "2032-01-06T16:00:00Z";
const presence = {state: "frozen", quality: "uncertain", reason: "Vacancy evidence lost"};
const result = {
  selected: {setback: 67, strategy: "direct", start: "2032-01-06T18:30:00Z"},
  comparison: {chosen: "recovery", evaluated: 197, eligible: 197, horizon: "2032-01-07T22:00:00Z",
    candidates: [{name: "reference", cost: 2.72}, {name: "recovery", cost: 2.63, savings: 0.09}]},
};

for (const name of ["hvac-manager-panel", "hvac-manager-card"]) {
  test(`${name} withdraws economics on frozen input loss and renders recovery`, () => {
    const element = Object.create(elements.get(name).prototype);
    const nodes = new Map();
    element.shadowRoot = {querySelector(id) {
      if (!nodes.has(id)) nodes.set(id, {});
      return nodes.get(id);
    }};
    element.renderCharts = () => {};
    element.data = {
      actual: {now, thermostat: {mode: "heat", action: "idle", modes: []}, quality: {}},
      mode: "shadow", status: "Monitoring", forecast: [], peaks: [], history: [], model: {errors: {}},
      heating_backfill: {"2032-01-01": {minutes: 60, kwh: 0.4, therms: 0.5, cost: 123.45}},
      heating_backfill_unallocated: 2,
      totals: {}, rates: {gas: [], gas_future: []}, commissioning: {}, learning: {preferences: {}, changes: []},
    };
    const render = (fields) => {
      element.data.shadow_recovery = {presence, status: "frozen", ...fields};
      element.render();
      return nodes.get("#data").innerHTML;
    };

    const initial = render({result, economic_valid: true});
    assert.doesNotMatch(initial, /Reconstructed heating costs|123\.45|source intervals/);
    assert.match(initial, /Estimated savings<\/dt><dd>\$0\.09/);
    const priceLoss = render({result: {...result, comparison: {...result.comparison,
      candidates: result.comparison.candidates.map(row => ({...row, cost: null, savings: null}))}},
    economic_valid: false, suppression_reason: "Savings withdrawn after changes to electricity prices."});
    assert.match(priceLoss, /Proposed recovery start/);
    assert.match(priceLoss, /Savings withdrawn after changes to electricity prices/);
    assert.doesNotMatch(priceLoss, /\$0\.09|\$2\.63|\$2\.72/);

    const weatherLoss = render({result: null, economic_valid: false,
      suppression_reason: "Comparison withdrawn after changes to weather coverage."});
    assert.match(weatherLoss, /proposal unavailable/);
    assert.match(weatherLoss, /Comparison withdrawn after changes to weather coverage/);
    assert.doesNotMatch(weatherLoss, /last proposal held|Proposed recovery start|\$0\.09/);
    assert.match(render({status: "evaluated", result, economic_valid: true}), /Comparison complete.*Estimated savings<\/dt><dd>\$0\.09/s);

    element.data.shadow_experiments = {
      calibration: {status: "inactive", reason: "insufficient_independent_calls", recorded_calls: 3,
        training_calls: {1: 2, 2: 0}},
      prices: {status: "inactive", reason: "insufficient_matched_price_pairs", hours: 19},
      risk: {status: "unavailable", reason: "insufficient_aligned_held_out_blocks"},
    };
    const sparse = render({result: null});
    assert.match(sparse, /Shadow validation.*inactive · insufficient independent calls.*Stage 1 \/ Stage 2<\/dt><dd>2 \/ 0/s);
    assert.match(sparse, /Scenario risk<\/dt><dd>unavailable · insufficient aligned held out blocks/);
    element.data.shadow_experiments.risk = {status: "active", requested: 20, completed: 20, blocks: 32,
      holdout_start: 1955772000,
      selected: "recovery", candidates: {recovery: {nominal_cost: -0.1, mean_cost: 0.08, worst_decile_cost: 0.20,
        downside: 0.12, risk_score: 0.11, success: 0.9, successes: 18}}};
    const independentRisk = render({result});
    assert.match(independentRisk, /Learned prices<\/dt><dd>inactive · insufficient matched price pairs.*Scenario risk<\/dt><dd>active/s);
    assert.match(independentRisk, /20 \/ 20 common scenarios · 32 aligned residual blocks/);
    assert.match(independentRisk, /Scenario holdout begins<\/dt><dd>Dec 23, 12:00 AM Chicago/);
    assert.match(independentRisk, /Nominal -\$0\.10.*downside \$0\.12.*risk score \$0\.11.*90% success \(18 \/ 20\)/s);

    const riskReference = render({status: "evaluated",
      suppression_reason: "Scenario risk favors the occupied reference.",
      result: {selected: null, comparison: {...result.comparison, chosen: "reference"}}});
    assert.match(riskReference, /Proposed recovery start<\/dt><dd>Occupied baseline/);
    assert.match(riskReference, /Estimated savings<\/dt><dd>Scenario risk favors the occupied reference/);
    assert.doesNotMatch(riskReference, /No lower-cost comparable schedule/);

    element.data.shadow_experiments = {staging: {status: "unavailable", reason: "staging_changes_ranking_or_readiness", outcomes: [
      {rule: "temperature", reverse: "off", chosen: "reference"}, {rule: "runtime", reverse: "off", chosen: "recovery-9"},
    ]}};
    const withheld = render({status: "evaluated", economic_valid: false,
      suppression_reason: "Plausible staging rules disagree on schedule ranking or deadline readiness.",
      result: {selected: null, comparison: {...result.comparison, chosen: "reference", disposition: "staging_unverified"}}});
    assert.match(withheld, /Staging sensitivity unresolved.*Occupied reference retained.*Plausible staging rules disagree/s);
    assert.match(withheld, /temperature · reverse off.*Occupied reference.*runtime · reverse off.*recovery-9/s);
    assert.doesNotMatch(withheld, /Proposed recovery start|\$0\.09/);
  });
}
