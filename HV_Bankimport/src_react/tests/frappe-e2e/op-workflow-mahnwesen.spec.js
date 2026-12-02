import { expect, test } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { writeFile } from "node:fs/promises";

const FRAPPE_USER = process.env.FRAPPE_USER || "Administrator";
const FRAPPE_PASSWORD = process.env.FRAPPE_PASSWORD || "admin";
const FRAPPE_SITE = process.env.FRAPPE_SITE || "frontend";
const FRAPPE_BACKEND_CONTAINER = process.env.FRAPPE_BACKEND_CONTAINER || "hausverwaltung_peters-backend-1";
const FRAPPE_BENCH_DIR = process.env.FRAPPE_BENCH_DIR || "/home/frappe/frappe-bench";

const TODAY = "2026-06-11";
const TEMPLATE = "HV UI Mahnung Vorlage";

const openRows = [
	{
		art: "Forderungen",
		party_type: "Customer",
		party: "CUST-UI-MAHN",
		party_name: "Mieter UI Mahnwesen",
		buchungsdatum: "2026-05-15",
		faellig_am: "2026-06-01",
		belegart: "Sales Invoice",
		belegnummer: "SI-UI-MAHN-0001",
		rechnungsbetrag: 1420.5,
		bezahlt: 0,
		offen: 1420.5,
		kostenstelle: "W65-HP",
		bemerkungen: "Nebenkosten 05/2026 Wasserschaden Treppenhaus",
		status: "Overdue",
		zahlungsrichtung: "Geld bekommen",
		alter_tage: 10,
		can_write_off: true,
		mahnstufe: 1,
	},
	{
		art: "Forderungen",
		party_type: "Customer",
		party: "CUST-UI-MAHN",
		party_name: "Mieter UI Mahnwesen",
		buchungsdatum: "2026-05-20",
		faellig_am: "2026-06-05",
		belegart: "Sales Invoice",
		belegnummer: "SI-UI-MAHN-0002",
		rechnungsbetrag: 279.75,
		bezahlt: 20,
		offen: 259.75,
		kostenstelle: "W65-HP",
		bemerkungen: "Miete 06/2026 Teilzahlung fehlt",
		status: "Partly Paid",
		zahlungsrichtung: "Geld bekommen",
		alter_tage: 6,
		can_write_off: true,
		mahnstufe: 0,
	},
	{
		art: "Forderungen",
		party_type: "Customer",
		party: "CUST-UI-GUT",
		party_name: "Mieter UI Guthaben",
		buchungsdatum: "2026-06-03",
		faellig_am: "2026-06-03",
		belegart: "Sales Invoice",
		belegnummer: "SI-UI-GUTHABEN-0001",
		rechnungsbetrag: -84.3,
		bezahlt: 0,
		offen: -84.3,
		kostenstelle: "P12-HP",
		bemerkungen: "Gutschrift nach Mieterwechsel",
		status: "Credit Note Issued",
		zahlungsrichtung: "Geld bezahlen / erstatten",
		alter_tage: 8,
		can_write_off: false,
		mahnstufe: 0,
	},
	{
		art: "Forderungen",
		party_type: "Customer",
		party: "CUST-UI-PAID",
		party_name: "Mieter UI Ausgeglichen",
		buchungsdatum: "2026-06-01",
		faellig_am: "2026-06-02",
		belegart: "Sales Invoice",
		belegnummer: "SI-UI-PAID-0001",
		rechnungsbetrag: 110,
		bezahlt: 110,
		offen: 0,
		kostenstelle: "W65-HP",
		bemerkungen: "Ausgeglichener Kontrollposten",
		status: "Paid",
		zahlungsrichtung: "Ausgeglichen",
		alter_tage: 9,
		can_write_off: false,
		mahnstufe: 0,
	},
	{
		art: "Forderungen",
		party_type: "Customer",
		party: "CUST-UI-WO",
		party_name: "Mieter UI Abgeschrieben",
		buchungsdatum: "2026-06-01",
		faellig_am: "2026-06-03",
		belegart: "Sales Invoice",
		belegnummer: "SI-UI-WRITEOFF-0001",
		rechnungsbetrag: 310,
		bezahlt: 0,
		offen: 310,
		kostenstelle: "P12-HP",
		bemerkungen: "Abgeschriebener Kontrollposten",
		status: "Written Off",
		zahlungsrichtung: "Geld bekommen",
		alter_tage: 8,
		can_write_off: false,
		mahnstufe: 3,
	},
	{
		art: "Rechnungen",
		party_type: "Supplier",
		party: "SUP-UI-SKONTO",
		party_name: "Lieferant UI Skonto",
		buchungsdatum: "2026-06-04",
		faellig_am: "2026-06-20",
		belegart: "Purchase Invoice",
		belegnummer: "PI-UI-SKONTO-0001",
		rechnungsbetrag: 880,
		bezahlt: 0,
		offen: 880,
		kostenstelle: "W65-HP",
		bemerkungen: "Hausmeisterdienst Skonto bis 15.06. 2%",
		status: "Unpaid",
		zahlungsrichtung: "Geld bezahlen / erstatten",
		alter_tage: -9,
		can_write_off: false,
		mahnstufe: 0,
	},
];

const mahnRows = [
	{
		key: "CUST-UI-MAHN::MV-UI-01",
		customer: "CUST-UI-MAHN",
		customer_name: "Mieter UI Mahnwesen",
		wohnung: "W65-1L",
		mietvertrag: "MV-UI-01",
		offen: 1680.25,
		oldest_due_date: "2026-06-01",
		oldest_age_days: 10,
		next_level: 2,
		next_dunning_type: "1. Mahnung - HP",
		serienbrief_vorlage: TEMPLATE,
		draft_warning: true,
		invoices: [
			{
				sales_invoice: "SI-UI-MAHN-0001",
				posting_date: "2026-05-15",
				due_date: "2026-06-01",
				grand_total: 1420.5,
				outstanding_amount: 1420.5,
				status: "Overdue",
				cost_center: "W65-HP",
				remarks: "Nebenkosten 05/2026 Wasserschaden Treppenhaus",
			},
			{
				sales_invoice: "SI-UI-MAHN-0002",
				posting_date: "2026-05-20",
				due_date: "2026-06-05",
				grand_total: 279.75,
				outstanding_amount: 259.75,
				status: "Partly Paid",
				cost_center: "W65-HP",
				remarks: "Miete 06/2026 Teilzahlung fehlt",
			},
		],
		mahnungen: [
			{
				name: "DUN-UI-DRAFT-0002",
				docstatus: 0,
				status: "Draft",
				dunning_type: "1. Mahnung - HP",
				posting_date: "2026-06-09",
				serienbrief_vorlage: TEMPLATE,
				fee_sales_invoice: "SI-UI-FEE-0002",
			},
			{
				name: "DUN-UI-DRAFT-0001",
				docstatus: 0,
				status: "Draft",
				dunning_type: "Zahlungserinnerung - HP",
				posting_date: "2026-06-08",
				serienbrief_vorlage: TEMPLATE,
				fee_sales_invoice: null,
			},
		],
	},
	{
		key: "CUST-UI-ALT::MV-UI-02",
		customer: "CUST-UI-ALT",
		customer_name: "Mieter UI Ohne Vorlage",
		wohnung: "P12-3R",
		mietvertrag: "MV-UI-02",
		offen: 350,
		oldest_due_date: "2026-06-04",
		oldest_age_days: 7,
		next_level: 1,
		next_dunning_type: "Zahlungserinnerung - HP",
		serienbrief_vorlage: "",
		invoices: [
			{
				sales_invoice: "SI-UI-MAHN-0003",
				posting_date: "2026-05-21",
				due_date: "2026-06-04",
				grand_total: 350,
				outstanding_amount: 350,
				status: "Overdue",
				cost_center: "P12-HP",
				remarks: "Kautionsnachforderung ohne Default-Vorlage",
			},
		],
		mahnungen: [],
	},
];

async function login(page) {
	await page.goto("/app");
	if (!page.url().includes("/login")) return;

	await page.locator("#login_email").fill(FRAPPE_USER);
	await page.locator("#login_password").fill(FRAPPE_PASSWORD);
	await page.getByRole("button", { name: /^(Login|Continue|Anmelden)$/ }).click();
	await expect(page).toHaveURL(/\/(app|desk)/);
}

function shellQuote(value) {
	return `'${String(value).replaceAll("'", "'\"'\"'")}'`;
}

function benchExecute(method, { args, kwargs } = {}) {
	const benchCmd = [
		`bench --site ${shellQuote(FRAPPE_SITE)} execute ${shellQuote(method)}`,
		args ? `--args ${shellQuote(JSON.stringify(args))}` : "",
		kwargs ? `--kwargs ${shellQuote(JSON.stringify(kwargs))}` : "",
	].filter(Boolean).join(" ");
	const cmd = `cd ${shellQuote(FRAPPE_BENCH_DIR)} && ${benchCmd}`;
	let out;
	try {
		out = execFileSync("docker", ["exec", FRAPPE_BACKEND_CONTAINER, "sh", "-lc", cmd], {
			encoding: "utf8",
			stdio: ["ignore", "pipe", "pipe"],
		}).trim();
	} catch (error) {
		throw new Error(`${error.message}\n${error.stderr || error.stdout || ""}`);
	}
	if (!out) return null;
	try {
		return JSON.parse(out);
	} catch {
		return out;
	}
}

function benchPython(script) {
	// `bench execute "__import__('builtins').exec"` lehnt Frappe inzwischen ab (nur Methoden installierter
	// Apps). Das Skript läuft deshalb direkt mit dem Bench-Python als Administrator auf der Site.
	const runner = [
		"import sys, frappe",
		`frappe.init(site=${JSON.stringify(FRAPPE_SITE)}, sites_path=".")`,
		"frappe.connect()",
		"try:",
		"    exec(compile(sys.stdin.read(), '<frappe-e2e>', 'exec'), {'__name__': '__frappe_e2e__'})",
		"finally:",
		"    frappe.destroy()",
	].join("\n");
	const cmd = `cd ${shellQuote(`${FRAPPE_BENCH_DIR}/sites`)} && ../env/bin/python -c ${shellQuote(runner)}`;
	let out;
	try {
		out = execFileSync("docker", ["exec", "-i", FRAPPE_BACKEND_CONTAINER, "sh", "-lc", cmd], {
			encoding: "utf8",
			input: script,
			stdio: ["pipe", "pipe", "pipe"],
		}).trim();
	} catch (error) {
		throw new Error(`${error.message}\n${error.stderr || error.stdout || ""}`);
	}
	if (!out) return null;
	const last = out.split("\n").pop();
	try {
		return JSON.parse(last);
	} catch {
		return out;
	}
}

function seedRealDunning(runId, dueDate = "2026-05-15", rent = false) {
	// Adapt the legacy fixture to current ERPNext autonaming and the 1:1 lease
	// invariant. These replacements are scoped to this one bench process.
	return benchPython(`import frappe, json
import hausverwaltung.cypress_fixtures as fixtures
run_id = ${JSON.stringify(runId)}
company = fixtures._resolve_company()
fixtures.prepare_e2e_site(company)
fixtures._ensure_fiscal_year(company, 2026)
label = "HV UI Mahnung " + run_id
parent_cc = frappe.db.get_value("Cost Center", {"company":company,"is_group":1}, "name")
assert parent_cc, "Testcompany benötigt eine Kostenstellen-Gruppe"
cost_center = frappe.get_doc({"doctype":"Cost Center","cost_center_name":label,"company":company,"parent_cost_center":parent_cc,"is_group":0}).insert(ignore_permissions=True)
address = frappe.get_doc({"doctype":"Address","address_title":label,"address_type":"Billing","address_line1":"Synthetische Mahn-Teststraße 1","city":"Berlin","pincode":"10115","country":frappe.db.get_value("Company",company,"country") or "Germany"}).insert(ignore_permissions=True)
property_doc = frappe.get_doc({"doctype":"Immobilie","bezeichnung":label,"adresse":address.name,"kostenstelle":cost_center.name}).insert(ignore_permissions=True)
extra = {}
def own_customer(_run_id):
    contact = frappe.get_doc({"doctype":"Contact", "first_name":"HV UI", "last_name":"Mahnwesen Real " + run_id}).insert(ignore_permissions=True)
    apartment = frappe.get_doc({"doctype":"Wohnung", "immobilie":property_doc.name,"name__lage_in_der_immobilie":label,"gebaeudeteil":"VH","status":"Leerstehend"}).insert(ignore_permissions=True)
    lease = frappe.get_doc({"doctype":"Mietvertrag", "wohnung":apartment.name, "von":"2026-05-01", "vertragsabschluss_am":"2026-04-01", "mieter":[{"mieter":contact.name,"rolle":"Hauptmieter","eingezogen":"2026-05-01"}], "miete":[{"von":"2026-05-01","miete":123.45,"art":"Monatlich"}]}).insert(ignore_permissions=True)
    extra.update({"mietvertrag":lease.name,"wohnung":apartment.name,"contact":contact.name,"immobilie":property_doc.name,"address":address.name,"cost_center":cost_center.name})
    return lease.kunde
def current_dunning_type(company, income_account, cost_center, template):
    actual_name = frappe.db.get_value("Dunning Type", {"dunning_type":"Zahlungserinnerung - HP", "company":company}, "name")
    if actual_name:
        doc = frappe.get_doc("Dunning Type", actual_name)
        extra["original_template"] = doc.hv_serienbrief_vorlage
        extra["original_cost_center"] = doc.cost_center
        extra["type_was_created"] = False
    else:
        doc = frappe.get_doc({"doctype":"Dunning Type","dunning_type":"Zahlungserinnerung - HP","company":company,"dunning_fee":0,"rate_of_interest":0,"income_account":income_account,"cost_center":cost_center})
        extra["original_template"] = None
        extra["original_cost_center"] = None
        extra["type_was_created"] = True
    doc.hv_serienbrief_vorlage = template
    doc.cost_center = cost_center
    if doc.is_new():
        doc.insert(ignore_permissions=True)
    else:
        doc.save(ignore_permissions=True)
    return doc.name
customer = own_customer(run_id)
income_account = fixtures._ensure_income_account(company)
receivable_account = fixtures._ensure_receivable_account(company)
item_code = fixtures._ensure_test_item(company, income_account)
if ${rent ? "True" : "False"}:
    if not frappe.db.exists("Item", "Miete"):
        frappe.copy_doc(frappe.get_doc("Item", item_code)).update({"item_code": "Miete", "item_name": "Miete"}).insert()
    item_code = "Miete"
template = fixtures._ensure_serienbrief_vorlage(run_id)
dunning_type = current_dunning_type(company, income_account, cost_center.name, template)
invoice = frappe.get_doc({"doctype":"Sales Invoice","company":company,"customer":customer,"wohnung":extra["wohnung"],"cost_center":cost_center.name,"set_posting_time":1,"posting_date":"2026-05-01","due_date":${JSON.stringify(dueDate)},"debit_to":receivable_account,"currency":frappe.db.get_value("Company",company,"default_currency") or "EUR","ignore_default_payment_terms_template":1,"remarks":"HV UI Mahnwesen Real " + run_id + " [MV:" + extra["mietvertrag"] + "]","items":[{"item_code":item_code,"item_name":item_code,"description":"HV UI Mahnwesen Real " + run_id,"qty":1,"rate":123.45,"income_account":income_account,"cost_center":cost_center.name,"wohnung":extra["wohnung"]}]})
invoice.set("payment_terms_template", None)
invoice.set("payment_schedule", [])
invoice.insert(ignore_permissions=True)
invoice.submit()
result = {"company":company,"customer":customer,"customer_name":frappe.db.get_value("Customer",customer,"customer_name"),"sales_invoice":invoice.name,"dunning_type":dunning_type,"serienbrief_vorlage":template,"outstanding_amount":invoice.outstanding_amount,"run_id":run_id}
frappe.db.commit()
result.update(extra)
print(json.dumps(result, default=str))`);
}

function cleanupRealDunning(fixture) {
	return benchPython(`import frappe, json
import hausverwaltung.cypress_fixtures as fixtures
fixture = json.loads(${JSON.stringify(JSON.stringify(fixture))})
if frappe.db.exists("Dunning Type", fixture["dunning_type"]):
    frappe.db.set_value("Dunning Type", fixture["dunning_type"], "hv_serienbrief_vorlage", fixture.get("original_template"))
    frappe.db.set_value("Dunning Type", fixture["dunning_type"], "cost_center", fixture.get("original_cost_center"))
result = fixtures.cleanup_real_op_dunning(fixture["run_id"], sales_invoice=fixture["sales_invoice"], template=fixture.get("serienbrief_vorlage"))
for doctype, key in [("Mietvertrag","mietvertrag"),("Customer","customer"),("Wohnung","wohnung"),("Contact","contact")]:
    if frappe.db.exists(doctype, fixture[key]):
        frappe.delete_doc(doctype, fixture[key], force=True, ignore_permissions=True)
if fixture.get("type_was_created"):
    frappe.delete_doc("Dunning Type", fixture["dunning_type"], force=True, ignore_permissions=True)
for doctype, key in [("Immobilie","immobilie"),("Address","address"),("Cost Center","cost_center")]:
    if frappe.db.exists(doctype, fixture[key]):
        frappe.delete_doc(doctype, fixture[key], force=True, ignore_permissions=True)
frappe.db.commit()
print(json.dumps(result, default=str))`);
}

function readDunningInvariant(fixture) {
	return benchPython(`import frappe, json
fixture = json.loads(${JSON.stringify(JSON.stringify(fixture))})
leases = frappe.get_all("Mietvertrag", filters={"kunde":fixture["customer"]}, fields=["name","kunde","wohnung","von","bis"])
invoice = frappe.db.get_value("Sales Invoice", fixture["sales_invoice"], ["name","customer","grand_total","outstanding_amount","docstatus","remarks","company","wohnung","cost_center"], as_dict=True)
items = frappe.get_all("Sales Invoice Item", filters={"parent":fixture["sales_invoice"]}, fields=["wohnung","cost_center"])
property_doc = frappe.db.get_value("Immobilie", fixture["immobilie"], ["name","kostenstelle"], as_dict=True)
print(json.dumps({"leases":leases,"invoice":invoice,"items":items,"property":property_doc},default=str))`);
}

function dunningsForInvoice(salesInvoice) {
	return benchExecute("hausverwaltung.cypress_fixtures.get_dunnings_for_sales_invoice", {
		kwargs: {
			sales_invoice: salesInvoice,
		},
	}) || [];
}

function parseRequestBody(request) {
	const raw = request.postData() || "";
	if (!raw) return Object.fromEntries(new URL(request.url()).searchParams);
	try {
		return JSON.parse(raw);
	} catch {
		return Object.fromEntries(new URLSearchParams(raw));
	}
}

function coerceFrappeValue(value) {
	if (Array.isArray(value)) return value.map(coerceFrappeValue);
	if (value && typeof value === "object") {
		return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, coerceFrappeValue(item)]));
	}
	if (value === "true") return true;
	if (value === "false") return false;
	if (value === "null") return null;
	return value;
}

function requestArgs(body) {
	if (typeof body.args === "string") {
		try {
			return coerceFrappeValue(JSON.parse(body.args));
		} catch {
			return coerceFrappeValue(body);
		}
	}
	if (body.args && typeof body.args === "object") return coerceFrappeValue(body.args);
	const { cmd, ...rest } = body;
	return coerceFrappeValue(rest);
}

async function fulfillJson(route, message, status = 200) {
	await route.fulfill({
		status,
		contentType: "application/json",
		body: JSON.stringify({ message }),
	});
}

async function dismissFrappeModal(page) {
	await page.waitForTimeout(500);
	await page.evaluate(() => {
		document.querySelectorAll(".modal.fade.show, .modal-backdrop").forEach((el) => el.remove());
		document.body.classList.remove("modal-open");
		document.body.style.removeProperty("padding-right");
	});
	await expect(page.locator(".modal.fade.show")).toHaveCount(0);
}

async function installOpWorkflowMocks(page, state) {
	await page.route("**/api/method/**", async (route) => {
		const url = new URL(route.request().url());
		const method = decodeURIComponent(url.pathname.replace(/^\/api\/method\//, ""));
		const body = parseRequestBody(route.request());
		const args = requestArgs(body);

		if (method.endsWith("op_workflow.get_open_items")) {
			state.openItemsCalls.push(args);
			if (state.failNextOpenItems) {
				state.failNextOpenItems = false;
				await route.fulfill({
					status: 500,
					contentType: "application/json",
					body: JSON.stringify({
						exc_type: "ValidationError",
						_server_messages: JSON.stringify([JSON.stringify({ message: "OP UI Test Fehler" })]),
					}),
				});
				return;
			}
			await fulfillJson(route, { columns: [], rows: state.openRows || openRows, today: TODAY });
			return;
		}

		if (method.endsWith("op_workflow.get_mahnkandidaten")) {
			state.mahnCalls.push(args);
			await fulfillJson(route, { rows: mahnRows, today: TODAY });
			return;
		}

		if (method.endsWith("op_workflow.list_dunning_types")) {
			await fulfillJson(route, ["Zahlungserinnerung - HP", "1. Mahnung - HP", "2. Mahnung - HP", "Letzte Mahnung - HP"]);
			return;
		}

		if (method.endsWith("op_workflow.list_serienbrief_vorlagen")) {
			await fulfillJson(route, [TEMPLATE, "HV UI Eskalation Vorlage"]);
			return;
		}

		if (method.includes("get_serienbrief_value_fields") || method.endsWith("op_workflow.get_serienbrief_vorlage_variables")) {
			await fulfillJson(route, {
				template: TEMPLATE,
				fields: [
					{
						key: "ansprechpartner",
						label: "Ansprechpartner",
						variable: "ansprechpartner",
						variable_type: "String",
						optional: false,
						value: "",
						source: "default",
					},
					{
						key: "__path__:objekt.iban",
						label: "objekt.iban",
						variable_type: "String",
						optional: true,
						value: "DE00TEST0000000000",
						kind: "path",
						source: "auto",
					},
				],
			});
			return;
		}

		if (method.endsWith("op_workflow.create_dunning")) {
			state.createdDunnings.push(args);
			await fulfillJson(route, {
				dunning: `DUN-UI-CREATED-${state.createdDunnings.length}`,
				summe: 286.11,
				serienbrief_vorlage: TEMPLATE,
			});
			return;
		}

		if (method.endsWith("mahnung_workflow.get_dunning_context")) {
			const party = args.party || "CUST-UI-ALT";
			const row = mahnRows.find((item) => item.customer === party) || mahnRows[0];
			await fulfillJson(route, {
				today: TODAY,
				basiszins: 1.27,
				absender: {
					firma: "Hausverwaltung Peters",
					telefon: "",
					email: "",
					iban: "DE00TEST0000000000",
					konto_erloese_mahn: "8950 — Mahngebühren-Erlöse",
				},
				mieter: [{
					id: party,
					name: row.customer_name,
					anrede: "Sehr geehrte Damen und Herren,",
					adresse: [row.customer_name],
					objekt: row.wohnung || "",
					einheit: "",
					kostenstelle: row.kostenstelle || "",
					email_recipients: state.emailRecipients || [],
					verbrauchertyp: "privat",
					mahnstufe: row.mahnstufe || 0,
					empf_vorlage: "zahlungserinnerung_hp",
					historie: state.initialHistory || [],
					posten: (row.invoices || []).map((invoice) => ({
						beleg: invoice.sales_invoice,
						art: "Sales Invoice",
						bez: invoice.remarks || "Mietabrechnung",
						posting: invoice.posting_date,
						faellig: invoice.due_date,
						betrag: invoice.grand_total,
						bezahlt: invoice.grand_total - invoice.outstanding_amount,
						offen: invoice.outstanding_amount,
						overdue_days: invoice.age_days || 1,
					})),
				}, ...(state.otherTenant ? [state.otherTenant] : [])],
				vorlagen: [{
					key: "zahlungserinnerung_hp",
					tpl_id: TEMPLATE,
					dunning_type: "Zahlungserinnerung - HP",
					serienbrief_vorlage: TEMPLATE,
					label: "Zahlungserinnerung - HP",
					kategorie: "Mahnungen",
					stufe_nr: 0,
					ton: "sachlich",
					gebuehr: 0,
					zinsen: false,
					variablen: [
						{ name: "frist_tage", type: "Zahl", default: "7", desc: "Zahlungsfrist in Tagen" },
						{ name: "kontonummer", type: "String", default: "DE00TEST0000000000", desc: "Empfänger-IBAN" },
						{ name: "ansprechpartner", type: "String", default: "UI Test Sachbearbeitung", desc: "Ansprechpartner" },
					],
					betreff: "Zahlungserinnerung — Objekt {objekt}",
					einleitung: "bitte gleichen Sie die unten aufgeführten offenen Forderungen bis zum {frist} aus.",
					schluss: "Sollten Sie die Zahlung zwischenzeitlich veranlasst haben, betrachten Sie dieses Schreiben bitte als gegenstandslos.",
				}],
			});
			return;
		}

		if (method.endsWith("mahnung_workflow.create_dunning")) {
			state.createdDunnings.push(args);
			await fulfillJson(route, {
				dunning: `DUN-UI-CREATED-${state.createdDunnings.length}`,
				summe: 286.11,
				draft: !state.emailRecipients,
				docstatus: state.emailRecipients ? 1 : 0,
				...(state.emailRecipients && {
					status: "E-Mail eingereiht",
					email_recipients: JSON.parse(args.email_recipients),
				}),
				docs: [{ id: `DUN-UI-CREATED-${state.createdDunnings.length}`, desc: "Dunning-Draft · Zahlungserinnerung - HP", amount: 286.11 }],
			});
			return;
		}


		if (method.endsWith("mahnung_workflow.get_dunning_detail") && state.emailRecipients) {
			const recipients = JSON.parse(state.createdDunnings[0]?.email_recipients || "[]");
			await fulfillJson(route, {
				beleg: args.dunning, stufe: "Zahlungserinnerung - HP", datum: TODAY, frist: "2026-06-18",
				kanal: "E-Mail", status: "E-Mail versendet",
				email_recipients: recipients, email_sent_to: recipients,
				belege: [], docs: [], summe: 286.11, hauptforderung: 286.11,
			});
			return;
		}

		if (method.endsWith("op_workflow.create_bulk_dunning")) {
			state.createdBulkDunnings.push(args);
			await fulfillJson(route, {
				created: [{ customer: "CUST-UI-MAHN", dunning: "DUN-UI-BULK-0001", summe: 1685.25 }],
				errors: [],
			});
			return;
		}

		if (method.endsWith("op_workflow.create_payment_entry")) {
			state.createdPayments.push(args);
			await fulfillJson(route, { payment_entry: "PE-UI-SKONTO-0001" });
			return;
		}

		if (method.endsWith("op_workflow.create_refund_payment")) {
			state.createdRefunds.push(args);
			await fulfillJson(route, { payment_entry: "PE-UI-REFUND-0001" });
			return;
		}

		if (method.endsWith("op_workflow.write_off_invoice")) {
			state.writeOffs.push(args);
			await fulfillJson(route, { journal_entry: "JE-UI-WRITEOFF-0001" });
			return;
		}

		if (method.endsWith("op_workflow.set_stundung_comment")) {
			await fulfillJson(route, { ok: true });
			return;
		}

		if (method.includes("frappe.client.get_list") || method.includes("frappe.desk.reportview.get")) {
			if (args.doctype === "Account") {
				await fulfillJson(route, [{ name: "1200 UI Bank - HP", account_type: "Bank", account_currency: "EUR" }]);
				return;
			}
			await fulfillJson(route, [
				{ name: "W65-HP", cost_center_name: "Warthestr. 65" },
				{ name: "P12-HP", cost_center_name: "Parkstr. 12" },
			]);
			return;
		}

		await route.fallback();
	});
}

test("OP-Workflow deckt komplexe Mahnwesen- und Offene-Posten-UI-Kanten ab", async ({ page }) => {
	// The fixture dates and the initial month filter must refer to the same day.
	// setFixedTime leaves timers running (unlike a paused virtual clock).
	await page.clock.setFixedTime(new Date(`${TODAY}T12:00:00Z`));
	const state = {
		openItemsCalls: [],
		mahnCalls: [],
		createdDunnings: [],
		createdBulkDunnings: [],
		createdPayments: [],
		createdRefunds: [],
		writeOffs: [],
		failNextOpenItems: false,
	};
	const pageErrors = [];
	const consoleErrors = [];

	page.on("pageerror", (error) => pageErrors.push(error.message));
	page.on("console", (message) => {
		if (message.type() !== "error") return;
		const text = message.text();
		if (text.includes("op data load failed")) return;
		if (text.includes("Error connecting to socket.io: Invalid origin")) return;
		if (text.includes("Failed to load resource: the server responded with a status of 400")) return;
		if (text.includes("Failed to load resource: the server responded with a status of 500")) return;
		consoleErrors.push(text);
	});

	await login(page);
	await installOpWorkflowMocks(page, state);
	await page.goto("/app/op-workflow");

	await expect(page.getByRole("heading", { name: "Noch offene Rechnungen und Forderungen" })).toBeVisible();
	await expect(page.locator(".op-load-state")).toBeHidden();
	await page.evaluate(() => window.OP_ADAPTER.refresh({ company: "HV Bugtest" }));
	await expect(page.getByText("Mieter UI Mahnwesen").first()).toBeVisible();
	await expect(page.getByText("SI-UI-MAHN-0001")).toBeVisible();
	await expect(page.getByText("1.420,50").first()).toBeVisible();
	await expect(page.getByText("Mieter UI Abgeschrieben")).toBeHidden();
	await expect(page.getByText("Mieter UI Ausgeglichen")).toBeHidden();

	await page.getByRole("button", { name: /Beides/ }).click();
	await expect(page.getByText("PI-UI-SKONTO-0001")).toBeVisible();
	await page.locator(".op-search").fill("Wasserschaden");
	await expect(page.getByText("SI-UI-MAHN-0001")).toBeVisible();
	await expect(page.getByText("SI-UI-MAHN-0002")).toBeHidden();
	await page.locator(".op-search").fill("");

	await page.locator(".op-chip", { hasText: "Guthaben" }).click();
	await expect(page.getByText("SI-UI-GUTHABEN-0001")).toBeVisible();
	await page.locator(".op-chip", { hasText: /^Alle / }).first().click();

	await page.locator("label.mk-toggle", { hasText: "Auch ausgeglichene" }).locator("input").check();
	await expect(page.getByText("SI-UI-PAID-0001")).toBeVisible();
	await page.locator("label.mk-toggle", { hasText: "Abgeschriebene" }).locator("input").check();
	await expect(page.getByText("SI-UI-WRITEOFF-0001")).toBeVisible();

	state.failNextOpenItems = true;
	await page.getByRole("textbox", { name: "Fälligkeit von", exact: true }).fill("02.06.2026");
	await page.getByRole("textbox", { name: "Fälligkeit von", exact: true }).press("Tab");
	await expect(page.locator(".op-load-state.is-error")).toContainText(/Offene Posten konnten nicht geladen|OP UI Test Fehler/);
	await dismissFrappeModal(page);
	await page.getByRole("textbox", { name: "Fälligkeit von", exact: true }).fill("01.06.2026");
	await page.getByRole("textbox", { name: "Fälligkeit von", exact: true }).press("Tab");
	await expect(page.locator(".op-load-state.is-error")).toBeHidden();
	await dismissFrappeModal(page);

	await page.locator(".op-view-tab", { hasText: "Mahnwesen" }).click();
	await expect(page.getByRole("heading", { name: "Mahnwesen" })).toBeVisible();
	await expect(page.getByText("2 Kandidaten")).toBeVisible();
	await expect(page.getByText("Mieter UI Mahnwesen").first()).toBeVisible();
	await expect(page.getByText("gesamt 1.680,25")).toBeVisible();

	const candidateRow = page.locator("tr", { hasText: "Mieter UI Mahnwesen" }).first();
	await candidateRow.locator(".op-row-toggle").click();
	await expect(page.getByText("Mehrere offene Drafts")).toBeVisible();
	await expect(page.getByText("DUN-UI-DRAFT-0002")).toBeVisible();
	await expect(page.getByText("SI-UI-MAHN-0002")).toBeVisible();
	await expect(page.getByText("SI-UI-MAHN-0001")).toBeHidden();

	await page.getByRole("button", { name: "Alle Rechnungen" }).click();
	await expect(page.getByText("SI-UI-MAHN-0001")).toBeVisible();
	await expect(candidateRow.getByRole("button", { name: "Drafts prüfen" })).toBeVisible();

	const noTemplateRow = page.locator("tr", { hasText: "Mieter UI Ohne Vorlage" }).first();
	await noTemplateRow.locator(".op-row-toggle").click();
	await page.locator('tr:has-text("Mieter UI Ohne Vorlage") + tr .op-mahn-detail input[type="checkbox"]').first().check();
	await expect(noTemplateRow.getByRole("button", { name: "Mahnung erstellen" })).toBeEnabled();
	await noTemplateRow.getByRole("button", { name: "Mahnung erstellen" }).click();

	await expect(page).toHaveURL(/mahnung-workflow/);
	await expect(page.getByRole("heading", { name: "Mahnung erstellen" })).toBeVisible();
	await expect(page.locator(".mh-tenant-select")).toHaveValue("CUST-UI-ALT");
	await expect(page.getByText("SI-UI-MAHN-0003").first()).toBeVisible();
	await expect(page.getByText(/Forderungsart der ausgewählten Rechnungen ist nicht eindeutig belegt/)).toBeVisible();
	await expect(page.getByRole("button", { name: "Als Draft speichern" })).toBeDisabled();
	await page.getByLabel("Briefvorlage für diesen Fall").selectOption("");
	await page.getByRole("button", { name: "Als Draft speichern" }).click();
	await expect(page.getByRole("heading", { name: "Mahnung-Draft erstellt" })).toBeVisible();
	expect(state.createdDunnings).toHaveLength(1);
	expect(state.createdDunnings[0]).toMatchObject({
		dunning_type: "Zahlungserinnerung - HP",
	});
	expect(state.createdDunnings[0].serienbrief_vorlage || null).toBeNull();
	expect(JSON.stringify(state.createdDunnings[0].sales_invoices)).toContain("SI-UI-MAHN-0003");
	expect(JSON.stringify(state.createdDunnings[0].serienbrief_werte)).toContain("UI Test Sachbearbeitung");

	await page.goto("/app/op-workflow");
	await expect(page.getByRole("heading", { name: "Noch offene Rechnungen und Forderungen" })).toBeVisible();
	await page.evaluate(() => window.OP_ADAPTER.refresh({ company: "HV Bugtest" }));
	await page.getByRole("button", { name: /Rechnungen/ }).click();
	await expect(page.getByText("PI-UI-SKONTO-0001")).toBeVisible();
	await page.getByRole("button", { name: "Zahlung anlegen" }).click();
	await expect(page.getByRole("heading", { name: "Zahlung an Lieferant anlegen" })).toBeVisible();
	await expect(page.getByText("Skonto bis 15.06. nutzen (2%)")).toBeVisible();
	await expect(page.getByRole("button", { name: /Zahlung als Draft anlegen/ })).toBeDisabled();
	await page.getByPlaceholder("z. B. Überweisungs-ID").fill("UI-SKONTO-REFERENZ");
	await page.getByRole("button", { name: /Zahlung als Draft anlegen/ }).click();
	await expect(page.getByText("Payment Entry PE-UI-SKONTO-0001 als Draft erstellt")).toBeVisible();
	expect(state.createdPayments).toHaveLength(1);
	expect(state.createdPayments[0]).toMatchObject({
		purchase_invoice: "PI-UI-SKONTO-0001",
		use_skonto: true,
		posting_date: TODAY,
		mode_of_payment: "Bank Draft",
		bank_account: "1200 UI Bank - HP",
		reference_no: "UI-SKONTO-REFERENZ",
		reference_date: TODAY,
	});
	expect(Number(state.createdPayments[0].skonto_amount)).toBe(17.6);

	await page.getByRole("button", { name: /Forderungen/ }).click();
	await page.locator(".op-chip", { hasText: "Guthaben" }).click();
	await page.getByRole("button", { name: "Guthaben auszahlen" }).click();
	await expect(page.getByRole("heading", { name: "Guthaben auszahlen" })).toBeVisible();
	await expect(page.getByRole("button", { name: /Auszahlung als Draft anlegen/ })).toBeDisabled();
	await page.getByPlaceholder("z. B. Überweisungs-ID").fill("UI-ERSTATTUNG-REFERENZ");
	await page.getByRole("button", { name: /Auszahlung als Draft anlegen/ }).click();
	await expect(page.getByText("Auszahlungs-Draft erstellt: PE-UI-REFUND-0001")).toBeVisible();
	expect(state.createdRefunds).toHaveLength(1);
	expect(state.createdRefunds[0]).toMatchObject({
		sales_invoice: "SI-UI-GUTHABEN-0001",
		mode_of_payment: "Bank Draft",
		bank_account: "1200 UI Bank - HP",
		reference_no: "UI-ERSTATTUNG-REFERENZ",
		reference_date: TODAY,
	});

	expect(pageErrors, "keine ungefangenen Page-Errors").toEqual([]);
	expect(consoleErrors, "keine unerwarteten Console-Errors").toEqual([]);
	expect(state.openItemsCalls.length).toBeGreaterThanOrEqual(3);
	expect(state.mahnCalls.length).toBeGreaterThanOrEqual(3);
});

test("Mahneditor reiht ausschließlich bestätigte Adressen ein und aktualisiert den Versandstatus", async ({ page }) => {
	const state = {
		createdDunnings: [],
		emailRecipients: ["confirmed@example.invalid", "unchecked@example.invalid"],
	};
	await login(page);
	await installOpWorkflowMocks(page, state);
	await page.goto("/app/mahnung-workflow?party=CUST-UI-MAHN");
	await page.getByRole("button", { name: "E-Mail", exact: true }).click();
	const submit = page.getByRole("button", { name: "Erstellen & E-Mail einreihen", exact: true });
	await expect(submit).toBeDisabled();
	await expect(page.getByRole("checkbox", { name: "unchecked@example.invalid" })).not.toBeChecked();
	await page.getByRole("checkbox", { name: "confirmed@example.invalid" }).check();
	await expect(submit).toBeDisabled();
	await page.getByLabel("Briefvorlage für diesen Fall").selectOption("");
	await expect(submit).toBeEnabled();
	await submit.click();
	await expect(page.getByRole("heading", { name: "E-Mail eingereiht" })).toBeVisible();
	expect(state.createdDunnings).toHaveLength(1);
	expect(JSON.parse(state.createdDunnings[0].email_recipients)).toEqual(["confirmed@example.invalid"]);
	await page.locator(".mh-sent-card").getByRole("button", { name: "Schließen" }).click();
	await page.getByRole("button", { name: /DUN-UI-CREATED-1/ }).click();
	await expect(page.locator(".mh-past-status")).toContainText("E-Mail versendet");
	await expect(page.locator(".mh-past-body")).toContainText("Der Empfang ist unbestätigt.");
});

test("Mahneditor verwirft die Historienantwort des vorherigen Mieters", async ({ page }) => {
	const state = {
		createdDunnings: [],
		emailRecipients: [],
		initialHistory: [{ beleg: "DUN-OTHER-TENANT", datum: TODAY, stufe: "Zahlungserinnerung", kanal: "E-Mail" }],
		otherTenant: {
			id: "CUST-UI-SECOND", name: "Zweiter Testmieter", adresse: ["Zweiter Testmieter"],
			verbrauchertyp: "privat", mahnstufe: 0, empf_vorlage: "zahlungserinnerung_hp", posten: [], historie: [],
		},
	};
	await login(page);
	await installOpWorkflowMocks(page, state);
	let requestStarted;
	const requested = new Promise((resolve) => { requestStarted = resolve; });
	let completeRequest;
	const release = new Promise((resolve) => { completeRequest = resolve; });
	const detailUrl = "**/api/method/**.get_dunning_detail";
	await page.route(detailUrl, async (route) => {
		requestStarted();
		await release;
		await route.fallback();
	});
	await page.goto("/app/mahnung-workflow?party=CUST-UI-MAHN");
	await page.getByRole("button", { name: /DUN-OTHER-TENANT/ }).click();
	await requested;
	await page.locator(".mh-tenant-select").selectOption("CUST-UI-SECOND");
	await expect(page.locator(".mh-tenant-select")).toHaveValue("CUST-UI-SECOND");
	const response = page.waitForResponse((response) => response.url().endsWith(".get_dunning_detail"));
	completeRequest();
	await response;
	await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
	await expect(page.locator(".mh-past-card")).toHaveCount(0);
});

test("OP-Skonto-Vorschau erhält die Rechnungs-Cents bei halben Centbeträgen", async ({ page }, testInfo) => {
	await page.clock.setFixedTime(new Date(`${TODAY}T12:00:00Z`));
	const state = {
		openItemsCalls: [], mahnCalls: [], createdDunnings: [], createdBulkDunnings: [],
		createdPayments: [], createdRefunds: [], writeOffs: [], failNextOpenItems: false,
		openRows: openRows.map((row) => row.belegart === "Purchase Invoice"
			? { ...row, offen: 880.25, rechnungsbetrag: 880.25 } : row),
	};
	await login(page);
	await installOpWorkflowMocks(page, state);
	await page.goto("/app/op-workflow");
	await expect(page.getByRole("heading", { name: "Noch offene Rechnungen und Forderungen" })).toBeVisible();
	await page.evaluate(() => window.OP_ADAPTER.refresh({ company: "HV Bugtest" }));
	await page.getByRole("button", { name: /Rechnungen/ }).click();
	await page.getByRole("button", { name: "Zahlung anlegen" }).click();
	await expect(page.getByRole("heading", { name: "Zahlung an Lieferant anlegen" })).toBeVisible();
	const texts = await page.locator(".op-preview-row .op-preview-val").allTextContents();
	const amounts = texts.map((value) => Number(value.replace(/[\s€−]/g, "").replaceAll(".", "").replace(",", ".")));
	await page.screenshot({ path: testInfo.outputPath("skonto-preview.png") });
	await page.getByPlaceholder("z. B. Überweisungs-ID").fill("UI-HALBCENT-SKONTO");
	await page.getByRole("button", { name: /Zahlung als Draft anlegen/ }).click();
	expect(state.createdPayments).toHaveLength(1);
	await testInfo.attach("skonto-cent-readback", {
		body: Buffer.from(JSON.stringify({ texts, amounts, rpc: state.createdPayments[0] }, null, 2)),
		contentType: "application/json",
	});
	expect(amounts).toHaveLength(3);
	expect(Math.round((amounts[1] + amounts[2]) * 100), "angezeigter Skonto + Auszahlung = Rechnungsbetrag").toBe(Math.round(amounts[0] * 100));
	expect(Number(state.createdPayments[0].skonto_amount), "RPC-Skonto entspricht angezeigtem Centbetrag").toBe(amounts[1]);
});

test("OP-Workflow erstellt echte Mahnung als Dunning-Draft in der Datenbank", async ({ page }, testInfo) => {
	const runId = `${Date.now()}`;
	let fixture = null;

	try {
		benchExecute("hausverwaltung.cypress_fixtures.cleanup_real_op_dunning", {
			kwargs: { run_id: runId },
		});
		fixture = seedRealDunning(runId);

		expect(fixture?.sales_invoice, "Seed Sales Invoice").toBeTruthy();
		expect(fixture?.customer_name, "Seed Customer").toContain(runId);
		expect(dunningsForInvoice(fixture.sales_invoice), "vor UI-Aktion keine Mahnung").toHaveLength(0);

		await login(page);
		await page.goto("/app/op-workflow?view=mahnwesen");
		await expect(page.getByRole("heading", { name: "Mahnwesen" })).toBeVisible();

		await page.locator(".op-search").fill(runId);
		await expect(page.getByText(fixture.customer_name).first()).toBeVisible();

		const candidateRow = page.locator("tr", { hasText: fixture.customer_name }).first();
		await candidateRow.locator(".op-row-toggle").click();
		await expect(page.getByText(fixture.sales_invoice).first()).toBeVisible();
		await page.locator(`tr:has-text("${fixture.customer_name}") + tr .op-mahn-detail input[type="checkbox"]`).first().check();
		await expect(candidateRow.getByRole("button", { name: "Mahnung erstellen" })).toBeEnabled();
		await candidateRow.getByRole("button", { name: "Mahnung erstellen" }).click();

		await expect(page).toHaveURL(/mahnung-workflow/);
		await expect(page.getByRole("heading", { name: "Mahnung erstellen" })).toBeVisible();
		await expect(page.locator(".mh-tenant-select")).toHaveValue(fixture.customer);
		await expect(page.getByText(fixture.sales_invoice).first()).toBeVisible();
		await page.getByLabel("Briefvorlage für diesen Fall").selectOption("");
		await page.getByRole("button", { name: "Als Draft speichern" }).click();

		await expect(page.getByRole("heading", { name: "Mahnung-Draft erstellt" })).toBeVisible();
		await expect.poll(() => dunningsForInvoice(fixture.sales_invoice).length, {
			message: "Dunning wurde in der DB angelegt",
			timeout: 15000,
		}).toBe(1);

		const [dunning] = dunningsForInvoice(fixture.sales_invoice);
		const invariant = readDunningInvariant(fixture);
		await testInfo.attach("database-readback", { body: Buffer.from(JSON.stringify({ fixture, dunning, invariant }, null, 2)), contentType: "application/json" });
		expect(invariant.leases).toEqual([expect.objectContaining({ name: fixture.mietvertrag, kunde: fixture.customer, wohnung: fixture.wohnung })]);
		expect(Number(invariant.invoice.grand_total)).toBe(123.45);
		expect(Number(invariant.invoice.outstanding_amount)).toBe(123.45);
		expect(invariant.invoice.customer).toBe(fixture.customer);
		expect(invariant.invoice).toMatchObject({ company: fixture.company, wohnung: fixture.wohnung, cost_center: fixture.cost_center });
		expect(invariant.items).toEqual([{ wohnung: fixture.wohnung, cost_center: fixture.cost_center }]);
		expect(invariant.property).toEqual({ name: fixture.immobilie, kostenstelle: fixture.cost_center });
		expect(dunning).toMatchObject({
			docstatus: 0,
			sales_invoice: fixture.sales_invoice,
			customer: fixture.customer,
			dunning_type: fixture.dunning_type,
		});
		expect(Number(dunning.outstanding_amount)).toBeCloseTo(Number(fixture.outstanding_amount), 2);
		if (fixture.serienbrief_vorlage) {
			expect(dunning.hv_serienbrief_vorlage).toBe(fixture.serienbrief_vorlage);
		}
	} finally {
		if (fixture) {
			cleanupRealDunning(fixture);
		}
	}
});

test("Geführter Mahnungsworkflow erstellt echten Dunning-Draft in der Datenbank", async ({ page }, testInfo) => {
	const runId = `${Date.now()}`;
	let fixture = null;

	try {
		benchExecute("hausverwaltung.cypress_fixtures.cleanup_real_op_dunning", {
			kwargs: { run_id: runId },
		});
		fixture = seedRealDunning(runId);

		expect(fixture?.sales_invoice, "Seed Sales Invoice").toBeTruthy();
		expect(dunningsForInvoice(fixture.sales_invoice), "vor UI-Aktion keine Mahnung").toHaveLength(0);

		const standardForAccountsUser = benchPython(`import frappe, json
from hausverwaltung.hausverwaltung.page.mahnung_workflow import mahnung_workflow as workflow
assert frappe.conf.hv_disposable_test_site
role = frappe.get_doc({"doctype": "Role", "role_name": "HV104 Mahnrecht " + ${JSON.stringify(runId)}}).insert()
user = frappe.get_doc({
    "doctype": "User", "email": "hv104-" + ${JSON.stringify(runId)} + "@example.invalid",
    "first_name": "HV104 Buchhaltung", "user_type": "System User",
    "send_welcome_email": 0, "roles": [{"role": "Accounts User"}, {"role": role.name}],
}).insert()
for doctype, may_create in (("Dunning", 1), ("Sales Invoice", 0)):
    frappe.get_doc({
        "doctype": "Custom DocPerm", "parent": doctype, "parenttype": "DocType",
        "parentfield": "permissions", "role": role.name, "permlevel": 0,
        "read": 1, "write": may_create, "create": may_create,
    }).insert()
    frappe.clear_cache(doctype=doctype)
frappe.set_user(user.name)
try:
    assert frappe.has_permission("Dunning", "create"), "Dunning-Anlagerecht fehlt"
    assert not frappe.has_permission("Serienbrief Vorlage", "read"), "Vorlagen-Leserecht ist zu weit"
    args = {
        "sales_invoices": [${JSON.stringify(fixture.sales_invoice)}],
        "dunning_type": ${JSON.stringify(fixture.dunning_type)},
        "serienbrief_werte": [{"variable": "ansprechpartner", "wert": "Rollen-Test"}],
    }
    for action, extra in ((workflow.render_dunning_preview_pdf, {}), (workflow.create_dunning, {"finalize": False})):
        try:
            action(**args, **extra, serienbrief_vorlage=${JSON.stringify(fixture.serienbrief_vorlage)})
        except frappe.PermissionError:
            pass
        else:
            raise AssertionError("Explizite Vorlage ohne Leserecht akzeptiert")
    context = workflow.get_dunning_context(${JSON.stringify(fixture.customer)})
    assert context["briefvorlagen"] == []
    args["expected_stage_template"] = ${JSON.stringify(fixture.serienbrief_vorlage)}
    preview = workflow.render_dunning_preview_pdf(**args)
    draft = workflow.create_dunning(**args, finalize=False)
    print(json.dumps({
        "role": "Accounts User", "pdf": preview["pdf_base64"].startswith("JVBER"),
        "template": frappe.db.get_value("Dunning", draft["dunning"], "hv_serienbrief_vorlage"),
    }))
finally:
    frappe.db.rollback()
    frappe.set_user("Administrator")
    for doctype in ("Dunning", "Sales Invoice"):
        frappe.clear_cache(doctype=doctype)`);
		expect(standardForAccountsUser).toEqual({ role: "Accounts User", pdf: true, template: fixture.serienbrief_vorlage });

		await login(page);
		await page.goto(`/app/mahnung-workflow?party=${encodeURIComponent(fixture.customer)}&invoices=${encodeURIComponent(fixture.sales_invoice)}`);
		await expect(page.getByRole("heading", { name: "Mahnung erstellen" })).toBeVisible();
		await expect(page.locator(".mh-tenant-select")).toHaveValue(fixture.customer);
		await expect(page.getByText(fixture.sales_invoice).first()).toBeVisible();
		await page.getByLabel("Briefvorlage für diesen Fall").selectOption("");

		await page.getByRole("button", { name: "Als Draft speichern" }).click();
		await expect(page.getByRole("heading", { name: "Mahnung-Draft erstellt" })).toBeVisible();
		await expect.poll(() => dunningsForInvoice(fixture.sales_invoice).length, {
			message: "Dunning wurde in der DB angelegt",
			timeout: 15000,
		}).toBe(1);

		const [dunning] = dunningsForInvoice(fixture.sales_invoice);
		const invariant = readDunningInvariant(fixture);
		await testInfo.attach("database-readback", { body: Buffer.from(JSON.stringify({ fixture, dunning, invariant }, null, 2)), contentType: "application/json" });
		expect(invariant.leases).toEqual([expect.objectContaining({ name: fixture.mietvertrag, kunde: fixture.customer, wohnung: fixture.wohnung })]);
		expect(Number(invariant.invoice.grand_total)).toBe(123.45);
		expect(Number(invariant.invoice.outstanding_amount)).toBe(123.45);
		expect(invariant.invoice.customer).toBe(fixture.customer);
		expect(invariant.invoice).toMatchObject({ company: fixture.company, wohnung: fixture.wohnung, cost_center: fixture.cost_center });
		expect(invariant.items).toEqual([{ wohnung: fixture.wohnung, cost_center: fixture.cost_center }]);
		expect(invariant.property).toEqual({ name: fixture.immobilie, kostenstelle: fixture.cost_center });
		expect(dunning).toMatchObject({
			docstatus: 0,
			sales_invoice: fixture.sales_invoice,
			customer: fixture.customer,
			dunning_type: fixture.dunning_type,
		});
		expect(Number(dunning.outstanding_amount)).toBeCloseTo(Number(fixture.outstanding_amount), 2);
		if (fixture.serienbrief_vorlage) {
			expect(dunning.hv_serienbrief_vorlage).toBe(fixture.serienbrief_vorlage);
		}
	} finally {
		if (fixture) {
			cleanupRealDunning(fixture);
		}
	}
});

const recommendationFields = ["mahnung_brief_standard", "mahnung_brief_teilzahlung", "mahnung_brief_staffelmiete", "mahnung_brief_bk_nachzahlung"];

function setRecommendationLetters(letters) {
	return benchPython(`import frappe, json
doctype = "Hausverwaltung Einstellungen"
assert frappe.conf.hv_disposable_test_site
fields = ${JSON.stringify(recommendationFields)}
values = json.loads(${JSON.stringify(JSON.stringify(letters))})
previous = [frappe.db.get_single_value(doctype, field) for field in fields]
for field, value in zip(fields, values):
    frappe.db.set_single_value(doctype, field, value)
frappe.clear_document_cache(doctype)
frappe.db.commit()
print(json.dumps(previous))`);
}

function bookDunningTestPayment(fixture, amount) {
	return benchPython(`import frappe, json
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from hausverwaltung.cypress_fixtures import _leaf_account
assert frappe.conf.hv_disposable_test_site
invoice = frappe.get_doc("Sales Invoice", ${JSON.stringify(fixture.sales_invoice)})
paid = ${amount === null ? "invoice.outstanding_amount" : JSON.stringify(amount)}
bank = _leaf_account(invoice.company, account_type="Bank")
payment = get_payment_entry("Sales Invoice", invoice.name, bank_account=bank)
payment.paid_amount = payment.received_amount = paid
payment.references[0].allocated_amount = paid
payment.reference_no = "HV104-" + invoice.name
payment.reference_date = frappe.utils.nowdate()
payment.insert()
payment.submit()
frappe.db.commit()
print(json.dumps(payment.name))`);
}

function pdfText(pdfBase64) {
	return benchPython(`import base64, io, json
from pypdf import PdfReader
pdf = PdfReader(io.BytesIO(base64.b64decode(${JSON.stringify(pdfBase64)})))
print(json.dumps(" ".join(page.extract_text() for page in pdf.pages)))`);
}

function prepareDunningMail(fixture, other, address, otherAddress) {
	return benchPython(`import frappe, json
from unittest.mock import patch
from frappe.email.doctype.email_account.email_account import EmailAccount
assert frappe.conf.hv_disposable_test_site
assert not frappe.db.exists("Email Account", {"enable_outgoing": 1})
previous = frappe.db.get_default("suspend_email_queue")
frappe.db.set_default("suspend_email_queue", 1)
contact = frappe.get_doc("Contact", ${JSON.stringify(fixture.contact)})
contact.update({"first_name": "Alex", "last_name": "Muster"})
contact.append("email_ids", {"email_id": ${JSON.stringify(address)}, "is_primary": 1})
contact.save()
other_contact = frappe.get_doc("Contact", ${JSON.stringify(other.contact)})
other_contact.update({"first_name": "Bela", "last_name": "Muster"})
other_contact.append("email_ids", {"email_id": ${JSON.stringify(otherAddress)}, "is_primary": 1})
other_contact.save()
other_lease = frappe.get_doc("Mietvertrag", ${JSON.stringify(other.mietvertrag)})
other_lease.append("mieter", {"mieter": contact.name, "rolle": "Hauptmieter"}).db_insert()
with patch.object(EmailAccount, "validate_smtp_conn"):
    account = frappe.get_doc({
        "doctype": "Email Account", "email_account_name": ${JSON.stringify(fixture.run_id)},
        "email_id": "dunning-test@example.invalid", "enable_outgoing": 1, "default_outgoing": 1,
        "smtp_server": "127.0.0.1", "smtp_port": 1, "no_smtp_authentication": 1,
    }).insert()
frappe.db.commit()
print(json.dumps({"account": account.name, "previous": previous}))`);
}

function processDunningMail(dunning, queueName, shouldFail) {
	return benchPython(`import base64, json, frappe
from email import message_from_bytes
from smtplib import SMTPException
from unittest.mock import MagicMock, patch
from frappe.email.doctype.email_queue import email_queue as core
from frappe.email.doctype.email_queue.email_queue import SendMailContext
assert frappe.conf.hv_disposable_test_site and str(frappe.db.get_default("suspend_email_queue")) == "1"
queue = frappe.get_doc("Email Queue", ${JSON.stringify(queueName)})
assert (queue.reference_doctype, queue.reference_name) == ("Dunning", ${JSON.stringify(dunning)})
assert len(queue.recipients) == 1 and queue.recipients[0].recipient.endswith("@example.invalid")
session = MagicMock()
session.has_extn.return_value = False
should_fail = ${shouldFail ? "True" : "False"}
if should_fail:
    session.sendmail.side_effect = SMTPException("synthetischer SMTP-Fehler")
with patch.object(SendMailContext, "notify_failed_email"), patch.object(core, "get_email_retry_limit", return_value=0):
    try:
        queue.send(smtp_server_instance=frappe._dict(session=session), force_send=True)
    except SMTPException:
        assert should_fail
if not should_fail:
    # Reprocessing a sent queue row must never call SMTP again.
    queue.reload().send(smtp_server_instance=frappe._dict(session=session), force_send=True)
session.sendmail.assert_called_once()
call = session.sendmail.call_args.kwargs
message = message_from_bytes(call["msg"])
attachments = [part for part in message.walk() if part.get_filename()]
assert len(attachments) == 1
queue.reload()
print(json.dumps({
    "status": queue.status, "recipient": call["to_addrs"], "filename": attachments[0].get_filename(),
    "pdf": base64.b64encode(attachments[0].get_payload(decode=True)).decode(),
}))`);
}

function checkDunningMailWithOldSnapshot(dispatch, contact, address) {
	return benchPython(`import frappe, json
from unittest.mock import MagicMock
from frappe.database import get_db
from frappe.email.doctype.email_queue.email_queue import retry_sending
assert frappe.conf.hv_disposable_test_site
frappe.db.rollback()
frappe.db.sql("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
queue = frappe.get_doc("Email Queue", ${JSON.stringify(dispatch.email_queue)})
assert queue.reference_name == ${JSON.stringify(dispatch.dunning)}
assert [row.recipient for row in queue.recipients] == [${JSON.stringify(address)}]
assert queue.status == "Not Sent"
email = frappe.get_doc("Contact", ${JSON.stringify(contact)}).email_ids[0]
assert email.email_id == ${JSON.stringify(address)}
conf = frappe.conf
writer = get_db(
    socket=conf.db_socket, host=conf.db_host, port=conf.db_port,
    user=conf.db_user or conf.db_name, password=conf.db_password, cur_db_name=conf.db_name,
)
update_address = "UPDATE \`tabContact Email\` SET email_id = %s WHERE name = %s"
snapshot_conflict = False
try:
    assert writer.sql("SELECT CONNECTION_ID()") != frappe.db.sql("SELECT CONNECTION_ID()")
    writer.sql(update_address, ("hv113-snapshot-changed@example.invalid", email.name))
    writer.commit()
    assert frappe.db.get_value("Contact Email", email.name, "email_id") == email.email_id
    smtp = MagicMock()
    smtp.has_extn.return_value = False
    server = frappe._dict(session=smtp)
    try:
        queue.send(smtp_server_instance=server, force_send=True)
    except frappe.QueryDeadlockError as error:
        # MariaDB with snapshot isolation can reject a locking read of a changed row.
        assert error.args[0].args[0] == 1020, error
        smtp.sendmail.assert_not_called()
        snapshot_conflict = True
        frappe.db.rollback()
        # A later scheduler attempt starts a fresh transaction.
        queue.reload().send(smtp_server_instance=server, force_send=True)
    smtp.sendmail.assert_not_called()
    queue_status = queue.reload().status
    assert queue_status == "Error"
    frappe.db.commit()
finally:
    frappe.db.rollback()
    writer.sql(update_address, (email.email_id, email.name))
    writer.commit()
    writer.close()
retry_sending([queue.name])
assert queue.reload().status == "Not Sent"
frappe.db.commit()
print(json.dumps({"queueStatus": queue_status, "smtpCalls": smtp.sendmail.call_count,
                  "snapshotConflict": snapshot_conflict}))`);
}

function changeDunningMailAddress(contact, address) {
	benchPython(`import frappe
assert frappe.conf.hv_disposable_test_site
doc = frappe.get_doc("Contact", ${JSON.stringify(contact)})
doc.email_ids[0].email_id = ${JSON.stringify(address)}
doc.save()
frappe.db.commit()`);
}

function cleanupDunningMail(mail, dunnings) {
	benchPython(`import frappe
assert frappe.conf.hv_disposable_test_site
for doctype in ("Email Queue", "Communication"):
    for name in frappe.get_all(doctype, filters={
        "reference_doctype": "Dunning", "reference_name": ["in", ${JSON.stringify(dunnings)}],
    }, pluck="name"):
        frappe.delete_doc(doctype, name, force=True)
frappe.delete_doc("Email Account", ${JSON.stringify(mail.account)})
frappe.db.set_default("suspend_email_queue", ${mail.previous == null ? "None" : JSON.stringify(mail.previous)})
frappe.db.commit()`);
}

test("Briefempfehlung je Vertrag aus den offenen Posten mit manueller PDF-Auswahl", async ({ page }, testInfo) => {
	test.setTimeout(180_000);
	const runId = `HV104${Date.now()}`;
	const fixtures = [];
	const payments = [];
	let additionalInvoices = [];
	let previousLetters;
	let mail;
	let final;
	let secondFinal;
	const confirmedAddress = "hv113-shared@example.invalid";
	const otherAddress = "hv113-other-contract@example.invalid";
	const emailChannel = page.getByRole("button", { name: "E-Mail", exact: true });
	const recipient = (address) => page.getByRole("checkbox", { name: address, exact: true });
	const confirmMail = page.getByRole("button", { name: "Erstellen & E-Mail einreihen", exact: true });
	const post = (method) => page.waitForResponse((response) =>
		response.url().endsWith(`.mahnung_workflow.${method}`), { timeout: 15_000 });
	const letter = () => page.getByLabel("Briefvorlage für diesen Fall");
	const account = page.locator(".mh-var-grid .mh-field", { hasText: "Empfänger-IBAN" }).locator("input");
	const draftButton = () => page.getByRole("button", { name: "Als Draft speichern" });
	const recommendation = () => page.getByRole("button", { name: /Vorschlag übernehmen/ });
	const tenant = page.locator(".mh-tenant-select");
	const frame = page.getByTitle("Vorschau des Mahnungsschreibens");
	const previewRoute = "**/api/method/**.render_dunning_preview_pdf";
	const previewFailure = (message) => ({
		status: 417,
		json: {
			exc_type: "ValidationError",
			_server_messages: JSON.stringify([JSON.stringify({ message, raise_exception: 1 })]),
		},
	});
	const nextPaint = () => page.evaluate(() =>
		new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
	const waitForPreview = (fixture) => page.waitForResponse((response) =>
		response.url().endsWith(".render_dunning_preview_pdf")
		&& (response.request().postData() || "").includes(fixture.sales_invoice), { timeout: 15_000 });
	const visiblePdfText = async () => {
		await expect(frame).toBeVisible();
		const bytes = await frame.evaluate(async (element) =>
			Array.from(new Uint8Array(await (await fetch(element.src)).arrayBuffer())));
		return pdfText(Buffer.from(bytes).toString("base64"));
	};
	const chooseAndCheckPdf = async (fixture, choice, text) => {
		const response = waitForPreview(fixture);
		await letter().selectOption(choice);
		const result = await response;
		expect(result.ok(), (await result.json()).exception).toBe(true);
		expect(await visiblePdfText()).toContain(text);
	};
	const captureLetterChoice = async (filename) => {
		await letter().evaluate((select) => select.closest(".mh-field").scrollIntoView({ block: "center" }));
		await page.screenshot({ path: testInfo.outputPath(filename) });
	};
	const chooseInvoices = async (rows) => {
		await page.goto("/app/op-workflow");
		await page.getByRole("textbox", { name: "Fälligkeit von", exact: true }).fill("01.05.2026");
		await page.getByRole("textbox", { name: "Fälligkeit von", exact: true }).press("Tab");
		await page.locator(".op-search").fill(runId);
		for (const fixture of rows) {
			await page.getByRole("row").filter({ hasText: fixture.sales_invoice })
				.locator(".col-check input").check();
		}
		await page.getByRole("button", { name: "Mahnung erstellen", exact: true })
			.and(page.locator(".op-bulk-btn")).click();
		await expect(page.getByRole("heading", { name: "Mahnung erstellen", exact: true })).toBeVisible();
	};

	try {
		benchPython("import frappe\nassert frappe.conf.hv_disposable_test_site");
		for (const day of [15, 16, 17]) {
			fixtures.push(seedRealDunning(`${runId}-${day}`, `2026-05-${day}`, true));
		}
		const [standard, partial, ambiguous] = fixtures;
		mail = prepareDunningMail(partial, ambiguous, confirmedAddress, otherAddress);
		const templates = fixtures.map((fixture) => fixture.serienbrief_vorlage);
		previousLetters = setRecommendationLetters([...templates, null]);
		const pathIban = benchPython(`import frappe, json
from frappe.utils import add_years, nowdate
from hausverwaltung.cypress_fixtures import ensure_bankimport_bank_account
bank = frappe.get_doc("Bank Account", ensure_bankimport_bank_account()["bank_account"])
assert bank.iban and bank.account
for property_name in ${JSON.stringify(fixtures.map((fixture) => fixture.immobilie))}:
    property_doc = frappe.get_doc("Immobilie", property_name)
    property_doc.append("bankkonten", {"konto": bank.account, "ist_hauptkonto": 1})
    property_doc.save()
lease = frappe.get_doc("Mietvertrag", ${JSON.stringify(ambiguous.mietvertrag)})
lease.append("miete", {"von": add_years(nowdate(), 1), "miete": 135, "art": "Monatlich"})
lease.save()
frappe.db.set_value("Dunning Type", ${JSON.stringify(standard.dunning_type)}, "hv_serienbrief_vorlage", ${JSON.stringify(standard.serienbrief_vorlage)})
for i, template in enumerate(${JSON.stringify(fixtures.map((fixture) => fixture.serienbrief_vorlage))}):
    doc = frappe.get_doc("Serienbrief Vorlage", template)
    doc.content = (
        "<p>Briefvariante-" + str(i) + " {{ ansprechpartner }} {{ kontonummer }}</p>"
        "<p>Vertragskunde {{ objekt.customer.name }} {{ objekt.customer.customer_name }}</p>"
        "{% for posten in objekt.overdue_payments %}"
        "<p>Wohnung {{ posten.sales_invoice.wohnung.name }} Beleg {{ posten.sales_invoice.name }}</p>"
        "{% endfor %}"
    )
    doc.append("variables", {"variable": "kontonummer", "label": "Empfänger-IBAN", "variable_type": "String", "optional": 1})
    if i == 1:
        doc.append("variablenbelegungen", {"bezeichnung": "Teilzahlungskonto", "ist_standard": 1,
            "werte": json.dumps({"kontonummer": {"value": "TEST-IBAN-TEILZAHLUNG"}})})
    if i == 0:
        doc.variablen_werte = json.dumps({"kontonummer": {"value": "TEST-IBAN-STANDARD"}})
    if i == 2:
        bank_path = "objekt.mietvertrag.wohnung.immobilie.bank_konto"
        doc.variablen_werte = json.dumps({
            "kontonummer": {"path": bank_path + ".iban"},
            "firmenkonto": {"path": bank_path + ".is_company_account"},
        })
        doc.append("variables", {"variable": "firmenkonto", "label": "Firmenkonto", "variable_type": "Bool"})
        doc.content += "<p>{% if firmenkonto %}KONTO-WAHR{% else %}KONTO-FALSCH{% endif %}</p>"
    doc.save()
frappe.db.commit()
print(json.dumps(bank.iban))`);
		additionalInvoices = benchPython(`import frappe, json
from hausverwaltung.cypress_fixtures import _ensure_test_item
assert frappe.conf.hv_disposable_test_site
source = frappe.get_doc("Sales Invoice", ${JSON.stringify(ambiguous.sales_invoice)})
lease = frappe.get_doc("Mietvertrag", ${JSON.stringify(ambiguous.mietvertrag)})
assert frappe.get_all("Mietvertrag", filters={"kunde": source.customer}, pluck="name") == [lease.name]
assert source.wohnung == lease.wohnung
legacy_item = _ensure_test_item(source.company, source.items[0].income_account)
if not frappe.db.exists("Item", "BK Nachzahlung"):
    frappe.copy_doc(frappe.get_doc("Item", legacy_item)).update({"item_code": "BK Nachzahlung", "item_name": "BK Nachzahlung"}).insert()
names = []
for item in ("BK Nachzahlung", legacy_item):
    invoice = frappe.copy_doc(source)
    invoice.items[0].update({"item_code": item, "item_name": item, "description": "Miete und Staffelmiete"})
    invoice.update({"mietabrechnung_id": None, "remarks": "Staffelmiete, wiederholt verspätet", "set_posting_time": 1})
    invoice.insert()
    invoice.submit()
    names.append(invoice.name)
frappe.db.commit()
print(json.dumps(names))`);
		const [settlement, legacy] = additionalInvoices;
		await login(page);
		const openInvoice = async (invoice) => {
			await page.goto(`/app/mahnung-workflow?${new URLSearchParams({ party: ambiguous.customer, invoice })}`);
			await expect(page.locator(".mh-tenant-select")).toHaveValue(ambiguous.customer);
		};
		const selectInvoice = (name) => page.getByRole("checkbox", { name: `${name} auswählen`, exact: true });

		await openInvoice(ambiguous.sales_invoice);
		await expect(recommendation()).toContainText(ambiguous.serienbrief_vorlage);
		await openInvoice(settlement);
		await expect(page.getByText(/Betriebskosten-Nachforderung ist keine passende Briefvorlage/)).toBeVisible();
		await expect(recommendation()).toHaveCount(0);

		setRecommendationLetters([...templates, standard.serienbrief_vorlage]);
		await openInvoice(settlement);
		await expect(recommendation()).toContainText(standard.serienbrief_vorlage);
		await letter().selectOption(partial.serienbrief_vorlage);
		const mixedResponse = waitForPreview({ sales_invoice: ambiguous.sales_invoice });
		await selectInvoice(ambiguous.sales_invoice).check();
		expect((await mixedResponse).ok()).toBe(true);
		await expect(page.getByText(/unterschiedliche oder nicht eindeutig zugeordnete Forderungen/)).toBeVisible();
		await expect(recommendation()).toHaveCount(0);
		await expect(letter()).toHaveValue(partial.serienbrief_vorlage);
		const mixedText = await visiblePdfText();
		expect(mixedText).toContain(`Vertragskunde ${ambiguous.customer} `);
		expect(mixedText).toContain(settlement);
		expect(mixedText).toContain(ambiguous.sales_invoice);

		payments.push(bookDunningTestPayment({ sales_invoice: legacy }, 20));
		await openInvoice(legacy);
		await expect(page.getByText(/Forderungsart der ausgewählten Rechnungen ist nicht eindeutig belegt/)).toBeVisible();
		await expect(recommendation()).toHaveCount(0);
		payments.push(bookDunningTestPayment({ sales_invoice: settlement }, 20));
		await openInvoice(settlement);
		await expect(recommendation()).toContainText(standard.serienbrief_vorlage);

		payments.push(bookDunningTestPayment(partial, 20));
		payments.push(bookDunningTestPayment(ambiguous, 20));

		await chooseInvoices([standard]);
		await expect(page.locator(".mh-tenant-select")).toHaveValue(standard.customer);
		await expect(page.getByText(/vollständig offen und die Monatsmiete/)).toBeVisible();
		await expect(recommendation()).toContainText(standard.serienbrief_vorlage);
		await expect(draftButton()).toBeDisabled();
		await expect(frame).toHaveCount(0);
		await expect(letter().locator('option[value=""]')).toContainText(standard.serienbrief_vorlage);
		await chooseAndCheckPdf(standard, "", "Briefvariante-0");
		expect(await visiblePdfText()).toContain("TEST-IBAN-STANDARD");
		await chooseAndCheckPdf(standard, ambiguous.serienbrief_vorlage, pathIban);
		await expect(account).toHaveValue("");
		const pathPdfText = await visiblePdfText();
		expect(pathPdfText).not.toContain("TEST-IBAN-STANDARD");
		expect(pathPdfText).toContain("KONTO-WAHR");
		const companyAccount = page.locator(".mh-var-grid .mh-field", { hasText: "Firmenkonto" }).locator("select");
		await expect(companyAccount.locator("option:checked")).toHaveText("Wert aus der Briefvorlage");
		for (const [value, text] of [["0", "KONTO-FALSCH"], ["", "KONTO-WAHR"]]) {
			const response = waitForPreview(standard);
			await companyAccount.selectOption(value);
			expect((await response).ok()).toBe(true);
			expect(await visiblePdfText()).toContain(text);
		}
		await chooseAndCheckPdf(standard, partial.serienbrief_vorlage, "Briefvariante-1");
		await chooseAndCheckPdf(standard, "", "Briefvariante-0");
		await expect(draftButton()).toBeEnabled();

		await page.goto("/app/mahnung-workflow");
		await tenant.selectOption(standard.customer);
		await page.evaluate(() => {
			const actions = window.MAHN_ACTIONS;
			const render = actions.previewDunning.bind(actions);
			// Hold the real server result before it is delivered to the first editor.
			actions.previewDunning = async (payload) => {
				actions.previewDunning = render;
				const result = await render(payload);
				await new Promise((resolve) => { window.releaseDunningPreview = resolve; });
				return result;
			};
		});
		const delayedResponse = waitForPreview(standard);
		try {
			await letter().selectOption("");
			await expect(page.getByText("PDF wird erzeugt …")).toBeVisible();
			const previousResult = await delayedResponse;
			expect(previousResult.ok()).toBe(true);
			expect(pdfText((await previousResult.json()).message.pdf_base64)).toContain("Briefvariante-0");
			await page.waitForFunction(() => typeof window.releaseDunningPreview === "function");
			await tenant.selectOption(partial.customer);
			await expect(letter()).toHaveValue("__choose__");
			await expect(frame).toHaveCount(0);
			await expect(page.getByText("Bitte eine Serienbriefvorlage für die Vorschau auswählen.")).toBeVisible();
			await page.route(previewRoute, (route) => route.fulfill(previewFailure("Der Posten ist bereits ausgeglichen.")), { times: 1 });
			await letter().selectOption("");
			await expect(page.getByText(/Die PDF-Vorschau konnte nicht geladen werden/)).toBeVisible();
			await expect(page.locator(".mh-pdf-preview-error")).toContainText("Der Posten ist bereits ausgeglichen.");
			await expect(page.locator(".modal.show")).toHaveCount(0);
			await chooseAndCheckPdf(partial, partial.serienbrief_vorlage, "Briefvariante-1");
		} finally {
			await page.evaluate(() => window.releaseDunningPreview?.());
			await nextPaint();
		}
		expect(await visiblePdfText()).toContain("Briefvariante-1");

		let releaseError;
		const heldError = new Promise((resolve) => { releaseError = resolve; });
		const staleMessage = "Verspäteter Fehler des vorherigen Vertrags.";
		const deliverError = async (route) => {
			if (!(route.request().postData() || "").includes(partial.sales_invoice)) {
				await route.continue();
				return;
			}
			await heldError;
			await route.fulfill(previewFailure(staleMessage));
		};
		await page.route(previewRoute, deliverError);
		const failedRequest = page.waitForRequest((request) =>
			request.url().endsWith(".render_dunning_preview_pdf") && (request.postData() || "").includes(partial.sales_invoice));
		const staleError = waitForPreview(partial);
		try {
			await letter().selectOption("");
			await failedRequest;
			await tenant.selectOption(standard.customer);
			await chooseAndCheckPdf(standard, "", "Briefvariante-0");
		} finally {
			releaseError();
		}
		const failedPreview = await staleError;
		expect(failedPreview.status()).toBe(417);
		await failedPreview.finished();
		await page.unroute(previewRoute, deliverError);
		await nextPaint();
		await expect(page.getByText(staleMessage)).toHaveCount(0);
		await expect(page.locator(".modal.show")).toHaveCount(0);
		expect(await visiblePdfText()).toContain("Briefvariante-0");

		await chooseInvoices(fixtures);
		await expect(page.locator(".mh-tenant-select")).toHaveValue(standard.customer);
		await expect(recommendation()).toContainText(standard.serienbrief_vorlage);
		await recommendation().click();
		await account.fill("TEST-IBAN-NUR-FALL-1");
		await page.getByRole("button", { name: "Fall 1 von 3 überspringen" }).click();
		await expect(page.locator(".mh-tenant-select")).toHaveValue(partial.customer);
		await expect(letter()).toHaveValue("__choose__");
		await expect(account).toHaveValue("TEST-IBAN-STANDARD");
		await expect(page.getByText(/Teilzahlungen gebucht/)).toBeVisible();
		await expect(recommendation()).toContainText(partial.serienbrief_vorlage);
		await recommendation().click();
		await expect(letter()).toHaveValue(partial.serienbrief_vorlage);
		await expect(account).toHaveValue("TEST-IBAN-TEILZAHLUNG");

		const previewResponse = page.waitForResponse((response) =>
			response.url().includes("mahnung_workflow.render_dunning_preview_pdf")
			&& (response.request().postData() || "").includes("HV104-Fallwert"), { timeout: 15_000 });
		await expect(letter().locator('option[value=""]')).toContainText(standard.serienbrief_vorlage);
		await letter().selectOption("");
		await expect(account).toHaveValue("TEST-IBAN-STANDARD");
		await page.locator(".mh-var-grid .mh-field", { hasText: "Ansprechpartner" }).locator("input").fill("HV104-Fallwert");
		const previewResult = await previewResponse;
		const previewBody = await previewResult.json();
		expect(previewResult.ok(), previewBody.exception).toBe(true);
		const preview = previewBody.message;
		const previewText = pdfText(preview.pdf_base64);
		expect(previewText).toContain("Briefvariante-0 HV104-Fallwert TEST-IBAN-STANDARD");
		expect(previewText).toContain(`Vertragskunde ${partial.customer} `);
		expect(previewText).toContain(`Wohnung ${partial.wohnung} Beleg ${partial.sales_invoice}`);
		expect(readDunningInvariant(partial).leases).toEqual([
			expect.objectContaining({ name: partial.mietvertrag, kunde: partial.customer, wohnung: partial.wohnung }),
		]);
		expect(previewText).not.toContain(ambiguous.sales_invoice);
		await expect(page.locator(".mh-pdf-preview-frame")).toBeVisible();
		await captureLetterChoice("briefauswahl-teilzahlung.png");
		expect(dunningsForInvoice(partial.sales_invoice)).toHaveLength(0);

		await emailChannel.click();
		await expect(confirmMail).toBeDisabled();
		await expect(recipient(confirmedAddress)).not.toBeChecked();
		await expect(recipient(otherAddress)).toHaveCount(0);

		const setStageTemplate = (name) => benchPython(`import frappe
assert frappe.conf.hv_disposable_test_site
frappe.db.set_value("Dunning Type", ${JSON.stringify(standard.dunning_type)}, "hv_serienbrief_vorlage", ${JSON.stringify(name)})
frappe.db.commit()`);
		setStageTemplate(partial.serienbrief_vorlage);
		try {
			const changedStage = post("create_dunning");
			await draftButton().click();
			expect((await changedStage).ok()).toBe(false);
			const changedStageDialog = page.getByRole("dialog").filter({ hasText: /Standard der Mahnstufe wurde geändert/ });
			await expect(changedStageDialog).toBeVisible();
			await changedStageDialog.getByRole("button").click();
			expect(dunningsForInvoice(partial.sales_invoice)).toHaveLength(0);
		} finally {
			setStageTemplate(standard.serienbrief_vorlage);
		}

		await draftButton().click();
		await expect(page.getByRole("heading", { name: "Mahnung-Draft erstellt" })).toBeVisible();
		const [draft] = dunningsForInvoice(partial.sales_invoice);
		expect(draft).toMatchObject({ customer: partial.customer, docstatus: 0, hv_serienbrief_vorlage: standard.serienbrief_vorlage });
		const draftVariables = benchPython(`import frappe, json
doc = frappe.get_doc("Dunning", ${JSON.stringify(draft.name)})
assert not frappe.db.exists("Email Queue", {"reference_doctype": "Dunning", "reference_name": doc.name})
assert not doc.get("hv_dunning_fee_sales_invoice")
print(json.dumps({row.variable: row.wert for row in doc.hv_serienbrief_werte}))
# Exercise the separate create-and-finalize path with the same editor selection.
assert frappe.conf.hv_disposable_test_site and doc.docstatus == 0
frappe.delete_doc("Dunning", doc.name)
frappe.db.commit()`);
		expect(draftVariables.ansprechpartner).toBe("HV104-Fallwert");
		expect(draftVariables.kontonummer).toBe("TEST-IBAN-STANDARD");
		await page.getByRole("button", { name: "Schließen", exact: true }).click();

		await expect(confirmMail).toBeDisabled();
		await recipient(confirmedAddress).check();

		const finalResponse = post("create_dunning");
		await confirmMail.click();
		const finalResult = await finalResponse;
		const finalBody = await finalResult.json();
		expect(finalResult.ok(), finalBody.exception).toBe(true);
		final = finalBody.message;
		await expect(page.getByRole("heading", { name: "E-Mail eingereiht", exact: true })).toBeVisible();
		expect(final).toMatchObject({ docstatus: 1, kanal: "E-Mail", email_recipients: [confirmedAddress] });
		expect(final.email_queue).toBeTruthy();
		expect(dunningsForInvoice(partial.sales_invoice)).toEqual([expect.objectContaining({
			name: final.dunning, customer: partial.customer, sales_invoice: partial.sales_invoice,
			docstatus: 1, hv_serienbrief_vorlage: standard.serienbrief_vorlage,
		})]);
		expect(dunningsForInvoice(standard.sales_invoice)).toHaveLength(0);
		const attachment = await page.request.get(final.pdf);
		expect(attachment.ok()).toBe(true);
		const finalText = pdfText((await attachment.body()).toString("base64"));
		expect(finalText).toBe(previewText);
		const snapshot = checkDunningMailWithOldSnapshot(final, partial.contact, confirmedAddress);
		expect(snapshot).toMatchObject({ queueStatus: "Error", smtpCalls: 0 });
		const failed = processDunningMail(final.dunning, final.email_queue, true);
		expect(failed).toMatchObject({ status: "Error", recipient: confirmedAddress });
		await page.locator(".mh-sent-card").getByRole("button", { name: "Schließen" }).click();
		const historyButton = page.getByRole("button", { name: new RegExp(final.dunning) });
		await historyButton.click();
		await expect(page.locator(".mh-past-status")).toContainText("E-Mail-Versand fehlgeschlagen");
		const retry = page.getByRole("button", { name: "E-Mail erneut einreihen", exact: true });
		changeDunningMailAddress(partial.contact, "hv113-changed@example.invalid");
		const rejectedRetry = post("retry_dunning_email");
		await retry.click();
		expect((await rejectedRetry).ok()).toBe(false);
		const staleAddressDialog = page.getByRole("dialog").filter({ hasText: /bestätigte Empfängerliste passt nicht mehr/ });
		await expect(staleAddressDialog).toBeVisible();
		await staleAddressDialog.getByRole("button").click();
		await expect(staleAddressDialog).toBeHidden();
		await expect(page.locator(".mh-past-status")).toContainText("E-Mail-Versand fehlgeschlagen");
		changeDunningMailAddress(partial.contact, confirmedAddress);
		await retry.click();
		await expect(page.locator(".mh-past-status")).toContainText("E-Mail eingereiht");
		const sent = processDunningMail(final.dunning, final.email_queue, false);
		expect(sent).toMatchObject({
			status: "Sent", recipient: confirmedAddress, filename: `${final.dunning}.pdf`,
			pdf: (await attachment.body()).toString("base64"),
		});
		expect(sent.pdf).toBe(failed.pdf);
		await page.locator(".mh-past-foot-actions").getByRole("button", { name: "Schließen", exact: true }).click();
		await historyButton.click();
		await expect(page.locator(".mh-past-status")).toContainText("E-Mail versendet");
		await page.locator(".mh-past-foot-actions").getByRole("button", { name: "Schließen", exact: true }).click();
		await page.getByRole("button", { name: /Fall 2 von 3 überspringen/ }).click();
		await expect(page.locator(".mh-tenant-select")).toHaveValue(ambiguous.customer);
		await expect(page.getByText(/Mehrere Briefregeln treffen zu/)).toBeVisible();
		await expect(recommendation()).toHaveCount(0);
		await expect(letter()).toHaveValue("__choose__");
		await expect(account).toHaveValue("TEST-IBAN-STANDARD");
		await expect(page.locator(".mh-var-grid .mh-field", { hasText: "Ansprechpartner" }).locator("input")).toHaveValue("");
		await expect(draftButton()).toBeDisabled();
		await captureLetterChoice("briefregeln-konflikt.png");

		await letter().selectOption(ambiguous.serienbrief_vorlage);
		payments.push(bookDunningTestPayment(ambiguous, null));
		const rejected = page.waitForResponse((response) => response.url().includes("mahnung_workflow.create_dunning"));
		await draftButton().click();
		expect((await rejected).ok()).toBe(false);
		expect(dunningsForInvoice(ambiguous.sales_invoice)).toHaveLength(0);
		await page.reload();
		await expect(page.getByText("Wählen Sie mindestens einen offenen Posten aus.")).toBeVisible();
		await expect(recommendation()).toHaveCount(0);
		await expect(draftButton()).toBeDisabled();

		await openInvoice(settlement);
		await chooseAndCheckPdf({ sales_invoice: settlement }, partial.serienbrief_vorlage, "Briefvariante-1");
		const secondPreview = await visiblePdfText();
		expect(secondPreview).toContain(`Vertragskunde ${ambiguous.customer} `);
		expect(secondPreview).toContain(`Wohnung ${ambiguous.wohnung} Beleg ${settlement}`);
		expect(readDunningInvariant(ambiguous).leases).toEqual([
			expect.objectContaining({ name: ambiguous.mietvertrag, kunde: ambiguous.customer, wohnung: ambiguous.wohnung }),
		]);
		expect(secondPreview).not.toContain(partial.sales_invoice);
		await emailChannel.click();
		await expect(recipient(confirmedAddress)).not.toBeChecked();
		await expect(recipient(otherAddress)).not.toBeChecked();
		await recipient(confirmedAddress).check();
		const secondResponse = post("create_dunning");
		await confirmMail.click();
		const secondResult = await secondResponse;
		const secondBody = await secondResult.json();
		expect(secondResult.ok(), secondBody.exception).toBe(true);
		secondFinal = secondBody.message;
		expect(secondFinal.email_queue).not.toBe(final.email_queue);
		expect(secondFinal.email_recipients).toEqual([confirmedAddress]);
		expect(dunningsForInvoice(settlement)).toEqual([expect.objectContaining({
			name: secondFinal.dunning, customer: ambiguous.customer, sales_invoice: settlement,
			hv_serienbrief_vorlage: partial.serienbrief_vorlage, docstatus: 1,
		})]);
		const stopped = processDunningMail(secondFinal.dunning, secondFinal.email_queue, true);
		expect(stopped).toMatchObject({ status: "Error", recipient: confirmedAddress });
		expect(pdfText(stopped.pdf)).toBe(secondPreview);
		await page.locator(".mh-sent-card").getByRole("button", { name: "Schließen" }).click();
		const openSecondHistory = async () => {
			await page.getByRole("button", { name: new RegExp(secondFinal.dunning) }).click();
			await page.getByRole("button", { name: "Im Editor öffnen →" }).click();
		};
		await openSecondHistory();
		await page.getByRole("button", { name: "Ansicht schließen", exact: true }).click();
		await expect(selectInvoice(settlement)).toBeChecked();
		await expect(selectInvoice(legacy)).not.toBeChecked();
		await openSecondHistory();
		await page.getByRole("button", { name: "Stornieren", exact: true }).click();
		const cancelResponse = post("cancel_dunning");
		await page.getByRole("dialog").locator(".modal-footer .btn-primary").click();
		const cancelResult = await cancelResponse;
		expect(cancelResult.ok()).toBe(true);
		expect((await cancelResult.json()).message.docstatus).toBe(2);
		expect(benchPython(`import frappe, json
from hausverwaltung.hausverwaltung.overrides.email_queue import DUNNING_DISPATCH_CANCELLED
queue = frappe.get_doc("Email Queue", ${JSON.stringify(secondFinal.email_queue)})
print(json.dumps(queue.status == "Error" and queue.hv_dunning_dispatch == DUNNING_DISPATCH_CANCELLED))`)).toBe(true);

		await writeFile(testInfo.outputPath("vorlage-und-pdf.json"), JSON.stringify({
			draft, draftVariables, final, finalText, mixedText, secondFinal, secondPreview,
			smtpStatuses: [failed.status, sent.status, stopped.status], rejectedStaleRetry: true, snapshot, cancelled: true,
		}, null, 2));
	} finally {
		if (mail) cleanupDunningMail(mail, [final?.dunning, secondFinal?.dunning].filter(Boolean));
		if (previousLetters) setRecommendationLetters(previousLetters);
		for (const payment of payments.reverse()) {
			benchPython(`import frappe
payment = frappe.get_doc("Payment Entry", ${JSON.stringify(payment)})
payment.cancel()
frappe.db.commit()`);
		}
		if (additionalInvoices.length) {
			benchPython(`import frappe
from hausverwaltung.cypress_fixtures import cleanup_real_op_dunning
assert frappe.conf.hv_disposable_test_site
if ${secondFinal ? "True" : "False"}:
    dunning = frappe.get_doc("Dunning", ${JSON.stringify(secondFinal?.dunning || "")})
    if dunning.docstatus == 1:
        dunning.cancel()
    frappe.delete_doc("Dunning", dunning.name, force=True)
for name in ${JSON.stringify(additionalInvoices)}:
    result = cleanup_real_op_dunning("", sales_invoice=name)
    assert name in result["deleted"]["Sales Invoice"], result`);
		}
		for (const fixture of fixtures.reverse()) cleanupRealDunning(fixture);
	}
});
