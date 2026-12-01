const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const test = require("node:test");

const sandbox = { window: {} };
vm.runInNewContext(fs.readFileSync(path.join(__dirname, "mahn-data-adapter.js"), "utf8"), sandbox);
const { recommendationFor, templateAfterSelection, createSubmissionGate } = sandbox.window.MAHN_ADAPTER;
const fallback = (stage) => `stage_${Math.min(4, stage + 1)}`;
const tenant = {
  mahnstufe: 3,
  empf_vorlage: "stage_4",
  posten: [
    { beleg: "NEW", mahnstufe: 0, empf_vorlage: "stage_1" },
    { beleg: "OLD", mahnstufe: 3, empf_vorlage: "stage_4" },
  ],
};

test("selecting only new debt ignores a higher stage on an unselected invoice", () => {
  const result = recommendationFor(tenant, new Set(["NEW"]), fallback);
  assert.equal(result.mahnstufe, 0);
  assert.equal(result.vorlageKey, "stage_1");
});

test("adding and removing an escalated invoice updates the automatic recommendation", () => {
  let selected = new Set(["NEW"]);
  let current = recommendationFor(tenant, selected, fallback).vorlageKey;
  selected.add("OLD");
  current = templateAfterSelection(current, recommendationFor(tenant, selected, fallback).vorlageKey, false);
  assert.equal(current, "stage_4");
  selected.delete("OLD");
  current = templateAfterSelection(current, recommendationFor(tenant, selected, fallback).vorlageKey, false);
  assert.equal(current, "stage_1");
});

test("a deliberately chosen template survives subsequent selection changes", () => {
  const recommended = recommendationFor(tenant, new Set(["NEW"]), fallback).vorlageKey;
  assert.equal(templateAfterSelection("custom_template", recommended, true), "custom_template");
  assert.equal(templateAfterSelection("custom_template", recommended, false), "stage_1");
});

test("an empty selection does not inherit the customer's highest stage", () => {
  const result = recommendationFor(tenant, new Set(), fallback);
  assert.equal(result.mahnstufe, 0);
  assert.equal(result.vorlageKey, "stage_1");
});

test("legacy mock data retains its existing tenant recommendation", () => {
  const result = recommendationFor({ mahnstufe: 1, empf_vorlage: "legacy", posten: [{ beleg: "A" }] }, new Set(["A"]), fallback);
  assert.equal(result.vorlageKey, "legacy");
});

test("concurrent submit clicks create only one letter until its request settles", async () => {
  const submit = createSubmissionGate();
  const busy = [];
  let finish;
  let created = 0;
  const action = () => {
    created++;
    return new Promise((resolve) => { finish = resolve; });
  };
  const first = submit(action, (value) => busy.push(value));
  await submit(action, (value) => busy.push(value));
  assert.equal(created, 1);
  assert.deepEqual(busy, [true]);
  finish("DUN-1");
  assert.equal(await first, "DUN-1");
  assert.deepEqual(busy, [true, false]);
});

test("failed submission releases the gate for a deliberate retry", async () => {
  const submit = createSubmissionGate();
  const busy = [];
  await assert.rejects(submit(async () => { throw new Error("failed"); }, (value) => busy.push(value)), /failed/);
  assert.equal(await submit(async () => "DUN-RETRY", (value) => busy.push(value)), "DUN-RETRY");
  assert.deepEqual(busy, [true, false, true, false]);
});

test("links keep only explicitly selected unpaid invoices, including names with comma and percent", () => {
  const { invoiceSelectionFromUrl, selectedOpenInvoices } = sandbox.window.MAHN_ADAPTER;
  sandbox.URLSearchParams = URLSearchParams;
  const rows = [{ beleg: "SI,1%" }, { beleg: "SI-2" }];
  const select = (query) => [...selectedOpenInvoices(rows, invoiceSelectionFromUrl(query))];
  assert.deepEqual(select("?invoice=SI%2C1%25&invoice=SETTLED"), ["SI,1%"]);
  assert.deepEqual(select("?invoices=SI-2%2CSETTLED"), ["SI-2"]);
  assert.deepEqual(select("?invoices=SETTLED"), []);
  assert.deepEqual(select(""), ["SI,1%", "SI-2"]);
});

test("letter rules use only the selected evidence and never break ties", () => {
  const { letterRecommendationFor, selectedOpenInvoices } = sandbox.window.MAHN_ADAPTER;
  const regular = { brief_anlass_miete: "standard", posten: [
    { beleg: "OPEN", brief_forderungsart: "miete", brief_anlass_zahlung: "offen" },
    { beleg: "PART", brief_forderungsart: "miete", brief_anlass_zahlung: "teilzahlung" },
    { beleg: "UNKNOWN", brief_forderungsart: "miete", brief_anlass_zahlung: null },
  ] };
  const stepped = { ...regular, brief_anlass_miete: "staffelmiete" };
  const rules = { standard: "Standard", teilzahlung: "Partial", staffelmiete: "Stepped" };
  const choose = (tenant, ids, config = rules) => letterRecommendationFor(tenant, new Set(ids), config);

  assert.equal(choose(regular, ["OPEN"]).name, "Standard");
  assert.equal(choose(regular, ["PART"]).name, "Partial");
  assert.equal(choose(stepped, ["OPEN"]).name, "Stepped");
  assert.equal(choose(stepped, ["PART"]).name, undefined);
  assert.match(choose(stepped, ["PART"]).hint, /Teilzahlung und Staffelmiete/);
  assert.equal(choose(regular, ["PART", "OPEN"]).name, undefined);
  assert.equal(choose(regular, ["UNKNOWN"]).name, undefined);
  assert.equal(choose(regular, ["OPEN"], {}).name, undefined);
  assert.equal(choose(regular, ["PART"], { standard: "Standard" }).name, undefined);
  assert.equal(choose({ ...regular, brief_anlass_miete: null }, ["OPEN"]).name, undefined);
  const settled = selectedOpenInvoices(regular.posten, new Set(["SETTLED"]));
  assert.equal(letterRecommendationFor(regular, settled, rules).name, undefined);
});

test("a case-specific letter keeps the dunning stage and uses its own text variables", () => {
  const fee = { name: "mahngebuehr", default: "10" };
  const stage = { dunning_type: "M2", gebuehr: 10, serienbrief_vorlage: "Standard",
    stufen_variablen: [fee, { name: "kontonummer", default: "SENDER" }],
    variablen: [fee, { name: "kontonummer", default: "STANDARD" }, { name: "aus_standard", default: "A" }],
  };
  const letter = { name: "Staffelmiete", variablen: [
    { name: "erhoehung", default: "20" }, { name: "kontonummer", has_path: true },
  ], variablenbelegungen: [] };
  const { stageWithLetter } = sandbox.window.MAHN_ADAPTER;
  assert.equal(stageWithLetter(stage, null), stage);
  const updated = stageWithLetter(stage, letter);
  assert.equal(updated.dunning_type, stage.dunning_type);
  assert.equal(updated.gebuehr, 10);
  assert.equal(updated.serienbrief_vorlage, "Staffelmiete");
  assert.deepEqual([...updated.variablen].map((v) => [v.name, v.default]), [
    ["mahngebuehr", "10"], ["erhoehung", "20"], ["kontonummer", null],
  ]);
  const withStageOverride = { ...stage, stufen_variablen: [fee, { name: "kontonummer", default: "STAGE", configured: true }] };
  assert.equal(stageWithLetter(withStageOverride, letter).variablen.find((v) => v.name === "kontonummer").default, "STAGE");
});

test("preview, draft and final letter send the same explicit template to the server", async () => {
  const calls = [];
  const ctx = { window: { MAHNUNG: { vorlageByKey: { m2: { dunning_type: "M2", serienbrief_vorlage: "Standard" } } } },
    fetch: async (url, opts) => {
      assert.match(url, /\.render_dunning_preview_pdf$/);
      calls.push({ args: JSON.parse(opts.body) });
      return { ok: true, json: async () => ({ message: {} }) };
    },
    frappe: { call: async (req) => { calls.push(req); return {message:{}}; } } };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "mahn-action-handlers.js"), "utf8"), ctx);
  const actions = ctx.window.MAHN_ACTIONS;
  const payload = { vorlageKey:"m2", dunningType:"M2", serienbriefVorlage:"Staffelmiete", belege:["TEST"] };
  await actions.previewDunning(payload);
  await actions.createDunning({...payload, finalize:false});
  await actions.createDunning({...payload, finalize:true});
  for (const {args} of calls) {
    assert.equal(args.serienbrief_vorlage, "Staffelmiete");
    assert.equal(args.dunning_type, "M2");
    assert.equal(args.serienbrief_werte.some((row) => row.variable === "kontonummer"), false);
  }
  assert.deepEqual(calls.slice(1).map((call) => call.args.finalize), [0,1]);

  const stage = { ...payload, serienbriefVorlage: null, expectedStageTemplate: "Standard" };
  await actions.previewDunning(stage);
  await actions.createDunning({ ...stage, finalize: false });
  await actions.createDunning(stage);
  for (const {args} of calls.slice(-3)) {
    assert.equal(args.serienbrief_vorlage, null);
    assert.equal(args.expected_stage_template, "Standard");
  }
});

test("only homogeneous proven claims can trigger a letter recommendation", () => {
  const { letterRecommendationFor } = sandbox.window.MAHN_ADAPTER;
  const tenant = {
    brief_anlass_miete: "staffelmiete",
    posten: [
      { beleg: "RENT", brief_forderungsart: "miete", brief_anlass_zahlung: "offen" },
      { beleg: "BK", brief_forderungsart: "bk_nachzahlung", brief_anlass_zahlung: "teilzahlung" },
      { beleg: "HK", brief_forderungsart: "hk_nachzahlung" },
      { beleg: "OTHER", brief_forderungsart: "sonstige" },
      { beleg: "LEGACY", brief_anlass_zahlung: "teilzahlung", bez: "Staffelmiete" },
    ],
  };
  const rentRules = { staffelmiete: "Staffelbrief", teilzahlung: "Mietteilzahlung" };
  const choose = (ids, rules = rentRules) => letterRecommendationFor(tenant, new Set(ids), rules);
  assert.equal(choose(["RENT"]).name, "Staffelbrief");
  assert.match(choose(["BK"]).hint, /Betriebskosten-Nachforderung/);
  assert.equal(choose(["BK"], { ...rentRules, bk_nachzahlung: "BK-Brief" }).name, "BK-Brief");
  assert.equal(choose(["HK"], { ...rentRules, hk_nachzahlung: "HK-Brief" }).name, "HK-Brief");
  assert.equal(choose(["RENT", "BK"]).name, undefined);
  assert.equal(choose(["BK", "HK"], { bk_nachzahlung: "BK-Brief", hk_nachzahlung: "HK-Brief" }).name, undefined);
  assert.equal(choose(["LEGACY"]).name, undefined);
  assert.match(choose(["OTHER"]).hint, /sonstige Forderungen/);
});
