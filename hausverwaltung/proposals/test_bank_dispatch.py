"""Transactional CSV and bank proposal test on a disposable Frappe site."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import hmac
import json
from threading import Barrier
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import frappe
import requests

from hausverwaltung import cypress_fixtures as fixtures
from hausverwaltung.hausverwaltung.doctype.bankauszug_import.bankauszug_import import parse_csv
from hausverwaltung.hausverwaltung.page.bankimport_v2.bankimport_v2 import get_overview
from hausverwaltung.proposals import bank_action, bank_dispatch as dispatch, bank_packages

HEADER = "Buchungstag;Betrag;Verwendungszweck\n"
CSV = HEADER + "03.04.2026;100,00;Eindeutige Referenz TEST-4711\n04.04.2026;17,00;Offene Zuordnung\n"


@contextmanager
def _connection(site, sites_path, config):
	frappe.init(site=site, sites_path=sites_path)
	frappe.connect()
	frappe.conf.update(config)
	frappe.set_user("Administrator")
	try:
		yield
	finally:
		frappe.db.rollback()
		frappe.destroy()


class TestBankDispatch(unittest.TestCase):
	def test_import_to_review_with_lost_delivery_result(self):
		if not frappe.conf.get("hv_disposable_test_site"):
			self.skipTest("Requires a disposable site and separate database connections")
		bank = fixtures.ensure_bankimport_bank_account()
		account = fixtures._ensure_income_account(bank["company"])
		key = uuid4().hex[:10]
		agent = f"bank-auto-{key}@example.invalid"
		frappe.get_doc({
			"doctype": "User", "email": agent, "first_name": "Bankagent", "send_welcome_email": 0,
			"roles": [{"role": "HV Proposal Agent"}],
		}).insert()
		import_doc = frappe.get_doc({
			"doctype": "Bankauszug Import", "bank_account": bank["bank_account"],
			"csv_file": self._file(CSV),
		}).insert()
		name = import_doc.name
		for doctype, target in [
			("Bankauszug Import", name), ("Bank Account", bank["bank_account"]), ("Account", account),
			("Account", frappe.db.get_value("Bank Account", bank["bank_account"], "account")),
			("Cost Center", frappe.db.get_value("Company", bank["company"], "cost_center")),
		]:
			if target:
				frappe.share.add(doctype, target, user=agent, read=1)
		frappe.db.commit()

		site, sites_path = frappe.local.site, frappe.local.sites_path
		config = {
			"hv_bank_proposals_enabled": True, "hv_bank_agent_dispatch_enabled": False,
			"hv_bank_agent_user": agent,
			"hv_bank_agent_webhook_url": "https://paperclip.invalid/api/routine-triggers/public/dev-bank/fire",
			"hv_bank_agent_webhook_secret": "synthetic-hmac-secret",
		}

		def jobs():
			return frappe.get_all(dispatch.JOB, filters={"import_name": name}, pluck="name")

		def saved_rows():
			return frappe.get_doc("Bankauszug Import", name).rows

		def parse():
			with _connection(site, sites_path, config):
				barrier.wait(timeout=10)
				try:
					result = parse_csv(name)
				except frappe.QueryDeadlockError:
					# MariaDB CHECKREAD can reject the concurrent request.
					# Its request transaction is rolled back on exit.
					return None
				frappe.db.commit()
				return result["count"]

		with patch.dict(frappe.conf, config):
			self.assertEqual(parse_csv(name)["count"], 2)
			frappe.db.commit()
			self.assertEqual(jobs(), [])
		config["hv_bank_agent_dispatch_enabled"] = True

		with patch.dict(frappe.conf, config):
			parse_csv(name)
			self.assertEqual(len(jobs()), 1)
			with ThreadPoolExecutor(1) as pool:
				def visible_jobs():
					with _connection(site, sites_path, config):
						return jobs()
				self.assertEqual(pool.submit(visible_jobs).result(timeout=10), [])
			frappe.db.rollback()
			self.assertEqual(jobs(), [])
			frappe.db.rollback()

			barrier = Barrier(2)
			with ThreadPoolExecutor(2) as pool:
				futures = [pool.submit(parse) for _ in range(2)]
				counts = [future.result(timeout=30) for future in futures]
			self.assertIn(2, counts)
			self.assertTrue(all(count in {2, None} for count in counts))
			[job_id] = jobs()
			rows = saved_rows()
			self.assertEqual(parse_csv(name)["count"], 2)
			frappe.db.commit()
			self.assertEqual([row.name for row in saved_rows()], [row.name for row in rows])
			frappe.db.set_value("Bankauszug Import", name, "saldo_laut_csv", 123)
			frappe.db.commit()
			self.assertEqual(jobs(), [job_id])

			remote_jobs = {}
			issue_id = str(uuid4())

			def simulate_paperclip(url, *, data, headers, **options):
				self.assertTrue(options["allow_redirects"] is False)
				self.assertNotIn("Authorization", headers)
				signature = hmac.new(config["hv_bank_agent_webhook_secret"].encode(), data, hashlib.sha256)
				self.assertEqual(headers["X-Hub-Signature-256"], "sha256=" + signature.hexdigest())
				self.assertEqual(json.loads(data), {"variables": {"import_name": name, "dispatch_id": job_id}})
				self.assertEqual(headers["Idempotency-Key"], job_id)
				if job_id not in remote_jobs:
					remote_jobs[job_id] = issue_id
					raise requests.Timeout()
				return Mock(status_code=202, json=lambda: {"status": "issue_created", "linkedIssueId": issue_id})

			with patch.object(dispatch.requests, "post", return_value=Mock(status_code=401)):
				dispatch.deliver_jobs()
			self.assertIn("Anmeldung", dispatch.status(name)["error_message"])
			dispatch.retry(name, job_id)
			frappe.db.commit()
			with patch.object(dispatch.requests, "post", side_effect=simulate_paperclip) as post:
				dispatch.deliver_jobs()
				self.assertEqual(dispatch.status(name)["status"], "Delivery Error")
				self.assertEqual(len(saved_rows()), 2)
				dispatch.retry(name, job_id)
				frappe.db.commit()
				dispatch.deliver_jobs()
				dispatch.deliver_jobs()
				self.assertEqual(post.call_count, 2)
			self.assertEqual(remote_jobs, {job_id: issue_id})
			self.assertEqual(dispatch.status(name)["issue_id"], issue_id)

			package = dispatch.PACKAGE_PREFIX + job_id
			lanes = [{
				"row": rows[0].name,
				"steps": [{
					"action": "hv.bankimport.journal_entry/v1",
					"payload": {"import_name": name, "row": rows[0].name, "fingerprint": bank_action.fingerprint(rows[0]),
						"parameters": {"account": account}},
					"metadata": {"title": "Eindeutige Referenz", "summary": "Synthetische passende Referenz",
						"rationale": "Die Referenz entspricht dem synthetischen Testfall.",
						"confidence": {"level": "hoch", "score": .99},
						"lane": {"key": rows[0].name, "label": "Eindeutige Zeile"}},
				}],
			}, {"row": rows[1].name, "note": "Kein eindeutiger Beleg gefunden."}]

			try:
				frappe.set_user(agent)
				self.assertFalse(frappe.has_permission("Bankauszug Import", "write", doc=name))
				self.assertEqual(dispatch.assignment(name, job_id)["package"], package)
				self.assertEqual(bank_packages.publish(name, package, lanes), {"package": package})
				self.assertEqual(bank_packages.publish(name, package, lanes), {"package": package})
				self.assertEqual(dispatch.assignment(name, job_id)["existing_package"], package)
				frappe.db.commit()
			finally:
				frappe.set_user("Administrator")
			overview = get_overview(name)
			self.assertEqual(overview["import"]["ki"]["package"], package)
			self.assertEqual(overview["rows"][0]["ki"]["status"], "Pending")
			self.assertEqual(overview["import"]["ki"]["counts"]["none"], 1)
			self.assertFalse(any(row["paymentDocument"] for row in overview["rows"]))

			frappe.db.set_value("Bankauszug Import", name, "csv_file", self._file(CSV.replace("17,00", "18,00")))
			self.assertEqual(parse_csv(name)["count"], 2)
			frappe.db.commit()
			self.assertEqual(len(jobs()), 2)
			self.assertNotEqual(dispatch.status(name)["name"], job_id)
			with self.assertRaises(frappe.ValidationError):
				dispatch.check_package(agent, frappe.get_doc("Bankauszug Import", name), package)

			frappe.db.set_value("Bankauszug Import", name, "csv_file", self._file(HEADER))
			self.assertEqual(parse_csv(name)["count"], 0)
			frappe.db.commit()
			self.assertEqual(len(jobs()), 2)
			self.assertEqual(dispatch.status(name), {})
			with patch.object(dispatch.requests, "post") as post:
				dispatch.deliver_jobs()
				post.assert_not_called()

	@staticmethod
	def _file(content):
		return frappe.get_doc({
			"doctype": "File", "file_name": f"hv-bank-{uuid4().hex}.csv",
			"content": content, "is_private": 1,
		}).insert().file_url
