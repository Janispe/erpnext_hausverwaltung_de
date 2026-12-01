const STORAGE_KEY = "hv.dunning.selection";
export const dunningOverview = "/app/op-workflow?view=mahnwesen";

function caseUrl(run) {
  const item = run.cases[run.index];
  const query = new URLSearchParams({ party: item.party, run: run.id });
  for (const invoice of item.invoices) query.append("invoice", invoice);
  return "/desk/mahnung-workflow?" + query;
}

export function startDunningSelection(rows, storage, id) {
  const byParty = new Map();
  for (const row of rows) {
    if (!row.party || !row.belegnummer) throw new Error("Unvollständige Postenauswahl.");
    if (!byParty.has(row.party)) byParty.set(row.party, new Set());
    byParty.get(row.party).add(row.belegnummer);
  }
  if (!byParty.size) throw new Error("Keine Posten ausgewählt.");
  const cases = Array.from(byParty, ([party, invoices]) => ({ party, invoices: [...invoices] }));
  const run = { id, cases, index: 0 };
  storage.setItem(STORAGE_KEY, JSON.stringify(run));
  return caseUrl(run);
}

export function currentDunningSelection(query, storage) {
  if (!query.has("run")) return null;
  try {
    const run = JSON.parse(storage.getItem(STORAGE_KEY));
    if (run?.id !== query.get("run") || run.cases?.[run.index]?.party !== query.get("party")) return null;
    return run;
  } catch {
    return null;
  }
}

export function nextDunningCase(query, storage) {
  const run = currentDunningSelection(query, storage);
  if (!run) return dunningOverview;
  run.index += 1;
  if (run.index >= run.cases.length) {
    storage.removeItem(STORAGE_KEY);
    return dunningOverview;
  }
  storage.setItem(STORAGE_KEY, JSON.stringify(run));
  return caseUrl(run);
}
