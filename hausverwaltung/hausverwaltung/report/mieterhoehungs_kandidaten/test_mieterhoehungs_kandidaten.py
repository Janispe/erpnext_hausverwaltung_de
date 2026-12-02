from datetime import date
from unittest import TestCase
from unittest.mock import patch

import frappe

from hausverwaltung.hausverwaltung.report.mieterhoehungs_kandidaten import mieterhoehungs_kandidaten as report


class TestMieterhoehungsKandidaten(TestCase):
	def rows(self, stichtag, *rates, translate=None, **filters):
		contracts = [{"mietvertrag": "MV-Test", "vertrag_von": rates[0][0]}]
		staffeln = [{"parent": "MV-Test", "von": start, "miete": amount} for start, amount in rates]
		with (
			patch.object(report, "frappe") as report_frappe,
			patch.object(report, "enrich_link_titles"),
			patch.object(report, "_", side_effect=translate or (lambda text: text)),
		):
			report_frappe.db.sql.side_effect = [contracts, staffeln]
			report_frappe.throw.side_effect = frappe.throw
			return report.execute({"stichtag": stichtag, **filters})[1]

	def test_leap_day_uses_last_valid_day_three_years_ago(self):
		rows = self.rows("2024-02-29", ("2021-02-28", 500), ("2021-03-01", 550))
		self.assertEqual(rows[0]["erhoehung_3j_pct"], 10.0)
		self.assertEqual(rows[0]["vergleichszeitraum_monate"], 36)

	def test_waiting_period_ends_on_calendar_anniversary(self):
		rates = [("2021-01-01", 500), ("2023-04-01", 520)]
		self.assertEqual(self.rows("2024-03-31", *rates, nur_kandidaten=1), [])
		self.assertEqual(len(self.rows("2024-04-01", *rates, nur_kandidaten=1)), 1)

	def test_waiting_status_names_the_filter_deadline(self):
		rates = [("2021-01-01", 500), ("2023-04-01", 520)]
		rows = self.rows("2024-03-31", *rates)
		self.assertEqual(rows[0]["status"], f"Sperrfrist endet am {frappe.utils.formatdate('2024-04-01')}")

	def test_out_of_range_or_invalid_wait_is_reported_as_a_filter_error(self):
		rates = [("2021-01-01", 500), ("2023-04-01", 520)]
		for months in (120000, 100000, -1, "invalid", "1.5"):
			with self.subTest(months=months), self.assertRaisesRegex(frappe.ValidationError, "Sperrfrist"):
				self.rows("2024-03-31", *rates, sperrfrist_monate=months)
		self.assertEqual(self.rows("2024-03-31", *rates, sperrfrist_monate=1200, nur_kandidaten=1), [])

	def test_one_cent_increase_starts_waiting_period(self):
		rows = self.rows("2024-06-01", ("2020-01-01", 500), ("2024-05-01", 500.01))
		self.assertEqual(rows[0]["letzte_erhoehung"], date(2024, 5, 1))
		self.assertIn("Sperrfrist", rows[0]["status"])

	def test_one_cent_future_increase_counts_as_staffel(self):
		rates = [("2020-01-01", 500), ("2025-01-01", 500.01)]
		self.assertEqual(self.rows("2024-06-01", *rates, nur_kandidaten=1), [])

	def test_translated_status_keeps_eligible_candidate(self):
		def translate(text):
			if text.startswith("Erhöhung möglich"):
				return "Rent increase possible (+{0:.1f}%)"
			return text

		rows = self.rows("2024-06-01", ("2020-01-01", 500), nur_kandidaten=1, translate=translate)
		self.assertEqual(len(rows), 1)
		self.assertIn("Rent increase possible", rows[0]["status"])


class TestContractSelection(TestCase):
	def test_contract_filters_and_last_valid_unit_condition(self):
		# Isolate the report by property. Roll back the synthetic reporting
		# history, including the cancelled rows, in the same transaction.
		prefix = f"HV-report-{frappe.generate_hash(length=10)}"
		savepoint = "report_mieterhoehung"
		frappe.db.savepoint(savepoint)
		self.addCleanup(frappe.db.rollback, save_point=savepoint)

		def fixture(doctype, suffix, **values):
			name = f"{prefix}-{suffix}"
			frappe.get_doc({"doctype": doctype, "name": name, **values}).db_insert()
			return name

		immobilie = fixture("Immobilie", "Haus")
		wohnung = fixture("Wohnung", "Wohnung", immobilie=immobilie)
		fixture(
			"Wohnungszustand", "gueltig", wohnung=wohnung, ab="2020-01-01",
			größe=50, mietspiegelkategorie=2, merkmalpunkte=1,
		)
		fixture(
			"Wohnungszustand", "storniert", wohnung=wohnung, ab="2021-01-01",
			größe=75, mietspiegelkategorie=4, merkmalpunkte=3, docstatus=2,
		)

		def contract(suffix, start, end=None, docstatus=1):
			customer = fixture("Customer", f"Kunde-{suffix}", customer_name=f"Test {suffix}")
			name = fixture(
				"Mietvertrag", suffix, wohnung=wohnung, kunde=customer, von=start, bis=end, docstatus=docstatus,
			)
			fixture(
				"Staffelmiete", f"Miete-{suffix}", parent=name, parenttype="Mietvertrag",
				parentfield="miete", von=start, miete=500,
			)
			return name

		current = contract("laufend", "2020-01-01")
		ended = contract("beendet", "2017-01-01", "2019-12-31")
		future = contract("kuenftig", "2030-01-01")
		contract("storno", "2010-01-01", docstatus=2)
		for filters, expected in (
			({"nur_aktive_vertraege": 1}, {current}),
			({"nur_aktive_vertraege": 0}, {current, ended, future}),
			({}, {current, ended, future}),  # Desk omits unchecked checkboxes.
			({"nur_kandidaten": 1}, {current}),
		):
			with self.subTest(filters=filters):
				rows = report.execute({"stichtag": "2024-06-01", "immobilie": immobilie, **filters})[1]
				self.assertEqual({row["mietvertrag"] for row in rows}, expected)
				for row in rows:
					self.assertEqual(
						(row["groesse_qm"], row["mietspiegel_kategorie"], row["merkmalpunkte"]),
						(50, 2, 1),
					)
					if row["mietvertrag"] in {ended, future}:
						self.assertEqual(row["status"], frappe._("Mietvertrag am Stichtag nicht aktiv"))
