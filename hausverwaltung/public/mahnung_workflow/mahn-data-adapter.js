// mahn-data-adapter.js — Datenschicht zwischen Frappe-Backend und Mahnung-Editor.
//
// PHASE 1: USE_MOCK_DATA = true  → exakt die Mock-Daten aus dem Studio (data-mahnung.js)
// PHASE 2: USE_MOCK_DATA = false → baut window.MAHNUNG aus echten Frappe-Daten:
//          überfällige Sales Invoices, Dunning-Historie, Serienbrief-/Dunning-Vorlagen.
//
// Die React-Components erwarten window.MAHNUNG mit Struktur:
//   { TODAY, absender, mieter:[...], vorlagen:[...], vorlageByKey,
//     naechsteVorlageKey(stufe), zinssatzFuer(typ), BASISZINS, overdueDays(d) }
// Siehe data-mahnung.js für das exakte Schema. Bei abweichendem Backend NUR
// die build*()-Funktionen unten anpassen, nicht die Components.

(function () {
  const USE_MOCK_DATA = false;

  const METHOD = "hausverwaltung.hausverwaltung.page.mahnung_workflow.mahnung_workflow";

  function recommendationFor(mieter, selected, fallback) {
    const posten = (mieter?.posten || []).filter((p) => selected.has(p.beleg));
    const hasInvoiceStages = (mieter?.posten || []).some((p) => Number.isFinite(p.mahnstufe));
    if (!hasInvoiceStages) {
      const mahnstufe = Number(mieter?.mahnstufe || 0);
      return { mahnstufe, vorlageKey: mieter?.empf_vorlage || fallback(mahnstufe) };
    }
    const mahnstufe = Math.max(0, ...posten.map((p) => Number(p.mahnstufe || 0)));
    const advanced = posten.find((p) => p.mahnstufe === mahnstufe && p.empf_vorlage);
    return { mahnstufe, vorlageKey: advanced?.empf_vorlage || fallback(mahnstufe) };
  }

  const templateAfterSelection = (currentKey, recommendedKey, manual) => manual ? currentKey : recommendedKey;

  function letterRecommendationFor(mieter, selected, rules) {
    const invoices = (mieter?.posten || []).filter((row) => selected.has(row.beleg));
    if (!invoices.length) return { hint: "Wählen Sie mindestens einen offenen Posten aus." };
    const kinds = new Set(invoices.map((row) => row.brief_forderungsart));
    const manual = (reason) => ({ hint: `${reason} Bitte wählen Sie eine Vorlage.` });
    if (kinds.size > 1 || kinds.has("gemischt")) {
      return manual("Die Auswahl enthält unterschiedliche oder nicht eindeutig zugeordnete Forderungen.");
    }

    const [kind] = kinds;
    const settlement = { bk_nachzahlung: "Betriebskosten", hk_nachzahlung: "Heizkosten" }[kind];
    if (settlement) {
      return rules[kind]
        ? { name: rules[kind], hint: `Die ausgewählten Rechnungen sind Nachforderungen aus der ${settlement}abrechnung.` }
        : manual(`Für die ${settlement}-Nachforderung ist keine passende Briefvorlage verfügbar.`);
    }
    if (kind === "sonstige") return manual("Für sonstige Forderungen ist keine automatische Briefempfehlung eingerichtet.");
    if (kind !== "miete") return manual("Die Forderungsart der ausgewählten Rechnungen ist nicht eindeutig belegt.");

    const payments = new Set(invoices.map((row) => row.brief_anlass_zahlung));
    if (payments.size !== 1 || payments.has(null) || payments.has(undefined) || !mieter.brief_anlass_miete) {
      return { hint: "Die Zahlungsstände der Mietforderungen oder die Mietkonditionen sind gemischt oder nicht eindeutig. Bitte wählen Sie eine Vorlage." };
    }

    const partial = payments.has("teilzahlung");
    const stepped = mieter.brief_anlass_miete === "staffelmiete";
    const matches = [];
    if (partial && rules.teilzahlung) {
      matches.push({ name: rules.teilzahlung, reason: "Für alle ausgewählten Mietrechnungen sind Teilzahlungen gebucht." });
    }
    if (stepped && rules.staffelmiete) {
      matches.push({ name: rules.staffelmiete, reason: "Die ausgewählten Rechnungen betreffen laufende Miete. Im Mietvertrag sind künftige Mietstaffeln erfasst." });
    }
    if (!partial && !stepped && rules.standard) {
      matches.push({ name: rules.standard, reason: "Alle ausgewählten Mietrechnungen sind vollständig offen und die Monatsmiete ist gleichbleibend." });
    }
    if (matches.length > 1) {
      return { hint: "Mehrere Briefregeln treffen zu: Teilzahlung und Staffelmiete. Bitte wählen Sie eine Vorlage." };
    }
    if (!matches.length) return { hint: "Für diesen Mietanlass ist keine passende Briefvorlage verfügbar. Bitte wählen Sie eine Vorlage." };
    const [{ name, reason }] = matches;
    return { name, hint: reason };
  }

  function invoiceSelectionFromUrl(query) {
    const params = new URLSearchParams(query);
    const repeated = params.getAll("invoice");
    return new Set((repeated.length ? repeated : (params.get("invoices") || "").split(",")).map((s) => s.trim()).filter(Boolean));
  }

  function selectedOpenInvoices(posten, requested) {
    const available = (posten || []).map((p) => p.beleg);
    return new Set(requested?.size ? available.filter((name) => requested.has(name)) : available);
  }

  function stageWithLetter(stage, letter) {
    if (!letter || letter.name === stage.serienbrief_vorlage) return stage;
    const stageVariables = stage.stufen_variablen || [];
    const base = stageVariables.filter((v) => ["frist_tage", "mahngebuehr", "kontonummer"].includes(v.name));
    const variables = letter.variablen.map((v) => {
      const stageVariable = stageVariables.find((item) => item.name === v.name);
      const defaultValue = v.has_path
        ? (stageVariable?.configured ? stageVariable.default : null)
        : (v.default ?? stageVariable?.default ?? "");
      return { ...v, default: defaultValue };
    });
    return {
      ...stage, serienbrief_vorlage: letter.name,
      variablen: [...base.filter((v) => !variables.some((item) => item.name === v.name)), ...variables],
      variablenbelegungen: letter.variablenbelegungen,
    };
  }

  function createSubmissionGate() {
    let pending = false;
    return async (action, onBusy) => {
      if (pending) return;
      pending = true;
      onBusy(true);
      try {
        return await action();
      } finally {
        pending = false;
        onBusy(false);
      }
    };
  }

  // ─── ROOT-ID-Shim ──────────────────────────────────────────────────────
  // mahn-app.jsx mounted auf #root — Frappe-Page hat #mahnung-workflow-root.
  function ensureRootMount() {
    const target = document.getElementById("mahnung-workflow-root");
    if (target && !document.getElementById("root")) target.id = "root";
  }

  // ─── Mock laden (Phase 1) ───────────────────────────────────────────────
  async function loadMock() {
    if (!window.MAHNUNG) {
      await new Promise((res) => {
        const s = document.createElement("script");
        s.src = "/assets/hausverwaltung/mahnung_workflow/data-mahnung.js";
        s.onload = res;
        document.head.appendChild(s);
      });
    }
  }

  // ─── Echte Daten laden (Phase 2) ────────────────────────────────────────
  // Lädt einen Mieter (aus ?party=) inkl. überfälliger Posten + Historie und
  // die verfügbaren Vorlagen. Mehrere Mieter im Switcher: party-Liste laden.
  async function loadReal() {
    const party = new URLSearchParams(location.search).get("party");

    const res = await frappe.call({
      method: `${METHOD}.get_dunning_context`,
      args: { party: party || null },
    });
    const ctx = res.message;

    const vorlagen = ctx.vorlagen || [];
    const vorlageByKey = Object.fromEntries(vorlagen.map((v) => [v.key, v]));
    const byStage = new Map();
    vorlagen.forEach((v) => {
      const stage = Number(v.stufe_nr ?? 0);
      if (!byStage.has(stage)) byStage.set(stage, v.key);
    });
    const fallbackKey = vorlagen[0]?.key || "";

    // ctx liefert bereits das fertige Schema (siehe mahnung_workflow.py).
    // Falls dein Backend abweicht: hier mappen.
    window.MAHNUNG = {
      TODAY: ctx.today,
      absender: ctx.absender,
      mieter: ctx.mieter,
      vorlagen,
      vorlageByKey,
      briefvorlagen: ctx.briefvorlagen || [],
      briefregeln: ctx.briefregeln || {},
      naechsteVorlageKey: (stufe) => {
        const nextStage = Math.min(3, Math.max(0, Number(stufe || 0)));
        return byStage.get(nextStage) || byStage.get(Math.min(3, nextStage + 1)) || fallbackKey;
      },
      zinssatzFuer: (typ) =>
        Math.round((ctx.basiszins + (typ === "gewerbe" ? 9 : 5)) * 100) / 100,
      BASISZINS: ctx.basiszins,
      overdueDays: (faellig) => {
        if (!faellig) return 0;
        return Math.max(0, Math.round((new Date(ctx.today) - new Date(faellig)) / 86400000));
      },
    };
  }

  window.MAHN_ADAPTER = {
    invoiceSelectionFromUrl,
    selectedOpenInvoices,
    stageWithLetter,
    recommendationFor,
    letterRecommendationFor,
    templateAfterSelection,
    createSubmissionGate,
    async loadInitial() {
      ensureRootMount();
      if (USE_MOCK_DATA) await loadMock();
      else await loadReal();
    },
    isMock: () => USE_MOCK_DATA,
  };
})();
