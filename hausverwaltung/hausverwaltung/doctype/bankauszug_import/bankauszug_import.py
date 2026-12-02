import csv
import io
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import List, Dict, Any, Optional, Tuple

import frappe
from frappe.model.document import Document
from frappe.utils import add_days, cint, flt, getdate

from hausverwaltung.proposals.registry import bank_proposals_enabled
from hausverwaltung.hausverwaltung.utils.document_naming import make_document_name
from hausverwaltung.hausverwaltung.utils.booking_locks import lock_accounting_scope
from hausverwaltung.hausverwaltung.utils.bankimport_rules import (
    apply_booking_rules_for_row,
    booking_rule_active,
    get_party_by_unique_iban,
    match_party_for_row,
    normalize_iban,
)
from hausverwaltung.hausverwaltung.utils.display_titles import with_display_titles
from hausverwaltung.hausverwaltung.utils.payment_auto_match import _AMOUNT_EPSILON, _amounts_equal, _cent_amount


RELEVANT_HEADERS = {
    "buchungstag": ["Buchungstag", "Buchungstag"],
    "betrag": ["Betrag", "Amount"],
    "soll": ["Soll"],
    "haben": ["Haben"],
    "iban": ["IBAN / Kontonummer", "IBAN", "Kontonummer"],
    "auftraggeber": ["Begünstigter / Auftraggeber", "Auftraggeber", "Empfänger"],
    "verwendungszweck": ["Verwendungszweck", "Verw. Zweck", "Zahlungsreferenz"],
    "waehrung": ["Währung", "Currency"],
    "transaction_id": ["Transaktions-ID", "Transaktions ID", "Transaction ID", "Transaction-ID", "transaction_id", "Umsatz-ID"],
}

SUPPORTED_PARTY_TYPES = ("Customer", "Supplier", "Eigentuemer")
SKIPPED_ROW_STATUSES = {"schon vorhanden", "vor start-datum"}


def _row_is_skipped(row: Any) -> bool:
    status = ""
    if hasattr(row, "get"):
        status = row.get("row_status") or ""
    else:
        status = getattr(row, "row_status", "") or ""
    return str(status).strip().lower() in SKIPPED_ROW_STATUSES


class BankauszugImport(Document):
    def autoname(self):
        """Allocate a stable ID independently of the bank and loaded CSV period."""
        if getattr(self, "amended_from", None):
            return
        self.name = make_document_name(self.doctype)

    def before_save(self):
        # update info and clear rows if file changed
        pass

    def validate(self):
        self._compute_title()

    def onload(self):
        # Beim normalen Formular-Öffnen stale Payment-Entry-Links entfernen
        # (z.B. wenn ein Voucher außerhalb der Bankimport-UI storniert wurde).
        try:
            sync_cancelled_payment_entry_links(import_name=self.name)
            sync_cancelled_journal_entry_links(import_name=self.name)
        except Exception:
            frappe.log_error(
                frappe.get_traceback(),
                f"Bankauszug Import: Storno-Sync beim Öffnen fehlgeschlagen ({self.name})",
            )
        # Status beim Öffnen aus aktuellem Zeilen-Stand neu berechnen, damit
        # ältere Dokumente (deren Status zur Bulk-Create-Zeit eingefroren wurde)
        # die aktuelle Phase im Header zeigen.
        try:
            new_status = _recompute_doc_status(self.name)
            self.status = new_status
        except Exception:
            pass
        # Saldo neu berechnen, damit nach nachträglichen Buchungen / Cancels der
        # angezeigte ERP-Saldo immer aktuell ist (Stale-Bug ohne manuellen Klick
        # auf "Saldo neu prüfen").
        try:
            _refresh_saldo_fields(self)
            _persist_saldo_fields(self)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Title + Naming-Helper
    # ------------------------------------------------------------------

    def _compute_title(self):
        """Setzt ``self.title`` aus Bank-Label + Datumsrange + Anzahl + Immobilie."""
        bank_label = self._bank_account_label() or "?"
        date_from, date_to = self._row_date_range()
        n_rows = len(self.get("rows") or [])
        immobilie = self._eindeutige_immobilie()

        parts = [bank_label]
        if date_from and date_to:
            if date_from == date_to:
                parts.append(f"{date_from:%d.%m.%Y}")
            elif date_from.year == date_to.year:
                parts.append(f"{date_from:%d.%m.}–{date_to:%d.%m.%Y}")  # noqa: RUF001
            else:
                parts.append(f"{date_from:%d.%m.%Y}–{date_to:%d.%m.%Y}")  # noqa: RUF001
        if n_rows:
            parts.append(f"{n_rows} {'Buchung' if n_rows == 1 else 'Buchungen'}")
        if immobilie:
            parts.append(immobilie)
        self.title = " · ".join(parts)

    def _bank_account_number(self) -> Optional[str]:
        """``"1812"`` / ``"1804"`` etc — aus dem GL-Account des Bank Accounts."""
        if not self.bank_account:
            return None
        gl_account = frappe.db.get_value("Bank Account", self.bank_account, "account")
        if not gl_account:
            return None
        return frappe.db.get_value("Account", gl_account, "account_number")

    def _bank_account_label(self) -> Optional[str]:
        """``"Wilhelmshavener (1812)"`` — Kombination aus Bezeichnung + Nr.

        Der Bank Account hat keine ``bezeichnung``, aber sein ``name`` ist
        meist sprechend (``"Wilhelmshavener - Postbank, Ndl Deutsche Bank"``).
        Wir nehmen den Teil vor `` - ``.
        """
        if not self.bank_account:
            return None
        short = (self.bank_account or "").split(" - ", 1)[0].strip() or self.bank_account
        bank_no = self._bank_account_number()
        if bank_no:
            return f"{short} ({bank_no})"
        return short

    def _row_date_range(self) -> Tuple[Optional[Any], Optional[Any]]:
        """``MIN/MAX buchungstag`` aus ``self.rows``."""
        dates = [
            getdate(r.buchungstag)
            for r in (self.get("rows") or [])
            if r.get("buchungstag")
        ]
        if not dates:
            return (None, None)
        return (min(dates), max(dates))

    def _eindeutige_immobilie(self) -> Optional[str]:
        """Reverse-Lookup: Immobilie, deren ``haupt_bank_account`` (Link auf
        Bank Account) oder ``bankkonten``-Tabelle (Link auf GL-Konto über
        ``konto``) diesen Bank Account enthält.

        Nur wenn EXAKT eine Immobilie matched — bei 0 oder mehreren wird
        ``None`` zurückgegeben, damit der Titel nicht falsch zuordnet.
        """
        if not self.bank_account:
            return None

        from_haupt = frappe.get_all(
            "Immobilie",
            filters={"haupt_bank_account": self.bank_account},
            pluck="name",
        )

        # Child-Tabelle `Immobilie Bankkonto.konto` ist Link auf GL-Account
        # (nicht Bank Account). Wir bridgen via Bank Account.account.
        gl_account = frappe.db.get_value("Bank Account", self.bank_account, "account")
        from_child = []
        if gl_account:
            from_child = frappe.get_all(
                "Immobilie Bankkonto",
                filters={"konto": gl_account},
                fields=["parent"],
                distinct=True,
            )

        candidates = set(from_haupt) | {c.get("parent") for c in from_child if c.get("parent")}
        if len(candidates) == 1:
            return next(iter(candidates))
        return None


def _recompute_doc_status(docname: str) -> str:
    """Phasen-Status aus dem aktuellen Zeilen-Stand berechnen und persistieren.

    Wird nach jeder Zeilen-Mutation aufgerufen (Parse, Bulk-BT-Erstellung,
    manuelle Reconciliation), damit der User immer den aktuellen Fortschritt
    im Header sieht — nicht nur den Snapshot der letzten Bulk-Aktion.
    """
    rows = frappe.get_all(
        "Bankauszug Import Row",
        filters={"parent": docname, "parenttype": "Bankauszug Import"},
        fields=["party_type", "party", "bank_transaction", "payment_entry", "journal_entry", "row_status"],
    )
    status, offene_buchungen = _import_progress(rows)
    frappe.db.set_value(
        "Bankauszug Import",
        docname,
        {"status": status, "offene_buchungen": offene_buchungen},
        update_modified=False,
    )
    return status


def _import_progress(rows) -> tuple[str, int]:
    actionable_rows = [r for r in rows if not _row_is_skipped(r)]
    skipped = len(rows) - len(actionable_rows)
    total = len(actionable_rows)
    if not rows:
        status = "Keine Zeilen geladen"
        offene_buchungen = 0
    elif not total:
        status = f"Abgeschlossen: {len(rows)} Zeilen bereits vorhanden/übersprungen"
        offene_buchungen = 0
    else:
        failed = sum(1 for r in actionable_rows if (r.get("row_status") or "") == "failed")
        progress_rows = [r for r in actionable_rows if (r.get("row_status") or "") != "failed"]
        with_party = sum(1 for r in progress_rows if r.get("party_type") and r.get("party"))
        with_voucher = sum(1 for r in actionable_rows if r.get("payment_entry") or r.get("journal_entry"))
        needs_review = sum(1 for r in actionable_rows if (r.get("row_status") or "") == "needs_review")
        offene_buchungen = total - with_voucher

        # Die Bank Transaction ist nur noch ein technisches Zwischenobjekt:
        # Eine Zeile blockiert Phase 1 nur, solange sie WEDER eine Party NOCH
        # eine BT hat — nur die ist noch nicht buchbar (spiegelt _row_phase()
        # in bankimport_v2.py). Aggregierte Counts (with_party < total UND
        # with_bt < total) würden fälschlich Phase 1 melden, wenn z.B. eine
        # Zeile Party-ohne-BT und eine andere BT-ohne-Party ist — beide sind
        # buchbar, keine blockiert.
        phase1_blockers = sum(
            1
            for r in progress_rows
            if not (r.get("party_type") and r.get("party")) and not r.get("bank_transaction")
        )
        if phase1_blockers:
            status = f"Phase 1: {with_party}/{total} Parteien zugeordnet"
        elif with_voucher < total:
            status = f"Phase 3: {with_voucher}/{total} Belege zugeordnet — {offene_buchungen} offen"
        else:
            status = f"Abgeschlossen: {total} Zeilen verbucht"

        if failed:
            status += f" · Fehler: {failed}"
        if needs_review:
            status += f" · Prüfung: {needs_review}"
        if skipped:
            status += f" · Übersprungen: {skipped}"

    return status, offene_buchungen


def _payment_entry_is_cancelled_or_missing(payment_entry_name: str | None) -> bool:
    return _voucher_is_cancelled_or_missing("Payment Entry", payment_entry_name)


def _voucher_is_cancelled_or_missing(
    doctype: str, voucher_name: str | None, *, for_update: bool = False
) -> bool:
    if not voucher_name:
        return False
    if for_update:
        docstatus = frappe.db.get_value(doctype, voucher_name, "docstatus", for_update=True)
    else:
        docstatus = frappe.db.get_value(doctype, voucher_name, "docstatus")
    if docstatus is None:
        return True
    try:
        return int(docstatus) == 2
    except Exception:
        return False


def _cancelled_single_voucher_links(row, *, for_update=False):
    """Project the correction for ordinary voucher links, excluding payment splits."""
    if row.get("customer_payments"):
        return {}, set()

    refs = {
        field: (doctype, row.get(field))
        for field, doctype in (("payment_entry", "Payment Entry"), ("journal_entry", "Journal Entry"))
        if row.get(field)
    }
    if row.get("payment_document_type") in {"Payment Entry", "Journal Entry"} and row.get("payment_document"):
        refs["payment_document"] = row.get("payment_document_type"), row.get("payment_document")

    stale = {
        (doctype, name) for doctype, name in sorted(set(refs.values()))
        if (_voucher_is_cancelled_or_missing(doctype, name, for_update=True) if for_update
            else _voucher_is_cancelled_or_missing(doctype, name))
    }
    if not stale:
        return {}, stale

    doctype, name = min(stale)
    updates = {field: None for field, ref in refs.items() if ref in stale}
    if "payment_document" in updates:
        updates["payment_document_type"] = None
    if set(refs.values()) == stale and not row.get("error"):
        updates["row_status"] = None
    updates["auto_match_message"] = f"Automatisch zurückgesetzt: {doctype} {name} ist storniert."
    return updates, stale


def _repair_cancelled_single_voucher_links(row, bt=None):
    updates, stale = _cancelled_single_voucher_links(row, for_update=True)
    if not stale:
        return
    if bt is not None:
        removed = [entry for entry in bt.get("payment_entries") or []
            if (entry.payment_document, entry.payment_entry) in stale]
        for entry in removed:
            bt.remove_payment_entry(entry)
        if removed:
            bt.save(ignore_permissions=True)
    row.db_set(updates, update_modified=False)


def sync_cancelled_voucher_links(
    voucher_doctype: str,
    voucher_name: str | None = None,
    import_name: str | None = None,
) -> Dict[str, Any]:
    """Entfernt stale Voucher-Links aus Bankimport-Zeilen.

    Wird nach PE/JE-Storno und beim Öffnen der Bankimport-UI genutzt. Die Bank
    Transaction bleibt an der Zeile; nur der erledigt wirkende Voucher-Link wird
    entfernt, damit die Zeile wieder in Phase 3 auftaucht.
    """
    if voucher_doctype not in ("Payment Entry", "Journal Entry"):
        frappe.throw(f"Voucher-Typ '{voucher_doctype}' wird nicht unterstützt.")

    direct_field = "payment_entry" if voucher_doctype == "Payment Entry" else "journal_entry"

    conditions = ["parenttype = 'Bankauszug Import'"]
    from .customer_payment_split import sync_cancelled_splits

    sync_cancelled_splits(voucher_name=voucher_name, import_name=import_name, voucher_doctype=voucher_doctype)
    conditions.append("(customer_payments IS NULL OR customer_payments = '[]')")
    values: Dict[str, Any] = {}
    if import_name:
        conditions.append("parent = %(import_name)s")
        values["import_name"] = import_name
    if voucher_name:
        conditions.append(
            f"({direct_field} = %(voucher_name)s OR "
            "(payment_document_type = %(voucher_doctype)s AND payment_document = %(voucher_name)s))"
        )
        values["voucher_name"] = voucher_name
        values["voucher_doctype"] = voucher_doctype
    else:
        conditions.append(
            f"(({direct_field} IS NOT NULL AND {direct_field} != '') OR "
            "(payment_document_type = %(voucher_doctype)s AND payment_document IS NOT NULL AND payment_document != ''))"
        )
        values["voucher_doctype"] = voucher_doctype

    rows = frappe.db.sql(
        f"""
        SELECT
            name,
            parent,
            payment_entry,
            payment_document_type,
            payment_document,
            journal_entry,
            row_status,
            error
        FROM `tabBankauszug Import Row`
        WHERE {" AND ".join(conditions)}
        """,
        values,
        as_dict=True,
    ) or []

    checked: set[str] = set()
    stale: set[str] = set()
    cleared_rows: list[str] = []
    affected_imports: set[str] = set()

    for row in rows:
        if voucher_doctype == "Payment Entry" and row.get("journal_entry"):
            continue

        linked_vouchers = {
            value for value in (
                row.get(direct_field),
                row.get("payment_document")
                if row.get("payment_document_type") == voucher_doctype
                else None,
            )
            if value
        }
        if voucher_name:
            linked_vouchers.add(voucher_name)

        should_clear = False
        stale_name = None
        for linked_name in linked_vouchers:
            if linked_name not in checked:
                checked.add(linked_name)
                if _voucher_is_cancelled_or_missing(voucher_doctype, linked_name):
                    stale.add(linked_name)
            if linked_name in stale:
                should_clear = True
                stale_name = linked_name
                break

        if not should_clear:
            continue

        updates = {
            "payment_document_type": None,
            "payment_document": None,
            "auto_match_message": (
                f"Automatisch zurückgesetzt: {voucher_doctype} {stale_name} ist storniert."
            ),
        }
        updates[direct_field] = None
        if not row.get("error"):
            updates["row_status"] = None

        frappe.db.set_value(
            "Bankauszug Import Row",
            row.get("name"),
            updates,
            update_modified=False,
        )
        cleared_rows.append(row.get("name"))
        if row.get("parent"):
            affected_imports.add(row.get("parent"))

    if stale:
        from hausverwaltung.hausverwaltung.utils.bank_transaction_links import (
            remove_bank_transaction_payment_links,
        )

        for stale_name in sorted(stale):
            remove_bank_transaction_payment_links(voucher_doctype, stale_name)

    for docname in sorted(affected_imports):
        _recompute_doc_status(docname)
        _refresh_and_persist_saldo(docname)

    return {
        "checked": len(rows),
        "cleared": len(cleared_rows),
        "rows": cleared_rows,
        "imports": sorted(affected_imports),
    }


def sync_cancelled_payment_entry_links(
    payment_entry_name: str | None = None,
    import_name: str | None = None,
) -> Dict[str, Any]:
    """Backward-compatible Wrapper für Payment-Entry-Storno-Sync."""
    return sync_cancelled_voucher_links(
        "Payment Entry",
        voucher_name=payment_entry_name,
        import_name=import_name,
    )


def sync_cancelled_journal_entry_links(
    journal_entry_name: str | None = None,
    import_name: str | None = None,
) -> Dict[str, Any]:
    """Entfernt stale Journal-Entry-Links aus Bankimport-Zeilen."""
    return sync_cancelled_voucher_links(
        "Journal Entry",
        voucher_name=journal_entry_name,
        import_name=import_name,
    )


def on_payment_entry_cancel(doc, method=None) -> None:
    """Doc-event hook: Bankimport-Zeilen nach Payment-Entry-Storno öffnen."""
    sync_cancelled_payment_entry_links(payment_entry_name=doc.name)


def on_journal_entry_cancel(doc, method=None) -> None:
    """Doc-event hook: Bankimport-Zeilen nach Journal-Entry-Storno öffnen."""
    sync_cancelled_journal_entry_links(journal_entry_name=doc.name)


def _normalize_iban(value: Optional[str]) -> Optional[str]:
    return normalize_iban(value)


def _get_party_by_iban(iban: Optional[str]) -> Optional[Tuple[str, str]]:
    """Resolve (party_type, party) from an IBAN via `Bank Account`.

    If the same IBAN points to multiple different parties, keep the row
    unresolved so phase 1 can be decided manually.
    """
    return get_party_by_unique_iban(iban)


def _get_default_group(doctype: str, setting_doctype: str, setting_field: str, fallback_name: str) -> str:
    try:
        val = frappe.db.get_single_value(setting_doctype, setting_field)
    except Exception:
        val = None
    if val and frappe.db.exists(doctype, val):
        return val
    if frappe.db.exists(doctype, fallback_name):
        return fallback_name
    rows = frappe.get_all(doctype, pluck="name", limit=1, order_by="name asc")
    if rows:
        return rows[0]
    frappe.throw(f"Kein {doctype} Datensatz vorhanden. Bitte zuerst Stammdaten konfigurieren.")


def _create_party_if_missing(party_type: str, party_name: str) -> Tuple[str, bool]:
    if party_type == "Customer":
        if frappe.db.exists("Customer", party_name):
            return party_name, False

        existing_customers = frappe.get_all(
            "Customer",
            filters={"customer_name": party_name},
            pluck="name",
            order_by="name",
            limit=2,
        )
        if len(existing_customers) == 1:
            return existing_customers[0], False
        if len(existing_customers) > 1:
            frappe.throw(
                f"Der Name {party_name} gehört zu mehreren Mieter-Customers. "
                "Bitte den Customer des konkreten Mietvertrags auswählen."
            )

        frappe.throw(
            "Ein neuer Mieter-Customer darf nicht ohne Mietvertrag angelegt werden. "
            "Bitte zuerst den Mietvertrag anlegen und anschließend dessen Customer auswählen."
        )

    if frappe.db.exists(party_type, party_name):
        return party_name, False

    existing_supplier = frappe.db.get_value("Supplier", {"supplier_name": party_name}, "name")
    if existing_supplier:
        return existing_supplier, False
    payload = {
        "doctype": "Supplier",
        "supplier_name": party_name,
        "supplier_type": "Company",
        "supplier_group": _get_default_group(
            "Supplier Group", "Buying Settings", "supplier_group", "All Supplier Groups"
        ),
    }
    doc = frappe.get_doc(payload).insert(ignore_permissions=True)
    return doc.name, True


def _get_default_bank() -> str:
    rows = frappe.get_all("Bank", pluck="name", limit=1, order_by="name asc")
    if not rows:
        frappe.throw("Kein Bank-Datensatz vorhanden. Bitte zuerst mindestens eine Bank anlegen.")
    return rows[0]


def _get_or_create_party_bank_account(*, party_type: str, party: str, iban: Optional[str]) -> Tuple[Optional[str], bool]:
    iban_norm = _normalize_iban(iban)
    if not iban_norm:
        return None, False

    existing = frappe.get_all(
        "Bank Account",
        filters={"iban": ("in", [iban_norm, iban])},
        fields=["name", "is_company_account", "party_type", "party"],
        limit=50,
    )
    party_lower = (party or "").lower()
    for bank in existing:
        if bank.get("is_company_account"):
            frappe.throw(f"IBAN {iban_norm} ist bereits einem Firmen-Bankkonto zugeordnet ({bank.get('name')}).")
        if (not bank.get("party")) and (not bank.get("party_type")):
            bank_doc = frappe.get_doc("Bank Account", bank.get("name"))
            bank_doc.party_type = party_type
            bank_doc.party = party
            if hasattr(bank_doc, "is_company_account"):
                bank_doc.is_company_account = 0
            bank_doc.save(ignore_permissions=True)
            return bank_doc.name, False
        # Case-insensitive vergleichen: Frappe-Link-Felder speichern den
        # tatsächlichen Doc-Namen (z.B. "BERLINER WASSERBETRIEBE"), während
        # der Caller den Namen in beliebiger Casing übergeben kann
        # ("Berliner Wasserbetriebe"). Beide referenzieren die gleiche Party.
        if (
            bank.get("party_type") == party_type
            and (bank.get("party") or "").lower() == party_lower
        ):
            return bank.get("name"), False
    # Wenn die IBAN bereits einer ANDEREN Party (Customer ↔ Supplier oder
    # Customer ↔ Customer) zugeordnet ist, legen wir bewusst einen ZWEITEN
    # Bank Account für die neue Party an. Dadurch sieht ``_get_party_by_iban``
    # mehrere Treffer und gibt None zurück → künftige Imports landen ohne
    # Auto-Zuordnung in der manuellen Phase, der User entscheidet pro Zeile.
    # Use-Case: gleiche IBAN bezahlt mal als Lieferant, mal als Mieter.

    # Bank Account Name = ``account_name + " - " + bank``. Frappe vergleicht
    # Namen case-insensitiv (utf8mb4_unicode_ci). Wenn schon ein Datensatz
    # mit kollidierendem Namen existiert, hängen wir die letzten 4 IBAN-
    # Zeichen an, um Eindeutigkeit zu erzwingen.
    bank_name = _get_default_bank()
    account_name = party
    candidate_pk = f"{account_name} - {bank_name}"
    if frappe.db.exists("Bank Account", candidate_pk):
        suffix = iban_norm[-4:] if iban_norm else ""
        if suffix:
            account_name = f"{party} ({suffix})"
    doc = frappe.get_doc(
        {
            "doctype": "Bank Account",
            "account_name": account_name,
            "bank": bank_name,
            "iban": iban_norm,
            "is_company_account": 0,
            "party_type": party_type,
            "party": party,
        }
    ).insert(ignore_permissions=True)
    return doc.name, True


def _get_contract_contact_for_customer(mietvertrag: Document, customer: str) -> Optional[str]:
    contacts = [
        (getattr(row, "mieter", None) or "").strip()
        for row in (mietvertrag.get("mieter") or [])
        if (getattr(row, "mieter", None) or "").strip()
    ]
    if not contacts:
        return None

    linked_contacts = frappe.get_all(
        "Dynamic Link",
        filters={
            "parenttype": "Contact",
            "parent": ("in", contacts),
            "link_doctype": "Customer",
            "link_name": customer,
        },
        pluck="parent",
        limit=2,
    )
    if len(linked_contacts) == 1:
        return linked_contacts[0]

    if len(contacts) == 1:
        return contacts[0]

    return None


def _link_customer_bank_account_to_mietvertraege(customer: str, bank_account: Optional[str]) -> Dict[str, Any]:
    if not customer or not bank_account:
        return {"updated": 0, "unchanged": 0, "errors": []}

    rows = frappe.get_all(
        "Mietvertrag",
        filters={
            "kunde": customer,
            "docstatus": ("<", 2),
        },
        fields=["name"],
        limit=2,
        order_by="modified desc",
    )

    if len(rows) > 1:
        return {
            "updated": 0,
            "unchanged": 0,
            "errors": [{
                "customer": customer,
                "error": (
                    f"Customer {customer} ist mehreren Mietverträgen zugeordnet; "
                    "Bankkonto wurde nicht automatisch verknüpft."
                ),
            }],
        }

    updated = 0
    unchanged = 0
    errors = []
    for row in rows:
        mv_name = row.get("name")
        if not mv_name:
            continue
        try:
            mv = frappe.get_doc("Mietvertrag", mv_name)
            if any(
                (getattr(link, "bankkonto", None) or "") == bank_account
                for link in (mv.get("kontoverbindungen") or [])
            ):
                unchanged += 1
                continue

            mv.append(
                "kontoverbindungen",
                {
                    "bankkonto": bank_account,
                    "kontakt": _get_contract_contact_for_customer(mv, customer),
                },
            )
            mv.save(ignore_permissions=True)
            updated += 1
        except Exception as exc:
            errors.append({"mietvertrag": mv_name, "error": str(exc)})
            frappe.log_error(
                frappe.get_traceback(),
                f"Bankauszug Import: Bankkonto-Link zu Mietvertrag fehlgeschlagen ({mv_name})",
            )

    return {"updated": updated, "unchanged": unchanged, "errors": errors}


def _get_row_by_name(doc: Document, row_name: str) -> Document:
    for row in doc.get("rows") or []:
        if row.name == row_name:
            return row
    frappe.throw(f"Zeile {row_name} wurde im Dokument {doc.name} nicht gefunden.")


_IMPORT_ROW_STATUS_ORDER = {
    "failed": 0,
    "": 1,
    "schon vorhanden": 2,
    "success": 3,
}


def _sort_import_row_status_key(row: Document, original_index: int) -> Tuple[int, int, int]:
    status = str(_doc_field(row, "row_status", "") or "").strip().lower()
    party_missing = 0 if not _doc_field(row, "party") else 1
    return (_IMPORT_ROW_STATUS_ORDER.get(status, 99), party_missing, original_index)


def _sort_import_row_booking_date_key(row: Document, original_index: int) -> Tuple[int, str, int]:
    value = _doc_field(row, "buchungstag")
    if not value:
        return (1, "", original_index)
    try:
        date_value = getdate(value)
        return (0, date_value.isoformat(), original_index)
    except Exception:
        return (0, str(value), original_index)


@frappe.whitelist()
def sort_import_rows(docname: str, sort_by: str) -> Dict[str, Any]:
    if not frappe.has_permission("Bankauszug Import", "write", doc=docname):
        frappe.throw("Keine Berechtigung zum Bearbeiten dieses Bankauszug Imports.")
    # Saving the parent also writes every child field. Read only after the
    # booking locks, otherwise a concurrent reconciliation can lose its links.
    _lock_bank_booking_scope(docname)
    doc = frappe.get_doc("Bankauszug Import", docname, for_update=True)

    rows = list(doc.get("rows") or [])
    indexed_rows = list(enumerate(rows))
    if sort_by == "status":
        indexed_rows.sort(key=lambda item: _sort_import_row_status_key(item[1], item[0]))
    elif sort_by == "buchungstag":
        indexed_rows.sort(key=lambda item: _sort_import_row_booking_date_key(item[1], item[0]))
    else:
        frappe.throw("Unbekannte Sortierung.")

    sorted_rows = [row for _, row in indexed_rows]
    for idx, row in enumerate(sorted_rows, start=1):
        row.idx = idx
    doc.rows = sorted_rows
    doc.save(ignore_permissions=True)

    return {
        "ok": True,
        "count": len(sorted_rows),
        "order": [row.name for row in sorted_rows],
    }


def _get_bt_party_fieldnames(meta) -> Tuple[Optional[str], Optional[str]]:
    present = {d.fieldname for d in meta.fields}
    return (
        "party_type" if "party_type" in present else None,
        "party" if "party" in present else None,
    )


def _resolve_row_party(row: Document) -> Optional[Tuple[str, str]]:
    if _doc_field(row, "customer_payments"):
        return None
    match = match_party_for_row(row)
    if match.get("matched") and match.get("party_type") and match.get("party"):
        return (match["party_type"], match["party"])
    return None


def _get_row_bank_transaction_name(row: Document) -> Optional[str]:
    """Return the row link without a snapshot-based existence check.

    Callers which mutate accounting state acquire a ``FOR UPDATE`` lock and
    handle a concurrently removed Bank Transaction explicitly.  A preceding
    ``db.exists`` would be a consistent (possibly stale) read under MariaDB's
    REPEATABLE READ isolation and could hide a just-created transaction.
    """
    return getattr(row, "bank_transaction", None) or getattr(row, "reference", None)


def _set_row_payment_document(row: Document, payment_document_type: str, payment_document: str) -> None:
    row.db_set("payment_document_type", payment_document_type)
    row.db_set("payment_document", payment_document)
    if bank_proposals_enabled(frappe.conf):
        from hausverwaltung.proposals.bank_packages import linked_voucher

        source = "rule" if booking_rule_active.get() else "manual"
        linked_voucher(row, payment_document_type, payment_document, source)


def _row_set(row: Document, fieldname: str, value: Any) -> None:
    if hasattr(row, "db_set"):
        row.db_set(fieldname, value)
    else:
        setattr(row, fieldname, value)


def _doc_field(row: Document, fieldname: str, default=None):
    return row.get(fieldname, default) if hasattr(row, "get") else getattr(row, fieldname, default)


def _resolve_row_party_for_validation(row: Document) -> Optional[Tuple[str, str]]:
    return _resolve_row_party(row)


def _collect_rows_missing_party(doc: Document, row_name: str | None = None) -> List[Dict[str, Any]]:
    missing: List[Dict[str, Any]] = []
    for row in doc.get("rows") or []:
        if row_name and row.name != row_name:
            continue
        if _row_is_skipped(row):
            continue
        party_tuple = _resolve_row_party_for_validation(row)
        if party_tuple:
            continue
        reason = "no_party_mapping"
        if not getattr(row, "iban", None) and not getattr(row, "party", None):
            reason = "missing_iban_and_party"
        elif getattr(row, "party_type", None) and not getattr(row, "party", None):
            reason = "party_type_without_party"
        elif getattr(row, "party", None) and getattr(row, "party_type", None) not in SUPPORTED_PARTY_TYPES:
            reason = "invalid_party_type"
        missing.append(
            {
                "row": getattr(row, "name", None),
                "buchungstag": str(getattr(row, "buchungstag", "") or ""),
                "betrag": getattr(row, "betrag", None),
                "iban": getattr(row, "iban", None),
                "reason": reason,
            }
        )
    return missing


def _throw_if_missing_party_rows(doc: Document, row_name: str | None = None) -> None:
    missing = _collect_rows_missing_party(doc, row_name=row_name)
    if not missing:
        return

    preview_limit = 12
    preview = missing[:preview_limit]
    lines = []
    for item in preview:
        lines.append(
            f"Zeile {item.get('row')} | Datum {item.get('buchungstag') or '-'} | "
            f"Betrag {item.get('betrag') or '-'} | IBAN {item.get('iban') or '-'} | "
            f"Grund {item.get('reason')}"
        )
    if len(missing) > preview_limit:
        lines.append(f"... und {len(missing) - preview_limit} weitere")

    msg = (
        f"Bank Transaktionen erstellt nicht: {len(missing)} Zeilen ohne Party.\n\n"
        + "\n".join(lines)
        + "\n\nBitte Party zuordnen oder Bankkonto mit passender IBAN anlegen und danach erneut starten."
    )
    frappe.throw(msg)


def _build_missing_party_warning_payload(doc: Document, row_name: str | None = None) -> Optional[Dict[str, Any]]:
    missing = _collect_rows_missing_party(doc, row_name=row_name)
    if not missing:
        return None

    preview_limit = 12
    preview = missing[:preview_limit]
    lines = []
    for item in preview:
        lines.append(
            f"Zeile {item.get('row')} | Datum {item.get('buchungstag') or '-'} | "
            f"Betrag {item.get('betrag') or '-'} | IBAN {item.get('iban') or '-'} | "
            f"Grund {item.get('reason')}"
        )
    if len(missing) > preview_limit:
        lines.append(f"... und {len(missing) - preview_limit} weitere")

    return {
        "requires_confirmation": True,
        "missing_count": len(missing),
        "preview_lines": lines,
        "message": (
            f"{len(missing)} Zeilen ohne Party gefunden.\n\n"
            + "\n".join(lines)
            + "\n\nSie können trotzdem fortfahren. In diesem Fall werden Bank Transaktionen ohne Party erstellt."
        ),
    }


def _party_relink_block_reason(row: Document, *, bt=None) -> Optional[str]:
    """Keep a booked identity stable, including reconciliations made outside the import."""
    if _doc_field(row, "customer_payments"):
        return "customer_split"
    if any(_doc_field(row, field) for field in ("payment_entry", "journal_entry", "payment_document")):
        return "row_has_voucher"
    bt_name = _get_row_bank_transaction_name(row)
    if bt is None and bt_name:
        bt = frappe.get_doc("Bank Transaction", bt_name, for_update=True)
    if bt is not None and (
        _doc_field(bt, "payment_entries")
        or flt(_doc_field(bt, "allocated_amount")) > 0
        or str(_doc_field(bt, "status") or "").strip().lower() in {"reconciled", "partially reconciled"}
    ):
        return "bank_transaction_reconciled"
    return None


def _update_bt_party_from_row(row: Document, *, overwrite: bool = True) -> Dict[str, Any]:
    blocked = _party_relink_block_reason(row)
    if blocked:
        return {"updated": False, "reason": blocked}
    bt_name = _get_row_bank_transaction_name(row)
    if not bt_name:
        return {"updated": False, "reason": "no_bank_transaction"}

    meta = frappe.get_meta("Bank Transaction")
    bt_party_type_field, bt_party_field = _get_bt_party_fieldnames(meta)
    if not bt_party_type_field or not bt_party_field:
        return {"updated": False, "reason": "bt_has_no_party_fields"}

    target_party = _resolve_row_party(row)
    if not target_party:
        return {"updated": False, "reason": "no_party_candidate"}
    target_party_type, target_party_name = target_party

    bt = frappe.get_doc("Bank Transaction", bt_name, for_update=True)
    current_party_type = getattr(bt, bt_party_type_field, None)
    current_party_name = getattr(bt, bt_party_field, None)

    if (
        str(current_party_type or "") == str(target_party_type)
        and str(current_party_name or "") == str(target_party_name)
    ):
        return {"updated": False, "reason": "unchanged"}

    if (not overwrite) and (current_party_type or current_party_name):
        return {"updated": False, "reason": "overwrite_disabled"}

    bt.db_set(bt_party_type_field, target_party_type, update_modified=False)
    bt.db_set(bt_party_field, target_party_name, update_modified=False)
    return {
        "updated": True,
        "bank_transaction": bt.name,
        "from_party_type": current_party_type,
        "from_party": current_party_name,
        "to_party_type": target_party_type,
        "to_party": target_party_name,
    }


def _set_bt_party(
    row: Document,
    party_type: Optional[str],
    party: Optional[str],
    *,
    clear: bool = False,
) -> Dict[str, Any]:
    bt_name = _get_row_bank_transaction_name(row)
    if not bt_name:
        return {"updated": False, "reason": "no_bank_transaction"}

    meta = frappe.get_meta("Bank Transaction")
    bt_party_type_field, bt_party_field = _get_bt_party_fieldnames(meta)
    if not bt_party_type_field or not bt_party_field:
        return {"updated": False, "reason": "bt_has_no_party_fields"}

    bt = frappe.get_doc("Bank Transaction", bt_name, for_update=True)
    current_party_type = getattr(bt, bt_party_type_field, None)
    current_party_name = getattr(bt, bt_party_field, None)
    target_party_type = None if clear else party_type
    target_party_name = None if clear else party

    if (
        str(current_party_type or "") == str(target_party_type or "")
        and str(current_party_name or "") == str(target_party_name or "")
    ):
        return {"updated": False, "reason": "unchanged", "bank_transaction": bt.name}

    bt.db_set(bt_party_type_field, target_party_type, update_modified=False)
    bt.db_set(bt_party_field, target_party_name, update_modified=False)
    return {
        "updated": True,
        "bank_transaction": bt.name,
        "from_party_type": current_party_type,
        "from_party": current_party_name,
        "to_party_type": target_party_type,
        "to_party": target_party_name,
    }


def _decode_file(file_url: str, encoding: str = "auto") -> str:
    if not file_url:
        frappe.throw("Bitte zuerst eine CSV-Datei hochladen.")
    file_name = frappe.get_value("File", {"file_url": file_url}, "name")
    if not file_name:
        frappe.throw("Datei nicht gefunden. Bitte speichern Sie das Dokument nach dem Hochladen und versuchen Sie es erneut.")
    file_doc = frappe.get_doc("File", file_name)
    content = file_doc.get_content()
    if isinstance(content, bytes):
        if encoding == "auto":
            for enc in ("utf-8", "latin-1", "cp1252"):
                try:
                    return content.decode(enc)
                except Exception:
                    continue
            return content.decode("utf-8", errors="ignore")
        return content.decode(encoding, errors="ignore")
    return content


def _sniff_delimiter(sample: str, preferred: str | None) -> str:
    if preferred and preferred.strip():
        return preferred
    try:
        dialect = csv.Sniffer().sniff(sample)
        return dialect.delimiter
    except Exception:
        return ";"


def _normalize_header(h: str) -> str:
    return (h or "").strip().strip("\ufeff").replace("\xa0", " ")


def _map_headers(headers: List[str]) -> Dict[str, int]:
    idx = {}
    norm = [_normalize_header(h) for h in headers]
    for key, options in RELEVANT_HEADERS.items():
        for opt in options:
            if opt in norm:
                idx[key] = norm.index(opt)
                break
    return idx


def _parse_decimal(value: str) -> float:
    """Parse a monetary value without confusing decimal and grouping marks.

    Accepted examples are ``1.234,56``, ``1,234.56``, ``1234,56`` and
    ``1234.56``.  Invalid non-empty values raise instead of silently turning
    into zero, because a wrong amount can create a valid but fatal posting.
    """
    if value is None:
        return 0.0
    raw = str(value).strip()
    if not raw:
        return 0.0

    cleaned = raw.upper().replace("EUR", "").replace("€", "")
    cleaned = cleaned.replace("\xa0", "").replace(" ", "").replace("'", "")
    if not re.fullmatch(r"[+-]?[0-9][0-9.,]*", cleaned):
        raise ValueError(f"ungültiger Geldbetrag {raw!r}")

    sign = ""
    if cleaned[0] in "+-":
        sign, cleaned = cleaned[0], cleaned[1:]
    if not cleaned:
        raise ValueError(f"ungültiger Geldbetrag {raw!r}")

    def grouped_integer(text: str, separator: str) -> Optional[str]:
        groups = text.split(separator)
        if (
            len(groups) > 1
            and 1 <= len(groups[0]) <= 3
            and groups[0].isdigit()
            and all(len(group) == 3 and group.isdigit() for group in groups[1:])
        ):
            return "".join(groups)
        return None

    normalized: Optional[str] = None
    if "." in cleaned and "," in cleaned:
        decimal_separator = "." if cleaned.rfind(".") > cleaned.rfind(",") else ","
        grouping_separator = "," if decimal_separator == "." else "."
        integer_part, fractional_part = cleaned.rsplit(decimal_separator, 1)
        grouped = grouped_integer(integer_part, grouping_separator)
        if grouping_separator not in integer_part and integer_part.isdigit():
            grouped = integer_part
        if grouped is not None and fractional_part.isdigit() and 1 <= len(fractional_part) <= 2:
            normalized = f"{grouped}.{fractional_part}"
    elif "." in cleaned or "," in cleaned:
        separator = "." if "." in cleaned else ","
        if cleaned.count(separator) == 1:
            integer_part, fractional_part = cleaned.split(separator, 1)
            if integer_part.isdigit() and fractional_part.isdigit():
                if 1 <= len(fractional_part) <= 2:
                    normalized = f"{integer_part}.{fractional_part}"
                elif len(fractional_part) == 3 and 1 <= len(integer_part) <= 3:
                    normalized = integer_part + fractional_part
        else:
            normalized = grouped_integer(cleaned, separator)
    elif cleaned.isdigit():
        normalized = cleaned

    if normalized is None:
        raise ValueError(f"mehrdeutiger oder ungültiger Geldbetrag {raw!r}")

    try:
        amount = Decimal(sign + normalized).quantize(Decimal("0.01"))
    except InvalidOperation as exc:
        raise ValueError(f"ungültiger Geldbetrag {raw!r}") from exc
    return float(amount)


def _find_existing_bank_transaction(
    *,
    bank_account: str,
    buchungstag,
    betrag: float,
    richtung: Optional[str],
    iban: Optional[str] = None,
    verwendungszweck: Optional[str] = None,
    strict: bool = False,
    transaction_id: Optional[str] = None,
    exclude_names: Optional[set[str]] = None,
) -> Optional[str]:
    """Findet eine bereits existierende Bank Transaction die zu den gegebenen
    CSV-Werten passt. Match-Strategie:

    1. Bank-Konto + Datum + Betrag (Eingang/Ausgang) — Pflicht
    2. Wenn IBAN vorhanden: zusätzlich ``bank_party_iban`` als Filter (sehr stark)
    3. Wenn ein Verwendungszweck vorhanden ist: bei mehreren oder abweichend
       beschriebenen Treffern nur eine Bank Transaction mit gleichem
       Verwendungszweck akzeptieren.

    Eine Bank-ID hat Vorrang. Ohne Bank-ID darf ein vorhandener Beleg innerhalb
    eines Auszugs nur einmal zugeordnet werden (``exclude_names``). Zwei gleiche
    CSV-Zeilen sind zwei Zahlungen, keine doppelte Darstellung derselben Zeile.

    Returns Name der BT oder None.

    ``strict=True`` wird unmittelbar vor dem Erzeugen neuer Bank Transactions
    verwendet. Metadaten-/Datenbankfehler dürfen dort nicht wie "kein Treffer"
    aussehen, weil sonst ein Doppelbeleg entstehen kann.
    """
    if not bank_account or not buchungstag or not betrag:
        return None
    try:
        meta = frappe.get_meta("Bank Transaction")
        fieldnames = {d.fieldname for d in meta.fields}
    except Exception as exc:
        if strict:
            raise frappe.ValidationError(
                "Duplikatprüfung für Bank Transactions fehlgeschlagen "
                "(Metadaten konnten nicht gelesen werden). Es wurde nichts angelegt."
            ) from exc
        return None

    filters: Dict[str, Any] = {"bank_account": bank_account, "docstatus": ["<", 2]}
    bank_id = (transaction_id or "").strip()
    if bank_id and "transaction_id" not in fieldnames:
        frappe.throw("Bank Transaction unterstützt keine Bank-Transaktions-ID. Bitte Schema aktualisieren.")
    if bank_id:
        filters["transaction_id"] = bank_id
    elif exclude_names:
        filters["name"] = ["not in", sorted(exclude_names)]
    date_field = None

    # Datum
    for candidate_date_field in ("date", "posting_date", "transaction_date"):
        if candidate_date_field in fieldnames:
            date_field = candidate_date_field
            filters[date_field] = buchungstag
            break

    # Betrag
    abs_betrag = abs(flt(betrag))
    amount_field = None
    amount_value = None
    if "deposit" in fieldnames and "withdrawal" in fieldnames:
        amount_field = "deposit" if richtung == "Eingang" else "withdrawal"
        amount_value = abs_betrag
        filters[amount_field] = amount_value
    elif "amount" in fieldnames:
        amount_field = "amount"
        amount_value = abs_betrag if richtung == "Eingang" else -abs_betrag
        filters[amount_field] = amount_value

    # IBAN als Verfeinerung (wenn vorhanden) — verhindert False-Positives
    iban_norm = _normalize_iban(iban)
    if iban_norm and "bank_party_iban" in fieldnames:
        filters["bank_party_iban"] = iban_norm
    if bank_id:
        # Bank IDs identify the event, independently of description changes.
        # Check its financial values below instead of silently creating a new
        # event when an existing ID arrives with a conflicting amount/date.
        filters = {"bank_account": bank_account, "docstatus": ["<", 2], "transaction_id": bank_id}

    try:
        fields = ["name"]
        if "description" in fieldnames:
            fields.append("description")
        if bank_id:
            fields.extend(field for field in (date_field, amount_field) if field)
        if strict:
            # A normal ``get_all`` is a consistent read.  If this transaction
            # had to wait for the global Bank-Account lock, MariaDB RR could
            # keep returning the snapshot from before the competing insert.
            # The locking read below sees the latest committed BT and locks all
            # matching rows before this caller is allowed to insert another.
            conditions = [
                "bank_account = %(bank_account)s",
                "docstatus < 2",
            ]
            values: Dict[str, Any] = {"bank_account": bank_account}
            if bank_id:
                conditions.append("transaction_id = %(transaction_id)s")
                values["transaction_id"] = bank_id
            elif exclude_names:
                conditions.append("name NOT IN %(exclude_names)s")
                values["exclude_names"] = tuple(sorted(exclude_names))
            if date_field and not bank_id:
                conditions.append(f"`{date_field}` = %(buchungstag)s")
                values["buchungstag"] = buchungstag
            if amount_field and not bank_id:
                conditions.append(f"`{amount_field}` = %(amount)s")
                values["amount"] = amount_value
            if iban_norm and "bank_party_iban" in fieldnames and not bank_id:
                conditions.append("bank_party_iban = %(iban)s")
                values["iban"] = iban_norm
            existing = frappe.db.sql(
                f"""
                SELECT {", ".join(f"`{field}`" for field in fields)}
                FROM `tabBank Transaction`
                WHERE {" AND ".join(conditions)}
                ORDER BY creation ASC, name ASC
                FOR UPDATE
                """,
                values,
                as_dict=True,
            )
        else:
            existing = frappe.get_all(
                "Bank Transaction",
                filters=filters,
                fields=fields,
                limit_page_length=0,
                order_by="creation asc, name asc",
            )
        if not existing:
            return None
        if bank_id:
            if len(existing) != 1:
                frappe.throw("Die Bank-Transaktions-ID ist mehrfach vergeben. Bitte bestehende Belege prüfen.")
            if (
                not date_field or not amount_field
                or not existing[0].get(date_field)
                or getdate(existing[0].get(date_field)) != getdate(buchungstag)
                or not _amounts_equal(existing[0].get(amount_field), amount_value)
            ):
                frappe.throw("Die Bank-Transaktions-ID existiert mit anderem Datum oder Betrag. Import abgebrochen.")
            return existing[0].get("name")

        purpose = (verwendungszweck or "").strip()
        if purpose and "description" in fieldnames:
            exact = [
                row
                for row in existing
                if (row.get("description") or "").strip() == purpose
            ]
            if exact:
                return exact[0].get("name")

            # Same date/amount/IBAN but different purpose: this is not a
            # duplicate. Example: two monthly rents posted on the same day.
            if len(existing) > 1 or (existing[0].get("description") or "").strip():
                return None

        return existing[0].get("name")
    except frappe.ValidationError:
        raise
    except Exception as exc:
        if strict:
            raise frappe.ValidationError(
                "Duplikatprüfung für Bank Transactions fehlgeschlagen "
                "(bestehende Buchungen konnten nicht gelesen werden). "
                "Es wurde nichts angelegt."
            ) from exc
        return None


def _extract_csv_kontostand_opening(possible: list) -> Optional[float]:
    """Eröffnungssaldo aus der Preamble — Postbank: ``Letzter Kontostand;;;;33.797,61;EUR``.

    "Letzter Kontostand" in Postbank-Sprech bedeutet: *der zuletzt bekannte
    Saldo bevor diese Periode begann* — also der Eröffnungssaldo. Wird nur als
    Fallback verwendet, falls die Footer-Zeile fehlt.
    """
    if not possible:
        return None
    first = _normalize_header(possible[0]).lower()
    if "letzter kontostand" not in first:
        return None
    for cell in possible[1:]:
        raw = str(cell).strip()
        if not raw:
            continue
        try:
            val = _parse_decimal(raw)
        except ValueError:
            continue
        return val
    return None


def _extract_csv_kontostand_closing(raw: list) -> Optional[Tuple[float, Optional[str]]]:
    """Schluss-Saldo aus der Footer-Zeile — Postbank: ``Kontostand;5.5.2026;;;45.235,83;EUR``.

    Erste Spalte ist exakt ``Kontostand`` (ohne Präfix). Eine der nachfolgenden
    Spalten enthält das Stichtags-Datum (dd.mm.yyyy), eine andere den Betrag.
    Liefert ``(betrag, datum_iso)`` oder ``None`` wenn die Zeile nicht passt.
    """
    if not raw:
        return None
    first = _normalize_header(raw[0]).lower()
    # Genauer Match: nur "Kontostand" allein, NICHT "Letzter Kontostand" o.Ä.
    if first != "kontostand":
        return None
    datum_iso: Optional[str] = None
    betrag: Optional[float] = None
    for cell in raw[1:]:
        s = str(cell).strip()
        if not s:
            continue
        # Erst Datum versuchen — sonst parst _parse_decimal "5.5.2026" als 552026.
        if datum_iso is None:
            parsed_date = None
            for fmt in ("%d.%m.%Y", "%d.%m.%y"):
                try:
                    parsed_date = datetime.strptime(s, fmt).date()
                    break
                except Exception:
                    continue
            if parsed_date is not None:
                datum_iso = parsed_date.isoformat()
                continue
        if betrag is None:
            try:
                val = _parse_decimal(s)
            except ValueError:
                continue
            if val is not None:
                betrag = val
    if betrag is None:
        return None
    return betrag, datum_iso


def reextract_saldo_from_csv(doc) -> Dict[str, Any]:
    """Liest Saldo + Datum aus der CSV erneut, ohne Rows anzufassen.

    Nutzbar von Patches, die historische Bankauszug-Imports nachträglich
    korrigieren wollen, die mit dem alten (falschen) Parser angelegt wurden
    und als ``saldo_laut_csv`` den Eröffnungssaldo statt den Schluss-Saldo
    halten.

    Returns ``{closing, opening, datum, applied}``. ``applied=False`` wenn
    keine CSV-Datei verlinkt ist oder die Datei nicht gelesen werden kann.
    """
    if not doc.get("csv_file"):
        return {"applied": False, "reason": "no_csv_file"}
    try:
        text = _decode_file(doc.csv_file, doc.encoding)
    except Exception as exc:
        return {"applied": False, "reason": f"decode_error: {exc}"}
    delimiter = _sniff_delimiter(text[:2048], doc.delimiter)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)

    csv_opening: Optional[float] = None
    csv_closing: Optional[float] = None
    csv_closing_datum: Optional[str] = None
    header_seen = False
    latest_buchungstag: Optional[str] = None

    for raw in reader:
        if not raw or (len(raw) == 1 and not raw[0].strip()):
            continue
        if not header_seen:
            ks = _extract_csv_kontostand_opening(raw)
            if ks is not None:
                csv_opening = ks
                continue
            tmp_map = _map_headers(raw)
            if "buchungstag" in tmp_map and (
                "betrag" in tmp_map or "soll" in tmp_map or "haben" in tmp_map
            ):
                header_seen = True
                header_map = tmp_map
                continue
        else:
            closing = _extract_csv_kontostand_closing(raw)
            if closing is not None:
                csv_closing, csv_closing_datum = closing
                break
            # Buchungstag mitschneiden für Fallback-Datum
            i = header_map.get("buchungstag")
            if i is not None and i < len(raw) and raw[i].strip():
                cell = raw[i].strip()
                for fmt in ("%d.%m.%Y", "%d.%m.%y"):
                    try:
                        d = datetime.strptime(cell, fmt).date().isoformat()
                        if (latest_buchungstag is None) or d > latest_buchungstag:
                            latest_buchungstag = d
                        break
                    except Exception:
                        continue

    saldo_value = csv_closing if csv_closing is not None else csv_opening
    if saldo_value is None:
        return {"applied": False, "reason": "no_kontostand_found"}

    doc.saldo_laut_csv = saldo_value
    if csv_closing_datum:
        doc.saldo_datum = csv_closing_datum
    elif latest_buchungstag and not doc.get("saldo_datum"):
        doc.saldo_datum = latest_buchungstag
    return {
        "applied": True,
        "closing": csv_closing,
        "opening": csv_opening,
        "datum": csv_closing_datum,
    }


def _auto_create_transactions_for_ready_rows(docname: str) -> Dict[str, Any]:
    """Nach dem Parsen automatisch verarbeitbare Zeilen anlegen/buchen.

    Scope bewusst eng: nur Zeilen mit bereits eindeutig gesetzter Party und
    ohne bestehende Bank Transaction. Der bestehende Create-Pfad entscheidet
    danach, ob eine Rechnung/Kreditrate/ein Abschlag eindeutig auto-matcht.
    """
    doc = frappe.get_doc("Bankauszug Import", docname)
    row_names = [
        row.name
        for row in (doc.get("rows") or [])
        if not row.get("error")
        and not _row_is_skipped(row)
        and not row.get("bank_transaction")
        and row.get("party_type") in SUPPORTED_PARTY_TYPES
        and row.get("party")
    ]

    summary: Dict[str, Any] = {
        "attempted": 0,
        "created": [],
        "errors": [],
        "created_without_party": 0,
        "skipped_before_cutoff": 0,
        "auto_matched": [],
        "auto_abschlag_matched": [],
        "auto_kredit_matched": [],
        "auto_match_failed": [],
    }

    for row_name in row_names:
        summary["attempted"] += 1
        try:
            result = create_bank_transactions(
                docname=docname,
                row_name=row_name,
                allow_missing_party=0,
            )
        except Exception as exc:
            summary["errors"].append({"row": row_name, "error": str(exc)})
            continue

        for key in ("created", "auto_matched", "auto_abschlag_matched", "auto_kredit_matched", "auto_match_failed", "errors"):
            summary[key].extend(result.get(key) or [])
        summary["created_without_party"] += int(result.get("created_without_party") or 0)
        summary["skipped_before_cutoff"] += int(result.get("skipped_before_cutoff") or 0)

    return summary


def _auto_create_transaction_for_ready_row(docname: str, row_name: str) -> Dict[str, Any]:
    doc = frappe.get_doc("Bankauszug Import", docname)
    row = _get_row_by_name(doc, row_name)
    if (
        row.get("error")
        or _row_is_skipped(row)
        or row.get("bank_transaction")
        or row.get("party_type") not in SUPPORTED_PARTY_TYPES
        or not row.get("party")
    ):
        return {"attempted": 0, "created": [], "errors": []}

    try:
        result = create_bank_transactions(
            docname=docname,
            row_name=row_name,
            allow_missing_party=0,
        )
    except Exception as exc:
        return {"attempted": 1, "created": [], "errors": [{"row": row_name, "error": str(exc)}]}
    result["attempted"] = 1
    return result


def _processed_rows_blocking_reparse(doc: Document) -> List[str]:
    """Return rows whose accounting/processing state must not be overwritten."""
    blocking = []
    for row in doc.get("rows") or []:
        has_voucher = any(
            _doc_field(row, fieldname)
            for fieldname in (
                "payment_entry",
                "journal_entry",
                "payment_document",
            )
        )
        has_bank_transaction = bool(
            _doc_field(row, "bank_transaction")
            or _doc_field(row, "reference")
            or cint(_doc_field(row, "bank_transaction_created_here"))
        )
        has_processing_status = bool(
            str(_doc_field(row, "row_status", "") or "").strip()
        )
        if has_voucher or has_bank_transaction or has_processing_status:
            blocking.append(_doc_field(row, "name") or f"Zeile {len(blocking) + 1}")
    return blocking


@frappe.whitelist()
def parse_csv(docname: str) -> Dict[str, Any]:
    if not frappe.has_permission("Bankauszug Import", "write", doc=docname):
        frappe.throw("Keine Berechtigung zum Bearbeiten dieses Bankauszug Imports.")
    _lock_bank_booking_scope(docname)
    doc = frappe.get_doc("Bankauszug Import", docname, for_update=True)
    blocking_rows = _processed_rows_blocking_reparse(doc)
    if blocking_rows:
        preview = ", ".join(blocking_rows[:5])
        suffix = " …" if len(blocking_rows) > 5 else ""
        frappe.throw(
            "CSV kann nicht neu eingelesen werden, weil bereits verarbeitete "
            f"Importzeilen existieren ({preview}{suffix}). Bitte einen neuen "
            "Bankauszug-Import anlegen oder die Zeilen zuerst sicher zurücksetzen."
        )
    text = _decode_file(doc.csv_file, doc.encoding)
    sample = text[:2048]
    delimiter = _sniff_delimiter(sample, doc.delimiter)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)

    # Find the actual header row: skip bank preamble until a row contains required headers.
    # In der Preamble steht oft ein "Letzter Kontostand" — das ist Postbank-Sprech
    # für den Eröffnungssaldo, nicht den Schluss-Saldo. Wir merken ihn nur als
    # Fallback; den echten Schluss-Saldo holen wir aus der Footer-Zeile.
    header_map = {}
    headers = None
    csv_opening: Optional[float] = None
    for possible in reader:
        # skip empty or 1-col lines like "Umsätze" or date range
        if not possible or (len(possible) == 1 and not possible[0].strip()):
            continue
        ks = _extract_csv_kontostand_opening(possible)
        if ks is not None:
            csv_opening = ks
            continue
        # Normalize and try mapping
        tmp_map = _map_headers(possible)
        if "buchungstag" in tmp_map and (
            "betrag" in tmp_map or "soll" in tmp_map or "haben" in tmp_map
        ):
            header_map = tmp_map
            headers = possible
            break
    if not headers:
        frappe.throw("CSV muss mindestens eine Betrags-Spalte (Betrag/Soll/Haben) enthalten.")
    csv_closing: Optional[float] = None
    csv_closing_datum: Optional[str] = None

    # Validate other required fields (IBAN is optional in some lines, don't hard-fail here)
    rows = []
    claimed_bank_transactions: set[str] = set()
    for raw in reader:
        if not any(raw):
            continue
        # Footer-Zeile "Kontostand;<datum>;;;<betrag>;EUR" = Schluss-Saldo. Wert
        # mitnehmen, dann Daten-Loop beenden.
        closing = _extract_csv_kontostand_closing(raw)
        if closing is not None:
            csv_closing, csv_closing_datum = closing
            break
        def getcol(key, default=""):
            i = header_map.get(key)
            return raw[i].strip() if i is not None and i < len(raw) else default

        buchungstag = getcol("buchungstag")
        betrag_txt = getcol("betrag")
        soll_txt = getcol("soll")
        haben_txt = getcol("haben")
        iban = getcol("iban")
        auftraggeber = getcol("auftraggeber")
        verwendungszweck = getcol("verwendungszweck")
        waehrung = getcol("waehrung", "EUR") or "EUR"
        transaction_id = getcol("transaction_id")

        party_type = None
        party = None
        party_rule = None

        # parse amount and direction
        betrag = None
        richtung = None
        error = None
        try:
            if betrag_txt:
                amt = _parse_decimal(betrag_txt)
                if amt < 0:
                    betrag = abs(amt)
                    richtung = "Ausgang"
                else:
                    betrag = amt
                    richtung = "Eingang"
            else:
                s = _parse_decimal(soll_txt)
                h = _parse_decimal(haben_txt)
                if s and not h:
                    betrag = abs(s)
                    richtung = "Ausgang"
                elif h and not s:
                    betrag = abs(h)
                    richtung = "Eingang"
        except ValueError as exc:
            error = f"Ungültiger Betrag: {exc}"

        party_match = match_party_for_row(
            frappe._dict(
                {
                    "iban": iban,
                    "party_type": party_type,
                    "party": party,
                    "auftraggeber": auftraggeber,
                    "verwendungszweck": verwendungszweck,
                    "betrag": betrag,
                    "richtung": richtung,
                }
            )
        )
        if party_match.get("matched"):
            party_type = party_match.get("party_type")
            party = party_match.get("party")
            party_rule = party_match.get("rule")

        # Datum parsen. Wichtig: deutsches Format dd.mm.yyyy (mit oder ohne
        # führende Nullen) ZUERST versuchen — getdate() bzw. dateutil parsen
        # ohne dayfirst-Hint und würden "4.12.2025" als 12. April lesen.
        parsed_date = None
        if buchungstag:
            s = buchungstag.strip()
            for fmt in ("%d.%m.%Y", "%d.%m.%y"):
                try:
                    parsed_date = datetime.strptime(s, fmt).date()
                    break
                except Exception:
                    continue
            if not parsed_date:
                # Fallback für ISO (yyyy-mm-dd) o.ä.
                try:
                    parsed_date = getdate(s)
                except Exception:
                    parsed_date = None
        if not parsed_date:
            error = error or "Ungültiges Datum"
        if not betrag or betrag == 0:
            error = error or "Betrag fehlt"
    # IBAN ist hilfreich, aber nicht immer vorhanden (z.B. Bargeld). Kein Hard-Error.

        # Bereits importierte BT erkennen — direkt beim Parsen, damit der User
        # in der Vorschau sofort sieht welche Zeilen schon im System sind.
        existing_bt = None
        existing_status = None
        if doc.bank_account and parsed_date and betrag and not error:
            existing_bt = _find_existing_bank_transaction(
                bank_account=doc.bank_account,
                buchungstag=parsed_date,
                betrag=betrag,
                richtung=richtung,
                iban=iban,
                verwendungszweck=verwendungszweck,
                transaction_id=transaction_id,
                exclude_names=claimed_bank_transactions,
                strict=True,
            )
            if existing_bt:
                claimed_bank_transactions.add(existing_bt)
                existing_status = "schon vorhanden"
                if not (party_type and party):
                    existing_party = frappe.db.get_value(
                        "Bank Transaction",
                        existing_bt,
                        ["party_type", "party"],
                        as_dict=True,
                    )
                    if (
                        existing_party
                        and existing_party.get("party_type") in SUPPORTED_PARTY_TYPES
                        and existing_party.get("party")
                    ):
                        party_type = existing_party.get("party_type")
                        party = existing_party.get("party")

        rows.append({
            "doctype": "Bankauszug Import Row",
            "buchungstag": parsed_date,
            "betrag": betrag,
            "richtung": richtung,
            "iban": iban,
            "party_type": party_type,
            "party": party,
            "party_rule": party_rule,
            "auftraggeber": auftraggeber,
            "verwendungszweck": verwendungszweck,
            "currency": waehrung,
            "transaction_id": transaction_id,
            "error": error,
            "bank_transaction": existing_bt,
            "bank_transaction_created_here": 0,
            "reference": existing_bt,
            "row_status": existing_status,
        })

    from hausverwaltung.proposals import bank_dispatch

    dispatch_digest = None
    import_rows = rows
    if bank_dispatch.enabled() and rows:
        import_rows, dispatch_digest = bank_dispatch.prepare_rows(doc, rows)
    doc.set("rows", import_rows)

    # Saldo-Felder aus CSV. Reihenfolge:
    #   1. Footer "Kontostand;<datum>;;;<betrag>" = echter Schluss-Saldo (bevorzugt).
    #   2. Preamble "Letzter Kontostand" = Eröffnungssaldo, nur als Fallback wenn
    #      Footer fehlt — besser als nichts, ist aber semantisch der Anfangswert
    #      und wird zu einer Differenz gegen den ERP-Saldo führen.
    saldo_value = csv_closing if csv_closing is not None else csv_opening
    if saldo_value is not None:
        doc.saldo_laut_csv = saldo_value
    if csv_closing_datum:
        doc.saldo_datum = csv_closing_datum
    else:
        parsed_dates = [r.get("buchungstag") for r in rows if r.get("buchungstag")]
        if parsed_dates:
            doc.saldo_datum = max(parsed_dates)

    doc.save()
    auto_create = _auto_create_transactions_for_ready_rows(doc.name)
    _recompute_doc_status(doc.name)
    bank_dispatch.record(doc, dispatch_digest)
    return {
        "rows": rows,
        "count": len(rows),
        "saldo_laut_csv": saldo_value,
        "auto_create": auto_create,
    }


@frappe.whitelist()
def create_party_and_bank_for_row(
    docname: str,
    row_name: str,
    party_type: str,
    party_name: Optional[str] = None,
) -> Dict[str, Any]:
    if not frappe.has_permission("Bankauszug Import", "write", doc=docname):
        frappe.throw("Keine Berechtigung zum Bearbeiten dieses Bankauszug Imports.")
    _lock_bank_booking_scope(docname)
    doc = frappe.get_doc("Bankauszug Import", docname, for_update=True)
    if party_type not in ("Customer", "Supplier"):
        frappe.throw("Party Typ muss Mieter oder Supplier sein.")

    row = _get_row_by_name(doc, row_name)
    if _party_relink_block_reason(row):
        frappe.throw("Die Partei einer gebuchten oder abgestimmten Zeile kann nicht neu verknüpft werden. Bitte zuerst die Buchung sicher zurücksetzen.")
    name_input = (party_name or row.auftraggeber or row.verwendungszweck or "").strip()
    if not name_input:
        frappe.throw("Kein Name vorhanden. Bitte Name im Dialog eingeben.")

    party, party_created = _create_party_if_missing(party_type, name_input)
    bank_account, bank_created = _get_or_create_party_bank_account(
        party_type=party_type,
        party=party,
        iban=row.iban,
    )
    mietvertrag_links = {}
    if party_type == "Customer" and bank_account:
        mietvertrag_links = _link_customer_bank_account_to_mietvertraege(party, bank_account)

    row.party_type = party_type
    row.party = party
    if getattr(row, "error", None):
        row.error = None
    doc.save(ignore_permissions=True)
    auto_create = _auto_create_transaction_for_ready_row(doc.name, row.name)
    _recompute_doc_status(doc.name)

    return {
        "party_type": party_type,
        "party": party,
        "party_created": party_created,
        "bank_account": bank_account,
        "bank_account_created": bank_created,
        "mietvertrag_links": mietvertrag_links,
        "auto_create": auto_create,
    }


@frappe.whitelist()
def relink_parties_for_all_rows(docname: str, overwrite: int = 1) -> Dict[str, Any]:
    if not frappe.has_permission("Bankauszug Import", "write", doc=docname):
        frappe.throw("Keine Berechtigung zum Bearbeiten dieses Bankauszug Imports.")
    _lock_bank_booking_scope(docname)
    doc = frappe.get_doc("Bankauszug Import", docname, for_update=True)

    processed = 0
    updated = 0
    row_updated = 0
    unchanged = 0
    skipped = 0
    skipped_rows = []
    errors = []
    changes = []
    row_updates = False

    for row in doc.get("rows") or []:
        processed += 1
        try:
            blocked = _party_relink_block_reason(row)
            if blocked:
                skipped += 1
                skipped_rows.append({"row": row.name, "reason": blocked})
                continue
            # Keep row view in sync with the mapping candidate.
            row_target = _resolve_row_party(row)
            if row_target and (row.party_type != row_target[0] or row.party != row_target[1]):
                row.party_type = row_target[0]
                row.party = row_target[1]
                row_updates = True
                row_updated += 1

            upd = _update_bt_party_from_row(row, overwrite=bool(int(overwrite or 0)))
            if upd.get("updated"):
                updated += 1
                changes.append(
                    {
                        "row": row.name,
                        "bank_transaction": upd.get("bank_transaction"),
                        "from_party_type": upd.get("from_party_type"),
                        "from_party": upd.get("from_party"),
                        "to_party_type": upd.get("to_party_type"),
                        "to_party": upd.get("to_party"),
                    }
                )
                continue

            reason = upd.get("reason")
            if reason == "unchanged" or reason == "overwrite_disabled":
                unchanged += 1
            else:
                skipped += 1
                skipped_rows.append({"row": row.name, "reason": reason or "skipped"})
        except Exception:
            errors.append({"row": row.name, "error": frappe.get_traceback()})

    if row_updates:
        doc.save(ignore_permissions=True)

    _recompute_doc_status(docname)

    return {
        "processed": processed,
        "updated": updated,
        "row_updated": row_updated,
        "unchanged": unchanged,
        "skipped": skipped,
        "skipped_rows": skipped_rows,
        "errors": errors,
        "changes": changes,
    }


@frappe.whitelist()
def apply_party_to_row_and_relink(
    docname: str,
    row_name: str,
    party_type: Optional[str] = None,
    party: Optional[str] = None,
    iban: Optional[str] = None,
    only_row: int = 0,
) -> Dict[str, Any]:
    if not frappe.has_permission("Bankauszug Import", "write", doc=docname):
        frappe.throw("Keine Berechtigung zum Bearbeiten dieses Bankauszug Imports.")
    _lock_bank_booking_scope(docname)
    doc = frappe.get_doc("Bankauszug Import", docname, for_update=True)

    row = _get_row_by_name(doc, row_name)
    changed_row = False
    if _party_relink_block_reason(row):
        frappe.throw("Die Partei einer gebuchten oder abgestimmten Zeile kann nicht neu verknüpft werden. Bitte zuerst die Buchung sicher zurücksetzen.")

    if cint(only_row):
        transaction = _get_row_bank_transaction_name(row)
        if _row_is_skipped(row) or (transaction and frappe.get_all(
            "Bankauszug Import Row",
            filters={"name": ["!=", row.name]},
            or_filters={"bank_transaction": transaction, "reference": transaction},
            pluck="name",
            limit_page_length=1,
        )):
            frappe.throw("Diese Banktransaktion ist bereits mit einer anderen Importzeile verknüpft.")
        if party_type not in SUPPORTED_PARTY_TYPES or not party:
            frappe.throw("Eine eindeutige Partei ist für die Zeilenzuordnung erforderlich.")
        _row_set(row, "party_type", party_type)
        _row_set(row, "party", party)
        update = _set_bt_party(row, party_type, party)
        _recompute_doc_status(docname)
        return {"row": row.name, "row_party_type": party_type, "row_party": party, "relink": update}

    # When called from Customer/Supplier auto-link with an IBAN, ensure a
    # Bank Account record exists for the party so the IBAN→party lookup works
    # for subsequent rows / future imports without manual setup.
    bank_account_info: Dict[str, Any] = {}
    iban_for_link = (iban or row.iban or "").strip()
    if party_type in SUPPORTED_PARTY_TYPES and party and iban_for_link:
        try:
            ba_name, ba_created = _get_or_create_party_bank_account(
                party_type=party_type, party=party, iban=iban_for_link
            )
            bank_account_info = {"bank_account": ba_name, "created": ba_created}
            if party_type == "Customer" and ba_name:
                bank_account_info["mietvertrag_links"] = _link_customer_bank_account_to_mietvertraege(
                    party, ba_name
                )
        except Exception as exc:
            bank_account_info = {"error": str(exc)}

    if party_type in SUPPORTED_PARTY_TYPES and party:
        if row.party_type != party_type or row.party != party:
            row.party_type = party_type
            row.party = party
            changed_row = True

    # Also refresh row party from IBAN mapping if available.
    row_target = _resolve_row_party(row)
    if row_target and (row.party_type != row_target[0] or row.party != row_target[1]):
        row.party_type = row_target[0]
        row.party = row_target[1]
        changed_row = True

    if changed_row:
        doc.save(ignore_permissions=True)

    upd = _update_bt_party_from_row(row, overwrite=True)

    # Now propagate the (possibly newly created) party/bank-account match to all
    # other rows in the document — every row whose IBAN now resolves to a party
    # via Bank Account gets its party_type/party + Bank Transaction party updated.
    # Non-destructive: existing matches are kept; only previously-unmatched rows
    # are touched. Skipped on errors so the primary row update isn't blocked.
    relink_all_count = 0
    relink_bt_count = 0
    try:
        any_change = False
        for other in doc.get("rows") or []:
            if other.name == row.name:
                continue
            if _party_relink_block_reason(other):
                continue
            target = _resolve_row_party(other)
            if target and (other.party_type != target[0] or other.party != target[1]):
                other.party_type = target[0]
                other.party = target[1]
                any_change = True
                relink_all_count += 1
            try:
                bt_upd = _update_bt_party_from_row(other, overwrite=True)
                if bt_upd.get("updated"):
                    relink_bt_count += 1
            except Exception:
                pass
        if any_change:
            doc.save(ignore_permissions=True)
    except Exception:
        pass

    auto_create = _auto_create_transaction_for_ready_row(docname, row.name)
    _recompute_doc_status(docname)

    return {
        "row": row.name,
        "row_party_type": row.party_type,
        "row_party": row.party,
        "relink": upd,
        "bank_account": bank_account_info,
        "relink_all_count": relink_all_count,
        "relink_bt_count": relink_bt_count,
        "auto_create": auto_create,
    }


def _linked_voucher_for_row(row: Document) -> Tuple[Optional[str], Optional[str]]:
    voucher_type = _doc_field(row, "payment_document_type")
    voucher_name = _doc_field(row, "payment_document")
    if voucher_type in ("Payment Entry", "Journal Entry") and voucher_name:
        return voucher_type, voucher_name
    if _doc_field(row, "payment_entry"):
        return "Payment Entry", _doc_field(row, "payment_entry")
    if _doc_field(row, "journal_entry"):
        return "Journal Entry", _doc_field(row, "journal_entry")
    from .customer_payment_split import split_vouchers

    entries = split_vouchers(row)
    if entries:
        return entries[0]
    return None, None


def _linked_vouchers_for_row(row):
    from .customer_payment_split import split_vouchers

    entries = split_vouchers(row)
    if entries:
        return entries
    doctype, name = _linked_voucher_for_row(row)
    return [(doctype, name)] if doctype and name else []


def _get_doc_for_update_if_exists(doctype: str, name: str | None) -> Document | None:
    if not name:
        return None
    try:
        return frappe.get_doc(doctype, name, for_update=True)
    except frappe.DoesNotExistError:
        return None


def _cancel_voucher_for_row(voucher_type: str, voucher_name: str) -> Dict[str, Any]:
    voucher = _get_doc_for_update_if_exists(voucher_type, voucher_name)
    if voucher is None:
        return {"voucher_type": voucher_type, "voucher": voucher_name, "status": "missing"}

    docstatus = getattr(voucher, "docstatus", None)
    try:
        docstatus_int = int(docstatus)
    except Exception:
        docstatus_int = docstatus

    if docstatus_int == 2:
        return {"voucher_type": voucher_type, "voucher": voucher_name, "status": "already_cancelled"}

    if docstatus_int == 1:
        voucher.flags.ignore_permissions = True
        voucher.cancel()
        return {"voucher_type": voucher_type, "voucher": voucher_name, "status": "cancelled"}

    return {"voucher_type": voucher_type, "voucher": voucher_name, "status": "not_submitted"}


def _clear_row_booking_links(row: Document, message: str) -> None:
    for fieldname in (
        "customer_payments",
        "payment_entry",
        "journal_entry",
        "payment_document_type",
        "payment_document",
    ):
        _row_set(row, fieldname, None)
    if not _doc_field(row, "error"):
        _row_set(row, "row_status", None)
    _row_set(row, "auto_match_message", message)


def _other_import_row_references_bank_transaction(
    row_name: str,
    bt_name: str,
    *,
    for_update: bool = False,
) -> bool:
    """Return whether another import row still points at the same BT."""
    lock_clause = "FOR UPDATE" if for_update else ""
    return bool(
        frappe.db.sql(
            f"""
            SELECT name
            FROM `tabBankauszug Import Row`
            WHERE name != %(row_name)s
              AND (bank_transaction = %(bt_name)s OR reference = %(bt_name)s)
            ORDER BY parent, name
            {lock_clause}
            """,
            {"row_name": row_name, "bt_name": bt_name},
        )
    )


def _other_import_row_references_voucher(
    voucher_type: str,
    voucher_name: str,
    *,
    exclude_row_name: str | None = None,
    exclude_import_name: str | None = None,
    for_update: bool = False,
) -> bool:
    """Return whether a voucher is still owned/referenced by another import row."""
    exclusions = []
    params = {
        "voucher_type": voucher_type,
        "voucher_name": voucher_name,
    }
    if exclude_row_name:
        exclusions.append("name != %(exclude_row_name)s")
        params["exclude_row_name"] = exclude_row_name
    if exclude_import_name:
        exclusions.append("parent != %(exclude_import_name)s")
        params["exclude_import_name"] = exclude_import_name
    exclusion_sql = "".join(f" AND {condition}" for condition in exclusions)
    lock_clause = "FOR UPDATE" if for_update else ""

    return bool(
        frappe.db.sql(
            f"""
            SELECT name
            FROM `tabBankauszug Import Row`
            WHERE (
                (%(voucher_type)s = 'Payment Entry' AND payment_entry = %(voucher_name)s)
                OR (%(voucher_type)s = 'Payment Entry' AND JSON_CONTAINS(
                    COALESCE(customer_payments, '[]'), JSON_OBJECT('payment_entry', %(voucher_name)s)
                ))
                OR (%(voucher_type)s = 'Journal Entry' AND journal_entry = %(voucher_name)s)
                OR (%(voucher_type)s = 'Journal Entry' AND JSON_CONTAINS(
                    COALESCE(customer_payments, '[]'), JSON_OBJECT('journal_entry', %(voucher_name)s)
                ))
                OR (
                    payment_document_type = %(voucher_type)s
                    AND payment_document = %(voucher_name)s
                )
            )
            {exclusion_sql}
            ORDER BY parent, name
            {lock_clause}
            """,
            params,
        )
    )


def _reset_import_owned_bank_transaction(row: Document) -> Dict[str, Any]:
    bt_name = _get_row_bank_transaction_name(row)
    if not bt_name:
        return {"reset": False, "reason": "no_bank_transaction"}
    if not cint(_doc_field(row, "bank_transaction_created_here")):
        return {"reset": False, "bank_transaction": bt_name, "reason": "not_import_owned"}
    bt = _get_doc_for_update_if_exists("Bank Transaction", bt_name)
    if _other_import_row_references_bank_transaction(
        row.name,
        bt_name,
        for_update=True,
    ):
        return {
            "reset": False,
            "bank_transaction": bt_name,
            "reason": "referenced_by_other_import_row",
        }

    if bt is None:
        _row_set(row, "bank_transaction_created_here", 0)
        return {"reset": True, "bank_transaction": bt_name, "status": "missing"}

    docstatus = getattr(bt, "docstatus", None)
    payment_entries = (
        bt.get("payment_entries")
        if hasattr(bt, "get")
        else getattr(bt, "payment_entries", None)
    )
    if payment_entries:
        return {
            "reset": False,
            "bank_transaction": bt_name,
            "reason": "has_payment_entries",
        }
    try:
        docstatus_int = int(docstatus)
    except Exception:
        docstatus_int = docstatus

    if docstatus_int == 2:
        _row_set(row, "bank_transaction_created_here", 0)
        return {"reset": True, "bank_transaction": bt_name, "status": "already_cancelled"}
    if docstatus_int == 1:
        if not getattr(bt, "flags", None):
            bt.flags = frappe._dict()
        bt.flags.ignore_permissions = True
        bt.cancel()
        _row_set(row, "bank_transaction_created_here", 0)
        return {"reset": True, "bank_transaction": bt_name, "status": "cancelled"}

    bt.delete(ignore_permissions=True)
    _row_set(row, "bank_transaction_created_here", 0)
    return {"reset": True, "bank_transaction": bt_name, "status": "deleted_draft"}


@frappe.whitelist()
def reset_row_booking(docname: str, row_name: str) -> Dict[str, Any]:
    if not frappe.has_permission("Bankauszug Import", "write", doc=docname):
        frappe.throw("Keine Berechtigung zum Bearbeiten dieses Bankauszug Imports.")

    # Use exactly the same global lock root/order as every booking path:
    # company bank accounts -> import -> row -> BT -> voucher -> other refs.
    # Consequently a reset can neither miss a concurrently attached voucher
    # nor cancel one while another import is starting to reference it.
    _lock_bank_booking_scope(docname, row_name=row_name)
    doc = frappe.get_doc("Bankauszug Import", docname, for_update=True)
    row = _get_row_by_name(doc, row_name)
    bt_name = _get_row_bank_transaction_name(row)
    if bt_name:
        _lock_bank_transaction(bt_name)

    if row.get("customer_payments"):
        from .customer_payment_split import reset_customer_split

        return reset_customer_split(docname, row)

    voucher_type, voucher_name = _linked_voucher_for_row(row)
    if not voucher_type or not voucher_name:
        return {"ok": True, "reset": False, "reason": "no_voucher"}

    # Lock before checking other rows.  The reference query itself is also a
    # current locking read; a plain SELECT here can remain on an older RR
    # snapshot after waiting for the voucher creator.
    _get_doc_for_update_if_exists(voucher_type, voucher_name)
    if _other_import_row_references_voucher(
        voucher_type,
        voucher_name,
        exclude_row_name=row.name,
        for_update=True,
    ):
        frappe.throw(
            f"{voucher_type} {voucher_name} wird auch von einer anderen "
            "Bankimport-Zeile verwendet. Die Buchung wird zum Schutz des anderen "
            "Imports nicht storniert; bitte die gemeinsame Zuordnung zuerst "
            "manuell auflösen."
        )

    from hausverwaltung.hausverwaltung.utils.bank_transaction_links import (
        remove_bank_transaction_payment_links,
    )

    cancel_result = _cancel_voucher_for_row(voucher_type, voucher_name)
    delinked_bank_transactions = remove_bank_transaction_payment_links(voucher_type, voucher_name)
    _clear_row_booking_links(
        row,
        f"Zurückgesetzt: {voucher_type} {voucher_name} wurde storniert.",
    )

    _recompute_doc_status(docname)
    _refresh_and_persist_saldo(docname)
    return {
        "ok": True,
        "reset": True,
        "voucher_type": voucher_type,
        "voucher": voucher_name,
        "cancel": cancel_result,
        "delinked_bank_transactions": delinked_bank_transactions,
    }


@frappe.whitelist()
def reset_row_processing(docname: str, row_name: str) -> Dict[str, Any]:
    """Setzt eine Import-Zeile auf den Anfang zurück.

    Storniert zuerst einen verknüpften Payment/Journal-Beleg, nimmt danach nur
    import-eigene Bank Transactions zurück und leert die Zeilen-Zuordnung.
    Bereits vorhandene Bank Transactions (``schon vorhanden`` / vor Startdatum)
    bleiben erhalten.
    """
    if not frappe.has_permission("Bankauszug Import", "write", doc=docname):
        frappe.throw("Keine Berechtigung zum Bearbeiten dieses Bankauszug Imports.")

    _lock_bank_booking_scope(docname, row_name=row_name)
    doc = frappe.get_doc("Bankauszug Import", docname, for_update=True)
    row = _get_row_by_name(doc, row_name)
    original_bank_transaction = _get_row_bank_transaction_name(row)
    booking_reset = reset_row_booking(docname, row_name)
    if booking_reset.get("reset"):
        # Keep using a current locking read after the nested reset.  A regular
        # reload can return this transaction's older REPEATABLE-READ snapshot.
        doc = frappe.get_doc("Bankauszug Import", docname, for_update=True)
        row = _get_row_by_name(doc, row_name)

    bank_transaction_reset = _reset_import_owned_bank_transaction(row)
    if (
        not bank_transaction_reset.get("reset")
        and bank_transaction_reset.get("reason") == "has_payment_entries"
    ):
        frappe.throw(
            f"Bank Transaction {original_bank_transaction} enthält noch aktive "
            "Zahlungszuordnungen. Die Zeile wurde nicht zurückgesetzt; bitte die "
            "Zuordnungen zuerst prüfen und sicher stornieren."
        )

    for fieldname in ("party_type", "party"):
        _row_set(row, fieldname, None)
    if original_bank_transaction:
        for fieldname in ("bank_transaction", "reference", "bank_transaction_created_here"):
            _row_set(row, fieldname, None)
    if not _doc_field(row, "error"):
        _row_set(row, "row_status", None)
    _row_set(row, "auto_match_message", "Zeile vollständig zurückgesetzt.")

    if hasattr(doc, "save"):
        doc.save(ignore_permissions=True)
    _recompute_doc_status(docname)
    _refresh_and_persist_saldo(docname)
    return {
        "ok": True,
        "row": row.name,
        "booking": booking_reset,
        "bank_transaction": bank_transaction_reset,
        "cleared_party": True,
        "cleared_bank_transaction": bool(original_bank_transaction),
    }


def unlink_party_bank_account_for_row(
    row: Document,
    party_type: Optional[str],
    party: Optional[str],
) -> Dict[str, Any]:
    iban_norm = _normalize_iban(_doc_field(row, "iban"))
    if not iban_norm or not party_type or not party:
        return {"updated": 0, "bank_accounts": []}

    accounts = frappe.get_all(
        "Bank Account",
        filters={
            "iban": ("in", [iban_norm, _doc_field(row, "iban")]),
            "party_type": party_type,
            "party": party,
        },
        fields=["name", "is_company_account"],
        limit=50,
    )
    updated = []
    for account in accounts:
        if account.get("is_company_account"):
            continue
        try:
            bank_doc = frappe.get_doc("Bank Account", account.get("name"))
            bank_doc.party_type = None
            bank_doc.party = None
            if hasattr(bank_doc, "is_company_account"):
                bank_doc.is_company_account = 0
            bank_doc.save(ignore_permissions=True)
            updated.append(bank_doc.name)
        except Exception:
            frappe.log_error(
                frappe.get_traceback(),
                f"Bankauszug Import: Bankkonto-Party-Link entfernen fehlgeschlagen ({account.get('name')})",
            )
    return {"updated": len(updated), "bank_accounts": updated}


def _row_is_unbooked(row: Document) -> bool:
    voucher_type, voucher_name = _linked_voucher_for_row(row)
    return not voucher_type and not voucher_name


@frappe.whitelist()
def change_row_party(
    docname: str,
    row_name: str,
    party_type: Optional[str] = None,
    party: Optional[str] = None,
    clear_party: int = 0,
    update_iban_mapping: int = 0,
    propagate_same_iban: int = 0,
    create_if_missing: int = 0,
) -> Dict[str, Any]:
    if not frappe.has_permission("Bankauszug Import", "write", doc=docname):
        frappe.throw("Keine Berechtigung zum Bearbeiten dieses Bankauszug Imports.")

    clear = bool(int(clear_party or 0))

    if not clear:
        if party_type not in SUPPORTED_PARTY_TYPES or not party:
            frappe.throw("Bitte eine gültige Partei auswählen.")
        if not frappe.db.exists(party_type, party):
            if bool(int(create_if_missing or 0)) and party_type in ("Customer", "Supplier"):
                party, party_created = _create_party_if_missing(party_type, party)
            else:
                frappe.throw(f"{party_type} {party} wurde nicht gefunden.")
        else:
            party_created = False
    else:
        party_created = False

    # Propagation can mutate multiple rows/BTs.  Lock all rows in that case;
    # otherwise keep the narrower target-row lock.  All BTs are then locked in
    # name order before a possible voucher cancellation.
    propagate = bool(int(propagate_same_iban or 0))
    _lock_bank_booking_scope(docname, row_name=None if propagate else row_name)
    doc = frappe.get_doc("Bankauszug Import", docname, for_update=True)
    row = _get_row_by_name(doc, row_name)
    old_party_type = _doc_field(row, "party_type")
    old_party = _doc_field(row, "party")
    target_iban = _normalize_iban(_doc_field(row, "iban"))
    rows_with_mutable_bt = [row]
    if propagate and target_iban:
        rows_with_mutable_bt.extend(
            other
            for other in (doc.get("rows") or [])
            if other.name != row.name
            and _normalize_iban(_doc_field(other, "iban")) == target_iban
            and _row_is_unbooked(other)
        )
    for bt_name in sorted({
        _get_row_bank_transaction_name(candidate)
        for candidate in rows_with_mutable_bt
        if _get_row_bank_transaction_name(candidate)
    }):
        _lock_bank_transaction(bt_name)

    reset = reset_row_booking(docname, row_name)
    if reset.get("reset"):
        doc = frappe.get_doc("Bankauszug Import", docname, for_update=True)
        row = _get_row_by_name(doc, row_name)

    bank_account_unlink = {"updated": 0, "bank_accounts": []}
    bank_account_link = {}
    if bool(int(update_iban_mapping or 0)):
        bank_account_unlink = unlink_party_bank_account_for_row(row, old_party_type, old_party)
        if not clear:
            ba_name, ba_created = _get_or_create_party_bank_account(
                party_type=party_type,
                party=party,
                iban=_doc_field(row, "iban"),
            )
            bank_account_link = {"bank_account": ba_name, "created": ba_created}
            if party_type == "Customer" and ba_name:
                bank_account_link["mietvertrag_links"] = _link_customer_bank_account_to_mietvertraege(
                    party, ba_name
                )

    _row_set(row, "party_type", None if clear else party_type)
    _row_set(row, "party", None if clear else party)
    if not _doc_field(row, "error"):
        _row_set(row, "row_status", None)
    _row_set(
        row,
        "auto_match_message",
        "Partei entfernt." if clear else f"Partei geändert: {party_type} {party}",
    )
    bt_update = _set_bt_party(row, None if clear else party_type, None if clear else party, clear=clear)

    propagated_rows = []
    propagation_skipped = None
    if (
        not clear
        and propagate
        and _normalize_iban(_doc_field(row, "iban"))
    ):
        resolved = _get_party_by_iban(_doc_field(row, "iban"))
        if resolved == (party_type, party):
            iban_norm = _normalize_iban(_doc_field(row, "iban"))
            for other in doc.get("rows") or []:
                if other.name == row.name:
                    continue
                if _normalize_iban(_doc_field(other, "iban")) != iban_norm:
                    continue
                if not _row_is_unbooked(other):
                    continue
                if _doc_field(other, "party_type") == party_type and _doc_field(other, "party") == party:
                    continue
                _row_set(other, "party_type", party_type)
                _row_set(other, "party", party)
                if not _doc_field(other, "error"):
                    _row_set(other, "row_status", None)
                bt_res = _set_bt_party(other, party_type, party)
                propagated_rows.append({
                    "row": other.name,
                    "bank_transaction": bt_res.get("bank_transaction"),
                    "bt_updated": bt_res.get("updated"),
                })
        else:
            propagation_skipped = "iban_not_unique"

    if hasattr(doc, "save"):
        doc.save(ignore_permissions=True)
    auto_create = (
        {"attempted": 0, "created": [], "errors": []}
        if clear
        else _auto_create_transaction_for_ready_row(docname, row.name)
    )
    _recompute_doc_status(docname)
    _refresh_and_persist_saldo(docname)

    return {
        "ok": True,
        "row": row.name,
        "old_party_type": old_party_type,
        "old_party": old_party,
        "row_party_type": None if clear else party_type,
        "row_party": None if clear else party,
        "party_created": party_created,
        "reset": reset,
        "bank_transaction": bt_update,
        "bank_account_unlink": bank_account_unlink,
        "bank_account_link": bank_account_link,
        "propagated_rows": propagated_rows,
        "propagation_skipped": propagation_skipped,
        "auto_create": auto_create,
    }


def _lock_bank_booking_scope(
    docname: str,
    row_name: str | None = None,
    additional_bank_accounts: list[str] | tuple[str, ...] | None = None,
) -> None:
    """Serialisiert Bankimport-Buchungen in einer stabilen Sperrreihenfolge.

    Zuerst wird die Company gesperrt, gemeinsam mit dem Rechnungslauf. Dadurch
    kann kein Pfad Bankkonto -> Mietvertrag gegen Mietvertrag -> Bankkonto
    laufen. Normale Buchungen sperren nur ihr eigenes Bankkonto. Interne Umbuchungen
    reichen das Gegenkonto zusätzlich ein; beide Konten werden alphabetisch
    gesperrt. Buchungen derselben Company werden bis zum Commit serialisiert;
    unterschiedliche Companies können unabhängig buchen.
    """
    preliminary = frappe.db.sql(
        """
        SELECT bank_account
        FROM `tabBankauszug Import`
        WHERE name = %s
        """,
        (docname,),
    )
    if not preliminary:
        frappe.throw(f"Bankauszug Import {docname} wurde nicht gefunden.")
    preliminary_bank_account = preliminary[0][0]
    requested_accounts = sorted({
        account
        for account in [
            preliminary_bank_account,
            *(additional_bank_accounts or ()),
        ]
        if account
    })
    if requested_accounts:
        placeholders = ", ".join(["%s"] * len(requested_accounts))
        account_companies = frappe.db.sql(
            f"SELECT name, company FROM `tabBank Account` WHERE name IN ({placeholders})",
            tuple(requested_accounts),
        )
        preliminary_companies = dict(account_companies)
        if set(preliminary_companies) != set(requested_accounts) or not all(preliminary_companies.values()):
            frappe.throw("Bankkonto fehlt oder hat keine Company; Buchung abgebrochen.")
        lock_accounting_scope(preliminary_companies.values())
        locked_accounts = frappe.db.sql(
            f"""
            SELECT name, company
            FROM `tabBank Account`
            WHERE name IN ({placeholders})
            ORDER BY name
            FOR UPDATE
            """,
            tuple(requested_accounts),
        )
        locked_names = {row[0] for row in locked_accounts}
        missing = sorted(set(requested_accounts) - locked_names)
        if missing:
            frappe.throw(
                "Bankkonto wurde nicht gefunden: " + ", ".join(missing)
            )
        if dict(locked_accounts) != preliminary_companies:
            frappe.throw("Die Company des Bankkontos wurde parallel geändert. Bitte neu laden.")
    parent = frappe.db.sql(
        """
        SELECT name, bank_account
        FROM `tabBankauszug Import`
        WHERE name = %s
        FOR UPDATE
        """,
        (docname,),
    )
    if not parent:
        frappe.throw(f"Bankauszug Import {docname} wurde nicht gefunden.")
    if parent[0][1] != preliminary_bank_account:
        frappe.throw(
            "Das Bankkonto des Imports wurde parallel geändert. Bitte neu laden."
        )

    values: tuple[str, ...]
    if row_name:
        row_filter = "AND name = %s"
        values = (docname, row_name)
    else:
        row_filter = ""
        values = (docname,)
    rows = frappe.db.sql(
        f"""
        SELECT name
        FROM `tabBankauszug Import Row`
        WHERE parent = %s
          AND parenttype = 'Bankauszug Import'
          {row_filter}
        ORDER BY name
        FOR UPDATE
        """,
        values,
    )
    if row_name and not rows:
        frappe.throw(f"Bankauszug-Zeile {row_name} gehört nicht zu Import {docname}.")


def _lock_bank_transaction(bank_transaction: str) -> None:
    locked = frappe.db.sql(
        """
        SELECT name
        FROM `tabBank Transaction`
        WHERE name = %s
        FOR UPDATE
        """,
        (bank_transaction,),
    )
    if not locked:
        frappe.throw(f"Bank Transaction {bank_transaction} wurde nicht gefunden.")


def _bankimport_start_date():
    try:
        value = frappe.db.get_single_value(
            "Hausverwaltung Einstellungen", "bankimport_start_datum"
        )
        return getdate(value) if value else None
    except Exception:
        return None


def _set_bank_transaction_field(bt, fieldnames: set[str], field: str, value) -> None:
    if field in fieldnames:
        bt.set(field, value)


def _set_bank_transaction_iban(bt, meta, fieldnames: set[str], iban: str) -> None:
    for fieldname in (
        "party_iban",
        "counterparty_iban",
        "bank_statement_party_iban",
        "iban",
    ):
        if fieldname in fieldnames:
            bt.set(fieldname, iban)
            return
    for field in meta.fields:
        if getattr(field, "label", None) and "iban" in field.label.lower():
            bt.set(field.fieldname, iban)
            return


def _assign_bank_transaction_party(bt, row, fieldnames: set[str]) -> bool:
    """Assign a party and return True only when none could be resolved."""
    if getattr(row, "party_type", None) and getattr(row, "party", None):
        _set_bank_transaction_field(bt, fieldnames, "party_type", row.party_type)
        _set_bank_transaction_field(bt, fieldnames, "party", row.party)
        return False
    party_match = match_party_for_row(row)
    if not party_match.get("matched"):
        return True
    party_type = party_match.get("party_type")
    party = party_match.get("party")
    _set_bank_transaction_field(bt, fieldnames, "party_type", party_type)
    _set_bank_transaction_field(bt, fieldnames, "party", party)
    row.db_set("party_type", party_type)
    row.db_set("party", party)
    try:
        if row.meta.get_field("party_rule"):
            row.db_set("party_rule", party_match.get("rule"))
    except Exception:
        pass
    return False


def _insert_bank_transaction_from_row(doc, row, meta, fieldnames: set[str]):
    bt = frappe.new_doc("Bank Transaction")
    bt.bank_account = doc.bank_account
    for date_field in ("date", "posting_date", "transaction_date"):
        if date_field in fieldnames:
            bt.set(date_field, row.buchungstag)
            break

    amount = abs(flt(row.betrag))
    if "amount" in fieldnames:
        bt.amount = amount if row.richtung == "Eingang" else -amount
    elif "deposit" in fieldnames and "withdrawal" in fieldnames:
        bt.deposit = amount if row.richtung == "Eingang" else 0
        bt.withdrawal = 0 if row.richtung == "Eingang" else amount

    _set_bank_transaction_field(
        bt, fieldnames, "description", row.verwendungszweck or row.auftraggeber
    )
    _set_bank_transaction_field(bt, fieldnames, "currency", row.currency or "EUR")
    _set_bank_transaction_field(bt, fieldnames, "transaction_id", row.get("transaction_id") or None)
    _set_bank_transaction_field(bt, fieldnames, "bank_party_name", row.auftraggeber)
    _set_bank_transaction_field(
        bt,
        fieldnames,
        "transaction_type",
        "Deposit" if row.richtung == "Eingang" else "Withdrawal",
    )
    _set_bank_transaction_iban(bt, meta, fieldnames, row.iban)
    _set_bank_transaction_field(bt, fieldnames, "counterparty_name", row.auftraggeber)
    _set_bank_transaction_field(bt, fieldnames, "reference_number", None)
    without_party = _assign_bank_transaction_party(bt, row, fieldnames)
    _set_bank_transaction_field(bt, fieldnames, "status", "Unreconciled")
    _set_bank_transaction_field(bt, fieldnames, "reconciliation_status", "Unreconciled")
    _set_bank_transaction_field(bt, fieldnames, "is_reconciled", 0)
    _set_bank_transaction_field(bt, fieldnames, "reconciled", 0)
    _set_bank_transaction_field(bt, fieldnames, "unallocated_amount", amount)
    bt.insert()
    if getattr(meta, "is_submittable", 0):
        try:
            bt.submit()
        except Exception as exc:
            frappe.throw(f"Bank Transaction konnte nicht eingereicht werden: {exc}")
    return bt, without_party


def _apply_rules_to_created_bank_transaction(doc, row, bt, *, skip_auto_match: bool) -> dict:
    if skip_auto_match:
        row.db_set("auto_match_message", "Bank Transaction manuell vorbereitet.")
        return {}
    try:
        result = apply_booking_rules_for_row(doc, row, bt)
        linked_type, linked_name = _linked_voucher_for_row(row)
        if (
            not (_doc_field(row, "party_type") and _doc_field(row, "party"))
            and not (linked_type and linked_name)
        ):
            row.db_set(
                "auto_match_message",
                "Keine Party an Bank Transaction – manuelle Zuordnung erforderlich.",
            )
        return result
    except Exception as exc:
        frappe.log_error(
            frappe.get_traceback(),
            f"Bankauszug Import: Auto-Match fehlgeschlagen für {bt.name}",
        )
        try:
            row.db_set("auto_match_message", f"Auto-Match-Fehler: {exc}")
        except Exception:
            pass
        return {}


def _preexisting_bankimport_row_result(row, cutoff_date) -> dict | None:
    if row.error:
        row.db_set("row_status", "failed")
        return {"error": row.error}
    if row.bank_transaction:
        row.db_set("reference", row.bank_transaction)
        if not row.row_status:
            row.db_set("row_status", "schon vorhanden")
        return {"existing": row.bank_transaction}
    if cutoff_date and row.buchungstag and getdate(row.buchungstag) < cutoff_date:
        row.db_set("row_status", "vor Start-Datum")
        return {"before_cutoff": True}
    return None


def _process_bankimport_row(
    doc,
    row,
    *,
    meta,
    fieldnames: set[str],
    cutoff_date,
    skip_auto_match: bool,
    force_new: bool = False,
) -> dict:
    preexisting = _preexisting_bankimport_row_result(row, cutoff_date)
    if preexisting is not None:
        return preexisting
    savepoint_name = "bankimport_create_transaction_row"
    frappe.db.savepoint(savepoint_name)
    try:
        duplicate = None if force_new else _find_existing_bank_transaction(
            bank_account=doc.bank_account,
            buchungstag=row.buchungstag,
            betrag=row.betrag,
            richtung=row.richtung,
            iban=row.iban,
            verwendungszweck=row.verwendungszweck,
            strict=True,
            transaction_id=row.get("transaction_id"),
            exclude_names={
                sibling.bank_transaction
                for sibling in doc.rows
                if sibling.name != row.name and sibling.bank_transaction
            },
        )
        if duplicate:
            row.db_set("bank_transaction", duplicate)
            row.db_set("bank_transaction_created_here", 0)
            row.db_set("row_status", "schon vorhanden")
            row.db_set("reference", duplicate)
            return {"existing": duplicate}
        bt, without_party = _insert_bank_transaction_from_row(
            doc, row, meta, fieldnames
        )
        row.db_set("bank_transaction", bt.name)
        row.db_set("bank_transaction_created_here", 1)
        row.db_set("row_status", "success")
        row.db_set("reference", bt.name)
        rules = _apply_rules_to_created_bank_transaction(
            doc,
            row,
            bt,
            skip_auto_match=skip_auto_match,
        )
        return {"created": bt.name, "without_party": without_party, "rules": rules}
    except Exception as exc:
        frappe.db.rollback(save_point=savepoint_name)
        frappe.log_error(frappe.get_traceback(), "Bankauszug Import: create error")
        row.db_set("error", str(exc))
        row.db_set("row_status", "failed")
        return {"error": str(exc)}


def _merge_bankimport_row_outcome(
    outcome: dict,
    row,
    *,
    created: list,
    errors: list,
    auto_matched: list,
    auto_abschlag_matched: list,
    auto_kredit_matched: list,
    auto_match_failed: list,
) -> tuple[int, int]:
    if outcome.get("error"):
        errors.append({"row": row.name, "error": outcome["error"]})
    if outcome.get("created"):
        created.append(outcome["created"])
    rules = outcome.get("rules") or {}
    auto_matched.extend(rules.get("auto_matched") or [])
    auto_abschlag_matched.extend(rules.get("auto_abschlag_matched") or [])
    auto_kredit_matched.extend(rules.get("auto_kredit_matched") or [])
    auto_match_failed.extend(rules.get("auto_match_failed") or [])
    return int(bool(outcome.get("without_party"))), int(
        bool(outcome.get("before_cutoff"))
    )


@frappe.whitelist()
def create_bank_transactions(
    docname: str,
    allow_missing_party: int = 0,
    row_name: str | None = None,
    skip_auto_match: int = 0,
) -> Dict[str, Any]:
    # Permission checks may use a lazy document, but no values read before the
    # global lock are authoritative for booking decisions.
    if not frappe.has_permission("Bankauszug Import", "write", doc=docname):
        frappe.throw("Keine Berechtigung zum Bearbeiten dieses Bankauszug Imports.")
    _lock_bank_booking_scope(docname, row_name=row_name)
    # Alle Prüfungen müssen auf dem Stand nach Erwerb der Sperren erfolgen.
    doc = frappe.get_doc("Bankauszug Import", docname, for_update=True)
    if not doc.bank_account:
        frappe.throw("Bitte Bankkonto auswählen.")
    # get_doc (uncached): falls is_company_account zwischen Anlage und Aufruf
    # geaendert wurde, soll der aktuelle Stand gelesen werden, nicht der Cache.
    bank_account = frappe.get_doc("Bank Account", doc.bank_account, for_update=True)
    if hasattr(bank_account, "is_company_account") and not bank_account.is_company_account:
        frappe.throw("Bitte ein Firmen-Bankkonto auswählen (Bank Account mit 'Is Company Account' = 1).")

    target_row = None
    if row_name:
        target_row = _get_row_by_name(doc, row_name)

    warning = _build_missing_party_warning_payload(doc, row_name=row_name)
    if warning and not bool(int(allow_missing_party or 0)):
        return {
            "created": [],
            "errors": [],
            "warning": warning,
        }

    bankimport_start_datum = _bankimport_start_date()
    created = []
    errors = []
    created_without_party = 0
    skipped_before_cutoff = 0
    auto_matched = []
    auto_abschlag_matched = []
    auto_kredit_matched = []
    auto_match_failed = []
    meta = frappe.get_meta("Bank Transaction")
    fieldnames = {field.fieldname for field in meta.fields}

    sorted_rows = sorted(
        [target_row] if target_row else doc.rows,
        key=lambda row: (
            getdate(row.buchungstag)
            if row.buchungstag
            else getdate("9999-12-31"),
            row.idx,
        ),
    )
    for row in sorted_rows:
        outcome = _process_bankimport_row(
            doc,
            row,
            meta=meta,
            fieldnames=fieldnames,
            cutoff_date=bankimport_start_datum,
            skip_auto_match=bool(int(skip_auto_match or 0)),
        )
        without_party, before_cutoff = _merge_bankimport_row_outcome(
            outcome,
            row,
            created=created,
            errors=errors,
            auto_matched=auto_matched,
            auto_abschlag_matched=auto_abschlag_matched,
            auto_kredit_matched=auto_kredit_matched,
            auto_match_failed=auto_match_failed,
        )
        created_without_party += without_party
        skipped_before_cutoff += before_cutoff
    doc.reload()
    _refresh_saldo_fields(doc)
    doc.save()
    _recompute_doc_status(doc.name)
    return {
        "created": created,
        "errors": errors,
        "created_without_party": created_without_party,
        "skipped_before_cutoff": skipped_before_cutoff,
        "cutoff_date": str(bankimport_start_datum) if bankimport_start_datum else None,
        "auto_matched": auto_matched,
        "auto_abschlag_matched": auto_abschlag_matched,
        "auto_kredit_matched": auto_kredit_matched,
        "auto_match_failed": auto_match_failed,
        "warning": warning if warning and bool(int(allow_missing_party or 0)) else None,
    }


@frappe.whitelist()
def create_distinct_bank_transaction_for_row(
    docname: str, row_name: str, existing_bank_transaction: str,
) -> Dict[str, Any]:
    """Explicitly confirm a second real payment without a bank event ID.

    The observed duplicate link is a confirmation snapshot. A double click or
    retry cannot create a third payment after that link has changed.
    """
    if not frappe.has_permission("Bankauszug Import", "write", doc=docname):
        frappe.throw("Keine Berechtigung zum Bearbeiten dieses Bankauszug Imports.")
    _lock_bank_booking_scope(docname, row_name=row_name)
    doc = frappe.get_doc("Bankauszug Import", docname, for_update=True)
    row = _get_row_by_name(doc, row_name)
    if (
        not existing_bank_transaction
        or row.bank_transaction != existing_bank_transaction
        or row.row_status != "schon vorhanden"
        or row.get("transaction_id")
        or row.get("bank_transaction_created_here")
        or row.get("payment_entry") or row.get("journal_entry")
        or row.get("payment_document") or row.get("customer_payments")
    ):
        frappe.throw("Die Duplikat-Zuordnung wurde geändert oder ist nicht bestätigbar. Bitte neu laden.")
    meta = frappe.get_meta("Bank Transaction")
    frappe.db.savepoint("confirm_distinct_bank_payment")
    row.db_set("bank_transaction", None)
    row.db_set("reference", None)
    row.db_set("row_status", None)
    result = _process_bankimport_row(
        doc, row, meta=meta,
        fieldnames={field.fieldname for field in meta.fields},
        cutoff_date=_bankimport_start_date(), skip_auto_match=True, force_new=True,
    )
    if not result.get("created"):
        frappe.db.rollback(save_point="confirm_distinct_bank_payment")
        frappe.throw(result.get("error") or "Die zusätzliche Zahlung konnte nicht angelegt werden.")
    _recompute_doc_status(docname)
    _refresh_and_persist_saldo(docname)
    return {"ok": True, "bank_transaction": result["created"]}


@frappe.whitelist()
def create_bank_transaction_for_row(
    docname: str,
    row_name: str,
    allow_missing_party: int = 0,
    skip_auto_match: int = 0,
) -> Dict[str, Any]:
    """Erstellt eine Bank Transaction nur für die ausgewählte Import-Zeile."""
    if not row_name:
        frappe.throw("Bitte eine Zeile auswählen.")
    return create_bank_transactions(
        docname=docname,
        row_name=row_name,
        allow_missing_party=allow_missing_party,
        skip_auto_match=skip_auto_match,
    )


def _retry_auto_match_for_row(docname: str, row_name: str) -> Dict[str, Any]:
    doc, row, bt = _row_with_unreconciled_bt(docname, row_name)
    try:
        rule_result = apply_booking_rules_for_row(doc, row, bt)
        fresh = frappe.db.get_value(
            "Bankauszug Import Row",
            row.name,
            ["payment_entry", "journal_entry", "auto_match_message"],
            as_dict=True,
        ) or {}
        return {
            "row": row.name,
            "bank_transaction": bt.name,
            "matched": bool(rule_result.get("matched") and (fresh.get("payment_entry") or fresh.get("journal_entry"))),
            "payment_entry": fresh.get("payment_entry"),
            "journal_entry": fresh.get("journal_entry"),
            "reason": rule_result.get("rule_key") or rule_result.get("rule"),
            "message": fresh.get("auto_match_message"),
        }
    except Exception as exc:
        frappe.log_error(
            frappe.get_traceback(),
            f"Bankauszug Import: Auto-Match-Retry fehlgeschlagen für {bt.name}",
        )
        row.db_set("auto_match_message", f"Auto-Match-Fehler: {exc}")
        return {
            "row": row.name,
            "bank_transaction": bt.name,
            "matched": False,
            "payment_entry": None,
            "journal_entry": None,
            "reason": "exception",
            "message": str(exc),
        }


@frappe.whitelist()
def retry_auto_match(docname: str, row_name: str | None = None) -> Dict[str, Any]:
    """Führt den Auto-Matcher erneut für offene Bankimport-Zeilen aus."""
    doc = frappe.get_doc("Bankauszug Import", docname)
    if not frappe.has_permission("Bankauszug Import", "write", doc=doc):
        frappe.throw("Keine Berechtigung zum Bearbeiten dieses Bankauszug Imports.")

    rows = [row for row in (doc.get("rows") or []) if (not row_name or row.name == row_name)]
    processed = 0
    matched = []
    unmatched = []
    errors = []

    for row in rows:
        if row.get("error") or not row.get("bank_transaction"):
            continue
        if row.get("payment_entry") or row.get("journal_entry") or row.get("payment_document") or row.get("customer_payments"):
            continue
        try:
            res = _retry_auto_match_for_row(docname, row.name)
            processed += 1
            if res.get("matched"):
                matched.append(res)
            else:
                unmatched.append(res)
        except Exception as exc:
            errors.append({"row": row.name, "error": str(exc)})

    _recompute_doc_status(docname)
    _refresh_and_persist_saldo(docname)
    return {"processed": processed, "matched": matched, "unmatched": unmatched, "errors": errors}


def _persist_saldo_fields(doc) -> None:
    """Schreibt aktualisierte Saldo-Werte ohne ``modified``-Timestamp zu ändern.

    Genutzt von ``onload`` und nach Voucher-Erstellungen, damit Listenansicht
    und Reports konsistente Zahlen sehen, ohne dass jede Form-Anzeige als
    "Änderung" gezählt wird.

    ``saldo_laut_csv`` muss mit drin sein, weil ``reextract_saldo_from_csv``
    (Patch-Helfer) ihn nur in-memory setzt und auf diese Funktion zum
    Persistieren angewiesen ist. Für ``onload`` und nach Voucher-Erstellung
    ist das ein No-op (der Wert ändert sich dort nicht), schadet aber nichts.
    """
    for field in ("saldo_laut_csv", "saldo_laut_erp", "saldo_differenz", "saldo_datum"):
        value = doc.get(field)
        if value is None:
            continue
        try:
            frappe.db.set_value(
                "Bankauszug Import", doc.name, field, value, update_modified=False,
            )
        except Exception:
            # Best-effort: stale Werte in der DB sind keine Katastrophe.
            pass


def _refresh_and_persist_saldo(docname: str) -> None:
    """Lädt das Doc, rechnet Saldo neu und persistiert ohne ``modified``-Bump.

    Aufrufstelle: am Ende jeder Whitelist-Funktion, die Voucher erzeugt
    (Payment Entry, Journal Entry) — damit der Saldo sofort den neuen
    GL-Stand widerspiegelt, statt erst nach manuellem "Saldo neu prüfen".
    """
    try:
        doc = frappe.get_doc("Bankauszug Import", docname)
        _refresh_saldo_fields(doc)
        _persist_saldo_fields(doc)
    except Exception:
        frappe.log_error(
            frappe.get_traceback(),
            f"Bankauszug Import: Saldo-Refresh nach Voucher fehlgeschlagen ({docname})",
        )


def _refresh_saldo_fields(doc, *, log_failure=True) -> None:
    """Berechnet ``saldo_laut_erp`` und ``saldo_differenz`` für das Bankkonto
    zum Stichtag ``saldo_datum``. Wenn keine Vergleichsdaten da sind, no-op.
    """
    if not doc.get("bank_account") or not doc.get("saldo_datum"):
        return
    try:
        gl_account = frappe.db.get_value("Bank Account", doc.bank_account, "account")
        if not gl_account:
            return
        # get_balance_on liefert vorzeichenbehaftet; bei Bank-Konten ist Soll-Saldo positiv
        from erpnext.accounts.utils import get_balance_on
        balance = flt(get_balance_on(account=gl_account, date=doc.saldo_datum))
        doc.saldo_laut_erp = balance
        if doc.get("saldo_laut_csv") is not None:
            doc.saldo_differenz = flt(doc.saldo_laut_csv) - balance
    except Exception:
        if log_failure:
            frappe.log_error(
                frappe.get_traceback(),
                f"Bankauszug Import: Saldo-Berechnung fehlgeschlagen ({doc.name})",
            )


@frappe.whitelist()
def refresh_saldo(docname: str) -> Dict[str, Any]:
    """Manueller Refresh nach manueller Reconciliation o.ä.

    Liest den GL-Saldo neu und vergleicht mit dem CSV-Wert. Erlaubt Mama nach
    manuellen Zuordnungen schnell zu prüfen, ob der ERP-Saldo jetzt zum Bank-
    Saldo passt — ohne Neuparsen der CSV.
    """
    doc = frappe.get_doc("Bankauszug Import", docname)
    if not frappe.has_permission("Bankauszug Import", "write", doc=doc):
        frappe.throw("Keine Berechtigung.")
    _refresh_saldo_fields(doc)
    doc.save(ignore_permissions=True)
    return {
        "saldo_laut_csv": doc.get("saldo_laut_csv"),
        "saldo_laut_erp": doc.get("saldo_laut_erp"),
        "saldo_differenz": doc.get("saldo_differenz"),
        "saldo_datum": doc.get("saldo_datum"),
    }


# ---------------------------------------------------------------------------
# Manual reconciliation endpoints (Phase A)
#
# Pro Bankauszug-Import-Zeile, deren Bank Transaction nicht auto-gematcht
# wurde, kann der User direkt in der Tabelle weiterarbeiten ohne ins
# ERPNext Bank Reconciliation Tool zu wechseln.
# ---------------------------------------------------------------------------


def _row_with_unreconciled_bt(
    docname: str,
    row_name: str,
    *,
    create_missing_bank_transaction: bool = True,
    allow_missing_party: int = 1,
    additional_bank_accounts: list[str] | tuple[str, ...] | None = None,
) -> Tuple[Document, Document, Document]:
    """Lädt (doc, row, bt), erzeugt fehlende BTs bei Bedarf ohne Auto-Match."""
    if not frappe.has_permission("Bankauszug Import", "write", doc=docname):
        frappe.throw("Keine Berechtigung zum Bearbeiten dieses Bankauszug Imports.")
    lock_kwargs = (
        {"additional_bank_accounts": additional_bank_accounts}
        if additional_bank_accounts
        else {}
    )
    _lock_bank_booking_scope(docname, row_name=row_name, **lock_kwargs)
    doc = frappe.get_doc("Bankauszug Import", docname, for_update=True)

    row = _get_row_by_name(doc, row_name)
    bt_name = getattr(row, "bank_transaction", None)
    if not bt_name and create_missing_bank_transaction:
        _repair_cancelled_single_voucher_links(row)
        result = create_bank_transactions(
            docname=docname,
            row_name=row_name,
            allow_missing_party=allow_missing_party,
            skip_auto_match=1,
        )
        if result.get("errors"):
            first = result["errors"][0]
            first_error = first.get("error") if hasattr(first, "get") else first
            frappe.throw(f"Bank Transaction konnte nicht erstellt werden: {first_error}")
        doc = frappe.get_doc("Bankauszug Import", docname, for_update=True)
        row = _get_row_by_name(doc, row_name)
        bt_name = getattr(row, "bank_transaction", None)

    if not bt_name:
        frappe.throw(
            "Diese Zeile hat noch keine Bank Transaction. Bitte zuerst "
            "'Bank Transaktionen erstellen' ausführen."
        )

    _lock_bank_transaction(bt_name)

    # Auch die Link- und Reconcile-Prüfungen müssen nach der BT-Sperre mit
    # frischen Daten laufen.
    doc = frappe.get_doc("Bankauszug Import", docname, for_update=True)
    row = _get_row_by_name(doc, row_name)
    if getattr(row, "bank_transaction", None) != bt_name:
        frappe.throw("Die Bankauszug-Zeile wurde parallel geändert. Bitte neu laden.")
    bt = frappe.get_doc("Bank Transaction", bt_name, for_update=True)
    _repair_cancelled_single_voucher_links(row, bt)
    if (
        getattr(row, "payment_entry", None)
        or getattr(row, "journal_entry", None)
        or getattr(row, "payment_document", None)
        or row.get("customer_payments")
    ):
        frappe.throw(
            "Zeile ist bereits einem Beleg zugeordnet "
            f"({getattr(row, 'payment_entry', None) or getattr(row, 'journal_entry', None) or getattr(row, 'payment_document', None)})."
        )

    if bt.get("payment_entries"):
        frappe.throw(
            "Bank Transaction ist bereits reconciled — bitte vorher die "
            "verknüpften Belege prüfen."
        )
    return doc, row, bt


def _transient_bt_for_row(doc: Document, row: Document) -> "frappe._dict":
    """BT-artiges Read-Only-Objekt für Lese-/Kandidaten-Endpoints.

    Die Kandidaten-Matcher lesen von der Bank Transaction nur ``bank_account``,
    ``date`` und Betrag — alles steht schon in Import-Doc + Row. Wir liefern daher
    ein transientes ``_dict`` statt eine echte BT anzulegen; sonst würde bloßes
    Laden der Kandidaten (Panel öffnen) eine Bank Transaction erzeugen und
    Write-Rechte verlangen. Der Lazy-BT-Insert passiert nur in echten
    Buchungsaktionen über ``_row_with_unreconciled_bt``.
    """
    betrag = flt(row.get("betrag"))
    eingang = row.get("richtung") == "Eingang"
    return frappe._dict(
        bank_account=doc.bank_account,
        date=row.get("buchungstag"),
        deposit=betrag if eingang else 0.0,
        withdrawal=0.0 if eingang else betrag,
        company=None,
    )


@frappe.whitelist()
def get_expected_cost_center_for_row(docname: str, row_name: str) -> Dict[str, Any]:
    """Liefert die erwartete Kostenstelle (aus Immobilie via Bank Account) für die Zeile.

    Wird vom Frontend genutzt, um z.B. den JE-Dialog mit der Kostenstelle vorzubelegen.
    """
    from hausverwaltung.hausverwaltung.utils.payment_auto_match import (
        _resolve_expected_cost_center_for_bt,
    )

    doc = frappe.get_doc("Bankauszug Import", docname)
    if not frappe.has_permission("Bankauszug Import", "read", doc=doc):
        frappe.throw("Keine Berechtigung.")
    row = _get_row_by_name(doc, row_name)
    # Die Kostenstelle hängt nur am Bankkonto (BT ist ein technisches
    # Zwischenobjekt). Party-ohne-BT-Zeilen sind seit dem Phasen-Umbau direkt
    # Phase 3, haben aber evtl. noch keine BT — daher über die transiente BT
    # auflösen statt eine persistierte vorauszusetzen, sonst bleibt der
    # JE-Dialog ohne Vorbelegung.
    bt = _transient_bt_for_row(doc, row)
    return {
        "cost_center": _resolve_expected_cost_center_for_bt(
            bt,
            allow_company_default=True,
        )
    }


def _get_expected_cost_center_for_supplier_row(doc: Document, row: Document) -> Optional[str]:
    if row.get("party_type") != "Supplier":
        return None

    from hausverwaltung.hausverwaltung.utils.payment_auto_match import (
        _resolve_expected_cost_center_for_bt,
    )

    return _resolve_expected_cost_center_for_bt(
        _transient_bt_for_row(doc, row),
        require_property=True,
    )


def _filter_invoices_by_expected_cost_center(
    invoices: List[Dict[str, Any]],
    *,
    invoice_doctype: str,
    expected_cost_center: Optional[str],
) -> Tuple[List[Dict[str, Any]], int]:
    if not expected_cost_center:
        return invoices, 0

    from hausverwaltung.hausverwaltung.utils.payment_auto_match import (
        _get_cost_center_of_invoice,
    )

    filtered = []
    excluded = 0
    for inv in invoices:
        invoice_name = inv.get("name")
        invoice_cost_center = _get_cost_center_of_invoice(invoice_name, invoice_doctype)
        inv["cost_center"] = invoice_cost_center
        inv["cost_center_match"] = bool(invoice_cost_center and invoice_cost_center == expected_cost_center)
        if inv["cost_center_match"]:
            filtered.append(inv)
        else:
            excluded += 1
    return filtered, excluded


def _throw_if_supplier_invoice_cost_center_mismatch(
    *,
    invoice_name: str,
    invoice_doctype: str,
    expected_cost_center: Optional[str],
    for_update: bool = False,
) -> Optional[str]:
    if not expected_cost_center:
        return None

    from hausverwaltung.hausverwaltung.utils.payment_auto_match import (
        _get_cost_center_of_invoice,
    )

    invoice_cost_center = _get_cost_center_of_invoice(
        invoice_name,
        invoice_doctype,
        for_update=for_update,
    )
    if invoice_cost_center != expected_cost_center:
        frappe.throw(
            f"Rechnung {invoice_name} gehört zur Kostenstelle "
            f"'{invoice_cost_center or 'ohne Kostenstelle'}', erwartet ist "
            f"'{expected_cost_center}' für dieses Bankkonto."
        )
    return invoice_cost_center


@frappe.whitelist()
def get_open_invoices_for_row(docname: str, row_name: str) -> Dict[str, Any]:
    """Listet offene Rechnungen für die Party einer Bankauszug-Zeile.

    Returns:
        {
          invoice_doctype: "Sales Invoice"|"Purchase Invoice"|None,
          invoices: [{name, outstanding_amount, posting_date, remarks}],
          target_amount: float,  # Bank-Betrag der Zeile
        }
    """
    doc = frappe.get_doc("Bankauszug Import", docname)
    if not frappe.has_permission("Bankauszug Import", "read", doc=doc):
        frappe.throw("Keine Berechtigung.")

    row = _get_row_by_name(doc, row_name)
    if not row.get("party_type") or not row.get("party"):
        return {"invoice_doctype": None, "invoices": [], "target_amount": flt(row.betrag)}

    allocation_mode = "invoice_payment"
    if row.party_type == "Customer":
        invoice_doctype = "Sales Invoice"
        party_field = "customer"
        if row.get("richtung") == "Ausgang":
            allocation_mode = "customer_refund"
    elif row.party_type == "Supplier":
        invoice_doctype = "Purchase Invoice"
        party_field = "supplier"
    else:
        return {"invoice_doctype": None, "invoices": [], "target_amount": flt(row.betrag)}

    outstanding_filter = ["<", -0.001] if allocation_mode == "customer_refund" else [">", 0.001]
    invoices = frappe.get_all(
        invoice_doctype,
        filters={
            party_field: row.party,
            "docstatus": 1,
            "outstanding_amount": outstanding_filter,
        },
        fields=["name", "outstanding_amount", "posting_date", "remarks", "grand_total"],
        order_by="posting_date asc",
        limit=200,
    )
    expected_cost_center = _get_expected_cost_center_for_supplier_row(doc, row)
    invoices, excluded_by_cost_center = _filter_invoices_by_expected_cost_center(
        invoices,
        invoice_doctype=invoice_doctype,
        expected_cost_center=expected_cost_center,
    )
    if allocation_mode == "customer_refund":
        from hausverwaltung.hausverwaltung.utils.tenant_refunds import get_journal_refund_candidates
        company = frappe.db.get_value("Bank Account", doc.bank_account, "company")
        invoices.extend(get_journal_refund_candidates(row.party, company))
    if row.party_type == "Supplier" and row.get("richtung") == "Eingang":
        from hausverwaltung.hausverwaltung.utils.insurance_receivables import get_candidates
        company = frappe.db.get_value("Bank Account", doc.bank_account, "company")
        insurance_claims = get_candidates(row.party, company, expected_cost_center)
        if insurance_claims:
            invoices = insurance_claims
            invoice_doctype = "Journal Entry"
            allocation_mode = "insurance_receipt"
    if row.party_type == "Customer":
        from hausverwaltung.hausverwaltung.utils.payment_auto_match import annotate_customer_invoice_reviews
        company = frappe.db.get_value("Bank Account", doc.bank_account, "company")
        annotate_customer_invoice_reviews(invoices, customer=row.party, company=company)
    for invoice in invoices:
        invoice["allocatable_amount"] = abs(flt(invoice.get("outstanding_amount")))
    return {
        "invoice_doctype": invoice_doctype,
        "invoices": invoices,
        "target_amount": flt(row.betrag),
        "allocation_mode": allocation_mode,
        "expected_cost_center": expected_cost_center,
        "excluded_by_cost_center": excluded_by_cost_center,
    }


@frappe.whitelist()
@with_display_titles
def get_abschlagsplan_candidates_for_row(docname: str, row_name: str) -> dict[str, Any]:
    """Listet offene Abschlagsplan-Zeilen für eine Supplier-Ausgangszeile.

    Die Kandidaten sind bewusst Plan-Zeilen, keine Rechnungen: der spätere
    Beleg ist ein unallocated Supplier Payment Entry, der an die Zeile gehängt
    und erst bei der Jahresabrechnung verrechnet wird.
    """
    doc = frappe.get_doc("Bankauszug Import", docname)
    if not frappe.has_permission("Bankauszug Import", "read", doc=doc):
        frappe.throw("Keine Berechtigung.")

    row = _get_row_by_name(doc, row_name)
    bt = _transient_bt_for_row(doc, row)
    return _get_abschlagsplan_candidates(row=row, bt=bt, exact_amount_only=True)


def _get_abschlagsplan_candidates(
    *,
    row,
    bt,
    exact_amount_only: bool = True,
) -> dict[str, Any]:
    from hausverwaltung.hausverwaltung.doctype.zahlungsplan.zahlungsplan import (
        MODUS_ABSCHLAGSPLAN,
        _active_allocation_amounts,
        _get_abschlag_tolerance_days,
    )
    from hausverwaltung.hausverwaltung.utils.payment_auto_match import (
        _resolve_expected_cost_center_for_bt,
    )

    if row.get("richtung") != "Ausgang" or row.get("party_type") != "Supplier" or not row.get("party"):
        return {"candidates": [], "target_amount": flt(row.get("betrag")), "reason": "not_supplier_outgoing"}

    target_amount = flt(row.get("betrag"))
    target_date = getdate(row.get("buchungstag")) if row.get("buchungstag") else None
    tolerance_days = _get_abschlag_tolerance_days()
    manual_window_days = max(tolerance_days, 45)
    expected_cc = _resolve_expected_cost_center_for_bt(bt)
    bank_account = getattr(bt, "bank_account", None)

    rows = frappe.db.sql(
        """
        SELECT
            p.name AS row_name,
            p.idx AS row_idx,
            p.faelligkeitsdatum,
            p.betrag,
            p.bemerkung,
            az.name AS zahlungsplan,
            az.bezeichnung,
            az.company,
            az.lieferant,
            az.immobilie,
            az.wohnung,
            az.bank_account,
            az.cost_center
        FROM `tabZahlungsplan Zeile` p
        INNER JOIN `tabZahlungsplan` az ON az.name = p.parent
        WHERE
            az.modus = %(modus)s
            AND az.status != 'Abgerechnet'
            AND az.lieferant = %(supplier)s
            AND (p.payment_entry IS NULL OR p.payment_entry = '')
        ORDER BY p.faelligkeitsdatum ASC, az.name ASC, p.idx ASC
        """,
        {"modus": MODUS_ABSCHLAGSPLAN, "supplier": row.party},
        as_dict=True,
    )

    candidates = []
    plan_cache = {}
    for item in rows:
        cached_plan = plan_cache.get(item.get("zahlungsplan"))
        if cached_plan is None:
            plan = frappe.get_doc("Zahlungsplan", item.get("zahlungsplan"))
            _amount_by_payment, amount_by_row = _active_allocation_amounts(plan)
            cached_plan = (plan, amount_by_row)
            plan_cache[plan.name] = cached_plan
        _plan, amount_by_row = cached_plan
        row_amount = flt(item.get("betrag"))
        remaining_amount = row_amount - flt(amount_by_row.get(item.get("row_name")))
        if remaining_amount <= _AMOUNT_EPSILON:
            continue
        if exact_amount_only:
            if not _amounts_equal(target_amount, remaining_amount):
                continue
        elif remaining_amount > target_amount + _AMOUNT_EPSILON:
            continue
        if bank_account and item.get("bank_account") and item.get("bank_account") != bank_account:
            continue
        if expected_cc and item.get("cost_center") and item.get("cost_center") != expected_cc:
            continue

        row_date = getdate(item.get("faelligkeitsdatum")) if item.get("faelligkeitsdatum") else None
        delta_days = abs((row_date - target_date).days) if row_date and target_date else None
        if delta_days is not None and delta_days > manual_window_days:
            continue
        item["delta_days"] = delta_days
        item["bank_account_match"] = bool(bank_account and item.get("bank_account") == bank_account)
        item["cost_center_match"] = bool(expected_cc and item.get("cost_center") == expected_cc)
        item["remaining_amount"] = remaining_amount
        candidates.append(item)

    candidates.sort(
        key=lambda c: (
            0 if c.get("bank_account_match") else 1,
            0 if c.get("cost_center_match") else 1,
            c.get("delta_days") if c.get("delta_days") is not None else 9999,
            c.get("faelligkeitsdatum") or "9999-12-31",
        )
    )
    return {
        "candidates": candidates,
        "target_amount": target_amount,
        "target_date": str(target_date) if target_date else None,
        "bank_account": bank_account,
        "expected_cost_center": expected_cc,
        "auto_tolerance_days": tolerance_days,
        "manual_window_days": manual_window_days,
    }


@frappe.whitelist()
def get_payment_split_options_for_row(docname: str, row_name: str) -> Dict[str, Any]:
    """Liefert offene Rechnungen und Abschlagsplan-Zeilen für gemischte Buchung."""
    invoices_payload = get_open_invoices_for_row(docname, row_name)
    doc = frappe.get_doc("Bankauszug Import", docname)
    if not frappe.has_permission("Bankauszug Import", "read", doc=doc):
        frappe.throw("Keine Berechtigung.")
    row = _get_row_by_name(doc, row_name)
    abschlag_payload = {"candidates": [], "target_amount": flt(row.get("betrag"))}
    if row.get("richtung") == "Ausgang" and row.get("party_type") == "Supplier":
        bt = _transient_bt_for_row(doc, row)
        abschlag_payload = _get_abschlagsplan_candidates(row=row, bt=bt, exact_amount_only=False)

    return {
        "invoice_doctype": invoices_payload.get("invoice_doctype"),
        "invoices": invoices_payload.get("invoices") or [],
        "abschlaege": abschlag_payload.get("candidates") or [],
        "target_amount": flt(row.get("betrag")),
    }


@frappe.whitelist()
def manually_reconcile_row(
    docname: str,
    row_name: str,
    invoice_names: str,
    leftover_as_advance: int = 0,
    confirmed_after_contract_end_invoices=None,
) -> Dict[str, Any]:
    """Erstellt Payment Entry mit Allocations gegen die ausgewählten Rechnungen.

    Args:
        invoice_names: JSON-Array oder kommaseparierte Liste der Rechnungs-Namen.
        leftover_as_advance: Wenn 1 und Auswahl-Summe < BT-Betrag, bleibt der Rest
            als ``unallocated_amount`` am PE (Vorauszahlung am Mieter).
    """
    import json as _json
    from hausverwaltung.hausverwaltung.utils.payment_auto_match import (
        create_payment_entry_for_invoices,
        reconcile_created_voucher_or_rollback,
    )

    _doc, row, bt = _row_with_unreconciled_bt(docname, row_name)
    customer_refund = row.party_type == "Customer" and row.get("richtung") == "Ausgang"

    # invoice_names parsen — drei akzeptierte Formate:
    #   1. JSON-Array von Objekten: [{"name": "SINV-1", "allocated_amount": 500}, ...] (UI sendet das)
    #   2. JSON-Array von Strings: ["SINV-1", "SINV-2"] (gibt Vollbetrag jeder Rechnung)
    #   3. Kommaseparierte Liste: "SINV-1,SINV-2" (Legacy)
    parsed = None
    try:
        if invoice_names and invoice_names.strip().startswith("["):
            parsed = _json.loads(invoice_names)
    except Exception:
        parsed = None

    has_explicit_allocations = False
    if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
        # Format 1: explizite Allocations
        items = [
            {
                "name": p.get("name"),
                "allocated_amount": _cent_amount(p.get("allocated_amount"), label=f"Zuweisung für {p.get('name')}"),
                "reference_doctype": p.get("reference_doctype") or "Sales Invoice",
            }
            for p in parsed
        ]
        has_explicit_allocations = any(item.get("allocated_amount") is not None for item in items)
    elif isinstance(parsed, list):
        # Format 2: nur Namen, kein Betrag → später Vollbetrag verwenden
        items = [{"name": n, "allocated_amount": None} for n in parsed]
    else:
        # Format 3: CSV
        items = [{"name": n.strip(), "allocated_amount": None} for n in (invoice_names or "").split(",") if n.strip()]

    if not items:
        frappe.throw("Bitte mindestens eine Rechnung auswählen.")

    if any(item.get("reference_doctype") == "Journal Entry" for item in items):
        from hausverwaltung.hausverwaltung.utils.tenant_refunds import create_refund_payment
        if row.party_type == "Supplier" and row.get("richtung") == "Eingang":
            from hausverwaltung.hausverwaltung.utils.insurance_receivables import create_receipt
            je = create_receipt(bt, items)
            reconcile_created_voucher_or_rollback(bt, "Journal Entry", je.name, flt(row.betrag))
            row.db_set("journal_entry", je.name)
            _set_row_payment_document(row, "Journal Entry", je.name)
            row.db_set("row_status", "success")
            row.db_set("auto_match_message", f"Versicherungsforderung ausgeglichen: {flt(row.betrag):.2f} €")
            _recompute_doc_status(docname)
            _refresh_and_persist_saldo(docname)
            return {"ok": True, "journal_entry": je.name, "invoices": [i.get("name") for i in items]}
        if not customer_refund:
            frappe.throw("Journal-Guthaben können hier nur bei einer Mieterauszahlung ausgewählt werden.")
        pe = create_refund_payment(bt, items)
        return _finish_manual_reconciliation(docname, row, bt, pe, items, True, 0)

    if row.party_type == "Customer":
        invoice_doctype = "Sales Invoice"
        expected_cost_center = None
    elif row.party_type == "Supplier":
        invoice_doctype = "Purchase Invoice"
        from hausverwaltung.hausverwaltung.utils.payment_auto_match import (
            _resolve_expected_cost_center_for_bt,
        )

        expected_cost_center = _resolve_expected_cost_center_for_bt(
            bt,
            require_property=True,
            for_update=True,
        )
    else:
        frappe.throw(f"Party-Typ '{row.party_type}' nicht unterstützt für manuelle Zuordnung.")

    target_amount = _cent_amount(row.betrag, label="Bankbetrag")

    # Rechnungen einzeln laden, um aktuelle outstanding_amount zu prüfen.
    # Allocation pro Rechnung: explizit aus Frontend (falls gesetzt) sonst Vollbetrag.
    invoices = []
    explicit_allocated_total = 0.0
    implicit_outstanding_total = 0.0
    for item in items:
        inv_name = item["name"]
        inv = frappe.db.get_value(
            invoice_doctype,
            inv_name,
            ["name", "outstanding_amount", "posting_date"],
            as_dict=True,
        )
        if not inv:
            frappe.throw(f"Rechnung {inv_name} nicht gefunden.")
        outstanding = flt(inv.outstanding_amount)
        if customer_refund:
            if outstanding >= -0.001:
                frappe.throw(f"Rechnung {inv_name} hat kein auszahlbares Guthaben mehr.")
            available_amount = abs(outstanding)
        else:
            if outstanding <= 0.001:
                frappe.throw(f"Rechnung {inv_name} hat keinen offenen Betrag mehr.")
            available_amount = outstanding
        invoice_cost_center = _throw_if_supplier_invoice_cost_center_mismatch(
            invoice_name=inv_name,
            invoice_doctype=invoice_doctype,
            expected_cost_center=expected_cost_center,
            for_update=row.party_type == "Supplier",
        )
        if invoice_cost_center:
            inv["cost_center"] = invoice_cost_center
        # Allocation festlegen: Frontend-Wert hat Vorrang, sonst voller outstanding_amount
        explicit_alloc = item.get("allocated_amount")
        if explicit_alloc is not None:
            explicit_alloc = _cent_amount(explicit_alloc, label=f"Zuweisung für {inv_name}")
            if explicit_alloc <= 0:
                frappe.throw(f"Zuweisung für {inv_name} muss größer als 0 € sein.")
            if explicit_alloc > available_amount + _AMOUNT_EPSILON:
                frappe.throw(
                    f"Zuweisung für {inv_name} ({explicit_alloc:.2f} €) übersteigt "
                    f"offenen Betrag ({available_amount:.2f} €)."
                )
            inv["allocated_amount"] = explicit_alloc
            explicit_allocated_total += explicit_alloc
        else:
            implicit_outstanding_total += available_amount
        invoices.append(inv)

    if has_explicit_allocations:
        if explicit_allocated_total > target_amount + _AMOUNT_EPSILON:
            frappe.throw(
                f"Zuweisungen summieren auf {explicit_allocated_total:.2f} €, "
                f"Bank-Betrag ist {target_amount:.2f} €. Bitte Beträge reduzieren."
            )
    elif implicit_outstanding_total > target_amount + _AMOUNT_EPSILON:
        frappe.throw(
            f"Ausgewählte Rechnungen summieren auf {implicit_outstanding_total:.2f} €, "
            f"Bank-Betrag ist {target_amount:.2f} €. Bitte passende Rechnungen wählen "
            "oder Teilbeträge explizit zuweisen."
        )
    elif customer_refund and target_amount - implicit_outstanding_total > _AMOUNT_EPSILON:
        frappe.throw(
            f"Ausgewählte Guthaben summieren auf {implicit_outstanding_total:.2f} €, "
            f"Bank-Betrag ist {target_amount:.2f} €. Bitte weitere Guthaben wählen "
            "oder den Auszahlungsbetrag vollständig zuordnen."
        )
    elif target_amount - implicit_outstanding_total > _AMOUNT_EPSILON and not bool(int(leftover_as_advance or 0)):
        frappe.throw(
            f"Ausgewählte Rechnungen summieren auf {implicit_outstanding_total:.2f} €, "
            f"Bank-Betrag ist {target_amount:.2f} €. Bitte weitere Rechnungen wählen "
            "oder 'Restbetrag als Vorauszahlung' aktivieren."
        )

    pe = create_payment_entry_for_invoices(
        bt=bt,
        invoices=invoices,
        invoice_doctype=invoice_doctype,
        target_amount=target_amount,
        leftover_as_advance=False if customer_refund else bool(int(leftover_as_advance or 0)),
        confirmed_after_contract_end_invoices=confirmed_after_contract_end_invoices,
    )

    return _finish_manual_reconciliation(docname, row, bt, pe, invoices, customer_refund, leftover_as_advance)


def _finish_manual_reconciliation(docname, row, bt, pe, invoices, customer_refund, leftover_as_advance):
    from hausverwaltung.hausverwaltung.utils.payment_auto_match import reconcile_created_voucher_or_rollback
    target_amount = flt(row.betrag)
    reconcile_created_voucher_or_rollback(bt, "Payment Entry", pe.name, target_amount)

    row.db_set("payment_entry", pe.name)
    _set_row_payment_document(row, "Payment Entry", pe.name)
    row.db_set("row_status", "success")
    row.db_set(
        "auto_match_message",
        (
            f"Guthaben ausgezahlt: {len(invoices)} Beleg(e), {target_amount:.2f} €"
            if customer_refund
            else f"Manuell zugeordnet: {len(invoices)} Rechnung(en), {target_amount:.2f} €"
            + (" (mit Vorauszahlung)" if int(leftover_as_advance or 0) else "")
        ),
    )
    _recompute_doc_status(docname)
    _refresh_and_persist_saldo(docname)

    return {
        "ok": True,
        "payment_entry": pe.name,
        "invoices": [i.get("name") for i in invoices],
    }


@frappe.whitelist()
def reconcile_split_row(
    docname: str,
    row_name: str,
    invoice_allocations: str | None = None,
    abschlag_rows: str | None = None,
    leftover_as_advance: int = 0,
) -> Dict[str, Any]:
    """Gemischte Zuordnung: Rechnungs-Allocations plus Abschlagsplan-Verlinkungen.

    Es entsteht bewusst genau ein Payment Entry über den Bankbetrag. Rechnungen
    werden als Payment-Entry-References zugeordnet; der nicht auf Rechnungen
    verteilte Betrag bleibt als Advance und wird an die ausgewählten
    Abschlagsplan-Zeilen gehängt.
    """
    import json as _json
    from hausverwaltung.hausverwaltung.doctype.zahlungsplan.zahlungsplan import (
        MODUS_ABSCHLAGSPLAN,
        _active_allocation_amounts,
        record_payment_allocation,
    )
    from hausverwaltung.hausverwaltung.utils.payment_auto_match import (
        _resolve_expected_cost_center_for_bt,
        create_payment_entry_for_invoices,
        create_standalone_payment_entry,
        reconcile_created_voucher_or_rollback,
    )

    _doc, row, bt = _row_with_unreconciled_bt(docname, row_name)
    if row.party_type not in ("Customer", "Supplier") or not row.party:
        frappe.throw("Bitte zuerst eine unterstützte Partei an der Bankzeile zuweisen.")

    def _loads_list(raw):
        if not raw:
            return []
        try:
            parsed = _json.loads(raw)
        except Exception:
            frappe.throw("Ungültige Split-Daten.")
        if not isinstance(parsed, list):
            frappe.throw("Ungültige Split-Daten.")
        return parsed

    invoice_items = _loads_list(invoice_allocations)
    plan_row_names = []
    for item in _loads_list(abschlag_rows):
        if isinstance(item, dict):
            name = item.get("row_name") or item.get("name")
        else:
            name = item
        if name and name not in plan_row_names:
            plan_row_names.append(name)

    if not invoice_items and not plan_row_names:
        frappe.throw("Bitte mindestens eine Rechnung oder Abschlagszeile auswählen.")

    if row.party_type == "Customer":
        invoice_doctype = "Sales Invoice"
        expected_cost_center = None
    else:
        invoice_doctype = "Purchase Invoice"
        expected_cost_center = _resolve_expected_cost_center_for_bt(
            bt,
            require_property=True,
            for_update=True,
        )

    target_amount = _cent_amount(row.betrag, label="Bankbetrag")
    invoices = []
    invoice_total = 0.0
    for item in invoice_items:
        if not isinstance(item, dict):
            frappe.throw("Rechnungs-Split muss Name und Betrag enthalten.")
        inv_name = item.get("name")
        allocated_amount = _cent_amount(item.get("allocated_amount"), label=f"Zuweisung für {inv_name}")
        if not inv_name:
            frappe.throw("Rechnung ohne Namen im Split.")
        if allocated_amount <= 0:
            frappe.throw(f"Zuweisung für {inv_name} muss größer als 0 € sein.")
        inv = frappe.db.get_value(
            invoice_doctype,
            inv_name,
            ["name", "outstanding_amount", "posting_date"],
            as_dict=True,
        )
        if not inv:
            frappe.throw(f"Rechnung {inv_name} nicht gefunden.")
        if flt(inv.outstanding_amount) <= 0:
            frappe.throw(f"Rechnung {inv_name} hat keinen offenen Betrag mehr.")
        invoice_cost_center = _throw_if_supplier_invoice_cost_center_mismatch(
            invoice_name=inv_name,
            invoice_doctype=invoice_doctype,
            expected_cost_center=expected_cost_center,
            for_update=row.party_type == "Supplier",
        )
        if invoice_cost_center:
            inv["cost_center"] = invoice_cost_center
        if allocated_amount > flt(inv.outstanding_amount) + _AMOUNT_EPSILON:
            frappe.throw(
                f"Zuweisung für {inv_name} ({allocated_amount:.2f} €) übersteigt "
                f"offenen Betrag ({flt(inv.outstanding_amount):.2f} €)."
            )
        inv["allocated_amount"] = allocated_amount
        invoices.append(inv)
        invoice_total += allocated_amount

    if invoice_total > target_amount + _AMOUNT_EPSILON:
        frappe.throw(
            f"Rechnungszuweisungen summieren auf {invoice_total:.2f} €, "
            f"Bank-Betrag ist {target_amount:.2f} €."
        )

    plan_rows = []
    plan_total = 0.0
    if plan_row_names:
        if row.get("richtung") != "Ausgang" or row.get("party_type") != "Supplier":
            frappe.throw("Abschlagsplan-Zuordnung ist nur für Lieferanten-Ausgänge möglich.")
        expected_cc = _resolve_expected_cost_center_for_bt(
            bt,
            require_property=True,
            for_update=True,
        )
        for plan_row_name in plan_row_names:
            plan_row = frappe.db.get_value(
                "Zahlungsplan Zeile",
                plan_row_name,
                ["name", "parent", "idx", "faelligkeitsdatum", "betrag", "payment_entry"],
                as_dict=True,
            )
            if not plan_row:
                frappe.throw(f"Abschlagsplan-Zeile {plan_row_name} nicht gefunden.")
            plan = frappe.get_doc("Zahlungsplan", plan_row.parent, for_update=True)
            if plan.get("modus") != MODUS_ABSCHLAGSPLAN:
                frappe.throw(f"Zeile {plan_row.idx} gehört nicht zu einem Abschlagsplan.")
            if plan.get("status") == "Abgerechnet":
                frappe.throw(f"Abschlagsplan {plan.name} ist bereits abgerechnet.")
            if plan.get("lieferant") != row.get("party"):
                frappe.throw(f"Lieferant von Abschlagsplan {plan.name} passt nicht zur Bankzeile.")
            if getattr(bt, "bank_account", None) and plan.get("bank_account") and plan.bank_account != bt.bank_account:
                frappe.throw(f"Bankkonto von Abschlagsplan {plan.name} passt nicht zur Bankzeile.")
            if expected_cc and plan.get("cost_center") and plan.cost_center != expected_cc:
                frappe.throw(f"Kostenstelle von Abschlagsplan {plan.name} passt nicht zur Bankzeile.")
            _amount_by_payment, amount_by_row = _active_allocation_amounts(plan)
            remaining_amount = flt(plan_row.get("betrag")) - flt(
                amount_by_row.get(plan_row.name)
            )
            if remaining_amount <= _AMOUNT_EPSILON:
                frappe.throw(f"Abschlagsplan-Zeile {plan_row.idx} ist bereits vollständig bezahlt.")
            plan_rows.append((plan, plan_row, remaining_amount))
            plan_total += remaining_amount

    advance_amount = target_amount - invoice_total
    if plan_total > advance_amount + _AMOUNT_EPSILON:
        frappe.throw(
            f"Ausgewählte Abschläge summieren auf {plan_total:.2f} €, "
            f"nach Rechnungen bleiben nur {advance_amount:.2f} €."
        )
    if advance_amount - plan_total > _AMOUNT_EPSILON and not bool(int(leftover_as_advance or 0)):
        frappe.throw(
            f"Nach Rechnungen und Abschlägen bleiben {advance_amount - plan_total:.2f} € übrig. "
            "Bitte Restbetrag als Vorauszahlung aktivieren oder die Auswahl ergänzen."
        )

    if not invoices:
        pe = create_standalone_payment_entry(bt=bt, party_type="Supplier", party=row.party)
    else:
        pe = create_payment_entry_for_invoices(
            bt=bt,
            invoices=invoices,
            invoice_doctype=invoice_doctype,
            target_amount=target_amount,
            leftover_as_advance=advance_amount > _AMOUNT_EPSILON,
        )
    reconcile_created_voucher_or_rollback(bt, "Payment Entry", pe.name, target_amount)

    allocation_results = []
    for plan, plan_row, allocation_amount in plan_rows:
        allocation_results.append(
            record_payment_allocation(
                plan_name=plan.name,
                plan_row_name=plan_row.name,
                payment_entry=pe.name,
                allocated_amount=allocation_amount,
                bank_transaction=bt.name,
                posting_date=row.get("buchungstag"),
            )
        )

    row.db_set("payment_entry", pe.name)
    _set_row_payment_document(row, "Payment Entry", pe.name)
    row.db_set("row_status", "success")
    row.db_set(
        "auto_match_message",
        (
            f"Aufgeteilt gebucht: {len(invoices)} Rechnung(en) "
            f"({invoice_total:.2f} €), {len(plan_rows)} Abschlag/Abschläge "
            f"({plan_total:.2f} €)"
        ),
    )
    _recompute_doc_status(docname)
    _refresh_and_persist_saldo(docname)

    return {
        "ok": True,
        "payment_entry": pe.name,
        "invoices": [i.name for i in invoices],
        "abschlag_rows": [r.name for _p, r, _amount in plan_rows],
        "abschlag_allocations": allocation_results,
        "invoice_total": invoice_total,
        "abschlag_total": plan_total,
        "advance_total": advance_amount,
    }


@frappe.whitelist()
def assign_abschlagsplan_row(
    docname: str,
    row_name: str,
    plan_row_name: str,
    remarks: str | None = None,
    plan_name: str | None = None,
) -> dict[str, Any]:
    """Bucht eine Supplier-Bankausgangszeile als Anzahlung und verlinkt sie zur Abschlagsplan-Zeile."""
    from hausverwaltung.hausverwaltung.doctype.zahlungsplan.zahlungsplan import (
        MODUS_ABSCHLAGSPLAN,
        _active_allocation_amounts,
        record_payment_allocation,
    )
    from hausverwaltung.hausverwaltung.utils.payment_auto_match import (
        _resolve_expected_cost_center_for_bt,
        create_standalone_payment_entry,
        reconcile_created_voucher_or_rollback,
    )

    _doc, row, bt = _row_with_unreconciled_bt(docname, row_name)
    if row.get("richtung") != "Ausgang" or row.get("party_type") != "Supplier" or not row.get("party"):
        frappe.throw("Abschlagsplan-Zuordnung ist nur für Lieferanten-Ausgänge möglich.")

    # Lock the plan (including its child rows via get_doc(for_update=True))
    # before creating/submitting the Payment Entry.  Candidate discovery is
    # read-only and can be stale by the time this booking starts.
    resolved_plan_name = plan_name
    if not resolved_plan_name:
        resolved_plan_name = frappe.db.get_value(
            "Zahlungsplan Zeile",
            plan_row_name,
            "parent",
        )
    if not resolved_plan_name:
        frappe.throw("Abschlagsplan-Zeile nicht gefunden.")
    plan = frappe.get_doc("Zahlungsplan", resolved_plan_name, for_update=True)
    plan_row = next(
        (candidate for candidate in (plan.get("plan") or []) if candidate.name == plan_row_name),
        None,
    )
    if not plan_row:
        frappe.throw("Abschlagsplan-Zeile nicht gefunden oder Plan wurde parallel geändert.")
    if plan.get("modus") != MODUS_ABSCHLAGSPLAN:
        frappe.throw("Die ausgewählte Zeile gehört nicht zu einem Abschlagsplan.")
    if plan.get("status") == "Abgerechnet":
        frappe.throw("Der ausgewählte Abschlagsplan ist bereits abgerechnet.")
    if plan.get("lieferant") != row.get("party"):
        frappe.throw("Lieferant der Bankzeile passt nicht zum Abschlagsplan.")
    _amount_by_payment, amount_by_row = _active_allocation_amounts(plan)
    remaining_amount = flt(plan_row.get("betrag")) - flt(amount_by_row.get(plan_row.name))
    if remaining_amount <= _AMOUNT_EPSILON:
        frappe.throw("Diese Abschlagsplan-Zeile ist bereits vollständig bezahlt.")
    if flt(row.get("betrag")) > remaining_amount + _AMOUNT_EPSILON:
        frappe.throw(
            f"Die Bankzeile übersteigt den offenen Restbetrag der Plan-Zeile "
            f"({remaining_amount:.2f} €)."
        )
    if getattr(bt, "bank_account", None) and plan.get("bank_account") and plan.bank_account != bt.bank_account:
        frappe.throw("Bankkonto der Bankzeile passt nicht zum Abschlagsplan.")

    expected_cc = _resolve_expected_cost_center_for_bt(
        bt,
        require_property=True,
        for_update=True,
    )
    if expected_cc and plan.get("cost_center") and plan.cost_center != expected_cc:
        frappe.throw("Kostenstelle der Bankzeile passt nicht zum Abschlagsplan.")

    pe = create_standalone_payment_entry(
        bt=bt,
        party_type="Supplier",
        party=row.party,
        remarks=remarks or row.get("verwendungszweck") or row.get("auftraggeber") or None,
    )
    target_amount = flt(row.betrag)
    reconcile_created_voucher_or_rollback(bt, "Payment Entry", pe.name, target_amount)
    allocation_result = record_payment_allocation(
        plan_name=plan.name,
        plan_row_name=plan_row.name,
        payment_entry=pe.name,
        allocated_amount=target_amount,
        bank_transaction=bt.name,
        posting_date=row.get("buchungstag"),
    )

    row.db_set("payment_entry", pe.name)
    _set_row_payment_document(row, "Payment Entry", pe.name)
    row.db_set("row_status", "success")
    row.db_set(
        "auto_match_message",
        f"Abschlag zugeordnet: {plan.name} Zeile {plan_row.idx}, "
        f"{target_amount:.2f} €; Rest {allocation_result['remaining_amount']:.2f} €",
    )
    _recompute_doc_status(docname)
    _refresh_and_persist_saldo(docname)

    return {
        "ok": True,
        "payment_entry": pe.name,
        "bank_transaction": bt.name,
        "zahlungsplan": plan.name,
        "row_idx": plan_row.idx,
        "plan_row": plan_row.name,
        "allocation": allocation_result,
    }


@frappe.whitelist()
def create_standalone_payment_for_row(
    docname: str,
    row_name: str,
    party_type: Optional[str] = None,
    party: Optional[str] = None,
    remarks: Optional[str] = None,
) -> Dict[str, Any]:
    """Standalone Payment Entry: kompletter BT-Betrag als unallocated.

    Wird z.B. genutzt wenn ein Mieter eine Vorauszahlung tätigt und die
    zugehörige Rechnung erst später erstellt wird. Der PE bleibt komplett
    unallocated und kann später manuell auf eine konkrete Rechnung verteilt
    werden.
    """
    from hausverwaltung.hausverwaltung.utils.payment_auto_match import (
        create_standalone_payment_entry,
        reconcile_created_voucher_or_rollback,
    )

    doc, row, bt = _row_with_unreconciled_bt(docname, row_name)

    effective_party_type = party_type or row.get("party_type")
    effective_party = party or row.get("party")
    pe = create_standalone_payment_entry(
        bt=bt,
        party_type=effective_party_type,
        party=effective_party,
        remarks=remarks,
    )
    target_amount = flt(row.betrag)
    reconcile_created_voucher_or_rollback(bt, "Payment Entry", pe.name, target_amount)

    row.db_set("payment_entry", pe.name)
    _set_row_payment_document(row, "Payment Entry", pe.name)
    row.db_set("row_status", "success")

    # Bei Lieferanten-Auszahlungen mit aktivem Abschlagsplan: PE direkt mit
    # passender Plan-Zeile verknüpfen, damit Mama nicht hinterher manuell
    # verlinken muss. Year-End-Reconciliation funktioniert weiter über
    # unallocated_amount, ist also unabhängig von dieser Verknüpfung.
    abschlag_match = None
    if (
        effective_party_type == "Supplier"
        and effective_party
        and row.get("richtung") == "Ausgang"
    ):
        try:
            from hausverwaltung.hausverwaltung.doctype.zahlungsplan.zahlungsplan import (
                link_payment_entry_to_abschlagsplan_row,
            )
            abschlag_match = link_payment_entry_to_abschlagsplan_row(
                supplier=effective_party,
                posting_date=row.get("buchungstag"),
                amount=target_amount,
                payment_entry=pe.name,
                bank_transaction=bt.name,
            )
        except Exception:
            frappe.log_error(
                frappe.get_traceback(),
                f"Bankauszug Import: Abschlagsplan-Verknüpfung fehlgeschlagen ({docname}/{row.name})",
            )

    msg = f"Manuell verbucht: Standalone Payment Entry über {target_amount:.2f} € (unallocated)"
    if abschlag_match:
        msg += (
            f" · verlinkt mit Abschlagsplan {abschlag_match['plan']} "
            f"Zeile {abschlag_match['row_idx']} ({abschlag_match['faelligkeitsdatum']})"
        )
    row.db_set("auto_match_message", msg)
    _recompute_doc_status(docname)
    _refresh_and_persist_saldo(docname)
    return {"ok": True, "payment_entry": pe.name}


def _internal_transfer_shape(bt, other_bank_account: str) -> dict[str, Any]:
    """Expected Payment Entry shape for an internal transfer from this BT side."""
    current_gl = frappe.db.get_value("Bank Account", bt.bank_account, "account")
    other_gl = frappe.db.get_value("Bank Account", other_bank_account, "account")
    if not current_gl or not other_gl:
        return {}

    deposit = flt(getattr(bt, "deposit", 0))
    withdrawal = flt(getattr(bt, "withdrawal", 0))
    if deposit > 0 and withdrawal == 0:
        paid_from = other_gl
        paid_to = current_gl
        amount = deposit
    elif withdrawal > 0 and deposit == 0:
        paid_from = current_gl
        paid_to = other_gl
        amount = withdrawal
    else:
        return {}
    return {"paid_from": paid_from, "paid_to": paid_to, "amount": amount}


def _payment_entry_matches_internal_transfer(pe_name: str, shape: dict[str, Any]) -> bool:
    if not pe_name or not shape:
        return False
    pe = frappe.db.get_value(
        "Payment Entry",
        pe_name,
        ["name", "docstatus", "payment_type", "paid_from", "paid_to", "paid_amount", "received_amount"],
        as_dict=True,
        for_update=True,
    )
    if not pe:
        return False
    return (
        int(pe.get("docstatus") or 0) == 1
        and pe.get("payment_type") == "Internal Transfer"
        and pe.get("paid_from") == shape.get("paid_from")
        and pe.get("paid_to") == shape.get("paid_to")
        and _amounts_equal(pe.get("paid_amount"), shape.get("amount"))
        and _amounts_equal(pe.get("received_amount"), shape.get("amount"))
    )


def _find_internal_transfer_import_counterpart(
    *,
    row,
    bt,
    other_bank_account: str,
    require_payment_entry: bool,
) -> dict[str, Any] | None:
    """Find a proven own-account counter-entry, never just an equal tenant receipt."""
    if not row.get("buchungstag") or not row.get("richtung"):
        return None
    opposite_direction = "Eingang" if row.get("richtung") == "Ausgang" else "Ausgang"
    amount = flt(row.get("betrag"))
    if amount <= 0:
        return None

    # An existing submitted Internal Transfer supplies explicit account evidence
    # below. An unbooked row needs reciprocal statement IBANs instead; equal
    # amounts/dates on another company account are not evidence of a transfer.
    own_iban = None
    iban_filter = ""
    if not require_payment_entry:
        source_bank = frappe.get_doc("Bank Account", bt.bank_account, for_update=True)
        other_bank = frappe.get_doc("Bank Account", other_bank_account, for_update=True)
        own_iban = _normalize_iban(source_bank.get("iban"))
        other_iban = _normalize_iban(other_bank.get("iban"))
        if (
            not own_iban or not other_iban
            or _normalize_iban(row.get("iban")) != other_iban
            or _normalize_iban(bt.get("bank_party_iban")) != other_iban
        ):
            return None
        iban_filter = """
            AND UPPER(REPLACE(TRIM(COALESCE(r.iban, '')), ' ', '')) = %(own_iban)s
            AND UPPER(REPLACE(TRIM(COALESCE(b.bank_party_iban, '')), ' ', '')) = %(own_iban)s
        """

    payment_filter = (
        "AND r.payment_entry IS NOT NULL AND r.payment_entry != ''"
        if require_payment_entry
        else "AND (r.payment_entry IS NULL OR r.payment_entry = '')"
    )
    rows = frappe.db.sql(
        f"""
        SELECT
            r.name,
            r.parent,
            r.bank_transaction,
            r.payment_entry,
            r.buchungstag,
            r.party_type,
            r.party,
            r.customer_payments,
            r.iban,
            b.party_type AS bt_party_type,
            b.party AS bt_party,
            b.bank_party_iban AS bt_iban
        FROM `tabBankauszug Import Row` r
        INNER JOIN `tabBankauszug Import` p ON p.name = r.parent
        INNER JOIN `tabBank Transaction` b ON b.name = r.bank_transaction
        WHERE
            r.name != %(row_name)s
            AND p.bank_account = %(other_bank_account)s
            AND r.richtung = %(opposite_direction)s
            AND ABS(r.betrag - %(amount)s) < 0.005
            AND r.buchungstag BETWEEN %(date_from)s AND %(date_to)s
            AND r.bank_transaction IS NOT NULL
            AND r.bank_transaction != ''
            AND b.bank_account = p.bank_account
            AND b.docstatus = 1
            AND COALESCE(r.party_type, '') = ''
            AND COALESCE(r.party, '') = ''
            AND COALESCE(b.party_type, '') = ''
            AND COALESCE(b.party, '') = ''
            AND (r.customer_payments IS NULL OR r.customer_payments = '' OR r.customer_payments = '[]')
            AND (r.journal_entry IS NULL OR r.journal_entry = '')
            AND (r.payment_document IS NULL OR r.payment_document = '' OR r.payment_document_type = 'Payment Entry')
            {payment_filter}
            {iban_filter}
        ORDER BY ABS(DATEDIFF(r.buchungstag, %(posting_date)s)) ASC, r.modified DESC
        LIMIT 2
        FOR UPDATE
        """,
        {
            "row_name": row.name,
            "other_bank_account": other_bank_account,
            "opposite_direction": opposite_direction,
            "amount": amount,
            "own_iban": own_iban,
            "date_from": add_days(getdate(row.get("buchungstag")), -3),
            "date_to": add_days(getdate(row.get("buchungstag")), 3),
            "posting_date": getdate(row.get("buchungstag")),
        },
        as_dict=True,
    )
    rows = [
        candidate for candidate in rows
        if not any(candidate.get(field) for field in ("party_type", "party", "bt_party_type", "bt_party"))
        and candidate.get("customer_payments") in (None, "", "[]", [])
        and (require_payment_entry or (
            _normalize_iban(candidate.get("iban")) == own_iban
            and _normalize_iban(candidate.get("bt_iban")) == own_iban
        ))
    ]
    if len(rows) > 1:
        candidate_names = ", ".join(row.get("name") or "?" for row in rows)
        frappe.throw(
            "Interne Umbuchung ist mehrdeutig: Mehrere mögliche Gegenzeilen "
            f"passen zu Betrag, Richtung, Bankkonto und Datumsfenster "
            f"({candidate_names}). Bitte die Gegenzeile(n) zuerst eindeutig "
            "zuordnen oder den Zeitraum bereinigen."
        )
    if not rows:
        return None

    candidate = rows[0]
    shape = _internal_transfer_shape(bt, other_bank_account)
    if require_payment_entry and not _payment_entry_matches_internal_transfer(candidate.payment_entry, shape):
        frappe.throw(
            f"Die mögliche Gegenzeile {candidate.name} verweist auf Payment Entry "
            f"{candidate.payment_entry}, dessen Konten/Betrag nicht zu dieser "
            "internen Umbuchung passen. Es wird kein zweiter Beleg erzeugt."
        )
    return candidate


def _link_internal_transfer_counterpart_row(
    *,
    source_row,
    source_bt,
    other_bank_account: str,
    payment_entry: str,
) -> dict[str, Any] | None:
    """Mark/reconcile the opposite import row with the same Internal Transfer PE."""
    candidate = _find_internal_transfer_import_counterpart(
        row=source_row,
        bt=source_bt,
        other_bank_account=other_bank_account,
        require_payment_entry=False,
    )
    if not candidate:
        return None

    bt = frappe.get_doc(
        "Bank Transaction",
        candidate.bank_transaction,
        for_update=True,
    )
    if bt.get("payment_entries"):
        return None

    from hausverwaltung.hausverwaltung.utils.payment_auto_match import (
        reconcile_created_voucher_or_rollback,
    )

    reconcile_created_voucher_or_rollback(
        bt,
        "Payment Entry",
        payment_entry,
        flt(source_row.get("betrag")),
        savepoint_name="bankimport_internal_transfer_counterpart",
        voucher_created_here=False,
    )
    peer_row = frappe.get_doc(
        "Bankauszug Import Row",
        candidate.name,
        for_update=True,
    )
    peer_row.db_set("payment_entry", payment_entry)
    _set_row_payment_document(peer_row, "Payment Entry", payment_entry)
    peer_row.db_set("row_status", "success")
    peer_row.db_set(
        "auto_match_message",
        f"Interne Umbuchung: Gegenbuchung zu {source_row.name}, Payment Entry {payment_entry}",
    )
    _recompute_doc_status(candidate.parent)
    _refresh_and_persist_saldo(candidate.parent)
    return {
        "row": candidate.name,
        "import": candidate.parent,
        "bank_transaction": candidate.bank_transaction,
    }


@frappe.whitelist()
def create_internal_transfer_for_row(
    docname: str,
    row_name: str,
    other_bank_account: str,
    remarks: Optional[str] = None,
) -> Dict[str, Any]:
    """Bucht eine party-lose Bankzeile als Payment Entry / Internal Transfer."""
    from hausverwaltung.hausverwaltung.utils.payment_auto_match import (
        create_internal_transfer_payment_entry,
        reconcile_created_voucher_or_rollback,
    )

    _doc, row, bt = _row_with_unreconciled_bt(
        docname,
        row_name,
        create_missing_bank_transaction=True,
        allow_missing_party=1,
        additional_bank_accounts=[other_bank_account],
    )

    target_amount = flt(row.betrag)
    existing = _find_internal_transfer_import_counterpart(
        row=row,
        bt=bt,
        other_bank_account=other_bank_account,
        require_payment_entry=True,
    )
    if existing:
        pe_name = existing.payment_entry
        reconcile_created_voucher_or_rollback(
            bt,
            "Payment Entry",
            pe_name,
            target_amount,
            voucher_created_here=False,
        )
        counterpart = {
            "row": existing.name,
            "import": existing.parent,
            "bank_transaction": existing.bank_transaction,
            "reused": True,
        }
    else:
        # Ambiguität vor dem Erzeugen/Buchen eines neuen Payment Entry erkennen.
        # Die Link-Funktion prüft später erneut, um zwischenzeitliche Änderungen
        # nicht stillschweigend zu übernehmen.
        _find_internal_transfer_import_counterpart(
            row=row,
            bt=bt,
            other_bank_account=other_bank_account,
            require_payment_entry=False,
        )
        pe = create_internal_transfer_payment_entry(
            bt=bt,
            other_bank_account=other_bank_account,
            remarks=remarks or row.get("verwendungszweck") or row.get("auftraggeber") or None,
        )
        pe_name = pe.name
        reconcile_created_voucher_or_rollback(bt, "Payment Entry", pe_name, target_amount)
        counterpart = _link_internal_transfer_counterpart_row(
            source_row=row,
            source_bt=bt,
            other_bank_account=other_bank_account,
            payment_entry=pe_name,
        )

    row.db_set("payment_entry", pe_name)
    _set_row_payment_document(row, "Payment Entry", pe_name)
    row.db_set("row_status", "success")
    row.db_set(
        "auto_match_message",
        f"Interne Umbuchung: {target_amount:.2f} € mit {other_bank_account}"
        + (" · bestehender Payment Entry wiederverwendet" if existing else ""),
    )
    _recompute_doc_status(docname)
    _refresh_and_persist_saldo(docname)
    return {
        "ok": True,
        "payment_entry": pe_name,
        "other_bank_account": other_bank_account,
        "counterpart": counterpart,
        "reused": bool(existing),
    }


@frappe.whitelist()
def create_journal_entry_for_row(
    docname: str,
    row_name: str,
    account: Optional[str] = None,
    cost_center: Optional[str] = None,
    remarks: Optional[str] = None,
    splits: Optional[str] = None,
    wertstellungsdatum: Optional[str] = None,
) -> Dict[str, Any]:
    """Journal Entry: Bank-Konto vs. ein oder mehrere Gegenkonten.

    Eingang: Bank Soll, Gegenkonten Haben.
    Ausgang: Bank Haben, Gegenkonten Soll.

    ``splits`` (JSON-Array oder Liste): ``[{account, cost_center?, amount}, ...]``.
    Summe muss dem BT-Betrag entsprechen. Wenn ``splits`` leer ist, wird der
    Single-Account-Modus mit ``account`` + ``cost_center`` genutzt.
    ``wertstellungsdatum`` landet auf ``custom_wertstellungsdatum`` des Journal
    Entry; ohne UI-Wert wird der Buchungstag der Bankzeile verwendet.

    Use-Case: Bankgebühren, Eigentümer-Entnahmen, manuelle Korrekturen — und
    Splits wie „Hauptbetrag + Bankgebühr in einem Vorgang".
    """
    import json as _json
    from hausverwaltung.hausverwaltung.utils.payment_auto_match import (
        create_journal_entry_for_bt,
        reconcile_created_voucher_or_rollback,
    )

    doc, row, bt = _row_with_unreconciled_bt(
        docname,
        row_name,
        create_missing_bank_transaction=True,
        allow_missing_party=1,
    )

    parsed_splits = None
    if splits:
        if isinstance(splits, str):
            try:
                parsed_splits = _json.loads(splits)
            except Exception:
                frappe.throw("Ungültiges Splits-Format (kein gültiges JSON).")
        else:
            parsed_splits = splits
        if not isinstance(parsed_splits, list) or not parsed_splits:
            frappe.throw("Splits muss eine nicht-leere Liste sein.")

    je = create_journal_entry_for_bt(
        bt=bt,
        account=account,
        cost_center=cost_center,
        splits=parsed_splits,
        remarks=remarks,
        wertstellungsdatum=wertstellungsdatum or row.get("buchungstag"),
        allow_company_default_cost_center=True,
    )
    target_amount = flt(row.betrag)
    reconcile_created_voucher_or_rollback(bt, "Journal Entry", je.name, target_amount)

    row.db_set("journal_entry", je.name)
    _set_row_payment_document(row, "Journal Entry", je.name)
    row.db_set("row_status", "success")
    if parsed_splits:
        accs = ", ".join((s.get("account") or "") for s in parsed_splits)
        message = (
            f"Buchungssatz: {target_amount:.2f} € auf {len(parsed_splits)} Konten ({accs})"
        )
    else:
        message = f"Buchungssatz: {target_amount:.2f} € gegen {account}"
    row.db_set("auto_match_message", message)
    _recompute_doc_status(docname)
    _refresh_and_persist_saldo(docname)
    return {"ok": True, "journal_entry": je.name}


# ---------------------------------------------------------------------------
# Kreditvertrag-Match (manuelle Fallback-Aktion)
# ---------------------------------------------------------------------------


@frappe.whitelist()
@with_display_titles
def get_open_kreditraten_for_row(docname: str, row_name: str) -> Dict[str, Any]:
    """Liefert die Kandidatenliste offener Kreditraten für eine Bankimport-Zeile.

    Server holt sich Bankkonto/Buchungsdatum/Betrag/Supplier selbst aus
    Row + Bank Transaction — UI übergibt nur docname + row_name (verhindert
    Parameter-Drift zwischen UI und Server-Match).
    """
    from hausverwaltung.hausverwaltung.doctype.kreditvertrag.kreditvertrag import (
        _extract_loan_match_hints,
        _find_kreditvertraege_for_statement,
        _loan_hints_are_complete,
        get_open_rates_for_match,
    )

    doc = frappe.get_doc("Bankauszug Import", docname)
    if not frappe.has_permission("Bankauszug Import", "read", doc=doc):
        frappe.throw("Keine Berechtigung.")
    row = _get_row_by_name(doc, row_name)
    bt = _transient_bt_for_row(doc, row)

    supplier = row.get("party") if row.get("party_type") == "Supplier" else None
    candidates = get_open_rates_for_match(
        bank_account=bt.bank_account,
        posting_date=bt.date,
        amount=row.get("betrag"),
        supplier=supplier,
        reference_text=row.get("verwendungszweck"),
    )

    # Statement-Hint: kann die Rate direkt aus dem Verwendungszweck angelegt werden?
    # Fall: keine vorhandene Planrate, aber "AZ … Tilgung X Zinsen Y" steht im
    # Verwendungszweck UND genau ein Kreditvertrag (Bankkonto + Vertragsnummer=AZ)
    # passt. Dann kann der Dialog die Rate anlegen+buchen (statement-getrieben).
    statement_hints = _extract_loan_match_hints(row.get("verwendungszweck"))
    can_create_from_statement = False
    statement_kreditvertrag = None
    if row.get("richtung") == "Ausgang" and _loan_hints_are_complete(statement_hints):
        contracts = _find_kreditvertraege_for_statement(
            bank_account=bt.bank_account,
            vertragsnummer=statement_hints["vertragsnummer"],
            supplier=supplier,
        )
        if len(contracts) == 1:
            can_create_from_statement = True
            statement_kreditvertrag = contracts[0].name

    return {
        "bank_account": bt.bank_account,
        "bank_transaction": row.get("bank_transaction"),
        "posting_date": str(bt.date),
        "amount": flt(row.betrag),
        "supplier": supplier,
        "candidates": candidates,
        "statement_hints": statement_hints,
        "can_create_from_statement": can_create_from_statement,
        "kreditvertrag": statement_kreditvertrag,
    }


@frappe.whitelist()
def assign_kreditrate_to_bank_row(
    docname: str,
    row_name: str,
    kreditvertrag: str,
    rate_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Manuelle Zuordnung: erzeugt JE für die ausgewählte Rate und verlinkt alles.

    Wird vom „Kreditrate zuordnen"-Dialog im Bankimport gerufen. Server
    leitet alle Match-Parameter aus der Row/BT ab (UI darf nicht überschreiben).
    """
    from hausverwaltung.hausverwaltung.doctype.kreditvertrag.kreditvertrag import (
        assign_kreditrate,
    )

    if not rate_name:
        frappe.throw(
            "Keine Kreditrate ausgewählt. Bitte den Dialog neu laden und eine Planzeile auswählen."
        )

    doc, row, bt = _row_with_unreconciled_bt(docname, row_name)
    if row.get("richtung") != "Ausgang":
        frappe.throw("Kreditraten-Buchung ist nur für Ausgänge möglich.")

    result = assign_kreditrate(
        kreditvertrag=kreditvertrag,
        rate_name=rate_name,
        bank_account=bt.bank_account,
        posting_date=bt.date,
        amount=row.get("betrag"),
        bank_transaction=bt.name,
    )

    je_name = result["journal_entry"]
    row.db_set("journal_entry", je_name)
    _set_row_payment_document(row, "Journal Entry", je_name)
    row.db_set("row_status", "success")
    row.db_set(
        "auto_match_message",
        (
            f"Kreditrate manuell gebucht: {result['kreditvertrag']} "
            f"Zeile {result['row_idx']} → {je_name}"
        ),
    )
    _recompute_doc_status(docname)
    _refresh_and_persist_saldo(docname)
    return {
        "ok": True,
        "journal_entry": je_name,
        "kreditvertrag": result["kreditvertrag"],
        "row_idx": result["row_idx"],
    }


@frappe.whitelist()
def book_kreditrate_from_statement_for_row(
    docname: str, row_name: str, expected_contract: Optional[str] = None
) -> Dict[str, Any]:
    """Legt eine Kreditrate aus dem Kontoauszug-Verwendungszweck an und bucht sie.

    Für den Fall, dass noch keine Planrate existiert (z.B. Darlehen ohne erfassten
    Tilgungsplan): nutzt den Statement-Hint (AZ + Tilgung + Zinsen). Bei genau
    einem passenden Vertrag (Bankkonto + Vertragsnummer=AZ) legt
    ``link_bank_transaction_to_kreditvertrag_rate`` die Rate an, erzeugt den JE mit
    Zins-/Tilgungs-Split und reconciled die Bank Transaction (inkl. Savepoint-
    Rollback). Spiegelt die Logik des Auto-Match-Loops in ``create_bank_transactions``
    für eine einzelne, bereits importierte Zeile.
    """
    from hausverwaltung.hausverwaltung.doctype.kreditvertrag.kreditvertrag import (
        _create_or_book_rate_from_statement,
        link_bank_transaction_to_kreditvertrag_rate,
    )

    doc, row, bt = _row_with_unreconciled_bt(docname, row_name)
    if row.get("richtung") != "Ausgang":
        frappe.throw("Kreditraten-Buchung ist nur für Ausgänge möglich.")

    match = _create_or_book_rate_from_statement if expected_contract else link_bank_transaction_to_kreditvertrag_rate
    result = match(
        bank_account=bt.bank_account,
        posting_date=bt.date,
        amount=row.get("betrag"),
        bank_transaction=bt.name,
        supplier=row.get("party") if row.get("party_type") == "Supplier" else None,
        reference_text=row.get("verwendungszweck"),
        **({"expected_contract": expected_contract} if expected_contract else {}),
    )

    if result and result.get("match_count") == 1:
        je_name = result["journal_entry"]
        row.db_set("journal_entry", je_name)
        _set_row_payment_document(row, "Journal Entry", je_name)
        row.db_set("row_status", "success")
        if result.get("created_from_statement"):
            msg = (
                f"Kreditrate aus Kontoauszug angelegt und gebucht: "
                f"{result['kreditvertrag']} Zeile {result['row_idx']} → {je_name}"
            )
        else:
            msg = (
                f"Kreditrate gebucht: {result['kreditvertrag']} "
                f"Zeile {result['row_idx']} → {je_name}"
            )
        row.db_set("auto_match_message", msg)
        _recompute_doc_status(docname)
        _refresh_and_persist_saldo(docname)
        return {
            "ok": True,
            "journal_entry": je_name,
            "kreditvertrag": result["kreditvertrag"],
            "row_idx": result["row_idx"],
            "created_from_statement": bool(result.get("created_from_statement")),
        }

    # Kein eindeutiges Ergebnis (blocked / 0 / >1 Treffer) — kein Throw, damit der
    # Dialog die Begründung anzeigen kann.
    message = (result.get("message") if result else None) or (
        "Keine eindeutige Kreditrate aus dem Kontoauszug ableitbar — bitte "
        "Kreditvertrag (Vertragsnummer = AZ) und Verwendungszweck prüfen."
    )
    return {
        "ok": False,
        "blocked": bool(result and result.get("blocked")),
        "match_count": (result.get("match_count") if result else 0) or 0,
        "message": message,
    }
