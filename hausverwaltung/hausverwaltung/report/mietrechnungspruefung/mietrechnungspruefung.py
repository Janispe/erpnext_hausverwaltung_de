import re
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

import frappe
from frappe import _
from frappe.utils import add_months, cint, flt, formatdate, get_first_day, get_last_day, getdate

from hausverwaltung.hausverwaltung.utils.booking_integrity_audit import _companies_by_wohnung
from hausverwaltung.hausverwaltung.utils.betriebskostenregelung import (
    BK_REGELUNG_VORAUSZAHLUNG,
    get_bk_regelung_from_rows,
    get_bk_regelungen_for_contracts,
)
from hausverwaltung.hausverwaltung.utils.mietberechnung import (
    KOSTENART_BK,
    KOSTENART_HK,
    KOSTENART_MIETE,
    calculate_monthly_charge,
    monthly_charge_reference_date,
)
from hausverwaltung.hausverwaltung.utils.report_helpers import enrich_link_titles

INVOICE_TYPES = ("Miete", "Betriebskosten", "Heizkosten")
ITEM_CODE_BY_TYP = {
    "Miete": "Miete",
    "Betriebskosten": "Betriebskosten",
    "Heizkosten": "Heizkosten",
}
SUM_TOLERANCE = 0.01


def execute(filters=None):
    filters = frappe._dict(filters or {})

    company = filters.get("company")
    if not company:
        frappe.throw(_("Bitte eine Firma wählen."))

    from_month = _normalize_month_start(filters.get("from_month"))
    to_month = _normalize_month_start(filters.get("to_month"))

    if not from_month or not to_month:
        frappe.throw(_("Bitte Zeitraum mit Von-Monat und Bis-Monat wählen."))

    if from_month > to_month:
        frappe.throw(_("Von-Monat darf nicht nach Bis-Monat liegen."))

    show_ok_rows = cint(filters.get("show_ok_rows") or 0)
    only_issues = cint(filters.get("only_issues") if filters.get("only_issues") is not None else 1)

    month_starts = _iter_month_starts(from_month, to_month)
    period_start = from_month
    period_end = get_last_day(to_month)

    contracts = _filter_contracts_by_company(
        _get_contracts(period_start=period_start, period_end=period_end),
        company,
    )
    staffel_by_contract = _get_staffelmieten_by_contract([c.name for c in contracts])
    part_month_by_contract = _get_part_months_by_contract([c.name for c in contracts])
    bk_regelungen_by_contract = get_bk_regelungen_for_contracts([c.name for c in contracts])
    ended_contracts = _filter_contracts_by_company(_get_contracts_ended_before(to_month), company)

    rows = []
    for month_start in month_starts:
        active_contracts = [c for c in contracts if _contract_overlaps_month(c, month_start)]
        ended_in_month = [c for c in ended_contracts if getdate(c.bis) < month_start]
        month_invoice_map = _get_invoice_map_for_month(
            company=company,
            month_start=month_start,
            contracts=active_contracts + ended_in_month,
        )
        month_label = month_start.strftime("%Y-%m")

        for contract in active_contracts:
            expected = _expected_amounts_for_month(
                contract,
                month_start,
                staffel_by_contract.get(contract.name, {}),
                bk_regelungen_by_contract.get(contract.name, []),
                part_month_by_contract.get(contract.name, []),
            )

            for typ in INVOICE_TYPES:
                expected_amount = flt(expected.get(typ) or 0)
                invoice_bucket = month_invoice_map.get(
                    (contract.name, typ),
                    {"invoice_names": [], "actual_amount": 0.0},
                )
                has_invoice = bool(invoice_bucket.get("invoice_names"))
                actual_amount = flt(invoice_bucket.get("actual_amount") or 0)

                if expected_amount <= 0 and not has_invoice:
                    status = "OK"
                    delta = 0.0
                    details = _("Erwarteter Betrag ist 0.")
                else:
                    status, delta, details = _evaluate_row(expected_amount, actual_amount, has_invoice, SUM_TOLERANCE)

                if not _should_emit_row(status, show_ok_rows, only_issues):
                    continue

                rows.append(
                    _report_row(
                        month_label, contract, typ, status, expected_amount, actual_amount, delta,
                        invoice_bucket.get("invoice_names") or [], details,
                    )
                )

        # Rechnungen für Monate nach Vertragsende (z.B. Auszug nach bereits
        # erzeugter Sollstellung): Das Soll ist 0, jede Restforderung fällt auf.
        for contract in ended_in_month:
            for typ in INVOICE_TYPES:
                invoice_bucket = month_invoice_map.get((contract.name, typ))
                if not invoice_bucket or not invoice_bucket.get("invoice_names"):
                    continue
                actual_amount = flt(invoice_bucket.get("actual_amount") or 0)
                if abs(actual_amount) >= SUM_TOLERANCE:
                    status = "NACH_VERTRAGSENDE"
                    details = _("Rechnung für einen Monat nach Vertragsende ({0}).").format(
                        formatdate(contract.bis)
                    )
                else:
                    status = "OK"
                    details = _("Rechnung nach Vertragsende ist vollständig gutgeschrieben.")
                if not _should_emit_row(status, show_ok_rows, only_issues):
                    continue
                rows.append(
                    _report_row(
                        month_label, contract, typ, status, 0.0, actual_amount, actual_amount,
                        invoice_bucket["invoice_names"], details,
                    )
                )

    rows.sort(key=lambda r: (r.get("monat") or "", r.get("wohnung") or "", r.get("mietvertrag") or "", r.get("typ") or ""))
    columns = get_columns()
    enrich_link_titles(rows, columns)
    return columns, rows


def get_columns():
    return [
        {"label": "Monat", "fieldname": "monat", "fieldtype": "Data", "width": 90},
        {"label": "Mietvertrag", "fieldname": "mietvertrag", "fieldtype": "Link", "options": "Mietvertrag", "width": 260},
        {"label": "Wohnung", "fieldname": "wohnung", "fieldtype": "Link", "options": "Wohnung", "width": 160},
        {"label": "Mieter", "fieldname": "kunde", "fieldtype": "Link", "options": "Customer", "width": 220},
        {"label": "Typ", "fieldname": "typ", "fieldtype": "Data", "width": 130},
        {"label": "Status", "fieldname": "status", "fieldtype": "Data", "width": 130},
        {"label": "Erwartet", "fieldname": "expected_amount", "fieldtype": "Currency", "width": 120},
        {"label": "Ist", "fieldname": "actual_amount", "fieldtype": "Currency", "width": 120},
        {"label": "Delta", "fieldname": "delta", "fieldtype": "Currency", "width": 120},
        {"label": "Sales Invoice", "fieldname": "sales_invoice", "fieldtype": "Link", "options": "Sales Invoice", "width": 220},
        {"label": "Details", "fieldname": "details", "fieldtype": "Data", "width": 280},
    ]


def _normalize_month_start(value: object) -> date | None:
    if not value:
        return None
    return getdate(get_first_day(getdate(value)))


def _iter_month_starts(from_month: date, to_month: date) -> list[date]:
    out = []
    current = from_month
    while current <= to_month:
        out.append(current)
        current = add_months(current, 1)
    return out


def _filter_contracts_by_company(contracts: list[frappe._dict], company: str) -> list[frappe._dict]:
    if not contracts or not company:
        return contracts
    wohnungen = {c.get("wohnung") for c in contracts if c.get("wohnung")}
    company_by_wohnung = _companies_by_wohnung(wohnungen)
    return [
        c
        for c in contracts
        if c.get("wohnung") and company_by_wohnung.get(c.get("wohnung"), (None, None))[0] == company
    ]


def _get_contracts(period_start: date, period_end: date) -> list[frappe._dict]:
    return frappe.db.sql(
        """
        SELECT name, kunde, wohnung, von, bis
        FROM `tabMietvertrag`
        WHERE docstatus != 2
          AND (von IS NULL OR von <= %(period_end)s)
          AND (bis IS NULL OR bis >= %(period_start)s)
        ORDER BY wohnung ASC, name ASC
        """,
        {"period_start": period_start, "period_end": period_end},
        as_dict=True,
    )


def _get_contracts_ended_before(month_start: date) -> list[frappe._dict]:
    """Verträge, die vor ``month_start`` enden; ihre Rechnungen danach sind überflüssig."""
    return frappe.db.sql(
        """
        SELECT name, kunde, wohnung, von, bis
        FROM `tabMietvertrag`
        WHERE docstatus != 2
          AND bis IS NOT NULL
          AND bis < %(month_start)s
        ORDER BY wohnung ASC, name ASC
        """,
        {"month_start": month_start},
        as_dict=True,
    )


def _report_row(
    month_label: str,
    contract: frappe._dict,
    typ: str,
    status: str,
    expected_amount: float,
    actual_amount: float,
    delta: float,
    invoice_names: list[str],
    details: str,
) -> dict:
    sales_invoice = invoice_names[0] if invoice_names else ""
    if len(invoice_names) > 1:
        details = f"{details} | Weitere Rechnungen: {', '.join(invoice_names[1:])}"
    return {
        "monat": month_label,
        "mietvertrag": contract.name,
        "wohnung": contract.wohnung,
        "kunde": contract.kunde,
        "typ": typ,
        "status": status,
        "expected_amount": round(expected_amount, 2),
        "actual_amount": round(actual_amount, 2),
        "delta": round(delta, 2),
        "sales_invoice": sales_invoice,
        "details": details,
    }


def _get_staffelmieten_by_contract(contract_names: list[str]) -> dict[str, dict[str, list[frappe._dict]]]:
    out: dict[str, dict[str, list[frappe._dict]]] = {}
    if not contract_names:
        return out

    rows = frappe.get_all(
        "Staffelmiete",
        filters={
            "parent": ("in", contract_names),
            "parenttype": "Mietvertrag",
            "parentfield": ("in", ["miete", "betriebskosten", "heizkosten"]),
        },
        fields=["name", "parent", "parentfield", "von", "miete", "art", "idx"],
        order_by="parent asc, parentfield asc, von asc, idx asc, name asc",
    )

    for row in rows:
        parent_map = out.setdefault(row.parent, {})
        parent_map.setdefault(row.parentfield, []).append(row)

    return out


def _get_part_months_by_contract(contract_names: list[str]) -> dict[str, list[frappe._dict]]:
    """Batch-load part-month rules of all Kostenarten, avoiding one query per row."""
    if not contract_names:
        return {}
    rows = frappe.get_all(
        "Miete Teilmonat",
        filters={
            "parent": ("in", contract_names),
            "parenttype": "Mietvertrag",
            "parentfield": "miete_teilmonate",
        },
        fields=["parent", "kostenart", "von", "bis", "berechnung", "betrag"],
        order_by="parent asc, von asc, bis asc",
    )
    out = {}
    for row in rows:
        out.setdefault(row.parent, []).append(row)
    return out


def _expected_amounts_for_month(
    contract: frappe._dict,
    month_start: date,
    staffel: dict[str, list[frappe._dict]],
    bk_regelungen: list[dict] | None = None,
    teilmonat_rows: list[dict] | None = None,
) -> dict[str, float]:
    miete_rows = staffel.get("miete") or []
    bk_rows = staffel.get("betriebskosten") or []
    hk_rows = staffel.get("heizkosten") or []
    reference_date = monthly_charge_reference_date(contract.von, month_start)

    def charge(rows: list[frappe._dict], kostenart: str) -> float:
        return calculate_monthly_charge(
            contract.von, contract.bis, month_start, rows, teilmonat_rows, kostenart=kostenart
        )["amount"]

    return {
        "Miete": charge(miete_rows, KOSTENART_MIETE),
        "Betriebskosten": (
            charge(bk_rows, KOSTENART_BK)
            if get_bk_regelung_from_rows(bk_regelungen or [], reference_date)
            == BK_REGELUNG_VORAUSZAHLUNG
            else 0.0
        ),
        "Heizkosten": charge(hk_rows, KOSTENART_HK),
    }


def _month_window(anchor: date) -> tuple[date, date, int]:
    start = get_first_day(anchor)
    end_excl = add_months(start, 1)
    days = (end_excl - start).days
    return start, end_excl, days


def _overlap(a_start: date, a_end_excl: date, b_start: date, b_end_excl: date) -> tuple[date, date, int]:
    s = max(a_start, b_start)
    e = min(a_end_excl, b_end_excl)
    days = max((e - s).days, 0)
    return s, e, days


def _contract_overlaps_month(contract: frappe._dict, month_start: date) -> bool:
    month_start, month_end_excl, _ = _month_window(month_start)

    c_start = getdate(contract.von) if contract.von else date(1900, 1, 1)
    c_end_excl = getdate(contract.bis) + timedelta(days=1) if contract.bis else date(9999, 12, 31)

    _, _, ov_days = _overlap(month_start, month_end_excl, c_start, c_end_excl)
    return ov_days > 0


def _get_invoice_map_for_month(
    company: str,
    month_start: date,
    contracts: list[frappe._dict],
) -> dict[tuple[str, str], dict[str, object]]:
    month_end = get_last_day(month_start)
    customers = {str(c.get("kunde") or "").strip() for c in contracts if c.get("kunde")}
    if not customers:
        return {}

    invoice_fields = [
        "name",
        "customer",
        "wohnung",
        "mietabrechnung_id",
        "remarks",
        "is_return",
        "return_against",
        "posting_date",
    ]
    common_filters = {
        "company": company,
        "customer": ("in", tuple(sorted(customers))),
        "docstatus": 1,
    }
    month_marker = month_start.strftime("%m/%Y")
    structured_ids = tuple(sorted(f"{c.name}|{month_marker}" for c in contracts))
    invoice_by_name: dict[str, frappe._dict] = {}

    def remember(rows) -> None:
        for row in rows or []:
            invoice_by_name[row.name] = row

    # 1) Im Zielmonat gebuchte Belege (inklusive Returns).
    remember(
        frappe.get_all(
            "Sales Invoice",
            filters={
                **common_filters,
                "posting_date": ("between", [month_start, month_end]),
            },
            fields=invoice_fields,
        )
    )
    # 2) Später gebuchte Ersatz-Sollstellungen mit technischer ID des
    # Zielmonats.
    remember(
        frappe.get_all(
            "Sales Invoice",
            filters={
                **common_filters,
                "mietabrechnung_id": ("in", structured_ids),
            },
            fields=invoice_fields,
        )
    )
    # 3) Spätere Legacy-/Korrekturbelege mit eindeutigem MV-Monatsmarker.
    remember(
        frappe.get_all(
            "Sales Invoice",
            filters={
                **common_filters,
                "remarks": ("like", f"%[MV:%] {month_marker}%"),
            },
            fields=invoice_fields,
        )
    )
    # 4) Returns dürfen ihre Zuordnung über das Original erben.
    if invoice_by_name:
        remember(
            frappe.get_all(
                "Sales Invoice",
                filters={
                    **common_filters,
                    "is_return": 1,
                    "return_against": ("in", tuple(sorted(invoice_by_name))),
                },
                fields=invoice_fields,
            )
        )

    invoices = sorted(
        invoice_by_name.values(),
        key=lambda invoice: (int(invoice.get("is_return") or 0), invoice.name),
    )

    bucket: dict[tuple[str, str], dict[str, object]] = {}
    invoice_names = [inv.name for inv in (invoices or [])]

    if not invoice_names:
        return bucket

    item_rows = frappe.db.sql(
        """
        SELECT
            sii.parent,
            sii.item_code,
            COALESCE(
                SUM(
                    CASE
                        WHEN si.is_return = 1 THEN -ABS(sii.amount)
                        ELSE sii.amount
                    END
                ),
                0
            ) AS amount
        FROM `tabSales Invoice Item` sii
        JOIN `tabSales Invoice` si ON si.name = sii.parent
        WHERE sii.parent IN %(parents)s
          AND sii.item_code IN ('Miete', 'Betriebskosten', 'Heizkosten')
        GROUP BY sii.parent, sii.item_code
        """,
        {"parents": tuple(invoice_names)},
        as_dict=True,
    )

    amount_by_invoice_and_code = {
        (r.parent, r.item_code): Decimal(str(r.amount or 0))
        for r in (item_rows or [])
    }
    invoice_code_pairs = set(amount_by_invoice_and_code.keys())
    contract_by_id = {c.name: c for c in contracts}
    structured_id_to_contract = {
        f"{c.name}|{month_start.strftime('%m/%Y')}": c.name
        for c in contracts
    }
    # Die Liste dient nur dazu, beschädigte doppelte Zuordnungen sicher
    # abzulehnen; im gültigen Domänenmodell enthält sie exakt einen Vertrag.
    contracts_by_customer_wohnung: dict[tuple[str, str], list[str]] = {}
    for contract in contracts:
        customer = (contract.get("kunde") or "").strip()
        wohnung = (contract.get("wohnung") or "").strip()
        if customer and wohnung:
            contracts_by_customer_wohnung.setdefault((customer, wohnung), []).append(contract.name)

    contract_by_invoice: dict[str, str] = {}
    for inv in invoices or []:
        contract_name = _invoice_contract_name(
            inv,
            month_start=month_start,
            contract_by_id=contract_by_id,
            structured_id_to_contract=structured_id_to_contract,
            contracts_by_customer_wohnung=contracts_by_customer_wohnung,
            contract_by_invoice=contract_by_invoice,
        )
        if not contract_name:
            continue
        contract_by_invoice[inv.name] = contract_name

        for typ, item_code in ITEM_CODE_BY_TYP.items():
            pair = (inv.name, item_code)
            if pair not in invoice_code_pairs:
                continue

            key = (contract_name, typ)
            entry = bucket.setdefault(key, {"invoice_names": [], "actual_amount": Decimal("0")})
            entry["invoice_names"].append(inv.name)
            entry["actual_amount"] = Decimal(str(entry.get("actual_amount") or 0)) + _amount_for_invoice_type(
                inv.name,
                typ,
                amount_by_invoice_and_code,
            )

    for entry in bucket.values():
        entry["invoice_names"] = sorted(set(entry.get("invoice_names") or []))
        entry["actual_amount"] = float(
            Decimal(str(entry.get("actual_amount") or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        )

    return bucket


def _invoice_contract_name(
    invoice: frappe._dict,
    *,
    month_start: date,
    contract_by_id: dict[str, frappe._dict],
    structured_id_to_contract: dict[str, str],
    contracts_by_customer_wohnung: dict[tuple[str, str], list[str]],
    contract_by_invoice: dict[str, str] | None = None,
) -> str | None:
    """Ordnet eine Rechnung genau einem aktiven Mietvertrag zu.

    Strukturierte Sollstellungs-IDs haben Vorrang. Legacy-Belege werden über
    ihren alten MV-Marker oder - nur wenn eindeutig - über Customer plus
    Wohnung zugeordnet. Ein bloßer Customer-Treffer reicht bewusst nicht.
    """
    structured_id = (invoice.get("mietabrechnung_id") or "").strip()
    remarks = invoice.get("remarks") or ""
    month_marker = month_start.strftime("%m/%Y")
    marker_pairs = set(re.findall(r"\[MV:([^\]]+)\]\s+(\d{2}/\d{4})", remarks))
    has_mv_marker = "[MV:" in remarks
    candidate: str | None = None

    if structured_id:
        candidate = structured_id_to_contract.get(structured_id)
        if not candidate:
            return None

    if has_mv_marker:
        if len(marker_pairs) != 1:
            return None
        marker_contract, marker_month = next(iter(marker_pairs))
        if marker_month != month_marker or marker_contract not in contract_by_id:
            return None
        if candidate and candidate != marker_contract:
            return None
        candidate = marker_contract

    if candidate:
        contract = contract_by_id.get(candidate)
        return candidate if contract and _invoice_headers_match_contract(invoice, contract) else None

    return_against = (invoice.get("return_against") or "").strip()
    if return_against:
        inherited = (contract_by_invoice or {}).get(return_against)
        if not inherited:
            return None
        contract = contract_by_id.get(inherited)
        return inherited if contract and _invoice_headers_match_contract(invoice, contract) else None

    customer = (invoice.get("customer") or "").strip()
    wohnung = (invoice.get("wohnung") or "").strip()
    candidates = contracts_by_customer_wohnung.get((customer, wohnung), [])
    return candidates[0] if len(candidates) == 1 else None


def _invoice_headers_match_contract(invoice: frappe._dict, contract: frappe._dict) -> bool:
    return (
        (invoice.get("customer") or "").strip() == (contract.get("kunde") or "").strip()
        and (invoice.get("wohnung") or "").strip() == (contract.get("wohnung") or "").strip()
    )


def _amount_for_invoice_type(
    invoice_name: str,
    typ: str,
    amount_by_invoice_and_code: dict[tuple[str, str], Decimal],
) -> Decimal:
    item_code = ITEM_CODE_BY_TYP.get(typ)
    if not item_code:
        return Decimal("0")
    return Decimal(str(amount_by_invoice_and_code.get((invoice_name, item_code), 0)))


def _evaluate_row(expected_amount: float, actual_amount: float, has_invoice: bool, tolerance: float) -> tuple[str, float, str]:
    quant = Decimal("0.01")
    expected = Decimal(str(expected_amount or 0)).quantize(quant, rounding=ROUND_HALF_UP)
    actual = Decimal(str(actual_amount or 0)).quantize(quant, rounding=ROUND_HALF_UP)
    delta = (actual - expected).quantize(quant, rounding=ROUND_HALF_UP)

    if not has_invoice:
        return "FEHLT", float(delta), _("Keine Rechnung zum Mieter gefunden.")

    tolerance_decimal = Decimal(str(tolerance or 0)).quantize(quant, rounding=ROUND_HALF_UP)
    if abs(delta) >= tolerance_decimal:
        return "FALSCHE_SUMME", float(delta), _("Abweichung ist größer oder gleich 0,01 EUR.")

    return "OK", float(delta), _("Rechnungssumme entspricht dem erwarteten Betrag.")


def _should_emit_row(status: str, show_ok_rows: int, only_issues: int) -> bool:
    if status != "OK":
        return True

    # "OK-Zeilen anzeigen" hat Vorrang. Dadurch liefert die Kombination
    # (show_ok_rows=1, only_issues=1) weiterhin sinnvolle Ergebnisse.
    if show_ok_rows:
        return True

    if only_issues:
        return False
    return False
