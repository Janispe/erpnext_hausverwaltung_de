import unittest
from datetime import date
from unittest.mock import MagicMock, patch

import frappe

from hausverwaltung.hausverwaltung.page.mahnung_workflow import mahnung_workflow


class TestDunningRecommendations(unittest.TestCase):
	def _build(self, counts, *, historic_count=6):
		customer = MagicMock(customer_name="Test Mieter", customer_type="Individual")
		customer.name = "CUST-1"
		invoices = [
			frappe._dict(
				name=name, posting_date=date(2026, 1, 1), due_date=date(2026, 1, 5),
				grand_total=600, outstanding_amount=100, remarks="Miete",
			)
			for name in counts
		]
		history = [frappe._dict(name=f"DUNNING-HISTORY-{index}") for index in range(historic_count)]
		with (
			patch.object(mahnung_workflow, "nowdate", return_value="2026-10-16"),
			patch.object(mahnung_workflow.frappe, "get_doc", return_value=customer),
			patch.object(mahnung_workflow.frappe, "get_list", side_effect=lambda doctype, **kwargs: invoices if doctype == "Sales Invoice" else history),
			patch.object(mahnung_workflow, "_history_entry", side_effect=lambda name: {"beleg": name}),
			patch.object(mahnung_workflow, "_submitted_dunning_count", side_effect=counts.get) as count,
			patch.object(mahnung_workflow, "_resolve_dunning_type", side_effect=lambda level: f"Stage {level}") as resolve,
			patch.object(mahnung_workflow, "_customer_tenancy", return_value=None),
		):
			result = mahnung_workflow._build_mieter("CUST-1")
		self.assertEqual({call.args[0] for call in count.call_args_list}, set(counts))
		self.assertEqual(len(result["historie"]), historic_count)
		return result, resolve

	def test_settled_old_debt_does_not_escalate_a_new_open_invoice(self):
		result, resolve = self._build({"SI-NEW": 0})
		self.assertEqual(result["mahnstufe"], 0)
		self.assertEqual(result["empf_vorlage"], "stage_1")
		self.assertEqual(result["posten"][0]["mahnstufe"], 0)
		resolve.assert_called_once_with(1)

	def test_open_invoices_use_highest_submitted_count_instead_of_history_length(self):
		result, resolve = self._build({"SI-FIRST": 1, "SI-NEW": 0, "SI-SECOND": 2})
		self.assertEqual(result["mahnstufe"], 2)
		self.assertEqual(result["empf_vorlage"], "stage_3")
		self.assertEqual({row["beleg"]: row["mahnstufe"] for row in result["posten"]}, {
			"SI-FIRST": 1, "SI-NEW": 0, "SI-SECOND": 2,
		})
		self.assertEqual([call.args[0] for call in resolve.call_args_list], [1, 2, 3])

	def test_no_open_invoice_has_no_escalation_despite_history(self):
		result, resolve = self._build({})
		self.assertEqual(result["mahnstufe"], 0)
		self.assertEqual(result["posten"], [])
		resolve.assert_called_once_with(1)

	def test_next_stage_is_capped_at_the_last_dunning_type(self):
		result, resolve = self._build({"SI-OLD": 8})
		self.assertEqual(result["mahnstufe"], 8)
		resolve.assert_called_once_with(4)


class TestDunningLetterEvidence(unittest.TestCase):
	def test_only_configured_and_accessible_dunning_letters_can_be_suggested(self):
		settings = {
			"mahnung_brief_standard": "Public",
			"mahnung_brief_teilzahlung": "Unavailable",
		}
		with patch.object(frappe, "get_cached_doc", return_value=settings):
			self.assertEqual(mahnung_workflow._load_briefregeln([{"name": "Public"}]), {"standard": "Public"})

	def test_claim_types_require_exact_positions_and_consistent_tenancy(self):
		contract = frappe._dict(name="MV-1", wohnung="W-1")
		cases = [
			("rent", ["Miete", "Betriebskosten", "Heizkosten"], "W-1", "MV-1|05/2026", None),
			("bk", ["BK Nachzahlung"], "W-1", None, None),
			("hk", ["HK Nachzahlung"], None, None, "W-1"),
			("other", ["Mahngebuehr"], "W-1", None, None),
			("mixed", ["Miete", "BK Nachzahlung"], "W-1", None, None),
			("legacy", ["Guthaben/Nachzahlungen"], None, None, None),
			("advance_only", ["Betriebskosten"], "W-1", "MV-1|05/2026", None),
			("wrong_unit", ["Miete"], "W-2", None, None),
			("wrong_item_unit", ["BK Nachzahlung"], "W-1", None, "W-2"),
			("wrong_lease", ["Miete"], "W-1", "MV-2|05/2026", None),
			("malformed_reference", ["Miete"], "W-1", "MV-1|13/2026", None),
		]
		invoices = [
			frappe._dict(name=name, wohnung=unit, mietabrechnung_id=reference, remarks="Staffelmiete")
			for name, _, unit, reference, _ in cases
		]
		items = [
			frappe._dict(parent=name, item_code=code, wohnung=item_unit, net_amount=100)
			for name, codes, _, _, item_unit in cases
			for code in codes
		]
		with patch.object(frappe, "get_all", return_value=items):
			self.assertEqual(
				mahnung_workflow._invoice_claim_types(contract, invoices),
				{"rent": "miete", "bk": "bk_nachzahlung", "hk": "hk_nachzahlung",
				 "other": "sonstige", "mixed": "gemischt"},
			)
		with patch.object(frappe, "get_all") as get_all:
			self.assertEqual(mahnung_workflow._invoice_claim_types(None, invoices), {})
		get_all.assert_not_called()

	def test_legacy_marker_can_only_disprove_tenancy_identity(self):
		contract = frappe._dict(name="MV-1", wohnung="W-1")
		invoices = [
			frappe._dict(name="legacy", wohnung="W-1", remarks="[MV:MV-2]"),
			frappe._dict(name="conflicting", wohnung="W-1", remarks="[MV:MV-2]", mietabrechnung_id="MV-1|05/2026"),
			frappe._dict(name="malformed", wohnung="W-1", remarks="[MV:MV-1"),
			frappe._dict(name="matching", wohnung="W-1", remarks="[MV:MV-1]"),
			frappe._dict(name="marker-only", wohnung="W-1", remarks="[MV:MV-1] Miete"),
		]
		items = [
			frappe._dict(parent=invoice.name, item_code="Miete", net_amount=100)
			for invoice in invoices if invoice.name != "marker-only"
		]
		with patch.object(frappe, "get_all", return_value=items):
			self.assertEqual(mahnung_workflow._invoice_claim_types(contract, invoices), {"matching": "miete"})

	def test_advance_with_zero_net_rent_has_no_rent_claim(self):
		contract = frappe._dict(name="MV-1", wohnung="W-1")
		invoice = frappe._dict(name="advance", wohnung="W-1", mietabrechnung_id="MV-1|05/2026")
		advance = frappe._dict(parent=invoice.name, item_code="Betriebskosten", net_amount=80)
		rent = frappe._dict(parent=invoice.name, item_code="Miete", net_amount=0)
		with patch.object(frappe, "get_all", return_value=[advance, rent]):
			self.assertEqual(mahnung_workflow._invoice_claim_types(contract, [invoice]), {})

	def test_contract_schedule_requires_current_rent_and_real_future_increase(self):
		current = frappe._dict(art="Monatlich", von="2026-01-01", miete=800)
		future = frappe._dict(art="Monatlich", von="2027-01-01", miete=830)
		fixed = frappe._dict(art="Festbetrag", von="2026-01-01", miete=20)
		for rows, expected in (
			([current, fixed], "standard"),
			([future, current, fixed], "staffelmiete"),
			([future], None),
			([current, current, future], None),
			([], None),
		):
			with self.subTest(rows=rows):
				self.assertEqual(
					mahnung_workflow._contract_rent_type(frappe._dict(von="2026-01-01", miete=rows), "2026-12-01"),
					expected,
				)

	def test_staffel_after_contract_end_cannot_establish_stepped_rent(self):
		contract = frappe._dict(von="2026-01-01", bis="2026-12-31", miete=[
			frappe._dict(art="Monatlich", von="2026-01-01", miete=800),
			frappe._dict(art="Monatlich", von="2027-01-01", miete=830),
		])
		self.assertEqual(mahnung_workflow._contract_rent_type(contract, "2026-12-01"), "standard")
		self.assertIsNone(mahnung_workflow._contract_rent_type(contract, "2027-01-01"))
		self.assertIsNone(mahnung_workflow._contract_rent_type(contract, "2025-12-01"))

	def test_rent_already_effective_at_contract_start_remains_part_of_the_schedule(self):
		contract = frappe._dict(von="2026-02-01", bis="2026-12-31", miete=[
			frappe._dict(art="Monatlich", von="2025-01-01", miete=750),
			frappe._dict(art="Monatlich", von="2026-01-01", miete=800),
			frappe._dict(art="Monatlich", von="2026-07-01", miete=850),
		])
		self.assertEqual(mahnung_workflow._contract_rent_type(contract, "2026-06-01"), "staffelmiete")
		self.assertIsNone(mahnung_workflow._contract_rent_type(contract, "2026-12-01"))
		contract.miete.pop()
		self.assertEqual(mahnung_workflow._contract_rent_type(contract, "2026-12-01"), "standard")

	def test_stage_iban_uses_its_letter_default_unless_the_stage_configures_an_override(self):
		template = frappe._dict(
			variables=[{"variable": "kontonummer", "variable_type": "String"}],
			variablen_werte='{"kontonummer": {"value": "TEMPLATE-IBAN"}}',
		)
		stage = frappe._dict(name="stage", hv_serienbrief_vorlage="letter", dunning_fee=0, rate_of_interest=0)
		for stage_variables, expected in (([], "TEMPLATE-IBAN"), ([{"variable": "kontonummer", "wert": "STAGE-IBAN"}], "STAGE-IBAN")):
			with (
				self.subTest(stage_variables=stage_variables),
				patch.object(frappe, "get_meta", return_value=MagicMock()),
				patch.object(frappe, "get_all", return_value=[stage]),
				patch.object(frappe, "get_cached_doc", side_effect=lambda doctype, name: (
					template if doctype == "Serienbrief Vorlage" else {"hv_serienbrief_werte": stage_variables}
				)),
				patch.object(mahnung_workflow, "_absender", return_value={"iban": "SENDER-IBAN"}),
			):
				[loaded] = mahnung_workflow._load_vorlagen()
				defaults = {variable["name"]: variable["default"] for variable in loaded["variablen"]}
				self.assertEqual(defaults["kontonummer"], expected)

	def test_reduced_balance_requires_an_active_matching_payment_allocation(self):
		invoices = [
			frappe._dict(name=name, company="Synthetic", debit_to="Receivables", currency="EUR",
				grand_total=100, rounded_total=0, outstanding_amount=outstanding)
			for name, outstanding in (("open", 100), ("part", 80), ("other", 80), ("paid", 0), ("mixed", 75))
		]
		ledger = [
			frappe._dict(against_voucher_no=name, account=account, company="Synthetic",
				account_currency="EUR", amount_in_account_currency=amount)
			for name, account, amount in (
				("part", "Receivables", -20), ("other", "Other account", -20),
				("paid", "Receivables", -100), ("mixed", "Receivables", -20),
			)
		]
		with patch.object(frappe, "get_all", return_value=ledger) as query:
			self.assertEqual(
				mahnung_workflow._payment_evidence("CUST-1", invoices, "2026-12-01"),
				{"open": "offen", "part": "teilzahlung"},
			)
		self.assertEqual(query.call_args.kwargs["filters"]["delinked"], 0)
		self.assertEqual(query.call_args.kwargs["filters"]["party"], "CUST-1")
		self.assertEqual(query.call_args.kwargs["filters"]["voucher_type"], "Payment Entry")


class TestDunningAccessAndTenancyIdentity(unittest.TestCase):
	def test_tenant_detail_queries_only_invoices_overdue_today(self):
		with patch.object(mahnung_workflow.frappe, "get_doc", return_value=MagicMock()), \
			patch.object(mahnung_workflow.frappe, "get_list", return_value=[]) as get_list, \
			patch.object(mahnung_workflow, "_resolve_dunning_type", return_value="Mahnung"), \
			patch.object(mahnung_workflow, "_customer_tenancy", return_value=None), \
			patch.object(mahnung_workflow, "nowdate", return_value="2026-10-16"):
			mahnung_workflow._build_mieter("CUST-1")
		self.assertEqual(get_list.call_args_list[0].kwargs["filters"]["due_date"], ["<", "2026-10-16"])

	def test_future_invoice_is_rejected_by_creation_and_preview_before_any_document_is_created(self):
		invoice = frappe._dict(
			name="SI-FUTURE", docstatus=1, outstanding_amount=600, due_date="2026-11-01",
			check_permission=MagicMock(),
		)
		with patch.object(mahnung_workflow.frappe, "has_permission", return_value=True), \
			patch.object(mahnung_workflow.frappe, "get_doc", return_value=invoice), \
			patch.object(mahnung_workflow, "create_op_bulk_dunning") as create:
			with self.assertRaisesRegex(frappe.ValidationError, "noch nicht überfällig"):
				mahnung_workflow.create_dunning(["SI-FUTURE"], "Mahnung", posting_date="2026-10-16")
			with self.assertRaisesRegex(frappe.ValidationError, "noch nicht überfällig"):
				mahnung_workflow._build_transient_dunning(
					sales_invoices=["SI-FUTURE"], dunning_type="Mahnung", posting_date="2026-10-16",
					frist_tage=7, mahngebuehr=0, zinssatz=10, zinsen_aktiv=True,
					serienbrief_vorlage=None, serienbrief_werte=None,
				)
		create.assert_not_called()

	def test_booked_history_and_details_use_erpnext_total_interest(self):
		doc = frappe._dict(
			name="DUN-1", total_interest=12.34, dunning_fee=3, total_outstanding_amount=600,
			grand_total=615.34, posting_date="2026-10-16", dunning_type="Mahnung",
			overdue_payments=[frappe._dict(sales_invoice="SI-1", outstanding=600)],
			check_permission=MagicMock(),
		)
		with patch.object(mahnung_workflow.frappe, "has_permission", return_value=True), \
			patch.object(mahnung_workflow.frappe, "get_doc", return_value=doc), \
			patch.object(mahnung_workflow, "get_dunning_invoice_remark_overrides", return_value={}):
			for result in (mahnung_workflow._history_entry("DUN-1"), mahnung_workflow.get_dunning_detail("DUN-1")):
				self.assertEqual(result["zinsBetrag"], 12.34)
				self.assertEqual(result["summe"], 615.34)

	def test_dunning_candidates_use_permission_filtered_invoice_query(self):
		with patch.object(mahnung_workflow.frappe, "get_list", return_value=[frappe._dict(customer="CUST-ALLOWED")]) as get_list, \
			patch.object(mahnung_workflow, "nowdate", return_value="2026-10-16"), \
			patch.object(mahnung_workflow.frappe.db, "sql") as sql:
			self.assertEqual(mahnung_workflow._mahnreife_customers(), ["CUST-ALLOWED"])
		sql.assert_not_called()
		self.assertEqual(get_list.call_args.args, ("Sales Invoice",))
		self.assertTrue(get_list.call_args.kwargs["distinct"])
		self.assertEqual(get_list.call_args.kwargs["limit_page_length"], 0)

	def test_customer_without_document_read_permission_cannot_expose_invoices(self):
		customer = MagicMock()
		customer.check_permission.side_effect = frappe.PermissionError
		with patch.object(mahnung_workflow.frappe, "get_doc", return_value=customer), \
			patch.object(mahnung_workflow.frappe, "get_list") as get_list, \
			self.assertRaises(frappe.PermissionError):
			mahnung_workflow._build_mieter("CUST-DENIED")
		get_list.assert_not_called()

	def test_ambiguous_customer_contract_is_never_guessed_for_dunning_location(self):
		with patch.object(mahnung_workflow.frappe, "get_all", return_value=[frappe._dict(name="MV-1", wohnung="WHG-1"), frappe._dict(name="MV-2", wohnung="WHG-2")]), \
			patch.object(mahnung_workflow, "apartment_location") as location, \
			self.assertRaisesRegex(frappe.ValidationError, "nicht eindeutig"):
			mahnung_workflow._customer_tenancy("CUST-1")
		location.assert_not_called()

	def test_dunning_detail_checks_the_specific_document_before_reading_amounts(self):
		doc = MagicMock()
		doc.check_permission.side_effect = frappe.PermissionError
		with patch.object(mahnung_workflow.frappe, "has_permission", return_value=True), \
			patch.object(mahnung_workflow.frappe, "get_doc", return_value=doc), \
			patch.object(mahnung_workflow, "get_dunning_invoice_remark_overrides") as remarks, \
			self.assertRaises(frappe.PermissionError):
			mahnung_workflow.get_dunning_detail("DUNNING-DENIED")
		doc.check_permission.assert_called_once_with("read")
		remarks.assert_not_called()

	def test_dunning_creation_checks_invoice_access_before_creating_or_emailing(self):
		invoice = MagicMock()
		invoice.check_permission.side_effect = frappe.PermissionError
		with patch.object(mahnung_workflow.frappe, "has_permission", return_value=True), \
			patch.object(mahnung_workflow.frappe, "get_doc", return_value=invoice), \
			patch.object(mahnung_workflow, "create_op_bulk_dunning") as create, \
			patch.object(mahnung_workflow, "_customer_email_recipients") as email, \
			self.assertRaises(frappe.PermissionError):
			mahnung_workflow.create_dunning(["SI-DENIED"], "Mahnung", kanal="E-Mail")
		create.assert_not_called()
		email.assert_not_called()


class TestSerienbriefVariableMetadata(unittest.TestCase):
	def test_preserves_declared_bool_type(self):
		template = frappe._dict(
			variables=[
				frappe._dict(
					variable="zeige_posten_tabelle",
					variable_type="Bool",
					label="1 = offene Rechnungen als Tabelle",
					beschreibung="",
				),
				frappe._dict(
					variable="klage_androhen",
					variable_type="Bool",
					label="Klage androhen",
					beschreibung="0 = keinen Klagesatz einblenden",
				),
			]
		)
		with patch.object(
			mahnung_workflow.frappe,
			"get_cached_doc",
			return_value=template,
		):
			metadata = mahnung_workflow._serienbrief_variable_metadata("Mahnung")

		self.assertEqual(metadata["zeige_posten_tabelle"]["type"], "Bool")
		self.assertEqual(
			metadata["zeige_posten_tabelle"]["desc"],
			"Wahr = offene Rechnungen als Tabelle",
		)
		self.assertEqual(
			metadata["klage_androhen"]["desc"],
			"Falsch = keinen Klagesatz einblenden",
		)

	def test_returns_empty_metadata_without_template(self):
		self.assertEqual(mahnung_workflow._serienbrief_variable_metadata(None), {})


class TestSerienbriefVariableAssignments(unittest.TestCase):
	def test_returns_named_values_and_ignores_paths(self):
		template = frappe._dict(
			variablenbelegungen=[
				frappe._dict(
					bezeichnung="Teilzahlung",
					ist_standard=1,
					werte=frappe.as_json(
						{
							"Zahlungssatz": {"value": "Bitte zahlen Sie den Restbetrag."},
							"Klage androhen": {"value": 0},
							"Objekt": {"path": "dunning.customer"},
						}
					),
				)
			]
		)
		with patch.object(mahnung_workflow.frappe, "get_cached_doc", return_value=template):
			assignments = mahnung_workflow._serienbrief_variable_assignments("Mahnung")

		self.assertEqual(
			assignments,
			[
				{
					"label": "Teilzahlung",
					"is_default": True,
					"values": {
						"zahlungssatz": "Bitte zahlen Sie den Restbetrag.",
						"klage_androhen": 0,
					},
				}
			],
		)

	def test_returns_empty_assignments_without_template(self):
		self.assertEqual(mahnung_workflow._serienbrief_variable_assignments(None), [])


class TestCaseSpecificDunningLetters(unittest.TestCase):
	def test_lists_readable_dunning_letters_with_scalar_defaults_and_assignments(self):
		template = frappe._dict(variablen_werte='{"Frist": {"value": 0}}', variables=[
			frappe._dict(variable="Frist", variable_type="Zahl"),
			frappe._dict(variable="vertrag", variable_type="Doctype"),
		], variablenbelegungen=[])
		with (
			patch.object(frappe.db, "exists", return_value=True),
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(frappe, "get_list", return_value=["Mietbrief"]) as get_list,
			patch.object(frappe, "get_cached_doc", return_value=template),
		):
			letters = mahnung_workflow._load_briefvorlagen()
		self.assertEqual(get_list.call_args.kwargs["filters"], {"haupt_verteil_objekt": "Dunning"})
		self.assertEqual(letters[0]["name"], "Mietbrief")
		self.assertEqual([(v["name"], v["default"]) for v in letters[0]["variablen"]], [("frist", 0)])

	def test_explicit_letter_requires_permission_and_dunning_compatibility(self):
		template = frappe._dict(haupt_verteil_objekt="Sales Invoice", check_permission=MagicMock())
		with patch.object(frappe, "get_doc", return_value=template):
			with self.assertRaises(frappe.ValidationError):
				mahnung_workflow._validate_letter_choice("Rechnung", "M1")
			template.haupt_verteil_objekt = "Dunning"
			mahnung_workflow._validate_letter_choice("Teilzahlung", "M1")
			template.check_permission.side_effect = frappe.PermissionError
			with self.assertRaises(frappe.PermissionError):
				mahnung_workflow._validate_letter_choice("Teilzahlung", "M1")

	def test_untyped_template_only_as_an_existing_stage_default(self):
		template = frappe._dict(check_permission=MagicMock())
		with (
			patch.object(frappe, "get_doc", return_value=template),
			patch.object(frappe.db, "has_column", return_value=True),
			patch.object(frappe.db, "get_value", return_value="Alter Standard"),
		):
			mahnung_workflow._validate_letter_choice("Alter Standard", "M1")
			with self.assertRaises(frappe.ValidationError):
				mahnung_workflow._validate_letter_choice("Andere Vorlage", "M1")


if __name__ == "__main__":
	unittest.main()
