const assert = require("node:assert/strict");
const test = require("node:test");
const vm = require("node:vm");
const fs = require("node:fs");
const source = fs.readFileSync(__dirname + "/../custom_components/hvac_manager/frontend/hvac-manager.js","utf8");
const ui = {HTMLElement: class {}, window:{}, customElements:{get(){},define(){}}};
vm.runInNewContext(source,ui);

test("Chicago days include spring and autumn DST transitions",()=>{
  for(const [date,count] of [["2026-03-08",23],["2026-11-01",25],["2026-12-18",24]]){
    const [a,b]=ui.dayBounds(Date.parse(date+"T17:00Z"));
    assert.equal((b-a)/3600000,count);
  }
});

test("Older RH keeps its timestamp",()=>{
  const data={actual:{now:"2026-12-18T18:00Z",humidity:null,quality:{humidity:"stale"}},
    dashboard:{last:{rh:[Date.parse("2026-12-18T16:00Z")/1000,38]}}};
  assert.match(ui.lastReading(data,"rh"),/38.0 % RH.*120 min ago.*last known, stale/);
  assert.equal(data.actual.humidity,null);
});

test("Signed prices, planned fan, projected target and expiry",()=>{
  const now="2026-12-18T18:00Z", end="2026-12-18T18:05Z";
  const data={actual:{now},history:[],forecast:[{start:now,end,price:-0.04,da:0}],
    totals:{electricity_hours:{"2026-12-18T17:00Z":{rate:-0.03}}},
    plan:{valid_until:end,steps:[{start:now,end,demand:{target:68},action:"idle",cost:0,fan_tail_minutes:2}]}};
  const d=ui.dailyData(data);
  assert.equal(d.rates[0][2],-3);
  assert.equal(d.expected[0][1],-4);
  assert.equal(d.dayAhead[0][1],0);
  assert.equal(d.predicted[0][2],"fan");
  assert.equal(d.predicted[1][2],"idle");
  assert.equal(d.predicted[0][1],12+2/60);
  assert.equal(d.target[0][1],68);
  data.actual.now=end;
  assert.equal(ui.dailyData(data).predicted.length,0);
});

test("Summary distinguishes complete, partial and missing simulation coverage",()=>{
  const day={start:Date.parse("2026-12-19T06:00Z"), at:13,n:24,span:row=>row,ahead:[]};
  assert.equal(ui.projectionLabel(day),"unavailable");
  day.ahead=[[13,14],[14,24]];
  assert.equal(ui.projectionLabel(day),"to midnight");
  day.ahead=[[13,14],[15,24]];
  assert.equal(ui.projectionLabel(day),"partial");
  day.ahead=[[13,14.5]];
  assert.equal(ui.projectionLabel(day),"to 2:30 PM");
});

test("Indoor summary flags held values while keeping a measured zero",()=>{
  const data={actual:{now:"2026-12-19T19:00Z",humidity:0,quality:{humidity:"fresh"}}};
  assert.equal(ui.indoorReading(data,"rh").value,"0.0 % RH");
  assert.equal(ui.indoorReading(data,"rh").stale,false);
  data.actual.humidity=null;
  assert.equal(ui.indoorReading(data,"rh").value,"Unavailable");
  data.dashboard={last:{rh:[Date.parse("2026-12-19T17:00Z")/1000,42]}};
  data.actual.quality.humidity="stale";
  assert.equal(ui.indoorReading(data,"rh").stale,true);
  assert.match(ui.indoorReading(data,"rh").report,/120 min ago.*last known, stale/);
});

test("Performance separates exclusions, zero error, no evidence and partial spend",()=>{
  const row={minutes:30,matched:1,absolute:0,signed:0,persistence:0.5,different:2,unverified:3,gap:4,pending:5};
  const data={performance:[row],totals:{known:{cost:1.2}}};
  const text=ui.performancePanel(data);
  assert.match(text,/1 of 10 matched/);
  assert.match(text,/5 pending/);
  assert.match(text,/0.00 °F/);
  assert.match(text,/\$1.20 · partial/);
  data.performance=[{...row,matched:0,absolute:null,signed:null,persistence:null}];
  assert.match(ui.performancePanel(data),/Waiting for matched operation/);
  delete data.performance;
  assert.match(ui.performancePanel(data),/unavailable on this backend/);
});


test("Cooling evidence disappears on withdrawal and never invents a peak credit",()=>{
  const study={status:"precool",draws:20,selected:{mean_cost:.8,offset_f:2,successes:19},reference:{mean_cost:1.3}};
  const shown=ui.coolingPanel(study);
  assert.match(shown,/19 of 20/);
  assert.ok(shown.includes("$0.50"));
  assert.match(shown,/Unpriced/);
  study.status="missing_quote";
  assert.doesNotMatch(ui.coolingPanel(study),/19 of 20|0.50/);
  assert.equal(ui.coolingPanel(null),"");
});

test("Conditions keeps outdoor observations and the actual thermostat target separate from forecasts",()=>{
  const now="2026-12-28T17:15Z", time=Date.parse(now)/1000-300;
  const data={actual:{now},history:[{time,outdoor:41,outdoor_rh:75,target:67}],
    dashboard:{series:{wind:[[time,2]]}},forecast:[{start:"2026-12-28T18:00Z",end:"2026-12-28T19:00Z",temperature:42,humidity:69}],totals:{}};
  const d=ui.dailyData(data);
  assert.equal(d.observed("outdoor")[0][1],41);
  assert.equal(d.observed("outdoor_rh")[0][1],75);
  assert.equal(d.observed("target")[0][1],67);
  assert.equal(d.weather("humidity")[0][1],69);
});

test("Shadow separates strict, practical and retrospective scoring and door energy",()=>{
  const row={minutes:30,matched:2,pending:1,active:1,inferred:1,door:1,absolute:.125,signed:-.1,
    persistence:.5,raw:.205,adjusted:.208,impact:.004,excluded:{contact:3,timing:2}};
  const data={totals:{},shadow_accuracy:{practical:[row],replay:[row],doors:{seconds:3.2,loss:19,gain:0,latent:-3,width:12,height:80,efficiency:95}}};
  const text=ui.performancePanel(data);
  for(const label of ["Strict forecast","Practical forecast","Thermal replay","3.2 contact-seconds","19 BTU lost",
      "3 contact unavailable","2 different timing","0.205 → 0.208","1 with estimated startup"]) assert.ok(text.includes(label),label);
});
