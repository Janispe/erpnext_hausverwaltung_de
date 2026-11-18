import unittest
from unittest.mock import patch

import frappe

from hausverwaltung.hausverwaltung.doctype.mietvertrag import mietvertrag
from hausverwaltung.hausverwaltung.utils.betriebskostenregelung import (
	BK_REGELUNG_PAUSCHALE,
	BK_REGELUNG_VORAUSZAHLUNG,
)


class TestMietvertrag(unittest.TestCase):
	def _submitted_doc(self, **values):
		return frappe.get_doc({
			"doctype": "Mietvertrag",
			"name": "MV-SUBMITTED",
			"docstatus": 1,
			"wohnung": "WHG-1",
			"kunde": "CUST-1",
			"von": "2026-01-01",
			"bis": "2026-12-31",
			**values,
		})

	def test_submitted_contract_extension_rejects_overlap_with_successor(self):
		doc = self._submitted_doc(bis="2027-01-31")
		with patch.object(doc, "_validate_customer_mietvertrag_invariant"), \
			patch.object(mietvertrag.frappe.db, "sql", side_effect=[
				[], [frappe._dict(name="MV-SUCCESSOR", von="2027-01-01", bis=None)],
			]), self.assertRaisesRegex(frappe.ValidationError, "überschneidet.*MV-SUCCESSOR"):
			doc.before_update_after_submit()

	def test_submitted_contract_cannot_be_ended_before_it_started(self):
		# This regression exercises the real submit-update hook and validation
		# without loading DocType metadata or requiring a database fixture.
		doc = object.__new__(mietvertrag.Mietvertrag)
		doc.__dict__.update(
			name="MV-SUBMITTED", docstatus=1, wohnung="WHG-1", kunde="CUST-1",
			von="2026-01-01", bis="2025-12-31", mieterwechsel=None,
			mieter=[], kontoverbindungen=[], betriebskostenregelungen=[],
		)
		with patch.object(doc, "_validate_customer_mietvertrag_invariant"), \
			patch.object(doc, "_validate_wohnung_contract_period"), \
			patch.object(doc, "_sort_betriebskostenregelungen"), \
			patch.object(mietvertrag, "_get_wohnung_immobilie", return_value="IMM-1"), \
			patch.object(mietvertrag, "_build_mietvertrag_display_title", return_value="Contract"), \
			self.assertRaisesRegex(frappe.ValidationError, "Vertragsende.*Vertragsbeginn"):
			doc.before_update_after_submit()

	def test_submitted_contract_bk_rule_rejects_advance_during_flat_rate(self):
		doc = self._submitted_doc(
			betriebskostenregelungen=[{"gueltig_von": "2026-01-01", "abrechnungsart": BK_REGELUNG_PAUSCHALE}],
			betriebskosten=[{"von": "2026-01-01", "miete": 150}],
		)
		with patch.object(doc, "_validate_customer_mietvertrag_invariant"), \
			patch.object(doc, "_validate_wohnung_contract_period"), \
			patch.object(mietvertrag, "_get_wohnung_immobilie", return_value="IMM-1"), \
			patch.object(mietvertrag, "_build_mietvertrag_display_title", return_value="Contract"), \
			self.assertRaisesRegex(frappe.ValidationError, "keine BK-Vorauszahlung"):
			doc.before_update_after_submit()

	def test_submitted_contract_rejects_non_partner_bank_contact(self):
		doc = self._submitted_doc(
			mieter=[{"mieter": "CONTACT-ALLOWED", "rolle": "Hauptmieter"}],
			kontoverbindungen=[{"kontakt": "CONTACT-OTHER"}],
		)
		with patch.object(doc, "_validate_customer_mietvertrag_invariant"), \
			patch.object(doc, "_validate_wohnung_contract_period"), \
			patch.object(mietvertrag, "_get_wohnung_immobilie", return_value="IMM-1"), \
			patch.object(mietvertrag, "_build_mietvertrag_display_title", return_value="Contract"), \
			self.assertRaisesRegex(frappe.ValidationError, "kein Vertragspartner"):
			doc.before_update_after_submit()

	def test_submitted_contract_allows_valid_bk_switch_and_sorts_staffels(self):
		doc = self._submitted_doc(
			betriebskostenregelungen=[
				{"gueltig_von": "2026-07-01", "abrechnungsart": BK_REGELUNG_VORAUSZAHLUNG},
				{"gueltig_von": "2026-01-01", "abrechnungsart": BK_REGELUNG_PAUSCHALE},
			],
			betriebskosten=[{"von": "2026-07-01", "miete": 150}],
			miete=[{"von": "2026-07-01", "miete": 650}, {"von": "2026-01-01", "miete": 500}],
		)
		with patch.object(doc, "_validate_customer_mietvertrag_invariant"), \
			patch.object(doc, "_validate_wohnung_contract_period"), \
			patch.object(mietvertrag, "_get_wohnung_immobilie", return_value="IMM-1"), \
			patch.object(mietvertrag, "_build_mietvertrag_display_title", return_value="Contract"):
			doc.before_update_after_submit()
		self.assertEqual([str(row.von) for row in doc.miete], ["2026-01-01", "2026-07-01"])
		self.assertEqual([str(row.gueltig_von) for row in doc.betriebskostenregelungen], ["2026-01-01", "2026-07-01"])

	def _regelungs_doc(self, rules, bk_rows=None):
		doc = frappe._dict(
			von="2026-01-01",
			bis="2026-12-31",
			betriebskostenregelungen=[frappe._dict(row) for row in rules],
			betriebskosten=[frappe._dict(row) for row in (bk_rows or [])],
		)
		doc._staffelbetrag_am = mietvertrag.Mietvertrag._staffelbetrag_am.__get__(doc)
		return doc

	def test_bk_regelung_accepts_gross_to_advance_switch(self):
		doc = self._regelungs_doc(
			[
				{"gueltig_von": "2026-01-01", "abrechnungsart": BK_REGELUNG_PAUSCHALE},
				{"gueltig_von": "2026-07-01", "abrechnungsart": BK_REGELUNG_VORAUSZAHLUNG},
			],
			[{"von": "2026-07-01", "miete": 150}],
		)

		mietvertrag.Mietvertrag._validate_betriebskostenregelungen(doc)

	def test_bk_regelung_rejects_advance_amount_during_flat_rate(self):
		doc = self._regelungs_doc(
			[{"gueltig_von": "2026-01-01", "abrechnungsart": BK_REGELUNG_PAUSCHALE}],
			[{"von": "2026-01-01", "miete": 150}],
		)

		with self.assertRaisesRegex(frappe.ValidationError, "keine BK-Vorauszahlung"):
			mietvertrag.Mietvertrag._validate_betriebskostenregelungen(doc)

	def test_bk_regelung_rejects_midmonth_change(self):
		doc = self._regelungs_doc(
			[
				{"gueltig_von": "2026-01-01", "abrechnungsart": BK_REGELUNG_PAUSCHALE},
				{"gueltig_von": "2026-07-15", "abrechnungsart": BK_REGELUNG_VORAUSZAHLUNG},
			]
		)

		with self.assertRaisesRegex(frappe.ValidationError, "Monatsersten"):
			mietvertrag.Mietvertrag._validate_betriebskostenregelungen(doc)

	def test_build_display_title_uses_address_unit_start_and_current_tenant(self):
		def get_value(doctype, name, fields, as_dict=False):
			if doctype == "Wohnung":
				return frappe._dict({
					"immobilie": "IMM-1",
					"gebaeudeteil": "Vorderhaus",
					"name__lage_in_der_immobilie": "Vorderhaus, 2. OG links",
				})
			if doctype == "Immobilie":
				return frappe._dict({
					"adresse": "ADDR-1",
					"adresse_titel": "Leinestr. 6",
					"bezeichnung": "Leinestraße",
					"objekt": "Haus L",
					"name": "IMM-1",
				})
			if doctype == "Address":
				return "Leinestr.6"
			return None

		doc = frappe._dict(wohnung="WHG-1", immobilie="IMM-1", von="2012-03-01", mieter=[])
		with patch("frappe.db.get_value", side_effect=get_value), \
			 patch.object(mietvertrag, "get_hauptmieter_display_name", return_value="Frieler Franz"):
			value = mietvertrag._build_mietvertrag_display_title(doc)

		self.assertEqual(value, "Leinestr. 6 · VH · 2. OG links · seit 01.03.2012 — Frieler Franz")

	def test_compute_status_value_handles_future_running_and_past_contracts(self):
		with patch.object(mietvertrag, "today", return_value="2026-06-10"):
			self.assertEqual(mietvertrag._compute_status_value("2026-07-01", None), "Zukunft")
			self.assertEqual(mietvertrag._compute_status_value("2026-01-01", None), "Läuft")
			self.assertEqual(mietvertrag._compute_status_value("2025-01-01", "2026-06-09"), "Vergangenheit")
			self.assertEqual(mietvertrag._compute_status_value(None, "kein-datum"), "Läuft")

	def test_autoname_is_tenant_independent(self):
		doc = frappe.get_doc({
			"doctype": "Mietvertrag",
			"wohnung": "WHG-1",
			"von": "2026-03-01",
			"mieter": [{"mieter": "CONTACT-1", "rolle": "Hauptmieter"}],
		})

		with patch.object(mietvertrag, "make_document_name", return_value="MV-00365") as allocate:
			doc.autoname()

		allocate.assert_called_once_with("Mietvertrag")
		self.assertEqual(doc.name, "MV-00365")
		self.assertNotIn("CONTACT-1", doc.name)

	def test_sort_staffel_table_orders_valid_dates_and_moves_empty_dates_last(self):
		doc = frappe.get_doc({
			"doctype": "Mietvertrag",
			"wohnung": "WHG-1",
			"von": "2026-01-01",
			"miete": [
				{"von": None, "miete": 999},
				{"von": "2026-05-01", "miete": 650},
				{"von": "2026-01-01", "miete": 600},
			],
		})

		doc._sort_staffel_table_by_von("miete")

		self.assertEqual([row.von for row in doc.miete], ["2026-01-01", "2026-05-01", None])
		self.assertEqual([row.idx for row in doc.miete], [1, 2, 3])

	def test_bruttomiete_uses_last_applicable_staffels_at_bounded_stichtag(self):
		doc = frappe.get_doc({
			"doctype": "Mietvertrag",
			"wohnung": "WHG-1",
			"von": "2026-01-01",
			"miete": [
				{"von": "2026-01-01", "miete": 500},
				{"von": "2026-07-01", "miete": 700},
			],
			"betriebskosten": [{"von": "2026-01-01", "miete": 120}],
			"heizkosten": [
				{"von": "2025-01-01", "miete": 80},
				{"von": "2026-06-01", "miete": 90},
			],
			"untermietzuschlag": [{"von": "2026-01-01", "miete": 25}],
		})

		with patch.object(mietvertrag, "today", return_value="2026-06-10"):
			self.assertEqual(doc.aktuelle_nettokaltmiete, 500.0)
			self.assertEqual(doc.aktuelle_heizkosten, 90.0)
			self.assertEqual(doc.bruttomiete, 735.0)

	def test_validate_rejects_bank_account_contact_that_is_not_contract_partner(self):
		doc = frappe.get_doc({
			"doctype": "Mietvertrag",
			"wohnung": "WHG-1",
			"von": "2026-01-01",
			"mieter": [{"mieter": "CONTACT-ALLOWED", "rolle": "Hauptmieter"}],
			"kontoverbindungen": [{"kontakt": "CONTACT-OTHER"}],
		})

		with patch.object(doc, "is_new", return_value=False), \
			 patch.object(mietvertrag, "_get_wohnung_immobilie", return_value="IMM-1"), \
			 self.assertRaisesRegex(frappe.ValidationError, "kein Vertragspartner"):
			doc.validate()

	def test_validate_rejects_gesamter_zeitraum_staffel_that_spans_multiple_months(self):
		doc = frappe.get_doc({
			"doctype": "Mietvertrag",
			"wohnung": "WHG-1",
			"von": "2026-01-15",
			"bis": "2026-02-14",
			"miete": [{"von": "2026-01-15", "miete": 500, "art": "Gesamter Zeitraum"}],
		})

		with patch.object(doc, "is_new", return_value=False), \
			 patch.object(mietvertrag, "_get_wohnung_immobilie", return_value="IMM-1"), \
			 self.assertRaisesRegex(frappe.ValidationError, "muss innerhalb eines Monats liegen"):
			doc.validate()

	def test_validate_allows_gesamter_zeitraum_staffel_within_single_month(self):
		doc = frappe.get_doc({
			"doctype": "Mietvertrag",
			"wohnung": "WHG-1",
			"von": "2026-01-01",
			"bis": "2026-01-31",
			"miete": [{"von": "2026-01-01", "miete": 500, "art": "Gesamter Zeitraum"}],
		})

		with patch.object(doc, "is_new", return_value=False), \
			 patch.object(mietvertrag, "_get_wohnung_immobilie", return_value="IMM-1"):
			doc.validate()

		self.assertEqual(doc.status, mietvertrag._compute_status_value("2026-01-01", "2026-01-31"))
		self.assertEqual(doc.immobilie, "IMM-1")

	def test_existing_contract_keeps_its_customer_and_wohnung(self):
		doc = frappe.get_doc({
			"doctype": "Mietvertrag",
			"name": "MV-CURRENT",
			"wohnung": "WHG-1",
			"kunde": "CUST-1",
		})

		with patch.object(
			mietvertrag.frappe.db,
			"sql",
			side_effect=[
				[{"name": "CUST-1"}],
				[frappe._dict(kunde="CUST-1", wohnung="WHG-1")],
				[],
			],
		) as sql:
			doc._validate_customer_mietvertrag_invariant()

		self.assertEqual(sql.call_count, 3)

	def test_customer_cannot_be_reused_for_second_contract(self):
		doc = frappe.get_doc({
			"doctype": "Mietvertrag",
			"name": "MV-CURRENT",
			"wohnung": "WHG-2",
			"kunde": "CUST-1",
		})
		conflict = frappe._dict(name="MV-EXISTING", wohnung="WHG-1")

		with patch.object(
			mietvertrag.frappe.db,
			"sql",
			side_effect=[[{"name": "CUST-1"}], [], [conflict]],
		), self.assertRaisesRegex(
			frappe.ValidationError,
			"CUST-1.*MV-EXISTING.*zweiten Mietvertrag",
		):
			doc._validate_customer_mietvertrag_invariant()

	def test_existing_contract_cannot_change_customer(self):
		doc = frappe.get_doc({
			"doctype": "Mietvertrag",
			"name": "MV-CURRENT",
			"wohnung": "WHG-1",
			"kunde": "CUST-NEW",
		})

		with patch.object(
			mietvertrag.frappe.db,
			"sql",
			side_effect=[
				[{"name": "CUST-NEW"}],
				[frappe._dict(kunde="CUST-OLD", wohnung="WHG-1")],
			],
		), self.assertRaisesRegex(frappe.ValidationError, "darf nicht geändert werden"):
			doc._validate_customer_mietvertrag_invariant()

	def test_existing_customer_contract_cannot_change_wohnung(self):
		doc = frappe.get_doc({
			"doctype": "Mietvertrag",
			"name": "MV-CURRENT",
			"wohnung": "WHG-2",
			"kunde": "CUST-1",
		})

		with patch.object(
			mietvertrag.frappe.db,
			"sql",
			side_effect=[
				[{"name": "CUST-1"}],
				[frappe._dict(kunde="CUST-1", wohnung="WHG-1")],
			],
		), self.assertRaisesRegex(frappe.ValidationError, "WHG-1.*WHG-2"):
			doc._validate_customer_mietvertrag_invariant()

	def test_amendment_discards_copied_customer(self):
		doc = frappe.get_doc({
			"doctype": "Mietvertrag",
			"name": "MV-OLD-1",
			"amended_from": "MV-OLD",
			"wohnung": "WHG-1",
			"kunde": "CUST-OLD",
		})

		with patch.object(doc, "is_new", return_value=True):
			doc.before_validate()

		self.assertIsNone(doc.kunde)

	def test_validate_creation_via_process_rejects_wrong_process_type(self):
		doc = frappe.get_doc({
			"doctype": "Mietvertrag",
			"wohnung": "WHG-1",
			"von": "2026-01-01",
			"mieterwechsel": "PI-1",
		})
		process = frappe._dict(name="PI-1", prozess_typ="reparatur", payload_json="{}")

		with patch("frappe.db.exists", return_value=True), \
			 patch("frappe.db.get_value", return_value=process), \
			 self.assertRaisesRegex(frappe.ValidationError, "kein Mieterwechsel-Prozess"):
			doc._validate_creation_via_process()

	def test_validate_creation_via_process_rejects_payload_mismatch(self):
		doc = frappe.get_doc({
			"doctype": "Mietvertrag",
			"name": "MV-NEW",
			"wohnung": "WHG-1",
			"von": "2026-01-01",
			"mieterwechsel": "PI-1",
		})
		process = frappe._dict(
			name="PI-1",
			prozess_typ="mieterwechsel",
			payload_json='{"wohnung": "WHG-2", "einzugsdatum": "2026-01-01"}',
		)

		with patch("frappe.db.exists", return_value=True), \
			 patch("frappe.db.get_value", return_value=process), \
			 self.assertRaisesRegex(frappe.ValidationError, "dieselbe Wohnung"):
			doc._validate_creation_via_process()

	def test_paperless_tag_name_uses_wohnung_context_and_contract_start(self):
		value = mietvertrag._build_mietvertrag_tag_name(
			"IMM-1",
			"Vorderhaus, EG links",
			"WHG-1",
			"2026-01-01",
			"MV-1",
		)

		self.assertIn("Mietvertrag 2026-01-01", value)
		self.assertIn("EG links", value)

	def test_onload_persists_changed_status_without_touching_modified(self):
		doc = frappe.get_doc({
			"doctype": "Mietvertrag",
			"name": "MV-STATUS",
			"wohnung": "WHG-1",
			"von": "2026-01-01",
			"bis": "2026-06-09",
			"status": "Läuft",
		})

		with patch.object(doc, "is_new", return_value=False), \
			 patch.object(mietvertrag, "today", return_value="2026-06-10"), \
			 patch.object(doc, "db_set") as db_set:
			doc.onload()

		db_set.assert_called_once_with("status", "Vergangenheit", update_modified=False)
		self.assertEqual(doc.status, "Vergangenheit")

	def test_on_update_guards_against_recursive_name_sync(self):
		doc = frappe.get_doc({
			"doctype": "Mietvertrag",
			"name": "MV-RECURSIVE",
			"wohnung": "WHG-1",
			"von": "2026-01-01",
		})
		doc.flags.hv_syncing_names = True

		with patch.object(doc, "_sync_customer_name") as sync_customer:
			doc.on_update()

		sync_customer.assert_not_called()

	def test_sync_customer_name_creates_missing_linked_customer_and_updates_doc(self):
		doc = frappe.get_doc({
			"doctype": "Mietvertrag",
			"name": "MV-CUSTOMER",
			"wohnung": "WHG-1",
			"von": "2026-01-01",
			"mieter": [{"mieter": "CONTACT-1", "rolle": "Hauptmieter"}],
		})

		with patch.object(mietvertrag, "get_hauptmieter_last_names", return_value=["Mustermann"]), \
			patch.object(mietvertrag, "get_hauptmieter_display_name", return_value="Mustermann Max"), \
			patch.object(
				mietvertrag,
				"_build_contract_customer_docname",
				return_value="DEB-00001",
			), \
			patch.object(mietvertrag, "_build_customer_display_title", return_value="WHG-1 · seit 01.01.2026 — Mustermann Max"), \
			patch("frappe.db.exists", return_value=False), \
			patch(
				"hausverwaltung.hausverwaltung.utils.customer.get_or_create_customer",
				return_value="DEB-00001",
			) as get_or_create, \
			patch.object(doc, "db_set") as db_set:
			result = doc._sync_customer_name()

		get_or_create.assert_called_once_with(
			"DEB-00001",
			customer_name="Mustermann Max",
			reuse_existing=False,
			hv_display_title="WHG-1 · seit 01.01.2026 — Mustermann Max",
		)
		db_set.assert_called_once_with(
			"kunde",
			"DEB-00001",
			update_modified=False,
		)
		self.assertEqual(result, "DEB-00001")
		self.assertEqual(doc.kunde, "DEB-00001")

	def test_sync_customer_name_preserves_existing_customer_id_and_updates_display_name(self):
		doc = frappe.get_doc({
			"doctype": "Mietvertrag",
			"name": "MV-CUSTOMER",
			"wohnung": "WHG-1",
			"von": "2026-01-01",
			"kunde": "Alter Kunde",
			"mieter": [{"mieter": "CONTACT-1", "rolle": "Hauptmieter"}],
		})

		def exists(doctype, name, cache=False):
			return doctype == "Customer" and name == "Alter Kunde"

		def get_value(doctype, name, fieldname, cache=False, as_dict=False):
			if doctype == "Customer" and name == "Alter Kunde":
				return {"customer_name": "Alter Anzeigename", "hv_display_title": "Alter Titel"}
			return None

		with patch.object(mietvertrag, "get_hauptmieter_last_names", return_value=["Neuer Name"]), \
			patch.object(mietvertrag, "get_hauptmieter_display_name", return_value="Neuer Name Nora"), \
			patch.object(mietvertrag, "_build_customer_display_title", return_value="WHG-1 · seit 01.01.2026 — Neuer Name Nora"), \
			patch("frappe.db.exists", side_effect=exists), \
			patch("frappe.db.get_value", side_effect=get_value), \
			patch("frappe.db.set_value") as set_value:
			result = doc._sync_customer_name()

		set_value.assert_called_once_with(
			"Customer",
			"Alter Kunde",
			{
				"customer_name": "Neuer Name Nora",
				"hv_display_title": "WHG-1 · seit 01.01.2026 — Neuer Name Nora",
			},
			update_modified=False,
		)
		self.assertEqual(result, "Alter Kunde")
		self.assertEqual(doc.kunde, "Alter Kunde")

	def test_same_named_tenants_in_same_wohnung_get_distinct_customer_ids(self):
		first = frappe._dict(
			name="MV-2025-001",
			wohnung="WHG-1",
			mieter=[],
		)
		second = frappe._dict(
			name="MV-2026-017",
			wohnung="WHG-1",
			mieter=[],
		)
		with patch.object(
			mietvertrag,
			"get_hauptmieter_last_names",
			return_value=["Mustermann"],
		), patch.object(
			mietvertrag.customer_utils,
			"make_document_name",
			side_effect=["DEB-00001", "DEB-00002"],
		) as make_name:
			first_id = mietvertrag._build_contract_customer_docname(first)
			second_id = mietvertrag._build_contract_customer_docname(second)

		self.assertNotEqual(first_id, second_id)
		self.assertEqual(first_id, "DEB-00001")
		self.assertEqual(second_id, "DEB-00002")
		self.assertEqual(make_name.call_args_list, [unittest.mock.call("Customer"), unittest.mock.call("Customer")])

	def test_contract_customer_creation_never_reuses_existing_id(self):
		with patch("frappe.db.exists", return_value=True), \
			self.assertRaisesRegex(frappe.ValidationError, "nicht nachweisbar"):
			mietvertrag.customer_utils.get_or_create_customer(
				"DEB-00001",
				customer_name="Mustermann Max",
				reuse_existing=False,
			)

	def test_sync_display_title_updates_title_without_renaming_contract(self):
		doc = frappe.get_doc({
			"doctype": "Mietvertrag",
			"name": "Alter MV",
			"wohnung": "WHG-1",
			"von": "2026-01-01",
		})

		with patch.object(mietvertrag, "_build_mietvertrag_display_title", return_value="Leinestr. 6 · VH · EG · Muster"), \
			 patch.object(doc, "is_new", return_value=False), \
			 patch("frappe.db.exists", return_value=True), \
			 patch("frappe.db.get_value", return_value="Alter Titel"), \
			 patch.object(doc, "db_set") as db_set:
			result = doc._sync_display_title()

		db_set.assert_called_once_with(
			"bezeichnung",
			"Leinestr. 6 · VH · EG · Muster",
			update_modified=False,
		)
		self.assertEqual(result, "Leinestr. 6 · VH · EG · Muster")
		self.assertEqual(doc.name, "Alter MV")

	def test_vorauszahlung_slots_filters_by_date_sorts_by_idx_and_pads_missing_slots(self):
		doc = frappe.get_doc({
			"doctype": "Mietvertrag",
			"wohnung": "WHG-1",
			"von": "2026-01-01",
			"festbetraege": [
				{"idx": 3, "betrag": 30, "gueltig_von": "2026-01-01", "gueltig_bis": "2026-12-31"},
				{"idx": 1, "betrag": 10, "gueltig_von": "2026-01-01", "gueltig_bis": "2026-12-31"},
				{"idx": 2, "betrag": 20, "gueltig_von": "2026-07-01", "gueltig_bis": None},
				{"idx": 4, "betrag": 40, "gueltig_von": "2025-01-01", "gueltig_bis": "2025-12-31"},
			],
		})

		with patch.object(mietvertrag, "today", return_value="2026-06-10"):
			slots = doc.vorauszahlung_slots

		self.assertIsNone(slots[0])
		self.assertIn("10", slots[1])
		self.assertIn("€", slots[1])
		self.assertIn("30", slots[2])
		self.assertIn("€", slots[2])
		self.assertEqual(slots[3], "")
		self.assertEqual(slots[4], "")

	def test_update_statuses_for_list_updates_status_and_immobilie_only_when_needed(self):
		rows = [
			frappe._dict(name="MV-1", wohnung="WHG-1", von="2026-01-01", bis=None, status="Zukunft", immobilie=None),
			frappe._dict(name="MV-2", wohnung="WHG-2", von="2026-07-01", bis=None, status="Zukunft", immobilie="IMM-2"),
			frappe._dict(name="MV-3", wohnung="WHG-3", von="2025-01-01", bis="2026-01-31", status="Vergangenheit", immobilie="IMM-3"),
		]

		def get_value(doctype, name, fieldname):
			if doctype == "Wohnung":
				return {"WHG-1": "IMM-1", "WHG-2": "IMM-2", "WHG-3": "IMM-3"}[name]
			return None

		with patch("frappe.db.has_column", return_value=True), \
			 patch("frappe.get_list", return_value=rows) as get_list, \
			 patch("frappe.has_permission", return_value=True), \
			 patch("frappe.db.get_value", side_effect=get_value), \
			 patch("frappe.db.set_value") as set_value, \
			 patch.object(mietvertrag, "today", return_value="2026-06-10"):
			result = mietvertrag.update_statuses_for_list()

		get_list.assert_called_once()
		self.assertEqual(result, {"updated": 1})
		set_value.assert_called_once_with(
			"Mietvertrag",
			"MV-1",
			{"status": "Läuft", "immobilie": "IMM-1"},
			update_modified=False,
		)

	def test_sync_names_for_contact_updates_mutable_titles_and_logs_per_row_errors(self):
		contact = frappe._dict(name="CONTACT-1")
		rows = [frappe._dict(parent="MV-1"), frappe._dict(parent="MV-MISSING"), frappe._dict(parent="MV-FAIL")]
		mv_ok = frappe._dict()
		mv_ok._sync_customer_name = unittest.mock.Mock()
		mv_ok._sync_display_title = unittest.mock.Mock()
		mv_fail = frappe._dict()
		mv_fail._sync_customer_name = unittest.mock.Mock(side_effect=Exception("sync failed"))
		mv_fail._sync_display_title = unittest.mock.Mock()

		def exists(doctype, name):
			return name in {"MV-1", "MV-FAIL"}

		def get_doc(doctype, name):
			return {"MV-1": mv_ok, "MV-FAIL": mv_fail}[name]

		with patch("frappe.get_all", return_value=rows), \
			 patch("frappe.db.exists", side_effect=exists), \
			 patch("frappe.get_doc", side_effect=get_doc), \
			 patch("frappe.log_error") as log_error:
			mietvertrag.sync_names_for_contact(contact)

		mv_ok._sync_customer_name.assert_called_once()
		mv_ok._sync_display_title.assert_called_once()
		mv_fail._sync_customer_name.assert_called_once()
		mv_fail._sync_display_title.assert_not_called()
		log_error.assert_called_once()

	def test_get_mietvertrag_paperless_link_builds_query_and_ensures_tags(self):
		config = frappe._dict(url="http://internal-paperless", token="secret")
		conf = {
			"paperless_ngx_public_url": "https://paperless.example.test/",
			"paperless_ngx_url": "http://internal-paperless",
		}
		mv = frappe._dict(wohnung="WHG-1", von="2026-01-01", name="MV-1")
		wohnung = frappe._dict(
			paperless_tag="",
			immobilie="IMM-1",
			name__lage_in_der_immobilie="Vorderhaus, EG links",
			name="WHG-1",
		)

		def get_value(doctype, name, fields, as_dict=False):
			if doctype == "Mietvertrag":
				return mv
			if doctype == "Wohnung":
				return wohnung
			return None

		ensured_tags = []

		def ensure_tag(config_arg, tag_name, parent_tag_id=None):
			ensured_tags.append((tag_name, parent_tag_id))
			return 99 if tag_name == "Mietvertrag" else 17

		with patch.object(frappe, "conf", conf), \
			 patch.object(mietvertrag.PaperlessConfig, "from_conf", return_value=config), \
			 patch("frappe.db.get_value", side_effect=get_value), \
			 patch("frappe.db.has_column", return_value=True), \
			 patch.object(mietvertrag, "_ensure_paperless_tag", side_effect=ensure_tag):
			url = mietvertrag.get_mietvertrag_paperless_link("MV-1")

		self.assertTrue(url.startswith("https://paperless.example.test/documents/?"))
		self.assertIn("query=", url)
		self.assertIn(("Mietvertrag", None), ensured_tags)
		self.assertTrue(any(tag.endswith("Mietvertrag 2026-01-01") and parent == 99 for tag, parent in ensured_tags))


class TestMietvertragDatabaseIntegration(unittest.TestCase):
	def test_contact_name_change_updates_title_but_keeps_contract_id(self):
		suffix = frappe.generate_hash(length=8)
		savepoint = f"mietvertrag_stable_id_{suffix}"
		frappe.db.savepoint(savepoint)
		try:
			wohnung = frappe.get_doc({
				"doctype": "Wohnung",
				"name__lage_in_der_immobilie": f"HV Stable ID Test {suffix}",
				"gebaeudeteil": "VH",
			}).insert(ignore_permissions=True)
			contact = frappe.get_doc({
				"doctype": "Contact",
				"first_name": "Max",
				"last_name": f"Alt{suffix}",
			}).insert(ignore_permissions=True)
			contract = frappe.get_doc({
				"doctype": "Mietvertrag",
				"wohnung": wohnung.name,
				"von": "2026-01-01",
				"mieter": [{"mieter": contact.name, "rolle": "Hauptmieter"}],
			}).insert(ignore_permissions=True)
			stable_name = contract.name

			contact.last_name = f"Neu{suffix}"
			contact.save(ignore_permissions=True)
			updated = frappe.get_doc("Mietvertrag", stable_name)

			self.assertEqual(updated.name, stable_name)
			self.assertIn(f"Neu{suffix}", updated.bezeichnung)
			self.assertNotIn(f"Alt{suffix}", updated.bezeichnung)
		finally:
			frappe.db.rollback(save_point=savepoint)

	def test_real_insert_sets_status_customer_and_sorts_staffels(self):
		suffix = frappe.generate_hash(length=8)
		savepoint = f"mietvertrag_insert_{suffix}"
		frappe.db.savepoint(savepoint)
		try:
			wohnung = frappe.get_doc({
				"doctype": "Wohnung",
				"name__lage_in_der_immobilie": f"HV Mietvertrag Test {suffix}",
				"gebaeudeteil": "VH",
			}).insert(ignore_permissions=True)
			contact = frappe.get_doc({
				"doctype": "Contact",
				"first_name": "Max",
				"last_name": f"Miettest{suffix}",
			}).insert(ignore_permissions=True)

			doc = frappe.get_doc({
				"doctype": "Mietvertrag",
				"wohnung": wohnung.name,
				"von": "2026-01-01",
				"mieter": [{"mieter": contact.name, "rolle": "Hauptmieter"}],
				"miete": [
					{"von": "2026-05-01", "miete": 650},
					{"von": "2026-01-01", "miete": 600},
				],
			}).insert(ignore_permissions=True)

			self.assertTrue(doc.kunde)
			self.assertTrue(frappe.db.exists("Customer", doc.kunde))
			self.assertRegex(doc.kunde, r"^DEB-\d{5,}$")
			customer = frappe.get_doc("Customer", doc.kunde)
			self.assertIn(f"Miettest{suffix}", customer.customer_name)
			self.assertEqual(customer.hv_display_title, doc.bezeichnung)
			self.assertEqual([row.von for row in doc.miete], ["2026-01-01", "2026-05-01"])
			self.assertEqual(doc.status, mietvertrag._compute_status_value("2026-01-01", None))
		finally:
			frappe.db.rollback(save_point=savepoint)

	def test_real_same_named_tenants_in_same_wohnung_never_share_customer(self):
		suffix = frappe.generate_hash(length=8)
		savepoint = f"customer_collision_{suffix}"
		frappe.db.savepoint(savepoint)
		try:
			wohnung = frappe.get_doc({
				"doctype": "Wohnung",
				"name__lage_in_der_immobilie": f"HV Customer Collision {suffix}",
				"gebaeudeteil": "VH",
			}).insert(ignore_permissions=True)
			first_contact = frappe.get_doc({
				"doctype": "Contact",
				"first_name": "Erste",
				"last_name": f"Gleichname{suffix}",
			}).insert(ignore_permissions=True)
			second_contact = frappe.get_doc({
				"doctype": "Contact",
				"first_name": "Zweite",
				"last_name": f"Gleichname{suffix}",
			}).insert(ignore_permissions=True)

			first = frappe.get_doc({
				"doctype": "Mietvertrag",
				"wohnung": wohnung.name,
				"von": "2026-01-01",
				"bis": "2026-12-31",
				"mieter": [{"mieter": first_contact.name, "rolle": "Hauptmieter"}],
			}).insert(ignore_permissions=True)
			second = frappe.get_doc({
				"doctype": "Mietvertrag",
				"wohnung": wohnung.name,
				"von": "2027-01-01",
				"mieter": [{"mieter": second_contact.name, "rolle": "Hauptmieter"}],
			}).insert(ignore_permissions=True)

			self.assertNotEqual(first.kunde, second.kunde)
			self.assertTrue(frappe.db.exists("Customer", first.kunde))
			self.assertTrue(frappe.db.exists("Customer", second.kunde))
			self.assertRegex(first.kunde, r"^DEB-\d{5,}$")
			self.assertRegex(second.kunde, r"^DEB-\d{5,}$")
			self.assertNotEqual(
				frappe.db.get_value("Customer", first.kunde, "hv_display_title"),
				frappe.db.get_value("Customer", second.kunde, "hv_display_title"),
			)
		finally:
			frappe.db.rollback(save_point=savepoint)

	def test_update_statuses_for_list_requires_role_and_write_permission(self):
		with patch.object(frappe, "only_for", side_effect=frappe.PermissionError) as only_for:
			with self.assertRaises(frappe.PermissionError):
				mietvertrag.update_statuses_for_list()
		only_for.assert_called_once_with(("System Manager", "Hausverwalter"))

		with (
			patch.object(frappe, "only_for"),
			patch.object(frappe, "has_permission", side_effect=frappe.PermissionError) as has_perm,
		):
			with self.assertRaises(frappe.PermissionError):
				mietvertrag.update_statuses_for_list()
		has_perm.assert_called_once_with("Mietvertrag", "write", throw=True)

	def test_update_statuses_for_list_enforces_per_record_write_permission(self):
		rows = [
			frappe._dict(name="MV-1", wohnung="WHG-1", von="2026-01-01", bis=None, status="Zukunft", immobilie=None),
			frappe._dict(name="MV-2", wohnung="WHG-2", von="2026-01-01", bis=None, status="Zukunft", immobilie=None),
		]

		def has_perm(doctype, ptype="read", doc=None, throw=False):
			if doc is None:
				return True
			return doc == "MV-1"

		with (
			patch.object(frappe, "only_for"),
			patch.object(frappe, "has_permission", side_effect=has_perm),
			patch("frappe.db.has_column", return_value=True),
			patch("frappe.get_list", return_value=rows),
			patch("frappe.db.get_value", return_value="IMM-1"),
			patch("frappe.db.set_value") as set_value,
			patch.object(mietvertrag, "today", return_value="2026-06-10"),
		):
			result = mietvertrag.update_statuses_for_list()

		self.assertEqual(result, {"updated": 1})
		set_value.assert_called_once_with(
			"Mietvertrag",
			"MV-1",
			{"status": "Läuft", "immobilie": "IMM-1"},
			update_modified=False,
		)

	def test_reconcile_statuses_scheduled_is_not_whitelisted(self):
		self.assertNotIn(mietvertrag.reconcile_statuses_scheduled, frappe.whitelisted)
