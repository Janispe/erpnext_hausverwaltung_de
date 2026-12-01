"""Server-Side API für die Frappe Page ``mahnung-workflow``.

Die separate Mahnungsseite nutzt dieselbe Dunning-Draft-Logik wie der produktive
OP-Workflow. Submit, Buchung der Mahngebühr und Storno bleiben damit weiterhin
zentral an den Dunning-DocEvents.
"""

from __future__ import annotations

import base64
import json
import re
from math import isclose

import frappe
from frappe import _
from frappe.permissions import has_permission
from frappe.utils import add_days, cint, date_diff, flt, getdate, nowdate, validate_email_address

from hausverwaltung.hausverwaltung.doctype.hv_dunning_dispatch.hv_dunning_dispatch import (
    load_dispatch,
    store_dispatch,
)
from hausverwaltung.hausverwaltung.overrides.email_queue import (
    DUNNING_DISPATCH_ACTIVE,
    DUNNING_DISPATCH_CANCELLED,
)
from hausverwaltung.hausverwaltung.page.op_workflow.op_workflow import (
    _parse_variable_values,
    _resolve_dunning_type,
    _serienbrief_vorlage_for_dunning_type,
    _submitted_dunning_count,
)
from hausverwaltung.hausverwaltung.page.op_workflow.op_workflow import (
    create_bulk_dunning as create_op_bulk_dunning,
)
from hausverwaltung.hausverwaltung.utils.display_titles import apartment_location
from hausverwaltung.hausverwaltung.utils.dunning_creation import validate_dunning_invoice
from hausverwaltung.hausverwaltung.utils.dunning_payment_schedule import require_overdue_payment_rows
from hausverwaltung.hausverwaltung.utils.serienbrief_print import (
    get_dunning_invoice_remark_overrides,
    render_serienbrief_pdf_for_print_format,
)

INVOICE_REMARKS_VARIABLE = "rechnungsbemerkung_statt_nummer"
INVOICE_REMARKS_TEMPLATE = "Dunning - Miete - Mahnung (alle Stufen)"
LETTER_RULE_FIELDS = {
    "standard": "mahnung_brief_standard",
    "teilzahlung": "mahnung_brief_teilzahlung",
    "staffelmiete": "mahnung_brief_staffelmiete",
    "bk_nachzahlung": "mahnung_brief_bk_nachzahlung",
    "hk_nachzahlung": "mahnung_brief_hk_nachzahlung",
}


# ───────────────────────────────────────────────────────────────────────────
# Phase 2 · Datenbereitstellung
# ───────────────────────────────────────────────────────────────────────────


@frappe.whitelist()
def get_dunning_context(party: str | None = None) -> dict:
    """Baut das komplette Frontend-Context-Objekt für den Mahnung-Editor.

    Args:
        party: optional vorausgewählter Customer (aus ?party=). Wenn None, werden
            alle mahnreifen Kunden geladen (für den Mieter-Switcher).

    Returns:
        ``{today, basiszins, absender, mieter:[...], vorlagen:[...]}``
        Schema siehe data-mahnung.js (Studio-Mock) — das Frontend erwartet es 1:1.
    """
    if not frappe.has_permission("Sales Invoice", "read"):
        frappe.throw(_("Keine Berechtigung."), frappe.PermissionError)

    # ─── Vorlagen ──────────────────────────────────────────────────────────
    # Option A: aus Dunning Type (ERPNext-Standard)
    # Option B: aus eurem Serienbrief-Modul, Kategorie "Mahnungen"
    vorlagen = _load_vorlagen()

    # ─── Mahnreife Kunden + Posten ─────────────────────────────────────────
    briefvorlagen = _load_briefvorlagen()
    briefregeln = _load_briefregeln(briefvorlagen)
    customers = [party] if party else _mahnreife_customers()
    mieter = [_build_mieter(c, with_letter_evidence=True) for c in customers]

    return {
        "today": nowdate(),
        "basiszins": _basiszins(),
        "absender": _absender(),
        "mieter": [m for m in mieter if m],
        "vorlagen": vorlagen,
        "briefvorlagen": briefvorlagen,
        "briefregeln": briefregeln,
    }


def _basiszins() -> float:
    """Configured Bundesbank base interest rate, in percent."""
    default = 1.27
    try:
        if not frappe.get_meta("Hausverwaltung Einstellungen").get_field("mahnung_basiszins"):
            return default
        value = frappe.db.get_single_value("Hausverwaltung Einstellungen", "mahnung_basiszins")
    except Exception:
        return default
    return flt(value if value is not None else default)


def _absender() -> dict:
    """Absender/Bankdaten aus der Default-Company. Felder ggf. anpassen."""
    company = frappe.defaults.get_user_default("Company")
    doc = frappe.get_cached_doc("Company", company) if company else None
    # Beispiel-Mapping — an eure Letterhead/Bank-Felder anpassen:
    return {
        "firma": getattr(doc, "company_name", "Hausverwaltung"),
        "strasse": "",
        "plz_ort": "",
        "telefon": getattr(doc, "phone_no", ""),
        "email": getattr(doc, "email", ""),
        "ust": getattr(doc, "tax_id", ""),
        "geschaeftsfuehrer": "",
        "sachbearbeiter": frappe.session.user_fullname or frappe.session.user,
        "bank": "",
        "iban": getattr(doc, "default_bank_account", "") or "",
        "bic": "",
        "konto_forderungen": "1400 — Forderungen Mieter",
        "konto_erloese_mahn": "8950 — Mahngebühren-Erlöse",
    }


def _serienbrief_variable_metadata(template_name: str | None) -> dict[str, dict]:
    """Return declared fields and their default values for a Serienbrief template."""
    if not template_name:
        return {}
    try:
        template = frappe.get_cached_doc("Serienbrief Vorlage", template_name)
    except frappe.DoesNotExistError:
        return {}

    defaults = _parse_variable_values(template.get("variablen_werte"))
    metadata = {}
    for variable in template.get("variables") or []:
        raw_name = (variable.get("variable") or variable.get("label") or "").strip()
        if not raw_name:
            continue
        variable_type = (variable.get("variable_type") or "String").strip()
        description = variable.get("beschreibung") or variable.get("label") or raw_name
        if variable_type == "Bool":
            description = re.sub(r"^\s*1\s*=", "Wahr =", description)
            description = re.sub(r"^\s*0\s*=", "Falsch =", description)
        name = frappe.scrub(raw_name)
        default = defaults.get(name)
        metadata[name] = {
            "label": variable.get("label") or raw_name,
            "type": variable_type,
            "desc": description,
            "default": default.get("value") if isinstance(default, dict) else default,
            "has_path": isinstance(default, dict) and bool(str(default.get("path") or "").strip()),
        }
    return metadata


def _serienbrief_variable_assignments(template_name: str | None) -> list[dict]:
    """Return named value assignments; Doctype path entries are intentionally ignored."""
    if not template_name:
        return []
    try:
        template = frappe.get_cached_doc("Serienbrief Vorlage", template_name)
    except frappe.DoesNotExistError:
        return []

    assignments = []
    for row in template.get("variablenbelegungen") or []:
        label = str(row.get("bezeichnung") or "").strip()
        if not label:
            continue
        try:
            raw_values = frappe.parse_json(row.get("werte") or "{}")
        except Exception:
            raw_values = {}
        values = {}
        if isinstance(raw_values, dict):
            for raw_key, entry in raw_values.items():
                key = frappe.scrub(str(raw_key or ""))
                if not key:
                    continue
                if isinstance(entry, dict):
                    if "value" not in entry:
                        continue
                    values[key] = entry.get("value")
                else:
                    values[key] = entry
        assignments.append(
            {
                "label": label,
                "is_default": bool(cint(row.get("ist_standard"))),
                "values": values,
            }
        )
    return assignments


def _load_briefvorlagen() -> list[dict]:
    """Only templates accessible to this user that explicitly render a Dunning."""
    if not frappe.db.exists("DocType", "Serienbrief Vorlage") or not frappe.has_permission("Serienbrief Vorlage", "read"):
        return []
    names = frappe.get_list(
        "Serienbrief Vorlage", filters={"haupt_verteil_objekt": "Dunning"},
        pluck="name", order_by="name asc", limit_page_length=0,
    )
    letters = []
    for name in names:
        fields = []
        for variable, metadata in _serienbrief_variable_metadata(name).items():
            if metadata["type"] not in {"Bool", "Datum", "String", "Text", "Zahl"}:
                continue
            fields.append({"name": variable, **metadata})
        letters.append({"name": name, "variablen": fields, "variablenbelegungen": _serienbrief_variable_assignments(name)})
    return letters


def _validate_letter_choice(template_name: str | None, dunning_type: str | None) -> None:
    if not template_name:
        return
    template = frappe.get_doc("Serienbrief Vorlage", template_name)
    template.check_permission("read")
    if template.get("haupt_verteil_objekt") == "Dunning":
        return
    # A legacy, untyped template explicitly linked on the stage is still supported.
    if not template.get("haupt_verteil_objekt") and dunning_type and (
        frappe.db.has_column("Dunning Type", "hv_serienbrief_vorlage")
        and frappe.db.get_value("Dunning Type", dunning_type, "hv_serienbrief_vorlage") == template_name
    ):
        return
    frappe.throw(_("Bitte eine Serienbriefvorlage für Mahnungen auswählen."))


def _resolve_letter_choice(
    template_name: str | None, dunning_type: str, expected_stage_template: str | None
) -> str | None:
    if expected_stage_template is not None:
        if template_name:
            frappe.throw(_("Bitte entweder eine Briefvorlage oder den Standard der Mahnstufe auswählen."))
        stage_template = _serienbrief_vorlage_for_dunning_type(dunning_type)
        if (stage_template or "") != expected_stage_template:
            frappe.throw(_("Der Standard der Mahnstufe wurde geändert. Bitte laden Sie den Editor neu und prüfen Sie die PDF-Vorschau."))
        return stage_template
    _validate_letter_choice(template_name, dunning_type)
    return template_name or _serienbrief_vorlage_for_dunning_type(dunning_type)


def _load_briefregeln(letters: list[dict]) -> dict[str, str]:
    if not letters:
        return {}
    settings = frappe.get_cached_doc("Hausverwaltung Einstellungen")
    available = {letter["name"] for letter in letters}
    return {
        rule: name
        for rule, field in LETTER_RULE_FIELDS.items()
        if (name := settings.get(field)) in available
    }


def _contract_rent_type(contract, today: str) -> str | None:
    """Only monthly rates effective within the active tenancy can establish a Staffel."""
    cutoff = getdate(today)
    start = getdate(contract.von) if contract.von else None
    end = getdate(contract.bis) if contract.bis else None
    if not start or cutoff < start or (end and cutoff > end):
        return None

    monthly = [row for row in contract.miete or [] if row.art == "Monatlich"]
    dates = [getdate(row.von) for row in monthly if row.von and flt(row.miete) > 0]
    if len(dates) != len(monthly):
        return None
    first_effective = max((date for date in dates if date <= start), default=start)
    prices = sorted(
        (effective_from, flt(row.miete))
        for effective_from, row in zip(dates, monthly)
        if effective_from >= first_effective and (not end or effective_from <= end)
    )
    if len({date for date, _ in prices}) != len(prices):
        return None
    current = [price for start, price in prices if start <= cutoff]
    future = [price for start, price in prices if start > cutoff]
    if not current:
        return None
    scheduled = [current[-1], *future]
    if future and all(a < b for a, b in zip(scheduled, scheduled[1:])):
        return "staffelmiete"
    if not future and len(set(current)) == 1:
        return "standard"
    return None


LEASE_MARKER = re.compile(r"\[MV:([^\]\r\n]+)\]")
RENT_ITEMS = {"Miete", "Betriebskosten", "Heizkosten", "Untermietzuschlag", "Garage/Stellplatz"}
SETTLEMENT_ITEMS = {"BK Nachzahlung": "bk_nachzahlung", "HK Nachzahlung": "hk_nachzahlung"}
OTHER_ITEMS = {"Mahngebuehr", "Mahnung", "Mahngebühr", "Sonstiges", "Sonstige"}


def _invoice_claim_types(contract, invoices: list) -> dict[str, str]:
    """Classify visible invoices based on exact position codes and tenancy identity."""
    if not contract or not invoices:
        return {}

    items_by_invoice = {}
    for row in frappe.get_all(
        "Sales Invoice Item",
        filters={
            "parenttype": "Sales Invoice", "parentfield": "items",
            "parent": ["in", [invoice.name for invoice in invoices]],
        },
        fields=["parent", "item_code", "wohnung", "net_amount"],
    ):
        items_by_invoice.setdefault(row.parent, []).append(row)

    claims = {}
    for invoice in invoices:
        items = items_by_invoice.get(invoice.name, [])
        units = {row.wohnung for row in items if row.wohnung}
        if invoice.wohnung:
            units.add(invoice.wohnung)
        if units - {contract.wohnung}:
            continue
        if reference := invoice.mietabrechnung_id:
            lease, _, period = reference.rpartition("|")
            if lease != contract.name or not re.fullmatch(r"(?:0[1-9]|1[0-2])/\d{4}", period):
                continue

        # Historical markers can disprove the identity, but cannot establish a claim type.
        remarks = invoice.remarks or ""
        markers = LEASE_MARKER.findall(remarks)
        if remarks.count("[MV:") != len(markers) or any(marker.strip() != contract.name for marker in markers):
            continue

        codes = {row.item_code for row in items}
        net_rent = sum(flt(row.net_amount) for row in items if row.item_code == "Miete")
        if net_rent > 0 and codes <= RENT_ITEMS:
            claims[invoice.name] = "miete"
        elif len(codes) == 1 and (kind := SETTLEMENT_ITEMS.get(next(iter(codes)))):
            claims[invoice.name] = kind
        elif codes and codes <= OTHER_ITEMS:
            claims[invoice.name] = "sonstige"
        elif len(codes & ({"Miete"} | SETTLEMENT_ITEMS.keys() | OTHER_ITEMS)) > 1:
            claims[invoice.name] = "gemischt"
    return claims


def _payment_evidence(customer: str, invoices: list, today: str) -> dict[str, str]:
    """Compare the balance with active incoming Payment Entry allocations."""
    if not invoices:
        return {}
    rows = frappe.get_all(
        "Payment Ledger Entry",
        filters={
            "party_type": "Customer", "party": customer, "delinked": 0,
            "voucher_type": "Payment Entry", "against_voucher_type": "Sales Invoice",
            "against_voucher_no": ["in", [invoice.name for invoice in invoices]],
            "posting_date": ["<=", today],
        },
        fields=["against_voucher_no", "account", "account_currency", "company", "amount_in_account_currency"],
    )
    totals = {}
    for row in rows:
        key = (row.against_voucher_no, row.account, row.account_currency, row.company)
        totals[key] = totals.get(key, 0) - flt(row.amount_in_account_currency)

    evidence = {}
    for inv in invoices:
        total = flt(inv.rounded_total or inv.grand_total)
        outstanding = flt(inv.outstanding_amount)
        payment = totals.get((inv.name, inv.debit_to, inv.currency, inv.company), 0)
        difference = total - outstanding
        if outstanding <= 0 or total <= 0:
            continue
        if isclose(difference, 0, abs_tol=1e-8) and isclose(payment, 0, abs_tol=1e-8):
            evidence[inv.name] = "offen"
        elif difference > 0 and payment > 0 and isclose(difference, payment, rel_tol=0, abs_tol=1e-8):
            evidence[inv.name] = "teilzahlung"
    return evidence


def _load_vorlagen() -> list[dict]:
    """Mahn-Vorlagen aus echten ERPNext ``Dunning Type``-Datensätzen."""
    fields = ["name", "dunning_type", "dunning_fee", "rate_of_interest"]
    has_serienbrief_werte = bool(frappe.get_meta("Dunning Type").get_field("hv_serienbrief_werte"))
    for fieldname in ("hv_serienbrief_vorlage",):
        if frappe.get_meta("Dunning Type").get_field(fieldname):
            fields.append(fieldname)

    types = frappe.get_all("Dunning Type", fields=fields, order_by="creation asc")
    vorlagen = []
    for row in types:
        key = frappe.scrub(row.name)
        serienbrief_vorlage = row.get("hv_serienbrief_vorlage")
        variable_metadata = _serienbrief_variable_metadata(serienbrief_vorlage)
        variablenbelegungen = _serienbrief_variable_assignments(serienbrief_vorlage)
        stufen_variablen = [
            {"name": "frist_tage", "type": "Zahl", "default": "7", "desc": "Zahlungsfrist in Tagen"},
            {
                "name": "mahngebuehr",
                "type": "Zahl",
                "default": str(flt(row.get("dunning_fee"))),
                "desc": "Mahngebühr in Euro",
            },
            {"name": "kontonummer", "type": "String", "default": _absender().get("iban") or "", "desc": "Empfänger-IBAN"},
        ]
        variablen = [field.copy() for field in stufen_variablen]
        for field in variablen:
            metadata = variable_metadata.get(field["name"], {})
            if metadata.get("has_path"):
                field.update(has_path=True, default=None)
            elif metadata.get("default") is not None:
                field["default"] = metadata["default"]
        werte_rows = []
        if has_serienbrief_werte:
            try:
                werte_rows = frappe.get_cached_doc("Dunning Type", row.name).get("hv_serienbrief_werte") or []
            except frappe.DoesNotExistError:
                werte_rows = []
        for wert in werte_rows:
            variable = (wert.get("variable") or "").strip()
            if not variable:
                continue
            scrubbed = frappe.scrub(variable)
            metadata = variable_metadata.get(scrubbed) or {}
            stage_field = next((v for v in stufen_variablen if v["name"] == scrubbed), None)
            if stage_field is None:
                stage_field = {"name": scrubbed, "type": "String", "desc": variable}
                stufen_variablen.append(stage_field)
            stage_field.update(default=wert.get("wert") if wert.get("wert") is not None else "", configured=True)
            existing = next((v for v in variablen if v["name"] == scrubbed), None)
            if existing:
                existing["default"] = stage_field["default"]
                existing["type"] = metadata.get("type") or existing["type"]
                existing["desc"] = metadata.get("desc") or existing["desc"]
                continue
            variablen.append(
                {
                    "name": scrubbed,
                    "type": metadata.get("type") or "String",
                    "default": stage_field["default"],
                    "desc": metadata.get("desc") or variable,
                }
            )

        for variable, metadata in variable_metadata.items():
            if any(v["name"] == variable for v in variablen):
                continue
            variablen.append(
                {
                    "name": variable,
                    "label": metadata.get("label") or variable,
                    "type": metadata.get("type") or "String",
                    "default": None if metadata["has_path"] else metadata["default"],
                    "has_path": metadata["has_path"],
                    "desc": metadata.get("desc") or variable,
                }
            )

        if (
            serienbrief_vorlage == INVOICE_REMARKS_TEMPLATE
            and not any(v["name"] == INVOICE_REMARKS_VARIABLE for v in variablen)
        ):
            variablen.append(
                {
                    "name": INVOICE_REMARKS_VARIABLE,
                    "label": "Rechnungsbemerkung verwenden",
                    "type": "Bool",
                    "default": "1",
                    "desc": (
                        "In der Postentabelle die Bemerkung statt der Rechnungsnummer "
                        "anzeigen; bei leerer Bemerkung bleibt die Rechnungsnummer sichtbar."
                    ),
                }
            )

        label = row.get("dunning_type") or row.name
        vorlagen.append(
            {
                "key": key,
                "tpl_id": serienbrief_vorlage or row.name,
                "dunning_type": row.name,
                "serienbrief_vorlage": serienbrief_vorlage,
                "label": label,
                "kategorie": "Mahnungen",
                "stufe_nr": _dunning_stage_from_type(label),
                "ton": "sachlich",
                "gebuehr": flt(row.get("dunning_fee")),
                "zinsen": flt(row.get("rate_of_interest")) > 0,
                "variablen": variablen,
                "stufen_variablen": stufen_variablen,
                "variablenbelegungen": variablenbelegungen,
                "betreff": f"{label} — Objekt {{objekt}}",
                "einleitung": "bitte gleichen Sie die unten aufgeführten offenen Forderungen bis zum {frist} aus.",
                "schluss": "Sollten Sie die Zahlung zwischenzeitlich veranlasst haben, betrachten Sie dieses Schreiben bitte als gegenstandslos.",
            }
        )
    return vorlagen


def _dunning_stage_from_type(dunning_type: str | None) -> int:
    dunning_type = dunning_type or ""
    if dunning_type.startswith("Zahlungserinnerung"):
        return 0
    if dunning_type.startswith("1. Mahnung"):
        return 1
    if dunning_type.startswith("2. Mahnung"):
        return 2
    return 3


def _vorlage_key_for_dunning_type(dunning_type: str | None) -> str | None:
    return frappe.scrub(dunning_type) if dunning_type else None


def _mahnreife_customers() -> list[str]:
    """Kunden mit mindestens einer überfälligen, offenen Sales Invoice."""
    rows = frappe.get_list(
        "Sales Invoice",
        filters={"docstatus": 1, "outstanding_amount": [">", 0], "due_date": ["<", nowdate()]},
        fields=["customer"], distinct=True, order_by="customer asc", limit_page_length=0,
    )
    return [r.customer for r in rows]


def _build_mieter(customer: str, *, with_letter_evidence: bool = False) -> dict | None:
    """Baut einen Mieter-Eintrag inkl. überfälliger Posten + Mahnhistorie."""
    if not customer:
        return None
    cust = frappe.get_doc("Customer", customer)
    cust.check_permission("read")

    today = nowdate()
    fields = ["name", "posting_date", "due_date", "grand_total", "outstanding_amount", "remarks"]
    if with_letter_evidence:
        fields.extend(["rounded_total", "debit_to", "currency", "company", "wohnung", "mietabrechnung_id"])
    invoices = frappe.get_list(
        "Sales Invoice",
        filters={"customer": customer, "docstatus": 1, "is_return": 0, "outstanding_amount": [">", 0], "due_date": ["<", today]},
        fields=fields,
        order_by="due_date asc",
        limit_page_length=0,
    )
    dunning_counts = {invoice.name: _submitted_dunning_count(invoice.name) for invoice in invoices}
    recommendations = {}
    for count in sorted(set(dunning_counts.values()) or {0}):
        try:
            recommendations[count] = _vorlage_key_for_dunning_type(_resolve_dunning_type(min(4, count + 1)))
        except Exception:
            recommendations[count] = None
    evidence = _payment_evidence(customer, invoices, today) if with_letter_evidence else {}
    tenancy = _customer_tenancy(customer)
    contract = None
    if with_letter_evidence and tenancy and tenancy.wohnung:
        doc = frappe.get_doc("Mietvertrag", tenancy.name)
        if doc.has_permission("read") and doc.kunde == customer and doc.wohnung == tenancy.wohnung:
            contract = doc
    claims = _invoice_claim_types(contract, invoices)
    posten = [{
        "beleg": inv.name,
        "art": "Sales Invoice",
        "bez": inv.remarks or "Mietabrechnung",
        "posting": str(inv.posting_date),
        "faellig": str(inv.due_date),
        "betrag": flt(inv.grand_total),
        "bezahlt": flt(inv.grand_total) - flt(inv.outstanding_amount),
        "offen": flt(inv.outstanding_amount),
        "overdue_days": max(0, date_diff(today, inv.due_date)),
        "mahnstufe": dunning_counts[inv.name],
        "empf_vorlage": recommendations[dunning_counts[inv.name]],
        "brief_anlass_zahlung": evidence.get(inv.name),
        "brief_forderungsart": claims.get(inv.name),
    } for inv in invoices]

    history = frappe.get_list(
        "Dunning",
        filters={"customer": customer, "docstatus": 1},
        fields=["name", "posting_date", "dunning_type"],
        order_by="posting_date asc",
        limit_page_length=0,
    )
    historie = [_history_entry(h.name) for h in history]

    # Settled invoices remain visible in history but must not escalate new debt.
    # Match the OP workflow: the most advanced open invoice determines the
    # recommendation, while creation evaluates the actually selected invoices.
    mahnstufe = max(dunning_counts.values(), default=0)
    empf_vorlage = recommendations[mahnstufe]
    recipients, recipient_issue = _customer_email_recipients(customer) if invoices else ([], None)
    return {
        "id": cust.name,
        "name": cust.customer_name,
        "anrede": "Sehr geehrte Damen und Herren,",
        "adresse": [cust.customer_name],
        **apartment_location(tenancy.wohnung if tenancy else None),
        "brief_anlass_miete": _contract_rent_type(contract, today) if contract else None,
        "kostenstelle": "",
        "email_recipients": recipients,
        "email_recipient_issue": recipient_issue,
        "verbrauchertyp": "gewerbe" if cust.customer_type == "Company" else "privat",
        "mahnstufe": mahnstufe,
        "empf_vorlage": empf_vorlage,
        "historie": historie,
        "posten": posten,
    }


def _customer_tenancy(customer: str):
    """Resolve the only contract and apartment assigned to this Customer."""
    contracts = frappe.get_all("Mietvertrag", filters={"kunde": customer}, fields=["name", "wohnung"], limit_page_length=2)
    if len(contracts) > 1:
        frappe.throw(_("Customer {0} ist mehreren Mietverträgen zugeordnet; die Mahnungsanschrift ist nicht eindeutig.").format(customer), frappe.ValidationError)
    return contracts[0] if contracts else None


def _history_entry(dunning_name: str) -> dict:
    doc = frappe.get_doc("Dunning", dunning_name)
    doc.check_permission("read")
    remark_overrides = get_dunning_invoice_remark_overrides(doc)
    belege = [
        {
            "beleg": row.get("sales_invoice"),
            "betrag": flt(row.get("outstanding") or row.get("outstanding_amount") or row.get("amount")),
            "bemerkung": remark_overrides.get(row.get("sales_invoice")),
        }
        for row in doc.get("overdue_payments", [])
        if row.get("sales_invoice")
    ]
    outstanding = flt(
        doc.get("total_outstanding_amount")
        or doc.get("total_outstanding")
        or doc.get("outstanding_amount")
        or sum(row["betrag"] for row in belege)
    )
    zinsbetrag = flt(doc.get("total_interest"))
    gebuehr = flt(doc.get("dunning_fee"))
    summe = flt(doc.get("grand_total") or outstanding + zinsbetrag + gebuehr)
    dispatch = _dispatch_details(doc)
    return {
        "datum": str(doc.get("posting_date") or ""),
        "stufe": doc.get("dunning_type"),
        "vorlageKey": frappe.scrub(doc.get("dunning_type") or ""),
        "serienbrief_vorlage": doc.get("hv_serienbrief_vorlage"),
        "beleg": doc.name,
        "frist": str(doc.get("due_date") or ""),
        "belege": belege,
        "hauptforderung": outstanding,
        "zinsBetrag": zinsbetrag,
        "gebuehr": gebuehr,
        "summe": summe,
        "docs": _dispatch_document_links(doc, summe, dispatch),
        **dispatch,
    }


# ───────────────────────────────────────────────────────────────────────────
# Phase 3 · Mahnung erstellen
# ───────────────────────────────────────────────────────────────────────────


@frappe.whitelist(methods=["POST"])
def create_dunning(
    sales_invoices: str | list,
    dunning_type: str,
    posting_date: str | None = None,
    frist_tage: int = 7,
    mahngebuehr: float | None = None,
    zinssatz: float | None = None,
    zinsen_aktiv: bool = True,
    kanal: str = "Brief",
    serienbrief_vorlage: str | None = None,
    serienbrief_werte: str | list | dict | None = None,
    finalize: bool = True,
    email_recipients: str | list | None = None,
    expected_stage_template: str | None = None,
) -> dict:
    """Erzeugt und finalisiert eine Mahnung aus dem separaten Mahnungs-Workflow.

    Der OP-Workflow bleibt Draft-orientiert. Diese Seite ist der geführte
    Abschluss: Dunning-Draft anlegen, submitten, PDF sichern und optional mailen.
    """
    if isinstance(sales_invoices, str):
        sales_invoices = json.loads(sales_invoices)
    sales_invoices = [name for name in (sales_invoices or []) if name]

    if not frappe.has_permission("Dunning", "create"):
        frappe.throw(_("Keine Berechtigung Mahnungen zu erstellen."), frappe.PermissionError)
    if not sales_invoices:
        frappe.throw(_("Keine Posten ausgewählt."))

    invoices = [frappe.get_doc("Sales Invoice", name) for name in sales_invoices]
    for invoice in invoices:
        invoice.check_permission("read")
        validate_dunning_invoice(invoice, posting_date)
    customers = {si.customer for si in invoices}
    if len(customers) != 1:
        frappe.throw(_("Eine Mahnung darf nur Rechnungen eines Mieters enthalten."))
    customer = invoices[0].customer
    if not dunning_type or not frappe.db.exists("Dunning Type", dunning_type):
        frappe.throw(_("Bitte einen gültigen Mahnungstyp auswählen."))
    effective_template = _resolve_letter_choice(serienbrief_vorlage, dunning_type, expected_stage_template)
    new_due_date = add_days(posting_date or nowdate(), int(frist_tage or 7))

    if kanal not in {"Brief", "E-Mail", "Brief + E-Mail"}:
        frappe.throw(_("Bitte einen gültigen Versandweg auswählen."))
    recipients = []
    if _as_bool(finalize) and "E-Mail" in kanal:
        recipients = _confirmed_email_recipients(customer, email_recipients)

    result = create_op_bulk_dunning(
        invoices_by_customer={customer: sales_invoices},
        dunning_type_per_customer={customer: dunning_type},
        posting_date=posting_date,
        new_due_date=new_due_date,
        mahngebuehr_per_customer={customer: mahngebuehr} if mahngebuehr is not None else None,
        zinsen_aktiv=zinsen_aktiv,
        serienbrief_vorlage_per_customer={customer: effective_template} if effective_template else None,
        serienbrief_werte_per_customer={customer: serienbrief_werte} if serienbrief_werte else None,
    )
    if result.get("errors"):
        frappe.throw("<br>".join(e.get("msg") or str(e) for e in result.get("errors") or []))

    docs = result.get("docs") or []
    dunning_name = (result.get("created") or [None])[0]
    if not dunning_name and docs:
        dunning_name = docs[0].get("dunning") or docs[0].get("name")
    if not dunning_name:
        frappe.throw(_("Die Mahnung konnte nicht erstellt werden."))

    doc = frappe.get_doc("Dunning", dunning_name)
    if zinssatz is not None:
        doc.rate_of_interest = flt(zinssatz) if _as_bool(zinsen_aktiv) else 0
        doc.save()
        doc.reload()
    summe = flt(getattr(doc, "grand_total", 0) or getattr(doc, "outstanding_amount", 0) or sum(flt(si.outstanding_amount) for si in invoices))
    if not _as_bool(finalize):
        return {
            "dunning": dunning_name,
            "summe": summe,
            "docs": [{"id": dunning_name, "desc": f"Dunning-Draft · {doc.dunning_type}", "amount": summe}],
            "docstatus": doc.docstatus,
            "draft": True,
            "kanal": kanal,
        }

    if doc.docstatus == 0:
        doc.submit()
        doc.reload()

    summe = flt(getattr(doc, "grand_total", 0) or getattr(doc, "outstanding_amount", 0) or sum(flt(si.outstanding_amount) for si in invoices))
    pdf_content = _render_dunning_pdf(doc)
    queue = _send_dunning_email(doc, recipients=recipients, pdf_content=pdf_content) if recipients else None
    pdf_file = _save_dunning_pdf(doc, pdf_content)
    store_dispatch(doc.name, {
        "kanal": kanal,
        "recipients": recipients,
        "pdf": pdf_file.file_url,
        "email_queue": queue.name if queue else None,
        "communication": queue.communication if queue else None,
        "communication_message_id": queue.message_id if queue else None,
    })

    dispatch = _dispatch_details(doc)
    docs = _dispatch_document_links(doc, summe, dispatch)
    return {
        "dunning": dunning_name,
        "summe": summe,
        "docs": docs,
        "docstatus": doc.docstatus,
        "draft": False,
        "serienbrief_vorlage": doc.get("hv_serienbrief_vorlage"),
        **dispatch,
    }


def _as_bool(value) -> bool:
    if isinstance(value, str):
        return value.lower() not in {"0", "false", "no", "nein", ""}
    return bool(value)


def _render_dunning_pdf(doc) -> bytes:
    pdf = render_serienbrief_pdf_for_print_format(
        "HV Dunning Letter",
        doc=doc,
        docname=doc.name,
        doctype="Dunning",
    )
    if pdf:
        return pdf

    html = frappe.get_print("Dunning", doc.name, print_format="HV Dunning Letter", doc=doc)
    from frappe.utils.pdf import get_pdf

    return get_pdf(html)


@frappe.whitelist()
def render_dunning_preview_pdf(
    sales_invoices: str | list | None = None,
    dunning_type: str | None = None,
    posting_date: str | None = None,
    frist_tage: int = 7,
    mahngebuehr: float | None = None,
    zinssatz: float | None = None,
    zinsen_aktiv: bool = True,
    serienbrief_vorlage: str | None = None,
    serienbrief_werte: str | list | dict | None = None,
    dunning: str | None = None,
    expected_stage_template: str | None = None,
) -> dict:
    """Rendert die echte Mahnungs-PDF ohne ein Vorschau-Dokument zu speichern."""
    if not frappe.has_permission("Dunning", "read"):
        frappe.throw(_("Keine Berechtigung Mahnungen anzuzeigen."), frappe.PermissionError)

    if dunning:
        doc = frappe.get_doc("Dunning", dunning)
        doc.check_permission("read")
    else:
        if not frappe.has_permission("Dunning", "create"):
            frappe.throw(_("Keine Berechtigung Mahnungen zu erstellen."), frappe.PermissionError)
        doc = _build_transient_dunning(
            sales_invoices=sales_invoices,
            dunning_type=dunning_type,
            posting_date=posting_date,
            frist_tage=frist_tage,
            mahngebuehr=mahngebuehr,
            zinssatz=zinssatz,
            zinsen_aktiv=zinsen_aktiv,
            serienbrief_vorlage=serienbrief_vorlage,
            serienbrief_werte=serienbrief_werte,
            expected_stage_template=expected_stage_template,
        )

    pdf_content = _render_dunning_pdf(doc)
    return {
        "pdf_base64": base64.b64encode(pdf_content).decode("ascii"),
        "filename": f"{doc.name or 'Mahnung-Vorschau'}.pdf",
    }


def _build_transient_dunning(
    *,
    sales_invoices: str | list | None,
    dunning_type: str | None,
    posting_date: str | None,
    frist_tage: int,
    mahngebuehr: float | None,
    zinssatz: float | None,
    zinsen_aktiv: bool,
    serienbrief_vorlage: str | None,
    serienbrief_werte: str | list | dict | None,
    expected_stage_template: str | None = None,
):
    """Baut denselben Dunning-Kontext wie ``create_dunning``, aber nur in-memory."""
    if isinstance(sales_invoices, str):
        sales_invoices = json.loads(sales_invoices or "[]")
    invoice_names = [str(name).strip() for name in (sales_invoices or []) if str(name or "").strip()]
    if not invoice_names:
        frappe.throw(_("Keine Posten ausgewählt."))

    invoices = [frappe.get_doc("Sales Invoice", name) for name in invoice_names]
    for invoice in invoices:
        invoice.check_permission("read")
        validate_dunning_invoice(invoice, posting_date)

    customers = {invoice.customer for invoice in invoices}
    companies = {invoice.company for invoice in invoices}
    if len(customers) != 1 or len(companies) != 1:
        frappe.throw(_("Eine Mahnung darf nur Rechnungen eines Mieters und einer Firma enthalten."))
    if not dunning_type or not frappe.db.exists("Dunning Type", dunning_type):
        frappe.throw(_("Bitte einen gültigen Mahnungstyp auswählen."))

    effective_template = _resolve_letter_choice(serienbrief_vorlage, dunning_type, expected_stage_template)
    type_values = frappe.db.get_value(
        "Dunning Type", dunning_type, ["dunning_fee", "rate_of_interest"], as_dict=True
    ) or {}
    interest_rate = flt(zinssatz if zinssatz is not None else type_values.get("rate_of_interest"))
    fee = flt(mahngebuehr if mahngebuehr is not None else type_values.get("dunning_fee"))
    first = invoices[0]
    overdue_rows = [
        row for invoice in invoices for row in require_overdue_payment_rows(invoice, posting_date)
    ]
    doc = frappe.new_doc("Dunning")
    doc.name = f"Mahnung-Vorschau-{first.customer}"
    for fieldname, value in {
        "customer": first.customer,
        "company": first.company,
        "dunning_type": dunning_type,
        "posting_date": posting_date or nowdate(),
        "due_date": add_days(posting_date or nowdate(), int(frist_tage or 7)),
        "currency": first.currency,
        "conversion_rate": flt(getattr(first, "conversion_rate", None)) or 1,
        "outstanding_amount": sum(row["outstanding"] for row in overdue_rows),
        "dunning_fee": fee,
        "rate_of_interest": interest_rate if _as_bool(zinsen_aktiv) else 0,
        "hv_serienbrief_vorlage": effective_template,
    }.items():
        if frappe.get_meta("Dunning").get_field(fieldname):
            doc.set(fieldname, value)

    overdue_field = frappe.get_meta("Dunning").get_field("overdue_payments")
    overdue_fields = (
        {field.fieldname for field in frappe.get_meta(overdue_field.options).fields}
        if overdue_field and overdue_field.options
        else set()
    )
    for row in overdue_rows:
        doc.append("overdue_payments", {key: value for key, value in row.items() if key in overdue_fields})

    werte_field = frappe.get_meta("Dunning").get_field("hv_serienbrief_werte")
    if werte_field and werte_field.options:
        werte_fields = {field.fieldname for field in frappe.get_meta(werte_field.options).fields}
        if isinstance(serienbrief_werte, str):
            serienbrief_werte = json.loads(serienbrief_werte or "[]")
        if isinstance(serienbrief_werte, dict):
            serienbrief_werte = [
                {"variable": variable, "wert": wert}
                for variable, wert in serienbrief_werte.items()
            ]
        for row in serienbrief_werte or []:
            if not (row.get("variable") or "").strip():
                continue
            doc.append(
                "hv_serienbrief_werte",
                {key: value for key, value in row.items() if key in werte_fields},
            )

    # Dieselben Berechnungen und Adressauflösungen wie beim späteren Insert,
    # jedoch ohne Datenbank-Schreibvorgang.
    doc.run_method("before_validate")
    doc.run_method("validate")
    return doc


def _save_dunning_pdf(doc, pdf_content: bytes):
    import hashlib
    import os

    from frappe.core.doctype.file.utils import generate_file_name
    from frappe.utils.file_manager import get_files_path

    content_hash = hashlib.sha1(pdf_content).hexdigest()
    target_dir = get_files_path(is_private=1)
    frappe.create_folder(target_dir)
    safe_name = generate_file_name(
        name=f"{doc.name}.pdf",
        suffix=content_hash[-6:],
        is_private=True,
    )
    full_path = os.path.join(target_dir, safe_name)
    with open(full_path, "wb") as f:
        f.write(pdf_content)

    file_doc = frappe.get_doc(
        {
            "doctype": "File",
            "file_name": safe_name,
            "file_url": f"/private/files/{safe_name}",
            "attached_to_doctype": "Dunning",
            "attached_to_name": doc.name,
            "is_private": 1,
            "file_size": len(pdf_content),
            "content_hash": content_hash,
            "folder": "Home",
        }
    )
    file_doc.flags.copy_from_existing_file = True
    file_doc.flags.ignore_permissions = True
    file_doc.insert()
    return file_doc


def _customer_email_recipients(customer: str, *, for_update: bool = False) -> tuple[list[str], str | None]:
    contracts = frappe.db.get_values(
        "Mietvertrag", {"kunde": customer}, ["name", "wohnung"], as_dict=True, limit=2, for_update=for_update,
    )
    if len(contracts) != 1:
        return [], _("Dem Debitor ist kein eindeutiger Mietvertrag zugeordnet.")
    contract = contracts[0]
    if not (
        has_permission("Customer", "read", doc=customer, print_logs=False)
        and has_permission("Mietvertrag", "read", doc=contract.name, print_logs=False)
        and contract.wohnung
        and has_permission("Wohnung", "read", doc=contract.wohnung, print_logs=False)
    ):
        return [], _("Für diesen Mahnfall sind keine E-Mail-Empfänger verfügbar.")

    tenancy = frappe.get_doc("Mietvertrag", contract.name, for_update=for_update)
    tenancy.apply_fieldlevel_read_permissions()
    partners = {row.get("mieter") for row in tenancy.get("mieter") or [] if row.get("mieter")}
    links = {"link_doctype": "Customer", "parenttype": "Contact"}
    linked_only = set(frappe.db.get_values(
        "Dynamic Link", {**links, "link_name": customer}, "parent", pluck=True, for_update=for_update,
    )) - partners
    # A Customer link alone remains sufficient only when it is unambiguous.
    if linked_only:
        shared = set(frappe.db.get_values(
            "Dynamic Link", {**links, "parent": ["in", sorted(linked_only)], "link_name": ["!=", customer]},
            "parent", pluck=True, for_update=for_update,
        ))
        shared.update(frappe.db.get_values(
            "Vertragspartner", {
                "parenttype": "Mietvertrag", "parentfield": "mieter", "parent": ["!=", contract.name],
                "mieter": ["in", sorted(linked_only)],
            }, "mieter", pluck=True, for_update=for_update,
        ))
        linked_only -= shared

    recipients = set()
    for name in frappe.db.get_values(
        "Contact", {"name": ["in", sorted(partners | linked_only)]}, "name",
        pluck=True, order_by="name", for_update=for_update,
    ):
        contact = frappe.get_doc("Contact", name, for_update=for_update)
        if not has_permission("Contact", "read", doc=contact, print_logs=False):
            continue
        contact.apply_fieldlevel_read_permissions()
        for email in contact.get("email_ids") or []:
            address = (email.get("email_id") or "").strip()
            if address and validate_email_address(address) == address:
                recipients.add(address)
    if recipients:
        return sorted(recipients), None
    return [], _("Bei den lesbaren Kontakten des Vertragskunden fehlt eine gültige E-Mail-Adresse.")

def _confirmed_email_recipients(customer: str, selected: str | list | None) -> list[str]:
    allowed, issue = _customer_email_recipients(customer)
    if issue:
        frappe.throw(issue)
    if isinstance(selected, str):
        selected = frappe.parse_json(selected)
    if not isinstance(selected, list) or not selected:
        frappe.throw(_("Bitte mindestens eine E-Mail-Adresse bestätigen."))
    if any(not isinstance(address, str) or address not in allowed for address in selected):
        frappe.throw(_("Die bestätigte Empfängerliste passt nicht mehr zum Mietvertrag. Bitte laden Sie den Editor neu."))
    return sorted(set(selected))


def _send_dunning_email(doc, *, recipients: list[str], pdf_content: bytes):
    subject = _("Mahnung {0}").format(doc.name)
    message = _(
        "Sehr geehrte Damen und Herren,<br><br>"
        "anbei erhalten Sie unsere Mahnung {0}. Bitte gleichen Sie die offenen Beträge "
        "bis zur angegebenen Frist aus.<br><br>Mit freundlichen Grüßen"
    ).format(doc.name)

    queue_doc = frappe.sendmail(
        recipients=recipients,
        subject=subject,
        message=message,
        attachments=[{"fname": f"{doc.name}.pdf", "fcontent": pdf_content}],
        reference_doctype="Dunning",
        reference_name=doc.name,
        delayed=True,
    )
    if not getattr(queue_doc, "name", None) or {row.recipient for row in queue_doc.recipients} != set(recipients):
        frappe.throw(_("Die Warteschlange konnte die bestätigte Empfängerliste nicht übernehmen. Bitte prüfen Sie Versandkonto und Abmeldungen."))
    # Frappe maps address fields to Contacts and their Customer timelines.
    # Keep the Communication as a status record on the referenced Dunning.
    communication = frappe.get_doc({
        "doctype": "Communication",
        "communication_type": "Communication",
        "communication_medium": "Email",
        "sent_or_received": "Sent",
        "delivery_status": "Scheduled",
        "subject": subject,
        "content": message,
        "message_id": queue_doc.message_id,
        "reference_doctype": "Dunning",
        "reference_name": doc.name,
    })
    communication.flags.skip_add_signature = True
    communication.insert(ignore_permissions=True)
    queue_doc.db_set({"communication": communication.name, "hv_dunning_dispatch": DUNNING_DISPATCH_ACTIVE})
    return queue_doc


def _dispatch_queue(doc, dispatch, *, for_update=False):
    name = dispatch.get("email_queue")
    if not name:
        return None
    try:
        queue = frappe.get_doc("Email Queue", name, for_update=for_update)
    except frappe.DoesNotExistError:
        frappe.clear_last_message()
        return None
    if (
        queue.reference_doctype != "Dunning" or queue.reference_name != doc.name
        or queue.communication != dispatch.get("communication")
    ):
        return None
    if {row.recipient for row in queue.recipients} == set(dispatch.get("recipients", [])):
        return queue
    return None


def _dispatch_details(doc) -> dict:
    dispatch = load_dispatch(doc.name)
    queue = _dispatch_queue(doc, dispatch)
    status = _("Versandstatus unbekannt")
    sent_to = sorted(row.recipient for row in queue.recipients if row.status == "Sent") if queue else []
    if queue:
        if sent_to and len(sent_to) == len(queue.recipients):
            status = _("E-Mail versendet")
        elif queue.hv_dunning_dispatch == DUNNING_DISPATCH_CANCELLED:
            status = _("E-Mail-Versand gestoppt")
        elif queue.status == "Error":
            status = _("E-Mail-Versand fehlgeschlagen")
        elif queue.status == "Partially Sent" or (queue.status == "Not Sent" and queue.retry and queue.error):
            status = _("E-Mail-Versandfehler – automatische Wiederholung")
        elif queue.status in {"Not Sent", "Sending"}:
            status = _("E-Mail eingereiht")
    elif dispatch.get("kanal") == "Brief" and dispatch.get("pdf"):
        status = _("Brief-PDF erzeugt")
    elif dispatch.get("communication") and not frappe.db.exists("Email Queue", dispatch.get("email_queue")):
        evidence = frappe.db.get_value("Communication", {
            "name": dispatch["communication"], "reference_doctype": "Dunning", "reference_name": doc.name,
        }, ["delivery_status", "message_id", "recipients"], as_dict=True)
        if evidence and _matches_dispatch_evidence(dispatch, evidence):
            if evidence.delivery_status == "Sent":
                status = _("E-Mail versendet")
                sent_to = dispatch["recipients"]
            elif evidence.delivery_status in {"Error", "Expired", "Bounced", "Rejected"}:
                status = _("E-Mail-Versand fehlgeschlagen")
    selected = dispatch.get("recipients", [])
    allowed = set()
    if selected and all(
        has_permission("Sales Invoice", "read", doc=row.sales_invoice, print_logs=False)
        for row in doc.get("overdue_payments") or []
    ):
        allowed = set(_customer_email_recipients(doc.customer)[0])
    pending = set(selected) - set(sent_to)
    return {
        "kanal": dispatch.get("kanal") or _("Unbekannt"),
        "status": status,
        "email_recipients": [address for address in selected if address in allowed],
        "email_sent_to": [address for address in sent_to if address in allowed],
        "email_queue": queue.name if queue else None,
        "can_retry_email": bool(
            queue and queue.status == "Error" and queue.hv_dunning_dispatch != DUNNING_DISPATCH_CANCELLED
            and doc.docstatus == 1 and pending and pending <= allowed
            and has_permission("Dunning", "submit", doc=doc, print_logs=False)
        ),
        "pdf": dispatch.get("pdf"),
    }


def _matches_dispatch_evidence(dispatch, evidence) -> bool:
    if "communication_message_id" in dispatch:
        return evidence.message_id == dispatch["communication_message_id"]
    return {address.strip() for address in (evidence.recipients or "").split(",")} == set(dispatch["recipients"])


def _dispatch_document_links(doc, amount, dispatch) -> list[dict]:
    docs = [{"id": doc.name, "desc": f"Dunning-Doc · {doc.dunning_type}", "amount": amount}]
    if fee_invoice := doc.get("hv_dunning_fee_sales_invoice"):
        docs.append({
            "id": fee_invoice, "desc": "Sales Invoice · Mahngebühr/Verzugszinsen",
            "amount": flt(doc.get("dunning_amount")),
        })
    if dispatch["pdf"]:
        docs.append({"id": dispatch["pdf"], "desc": "PDF · HV Dunning Letter", "amount": None})
    if dispatch["email_queue"]:
        docs.append({"id": dispatch["email_queue"], "desc": "E-Mail Queue · Mahnung", "amount": None})
    return docs


@frappe.whitelist(methods=["POST"])
def retry_dunning_email(dunning: str) -> dict:
    doc = frappe.get_doc("Dunning", dunning, for_update=True)
    doc.check_permission("read")
    doc.check_permission("submit")
    if doc.docstatus != 1:
        frappe.throw(_("Nur für eine gebuchte Mahnung kann der E-Mail-Versand wiederholt werden."))
    dispatch = load_dispatch(doc.name)
    queue = _dispatch_queue(doc, dispatch, for_update=True)
    if not queue:
        frappe.throw(_("Für diese Mahnung ist kein nachweisbarer E-Mail-Auftrag vorhanden."))
    if queue.status == "Error":
        pending = [row.recipient for row in queue.recipients if row.status != "Sent"]
        if pending:
            for row in doc.overdue_payments:
                frappe.get_doc("Sales Invoice", row.sales_invoice).check_permission("read")
            _confirmed_email_recipients(doc.customer, pending)
            # Keep the original queue, including the per-recipient Sent markers used by Frappe.
            queue.update_status("Not Sent", retry=0, error=None)
    return _dispatch_details(doc)



def validate_dunning_dispatch_can_cancel(doc, method=None) -> None:
    dispatch = load_dispatch(doc.name, for_update=True)
    queue = _dispatch_queue(doc, dispatch, for_update=True)
    if not queue:
        return
    if queue.is_to_be_sent() or queue.status == "Sending":
        frappe.throw(_("Der E-Mail-Versand läuft noch. Bitte prüfen Sie zuerst den Versandstatus."))
    # A standard queue retry can reset the Core status but leaves this marker intact.
    queue.db_set("hv_dunning_dispatch", DUNNING_DISPATCH_CANCELLED)


@frappe.whitelist()
def cancel_dunning(dunning: str) -> dict:
    """Cancel a submitted Dunning from the guided Mahnung editor."""
    if not dunning:
        frappe.throw(_("Keine Mahnung angegeben."))

    doc = frappe.get_doc("Dunning", dunning, for_update=True)
    doc.check_permission("cancel")
    if doc.docstatus == 2:
        return {"dunning": doc.name, "docstatus": doc.docstatus, "cancelled": True}
    if doc.docstatus != 1:
        frappe.throw(_("Nur gebuchte Mahnungen können storniert werden."))

    fee_invoice = doc.get("hv_dunning_fee_sales_invoice")
    doc.cancel()
    doc.reload()
    return {
        "dunning": doc.name,
        "docstatus": doc.docstatus,
        "cancelled": True,
        "fee_sales_invoice": fee_invoice,
    }


@frappe.whitelist()
def get_dunning_detail(dunning: str) -> dict:
    """Detail einer bereits gebuchten Mahnung (für die Read-only-Ansicht)."""
    if not frappe.has_permission("Dunning", "read"):
        frappe.throw(_("Keine Berechtigung."), frappe.PermissionError)

    doc = frappe.get_doc("Dunning", dunning)
    doc.check_permission("read")
    remark_overrides = get_dunning_invoice_remark_overrides(doc)
    belege = [
        {
            "beleg": p.sales_invoice,
            "betrag": flt(p.outstanding),
            "bemerkung": remark_overrides.get(p.sales_invoice),
        }
        for p in doc.get("overdue_payments", [])
    ]
    outstanding = flt(
        doc.get("total_outstanding_amount")
        or doc.get("total_outstanding")
        or doc.get("outstanding_amount")
        or sum(row["betrag"] for row in belege)
    )
    zinsbetrag = flt(doc.get("total_interest"))
    gebuehr = flt(doc.get("dunning_fee"))
    summe = flt(doc.get("grand_total") or outstanding + zinsbetrag + gebuehr)
    dispatch = _dispatch_details(doc)
    return {
        "beleg": doc.name,
        "datum": str(doc.get("posting_date") or ""),
        "stufe": doc.get("dunning_type"),
        "vorlageKey": frappe.scrub(doc.get("dunning_type") or ""),
        "serienbrief_vorlage": doc.get("hv_serienbrief_vorlage"),
        "frist": str(doc.get("due_date") or ""),
        "belege": belege,
        "hauptforderung": outstanding,
        "zinsBetrag": zinsbetrag,
        "gebuehr": gebuehr,
        "summe": summe,
        "docs": _dispatch_document_links(doc, summe, dispatch),
        **dispatch,
    }
