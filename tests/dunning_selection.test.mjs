import test from "node:test";
import assert from "node:assert/strict";
import {
  currentDunningSelection, dunningOverview, nextDunningCase, startDunningSelection,
} from "../hausverwaltung/public/js/dunning_selection.mjs";

function tabStorage() {
  const values = new Map();
  return {
    setItem: (key, value) => values.set(key, value),
    getItem: (key) => values.get(key),
    removeItem: (key) => values.delete(key),
  };
}
const queryOf = (url) => new URL(url, "http://localhost").searchParams;
const rows = [
  { party: "MV-A", belegnummer: "RE,A" },
  { party: "MV-B", belegnummer: "RE/B & C" },
  { party: "MV-A", belegnummer: "RE%A" },
  { party: "MV-A", belegnummer: "RE,A" },
];
test("a run keeps selected invoices separate per debtor, including across reloads", () => {
  const tab = tabStorage();
  const first = queryOf(startDunningSelection(rows, tab, "run-1"));
  assert.equal(first.get("party"), "MV-A");
  assert.deepEqual(first.getAll("invoice"), ["RE,A", "RE%A"]);
  assert.equal(currentDunningSelection(first, tab).cases.length, 2);
  const second = queryOf(nextDunningCase(first, tab));
  assert.equal(second.get("party"), "MV-B");
  assert.deepEqual(second.getAll("invoice"), ["RE/B & C"]);
  assert.equal(currentDunningSelection(first, tab), null);
  assert.equal(nextDunningCase(second, tab), dunningOverview);
  assert.equal(currentDunningSelection(second, tab), null);
});

test("old links and another tenant cannot advance a newer run", () => {
  const tab = tabStorage();
  const old = queryOf(startDunningSelection(rows, tab, "old"));
  const active = queryOf(startDunningSelection(rows, tab, "active"));
  assert.equal(nextDunningCase(old, tab), dunningOverview);
  const changed = new URLSearchParams(active);
  changed.set("party", "MV-B");
  assert.equal(nextDunningCase(changed, tab), dunningOverview);
  assert.equal(currentDunningSelection(active, tab).index, 0);
});

test("incomplete or empty selections never open an unrelated debtor", () => {
  const tab = tabStorage();
  assert.throws(() => startDunningSelection([], tab, "r"));
  assert.throws(() => startDunningSelection([{ party: "MV-A" }], tab, "r"));
});
