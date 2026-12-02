import unittest
from datetime import date
from email import message_from_bytes
from pathlib import Path
from unittest.mock import MagicMock, patch

import frappe
from frappe.client import cancel as cancel_standard_document
from frappe.client import get as get_standard_document
from frappe.desk.form.load import get_communication_data
from frappe.email.doctype.email_account.email_account import EmailAccount
from frappe.email.doctype.email_queue import email_queue as email_queue_module
from frappe.email.doctype.email_queue.email_queue import EmailQueue, SendMailContext
from frappe.model.base_document import get_controller
from frappe.utils import add_days, nowdate

from hausverwaltung.hausverwaltung.doctype.hv_dunning_dispatch.hv_dunning_dispatch import load_dispatch
from hausverwaltung.hausverwaltung.overrides import test_payment_dimensions_integration as payment_tests
from hausverwaltung.hausverwaltung.page.mahnung_workflow import mahnung_workflow
from hausverwaltung.hausverwaltung.patches.post_model_sync import move_dunning_dispatch_evidence
from hausverwaltung.hausverwaltung.utils import test_dunning_installments_integration as installment_tests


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
			patch.object(mahnung_workflow, "_customer_email_recipients", return_value=([], None)),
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
		for stage_variables, expected, stage_expected in (
			([], "TEMPLATE-IBAN", "SENDER-IBAN"),
			([{"variable": "kontonummer", "wert": "STAGE-IBAN"}], "STAGE-IBAN", "STAGE-IBAN"),
		):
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
				stage_defaults = {variable["name"]: variable["default"] for variable in loaded["stufen_variablen"]}
				self.assertEqual(stage_defaults["kontonummer"], stage_expected)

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
			patch.object(mahnung_workflow, "_customer_email_recipients", return_value=([], None)), \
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
		template = frappe._dict(variablen_werte='{"Frist": {"value": 0}, "kontonummer": {"path": "objekt.bank.iban"}}', variables=[
			frappe._dict(variable="Frist", variable_type="Zahl"),
			frappe._dict(variable="vertrag", variable_type="Doctype"),
			frappe._dict(variable="kontonummer", variable_type="String"),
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
		self.assertEqual([(v["name"], v["default"], v["has_path"]) for v in letters[0]["variablen"]], [
			("frist", 0, False), ("kontonummer", None, True),
		])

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


class TestGuidedDunningDispatch(payment_tests.TestPaymentDimensionsIntegration):
	"""Real bookings and queue rows on the disposable site, with an intercepted transport."""

	test_plain_save_preserves_empty_and_populated_dimensions_and_gl = None
	test_real_full_and_partial_reconciliation_preserves_dimensions_and_gl = None
	test_submitted_dimension_change_is_rejected_even_with_core_check_disabled = None

	def setUp(self):
		if not frappe.conf.get("hv_disposable_test_site"):
			self.skipTest("Requires the disposable agent CI site")
		# The shared fixture checks its own opt-in flag.
		with patch.dict(frappe.conf, {"hv_isolated_integration_test": 1}):
			super().setUp()

	def _contact(self, addresses, *contracts):
		contact = frappe.get_doc({
			"doctype": "Contact",
			"first_name": self.point + frappe.generate_hash(length=6),
			"email_ids": [{"email_id": address, "is_primary": index == 0}
				for index, address in enumerate(addresses)],
			"links": [{"link_doctype": "Customer", "link_name": contract.kunde} for contract in contracts],
		}).insert()
		for contract in contracts:
			contract.append("mieter", {"mieter": contact.name, "rolle": "Hauptmieter"}).db_insert()
		return contact

	def _invoice(self):
		return installment_tests.TestDunningInstallmentsIntegration._invoice(self)

	def _letter_type(self, invoice, *, fee=5):
		label = self.point
		return frappe.get_doc({
			"doctype": "Dunning Type", "dunning_type": label, "company": self.company,
			"dunning_fee": fee, "rate_of_interest": 0, "income_account": invoice.items[0].income_account,
			"cost_center": self.cc,
		}).insert().name

	def _queue_names(self, dunning):
		return frappe.get_all("Email Queue", filters={
			"reference_doctype": "Dunning", "reference_name": dunning,
		}, pluck="name")

	def test_scoped_recipients_and_retry_reuse_the_booked_letter_fee_and_queue(self):
		customer = self.contract.kunde
		invoice = self._invoice()
		args = {
			"sales_invoices": [invoice.name], "dunning_type": self._letter_type(invoice),
			"posting_date": "2026-10-16", "zinsen_aktiv": False, "kanal": "Brief + E-Mail",
		}

		options = mahnung_workflow._build_mieter(customer)
		self.assertEqual(options["email_recipients"], [])
		self.assertIn("fehlt", options["email_recipient_issue"])
		with self.assertRaisesRegex(frappe.ValidationError, "fehlt eine gültige"):
			mahnung_workflow.create_dunning(**args, email_recipients=["missing@example.invalid"])

		other = payment_tests.fixture(auto_customer=True)[-1]
		self.assertNotEqual(customer, other.kunde)
		foreign = "other-contract@example.invalid"
		shared_contact = self._contact([foreign], other)
		shared_contact.append("links", {"link_doctype": "Customer", "link_name": customer}).db_insert()
		frappe.db.set_value("Customer", customer, {
			"customer_primary_contact": shared_contact.name, "email_id": foreign,
		})
		other_email = "other-exclusive@example.invalid"
		self._contact([other_email], other)
		selected = ["first@example.invalid", "second@example.invalid"]
		recipient_contact = self._contact([*selected, "unselected@example.invalid"], self.contract)

		options = mahnung_workflow._build_mieter(customer)
		self.assertEqual(options["email_recipients"], [*selected, "unselected@example.invalid"])
		self.assertEqual(mahnung_workflow._customer_email_recipients(other.kunde), ([foreign, other_email], None))
		with self.assertRaisesRegex(frappe.ValidationError, "passt nicht mehr zum Mietvertrag"):
			mahnung_workflow.create_dunning(**args, email_recipients=[selected[0], foreign])
		with self.assertRaisesRegex(frappe.ValidationError, "mindestens eine E-Mail-Adresse"):
			mahnung_workflow.create_dunning(**args, email_recipients=[])

		pdf = b"%PDF-1.4\n% synthetic test PDF\n"
		account = frappe.new_doc("Email Account", email_id="sender@example.invalid")
		with (
			patch.object(EmailAccount, "find_outgoing", return_value=account),
			patch.object(mahnung_workflow, "_render_dunning_pdf", return_value=pdf),
			patch.object(EmailQueue, "send") as send,
		):
			result = mahnung_workflow.create_dunning(**args, email_recipients=frappe.as_json(selected))
			with self.assertRaisesRegex(frappe.ValidationError, "bereits Mahnung"):
				mahnung_workflow.create_dunning(**args, email_recipients=selected)
		send.assert_not_called()
		dunning = result["dunning"]
		doc = frappe.get_doc("Dunning", dunning)
		fee = doc.hv_dunning_fee_sales_invoice
		self.assertTrue(fee)
		self.assertEqual(frappe.db.get_value("Sales Invoice", fee, "docstatus"), 1)
		self.assertEqual(result["status"], "E-Mail eingereiht")
		self.assertEqual(result["email_recipients"], selected)
		queue = frappe.get_doc("Email Queue", result["email_queue"])
		self.assertEqual({row.recipient for row in queue.recipients}, set(selected))
		self.assertEqual(self._queue_names(dunning), [queue.name])
		with self.assertRaisesRegex(frappe.ValidationError, "E-Mail-Versand läuft noch"):
			doc.cancel()
		self.assertEqual(frappe.db.get_value("Dunning", dunning, "docstatus"), 1)

		# Core transitions and per-recipient evidence, with a fake SMTP session.
		session = MagicMock()
		session.has_extn.return_value = False
		session.sendmail.side_effect = [None, RuntimeError("synthetic SMTP failure")]
		first, second = [row.recipient for row in queue.recipients]
		pending_email = next(row for row in recipient_contact.email_ids if row.email_id == second)
		changed_address = "changed@example.invalid"

		def connect(ctx):
			ctx.smtp_server = frappe._dict(session=session)
			ctx.email_account_doc = frappe._dict(service="SMTP", append_emails_to_sent_folder=False)

		with (
			patch.object(SendMailContext, "fetch_outgoing_server", connect),
			patch.object(SendMailContext, "notify_failed_email"),
			patch.object(EmailQueue, "can_send_now", lambda q: q.is_to_be_sent()),
			patch.object(email_queue_module, "get_email_retry_limit", return_value=3),
			patch.object(email_queue_module, "get_hook_method", return_value=None),
			patch.object(frappe.db, "commit"),
			patch.dict(frappe.flags, {"testing_email": True}),
		):
			# The scheduler rechecks the addresses even before the first SMTP attempt.
			frappe.db.set_value("Contact Email", pending_email.name, "email_id", changed_address)
			queue.send()
			session.sendmail.assert_not_called()
			self.assertEqual(queue.reload().status, "Error")
			frappe.db.set_value("Contact Email", pending_email.name, "email_id", second)
			mahnung_workflow.retry_dunning_email(dunning)
			queue.reload().db_set("retry", 3)
			with self.assertRaisesRegex(RuntimeError, "synthetic SMTP failure"):
				queue.send()
			history = mahnung_workflow._history_entry(dunning)
			self.assertEqual(history["status"], "E-Mail-Versand fehlgeschlagen")
			self.assertEqual(history["email_sent_to"], [first])
			self.assertTrue(history["can_retry_email"])
			# Frappe's own retry bypasses the guided retry endpoint, but not the SMTP guard.
			frappe.db.set_value("Contact Email", pending_email.name, "email_id", changed_address)
			email_queue_module.retry_sending([queue.name])
			email_queue_module.send_now(queue.name, force_send=True)
			self.assertEqual(session.sendmail.call_count, 2)
			self.assertEqual(queue.reload().status, "Error")
			self.assertEqual([row.recipient for row in queue.recipients if row.status == "Sent"], [first])
			frappe.db.set_value("Contact Email", pending_email.name, "email_id", second)
			aged = add_days(nowdate(), -45)
			frappe.db.set_value("Email Queue", queue.name, "creation", aged)
			frappe.db.set_value("Email Queue Recipient", {"parent": queue.name}, "creation", aged)
			get_controller("Email Queue").clear_old_logs(days=30)
			self.assertEqual(self._queue_names(dunning), [queue.name])
			self.assertEqual(mahnung_workflow.get_dunning_detail(dunning)["email_sent_to"], [first])
			for _ in range(2):
				self.assertEqual(mahnung_workflow.retry_dunning_email(dunning)["status"], "E-Mail eingereiht")
			session.sendmail.side_effect = None
			queue.reload().send()
		self.assertEqual([call.kwargs["to_addrs"] for call in session.sendmail.call_args_list], [first, second, second])
		archived_file = frappe.get_doc("File", {"file_url": result["pdf"]})
		archived_pdf = Path(archived_file.get_full_path()).read_bytes()
		self.assertEqual(archived_pdf, pdf)
		for call in session.sendmail.call_args_list:
			payload = call.kwargs["msg"]
			message = message_from_bytes(payload.encode() if isinstance(payload, str) else payload)
			attachments = [part for part in message.walk() if part.get_filename()]
			self.assertEqual([part.get_filename() for part in attachments], [f"{dunning}.pdf"])
			self.assertEqual(attachments[0].get_payload(decode=True), archived_pdf)
		detail = mahnung_workflow.get_dunning_detail(dunning)
		self.assertEqual(detail["status"], "E-Mail versendet")
		self.assertEqual(detail["email_sent_to"], selected)
		self.assertFalse(detail["can_retry_email"])
		self.assertEqual(self._queue_names(dunning), [queue.name])
		self.assertEqual(frappe.get_all("Dunning", filters={"customer": customer}, pluck="name"), [dunning])
		self.assertEqual(frappe.get_all("Sales Invoice", filters={
			"customer": customer, "hv_is_dunning_fee_invoice": 1,
		}, pluck="name"), [fee])

		# Frappe periodically removes the queue; its Communication retains the final evidence.
		self.assertEqual(frappe.db.get_value("Communication", queue.communication, "delivery_status"), "Sent")
		get_controller("Email Queue").clear_old_logs(days=30)
		self.assertEqual(self._queue_names(dunning), [])
		self.assertFalse(frappe.db.exists("Email Queue Recipient", {"parent": queue.name}))
		archived = mahnung_workflow.get_dunning_detail(dunning)
		self.assertEqual(archived["status"], "E-Mail versendet")
		self.assertEqual(archived["email_sent_to"], selected)
		self.assertIsNone(archived["email_queue"])

		# Simulate a pre-migration Communication and check that its archived status survives.
		dispatch = load_dispatch(dunning)
		dispatch.pop("communication_message_id")
		frappe.db.set_value("Dunning", dunning, "hv_dispatch", frappe.as_json(dispatch))
		frappe.db.delete("HV Dunning Dispatch", {"name": dunning})
		frappe.db.set_value("Communication", queue.communication, "recipients", ", ".join(selected))
		communication = frappe.get_doc("Communication", queue.communication)
		communication.append("timeline_links", {
			"link_doctype": "Customer", "link_name": other.kunde,
		}).db_insert()
		with patch.object(move_dunning_dispatch_evidence, "ensure_dispatch_fields"):
			move_dunning_dispatch_evidence.execute()
			move_dunning_dispatch_evidence.execute()
		self.assertFalse(frappe.db.get_value("Dunning", dunning, "hv_dispatch"))
		self.assertEqual(load_dispatch(dunning)["recipients"], selected)
		self.assertFalse(frappe.db.get_value("Communication", queue.communication, "recipients"))
		self.assertNotIn(queue.communication, {entry.name for entry in get_communication_data("Customer", other.kunde)})
		self.assertEqual(mahnung_workflow.get_dunning_detail(dunning)["email_sent_to"], selected)

	def test_explicit_shared_contact_is_scoped_to_each_readable_contract(self):
		first_invoice = self._invoice()
		company, cost_center, _, flat, other = payment_tests.fixture(auto_customer=True)
		second_fixture = frappe._dict(company=company, cc=cost_center, flat=flat, contract=other, helper=self.helper)
		second_invoice = installment_tests.TestDunningInstallmentsIntegration._invoice(second_fixture)
		self.assertNotEqual(first_invoice.customer, second_invoice.customer)
		self.assertNotEqual(first_invoice.wohnung, second_invoice.wohnung)

		shared = "shared@example.invalid"
		other_only = "other@example.invalid"
		legacy = "legacy@example.invalid"
		contact = self._contact([shared], self.contract, other)
		foreign_contact = self._contact([other_only], other)
		self._contact([legacy]).append("links", {
			"link_doctype": "Customer", "link_name": self.contract.kunde,
		}).db_insert()
		args = {
			"dunning_type": self._letter_type(first_invoice, fee=0), "posting_date": "2026-10-16",
			"zinsen_aktiv": False, "mahngebuehr": 0,
		}
		first_args = dict(args, sales_invoices=[first_invoice.name])
		second_args = dict(args, sales_invoices=[second_invoice.name])

		with patch.object(mahnung_workflow, "nowdate", return_value="2026-12-01"):
			first = mahnung_workflow._build_mieter(first_invoice.customer)
			second = mahnung_workflow._build_mieter(second_invoice.customer)
		self.assertEqual(first["email_recipients"], [legacy, shared])
		self.assertEqual(second["email_recipients"], [other_only, shared])
		self.assertEqual([row["beleg"] for row in first["posten"]], [first_invoice.name])
		self.assertEqual([row["beleg"] for row in second["posten"]], [second_invoice.name])

		with (
			patch.object(EmailAccount, "find_outgoing", return_value=frappe.new_doc(
				"Email Account", email_id="sender@example.invalid",
			)),
			patch.object(mahnung_workflow, "_render_dunning_pdf", return_value=b"%PDF-1.4"),
			patch.object(EmailQueue, "send") as send,
			patch.object(frappe, "sendmail", wraps=frappe.sendmail) as queue_mail,
		):
			mahnung_workflow.render_dunning_preview_pdf(**first_args)
			draft = mahnung_workflow.create_dunning(**first_args, kanal="E-Mail", finalize=False)
			self.assertEqual(self._queue_names(draft["dunning"]), [])
			frappe.get_doc("Dunning", draft["dunning"]).delete()
			with self.assertRaisesRegex(frappe.ValidationError, "passt nicht mehr zum Mietvertrag"):
				mahnung_workflow.create_dunning(**first_args, kanal="E-Mail", email_recipients=[other_only])
			with self.assertRaisesRegex(frappe.ValidationError, "nur Rechnungen eines Mieters"):
				mahnung_workflow.create_dunning(
					**args, sales_invoices=[first_invoice.name, second_invoice.name],
					kanal="E-Mail", email_recipients=[shared],
				)

			partner = frappe.get_doc("Vertragspartner", frappe.db.get_value(
				"Vertragspartner", {"parent": self.contract.name, "mieter": contact.name},
			))
			frappe.db.delete("Vertragspartner", {"name": partner.name})
			with self.assertRaisesRegex(frappe.ValidationError, "passt nicht mehr zum Mietvertrag"):
				mahnung_workflow.create_dunning(**first_args, kanal="E-Mail", email_recipients=[shared])
			queue_mail.assert_not_called()
			partner.db_insert()
			first_result = mahnung_workflow.create_dunning(
				**first_args, kanal="E-Mail", email_recipients=[shared, legacy],
			)
			second_result = mahnung_workflow.create_dunning(
				**second_args, kanal="E-Mail", email_recipients=[shared, other_only],
			)
		send.assert_not_called()
		self.assertEqual(queue_mail.call_count, 2)

		for result, invoice, recipients in (
			(first_result, first_invoice, {shared, legacy}), (second_result, second_invoice, {shared, other_only}),
		):
			dunning = frappe.get_doc("Dunning", result["dunning"])
			queue = frappe.get_doc("Email Queue", result["email_queue"])
			self.assertEqual(dunning.customer, invoice.customer)
			self.assertEqual({row.sales_invoice for row in dunning.overdue_payments}, {invoice.name})
			self.assertEqual(queue.reference_name, dunning.name)
			self.assertEqual({row.recipient for row in queue.recipients}, recipients)
			evidence = [row for row in get_communication_data("Dunning", dunning.name) if row.name == queue.communication]
			self.assertEqual(len(evidence), 1)
			self.assertFalse(evidence[0].recipients)
			self.assertFalse(frappe.db.exists("Communication Link", {"parent": queue.communication}))
			queue.update_status("Error", error="synthetic failure")

		for customer, foreign, foreign_address in (
			(first_invoice.customer, second_result, other_only), (second_invoice.customer, first_result, legacy),
		):
			timeline = get_communication_data("Customer", customer)
			self.assertNotIn(foreign["dunning"], {row.reference_name for row in timeline})
			self.assertNotIn(foreign_address, frappe.as_json(timeline))

		role = frappe.get_doc({"doctype": "Role", "role_name": self.point}).insert()
		for doctype in ("Sales Invoice", "Dunning", "Customer", "Mietvertrag", "Wohnung"):
			frappe.get_doc({
				"doctype": "Custom DocPerm", "parent": doctype, "parenttype": "DocType",
				"parentfield": "permissions", "role": role.name, "read": 1, "permlevel": 0,
				**dict.fromkeys(("create", "write", "submit", "cancel"), int(doctype == "Dunning")),
			}).db_insert()
			frappe.clear_cache(doctype=doctype)
		user = frappe.get_doc({
			"doctype": "User", "email": f"{self.point}@example.invalid", "first_name": "Mahnfall Test",
			"send_welcome_email": 0, "roles": [{"role": role.name}],
		}).insert()
		frappe.get_doc({
			"doctype": "User Permission", "user": user.name, "allow": "Wohnung", "for_value": self.flat.name,
			"apply_to_all_doctypes": 0, "applicable_for": "Mietvertrag",
		}).insert()
		previous_user = frappe.session.user
		try:
			frappe.set_user(user.name)
			self.assertTrue(frappe.has_permission("Mietvertrag", "read", doc=self.contract.name))
			self.assertFalse(frappe.has_permission("Mietvertrag", "read", doc=other.name))
			self.assertFalse(frappe.has_permission("Contact", "read", doc=contact))
			with patch.object(mahnung_workflow, "nowdate", return_value="2026-12-01"):
				detail = mahnung_workflow._build_mieter(first_invoice.customer)
			self.assertEqual(detail["email_recipients"], [])
			self.assertNotIn(contact.full_name, frappe.as_json(detail))
			self.assertNotIn(foreign_contact.full_name, frappe.as_json(detail))
			detail = mahnung_workflow.get_dunning_detail(first_result["dunning"])
			self.assertEqual(detail["email_recipients"], [])
			self.assertFalse(detail["can_retry_email"])
			standard = get_standard_document("Dunning", first_result["dunning"])
			self.assertFalse(standard.get("hv_dispatch"))
			self.assertNotIn(shared, frappe.as_json(standard))
			self.assertNotIn(legacy, frappe.as_json(standard))
			with self.assertRaises(frappe.PermissionError):
				get_standard_document("HV Dunning Dispatch", first_result["dunning"])
			with self.assertRaisesRegex(frappe.ValidationError, "fehlt eine gültige"):
				mahnung_workflow.retry_dunning_email(first_result["dunning"])
			with self.assertRaisesRegex(frappe.ValidationError, "fehlt eine gültige"):
				mahnung_workflow.create_dunning(**first_args, kanal="E-Mail", email_recipients=[shared])
		finally:
			frappe.set_user(previous_user)

		frappe.db.delete("Vertragspartner", {"name": partner.name})
		with self.assertRaisesRegex(frappe.ValidationError, "passt nicht mehr zum Mietvertrag"):
			mahnung_workflow.retry_dunning_email(first_result["dunning"])
		frappe.db.set_value("Contact Email", contact.email_ids[0].name, "email_id", "new@example.invalid")
		with self.assertRaisesRegex(frappe.ValidationError, "passt nicht mehr zum Mietvertrag"):
			mahnung_workflow.retry_dunning_email(second_result["dunning"])
		for result in (first_result, second_result):
			self.assertEqual(frappe.db.get_value("Email Queue", result["email_queue"], "status"), "Error")

		try:
			frappe.set_user(user.name)
			cancelled = cancel_standard_document("Dunning", first_result["dunning"])
		finally:
			frappe.set_user(previous_user)
		self.assertEqual(cancelled["docstatus"], 2)
		self.assertFalse(cancelled.get("hv_dispatch"))
		self.assertNotIn(shared, frappe.as_json(cancelled))
		self.assertNotIn(legacy, frappe.as_json(cancelled))

	def test_cancelled_failed_queue_cannot_send_after_standard_retry(self):
		address = "cancelled@example.invalid"
		self._contact([address], self.contract)
		invoice = self._invoice()
		account = frappe.new_doc("Email Account", email_id="sender@example.invalid")
		with (
			patch.object(EmailAccount, "find_outgoing", return_value=account),
			patch.object(mahnung_workflow, "_render_dunning_pdf", return_value=b"%PDF-1.4"),
		):
			result = mahnung_workflow.create_dunning(
				[invoice.name], self._letter_type(invoice), posting_date="2026-10-16",
				mahngebuehr=0, zinsen_aktiv=False, kanal="E-Mail", email_recipients=[address],
			)
		queue = frappe.get_doc("Email Queue", result["email_queue"])
		queue.update_status("Error", error="synthetic failure")
		doc = frappe.get_doc("Dunning", result["dunning"])
		doc.cancel()
		self.assertEqual(doc.docstatus, 2)
		email_queue_module.retry_sending([queue.name])
		self.assertEqual(frappe.db.get_value("Email Queue", queue.name, "status"), "Not Sent")
		with patch.object(EmailQueue, "send") as send:
			email_queue_module.send_now(queue.name, force_send=True)
		send.assert_not_called()
		self.assertEqual(frappe.db.get_value("Email Queue", queue.name, "status"), "Error")
		detail = mahnung_workflow.get_dunning_detail(doc.name)
		self.assertEqual(detail["status"], "E-Mail-Versand gestoppt")
		self.assertFalse(detail["can_retry_email"])

	def test_previews_and_drafts_do_not_send_and_history_needs_evidence(self):
		invoice = self._invoice()
		args = {"sales_invoices": [invoice.name], "dunning_type": self._letter_type(invoice),
			"posting_date": "2026-10-16", "zinsen_aktiv": False}
		pdf = b"%PDF-1.4\n% synthetic test PDF\n"
		with patch.object(frappe, "sendmail") as send, patch.object(
			mahnung_workflow, "_render_dunning_pdf", return_value=pdf,
		):
			self.assertTrue(mahnung_workflow.render_dunning_preview_pdf(**args)["pdf_base64"])
			draft = mahnung_workflow.create_dunning(**args, kanal="E-Mail", finalize=False)
			self.assertTrue(draft["draft"])
			self.assertEqual(mahnung_workflow._history_entry(draft["dunning"])["status"], "Versandstatus unbekannt")
			frappe.get_doc("Dunning", draft["dunning"]).delete()
			letter = mahnung_workflow.create_dunning(**args)
			self.assertEqual(letter["status"], "Brief-PDF erzeugt")
			self.assertTrue(mahnung_workflow.render_dunning_preview_pdf(dunning=letter["dunning"])["pdf_base64"])
		send.assert_not_called()
		self.assertEqual(self._queue_names(letter["dunning"]), [])
