"""Transactional CSV and bank proposal test on a disposable Frappe site."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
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
from hausverwaltung.proposals import frappe_service
from hausverwaltung.proposals.frappe_guards import service_scope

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
	def test_dispatch_skips_import_replaced_after_binding_trigger(self):
		if not frappe.conf.get("hv_disposable_test_site"):
			self.skipTest("Requires a disposable site")
		bank = fixtures.ensure_bankimport_bank_account()
		changed_file = self._file(CSV.replace("17,00", "18,00"))
		name = frappe.get_doc({
			"doctype": "Bankauszug Import", "bank_account": bank["bank_account"],
			"csv_file": self._file(CSV),
		}).insert().name
		with patch.dict(frappe.conf, self._config("bank-dispatch-race@example.invalid")):
			parse_csv(name)
			old_job = dispatch.status(name)["name"]
			frappe.db.commit()
			commit = frappe.db.commit
			new_jobs = []

			def replace_import_after_first_commit():
				commit()
				if not new_jobs:
					self.assertTrue(frappe.db.get_value(dispatch.JOB, old_job, "trigger_digest"))
					frappe.db.set_value("Bankauszug Import", name, "csv_file", changed_file)
					parse_csv(name)
					new_jobs.append(dispatch.status(name)["name"])
					commit()

			with patch.object(frappe.db, "commit", side_effect=replace_import_after_first_commit), \
					patch.object(dispatch.requests, "post", return_value=Mock(status_code=401)) as post:
				dispatch.deliver_jobs()
				post.assert_not_called()
			self.assertEqual(frappe.db.get_value(dispatch.JOB, old_job, ["status", "attempts"]), ("Superseded", 0))
			[new_job] = new_jobs
			self.assertNotEqual(old_job, new_job)
			self.assertEqual(dispatch.status(name)["status"], "Queued")

			issue_id = str(uuid4())
			response = Mock(status_code=202, json=lambda: {"status": "issue_created", "linkedIssueId": issue_id})
			with patch.object(dispatch.requests, "post", return_value=response) as post:
				dispatch.deliver_jobs()
				post.assert_called_once()
				self.assertEqual(post.call_args.kwargs["headers"]["Idempotency-Key"], new_job)
			self.assertEqual(dispatch.status(name)["issue_id"], issue_id)
	def test_two_imports_keep_separate_assignments_and_proposal_packages(self):
		if not frappe.conf.get("hv_disposable_test_site"):
			self.skipTest("Requires a disposable site")
		bank = fixtures.ensure_bankimport_bank_account()
		account = fixtures._ensure_income_account(bank["company"])
		agent = f"bank-pair-{uuid4().hex[:10]}@example.invalid"
		frappe.get_doc({
			"doctype": "User", "email": agent, "first_name": "Bankagent", "send_welcome_email": 0,
			"roles": [{"role": "HV Proposal Agent"}],
		}).insert()
		for doctype, target in [
			("Bank Account", bank["bank_account"]), ("Account", account),
			("Account", frappe.db.get_value("Bank Account", bank["bank_account"], "account")),
			("Cost Center", frappe.db.get_value("Company", bank["company"], "cost_center")),
		]:
			if target:
				frappe.share.add(doctype, target, user=agent, read=1)
		with patch.dict(frappe.conf, self._config(agent)):
			imports = []
			for reference in ("PAIR-A", "PAIR-B"):
				name = frappe.get_doc({
					"doctype": "Bankauszug Import", "bank_account": bank["bank_account"],
					"csv_file": self._file(CSV.replace("TEST-4711", reference)),
				}).insert().name
				frappe.share.add("Bankauszug Import", name, user=agent, read=1)
				self.assertEqual(parse_csv(name)["count"], 2)
				frappe.db.commit()
				imports.append(name)
			jobs = [dispatch.status(name)["name"] for name in imports]
			self.assertNotEqual(*jobs)
			assignments = dict(zip(jobs, imports, strict=True))
			issues = {job: str(uuid4()) for job in jobs}

			def simulate_paperclip(url, *, data, headers, **options):
				job = headers["Idempotency-Key"]
				self.assertEqual(json.loads(data)["variables"], {"import_name": assignments[job], "dispatch_id": job})
				return Mock(status_code=202, json=lambda: {"status": "issue_created", "linkedIssueId": issues[job]})

			with patch.object(dispatch.requests, "post", side_effect=simulate_paperclip) as post:
				dispatch.deliver_jobs()
				dispatch.deliver_jobs()
				self.assertEqual(post.call_count, 2)
			self.assertEqual([dispatch.status(name)["issue_id"] for name in imports], [issues[job] for job in jobs])

			with self._agent(agent):
				with self.assertRaisesRegex(frappe.ValidationError, "anderen Zeilenstand"):
					dispatch.assignment(imports[0], jobs[1])
				for job, name in assignments.items():
					assignment = dispatch.assignment(name, job)
					matched, unclear = frappe.get_doc("Bankauszug Import", name).rows
					lanes = [{"row": matched.name, "steps": [{
						"action": "hv.bankimport.journal_entry/v1",
						"payload": {"import_name": name, "row": matched.name,
							"fingerprint": bank_action.fingerprint(matched), "parameters": {"account": account}},
						"metadata": {"title": "Eindeutige Referenz", "summary": "Synthetischer Prüffall",
							"rationale": "Die Referenz entspricht dem synthetischen Testfall.",
							"confidence": {"level": "hoch"}, "lane": {"key": matched.name, "label": "Eindeutige Zeile"}},
					}]}, {"row": unclear.name, "note": "Kein eindeutiger Beleg gefunden."}]
					bank_packages.publish(name, assignment["package"], lanes, snapshot=assignment["snapshot"])
					frappe.db.commit()

			packages = {item["package"]: item["reference"]["name"]
				for item in frappe_service.list_packages(kind="booking", agent=agent)}
			self.assertEqual(packages, {dispatch.PACKAGE_PREFIX + job: name for job, name in assignments.items()})
			for job, name in assignments.items():
				overview = get_overview(name)
				self.assertEqual(overview["import"]["ki"]["package"], dispatch.PACKAGE_PREFIX + job)
				self.assertEqual(overview["rows"][0]["ki"]["status"], "Pending")
				self.assertEqual(overview["import"]["ki"]["counts"]["none"], 1)
				self.assertFalse(any(row["paymentDocument"] for row in overview["rows"]))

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
		config = self._config(agent) | {"hv_bank_agent_dispatch_enabled": False}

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

			with self._agent(agent):
				self.assertFalse(frappe.has_permission("Bankauszug Import", "write", doc=name))
				assignment = dispatch.assignment(name, job_id)
				self.assertEqual(assignment["package"], package)
				self.assertEqual([row["name"] for row in assignment["rows"]], [row.name for row in rows])
			frappe.db.set_value(rows[0].doctype, rows[0].name, "auftraggeber", "Nachträglich ergänzt")
			frappe.db.commit()
			with self._agent(agent):
				with self.assertRaisesRegex(frappe.ValidationError, "seit der Prüfung geändert"):
					bank_packages.publish(name, package, lanes, snapshot=assignment["snapshot"])
			frappe.db.rollback()
			with self._agent(agent):
				snapshot = dispatch.assignment(name, job_id)["snapshot"]
				self.assertEqual(bank_packages.publish(name, package, lanes, snapshot=snapshot), {"package": package})
				frappe.db.commit()
			frappe.db.set_value(rows[0].doctype, rows[0].name, "auftraggeber", rows[0].auftraggeber)
			frappe.db.commit()
			with self._agent(agent):
				self.assertEqual(dispatch.assignment(name, job_id)["existing_package"], package)
				self.assertEqual(bank_packages.publish(name, package, lanes, snapshot=snapshot), {"package": package})
				frappe.db.commit()
			overview = get_overview(name)
			self.assertEqual(overview["import"]["ki"]["package"], package)
			self.assertEqual(overview["rows"][0]["ki"]["status"], "Pending")
			self.assertEqual(overview["import"]["ki"]["counts"]["none"], 1)
			self.assertFalse(any(row["paymentDocument"] for row in overview["rows"]))

			with service_scope():
				bank_packages.record_request(package, rows[1].name, "Bitte auf Journalbuchung prüfen.")
			frappe.db.commit()
			first_step = overview["rows"][0]["ki"]["steps"][0]
			binding = {"id": first_step["proposal"], "revision": first_step["revision"], "hash": first_step["hash"]}
			with self._agent(agent):
				self.assertEqual([request.row for request in bank_packages.open_requests(name)], [rows[1].name])
				step = deepcopy(lanes[0]["steps"][0])
				revised = frappe_service.revise(binding, step["payload"], metadata=step["metadata"])
				self.assertEqual(revised["revision"], 2)
				step["payload"].update(row=rows[1].name, fingerprint=bank_action.fingerprint(rows[1]))
				step["metadata"]["lane"] = {"key": rows[1].name, "label": "Nachgeprüfte Zeile"}
				bank_packages.answer_abstention(name, package, rows[1].name, [step])
				frappe.db.commit()
				self.assertEqual(bank_packages.open_requests(name), [])

			bank_doc = frappe.get_doc("Bank Account", bank["bank_account"])
			ledger = frappe.get_doc({
				"doctype": "Account", "account_name": f"Testbank {key}", "company": bank["company"],
				"parent_account": frappe.db.get_value("Account", bank_doc.account, "parent_account"),
				"account_type": "Bank",
			}).insert()
			other_bank = frappe.get_doc({
				"doctype": "Bank Account", "account_name": ledger.account_name, "company": bank["company"],
				"is_company_account": 1, "account": ledger.name, "bank": bank_doc.bank,
			}).insert()
			frappe.share.add("Bankauszug Import", name, user=agent, read=1, write=1)
			frappe.db.commit()
			with self._agent(agent):
				manual = dispatch.assignment(name)
			frappe.db.set_value("Bankauszug Import", name, "bank_account", other_bank.name)
			frappe.db.commit()
			with self._agent(agent):
				with self.assertRaisesRegex(frappe.ValidationError, "seit der Prüfung geändert"):
					bank_packages.publish(name, manual["package"], lanes, snapshot=manual["snapshot"])
			frappe.db.rollback()
			frappe.db.set_value("Bankauszug Import", name, "bank_account", bank["bank_account"])
			frappe.db.commit()
			with self._agent(agent):
				legacy_package = f"BANK-LEGACY-{key}"
				self.assertEqual(bank_packages.publish(name, legacy_package, lanes), {"package": legacy_package})
				frappe.db.commit()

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
	def _config(agent):
		return {
			"hv_bank_proposals_enabled": True, "hv_bank_agent_dispatch_enabled": True,
			"hv_bank_agent_user": agent,
			"hv_bank_agent_webhook_url": "https://paperclip.invalid/api/routine-triggers/public/dev-bank/fire",
			"hv_bank_agent_webhook_secret": "synthetic-hmac-secret",
		}

	@staticmethod
	@contextmanager
	def _agent(user):
		frappe.set_user(user)
		try:
			yield
		finally:
			frappe.set_user("Administrator")

	@staticmethod
	def _file(content):
		return frappe.get_doc({
			"doctype": "File", "file_name": f"hv-bank-{uuid4().hex}.csv",
			"content": content, "is_private": 1,
		}).insert().file_url
