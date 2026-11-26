"""Focused HTTP contract on a disposable loopback Frappe site."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import re
import sys
from threading import Barrier
import unittest
from urllib.parse import urlencode
from uuid import uuid4

from proposals_http_contracts import Client, HTTPFailure, binding

APP = "/api/method/hausverwaltung.proposals."
PROCESS = "/api/method/hausverwaltung.hv_proposals.process_tasks."
ENGINE = "/api/method/process_engine.process_engine.doctype.prozess_instanz.prozess_instanz."
INSTANCE = "Prozess Instanz"


class Contracts(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.agent = cls.login("process-agent", "agent")
		cls.reviewer = cls.login("process-reviewer", "reviewer")
		cls.reader = cls.login("process-reader", "reviewer")
		cls.no_create = cls.login("process-no-create", "reviewer")
		cls.admin = cls.login("Administrator", "admin")

	@classmethod
	def login(cls, account, password):
		client = Client(cls.base)
		client.login(account if account == "Administrator" else f"{account}@hv4.invalid", cls.auth[password])
		return client

	def context(self, case):
		return {key: self.fixture[case][key] for key in ("instance", "row")}

	def call(self, client, method, case, **data):
		return client.call(PROCESS + method, self.context(case) | data)["message"]

	def submit(self, case, *, client=None, key=None, **values):
		return self.call(client or self.agent, "submit", case, key=key or uuid4().hex,
			values=values or {"description": f"KI Pilot {case}"})

	def accept(self, case, proposal, *, client=None):
		return self.call(client or self.reviewer, "accept", case, binding=binding(proposal))

	def manual(self, case, *, raw=False, values=None):
		ctx = self.context(case)
		payload = {"user_values": values or {"description": f"Manuell Pilot {case}"}}
		if raw:
			data = {"docname": ctx["instance"], "action": "create_linked_doc",
				"payload_json": json.dumps(payload | {"row_name": ctx["row"]})}
			return self.reviewer.call(ENGINE + "dispatch_workflow_action", data)["message"]
		return self.reviewer.call(ENGINE + "run_task_action", {
			"docname": ctx["instance"], "row_name": ctx["row"], "action_key": "create_linked",
			"payload_json": json.dumps(payload),
		})["message"]

	def state(self, case):
		doc = self.admin.resource(INSTANCE, self.context(case)["instance"])
		row = next(r for r in doc["aufgaben"] if r["name"] == self.context(case)["row"])
		return json.loads(doc["payload_json"]), row

	def assert_created(self, case, description):
		payload, row = self.state(case)
		name = payload["created_todo"]
		self.assertEqual(row["status"], "Erledigt")
		self.assertTrue(row["erfuellt"])
		self.assertEqual(row["erfuellt_von"], "process-reviewer@hv4.invalid")
		self.assertEqual(json.loads(row["result_json"]), {"created": name})
		todo = self.admin.resource("ToDo", name)
		self.assertEqual((todo["description"], todo["priority"], todo["status"]), (description, "High", "Open"))
		return name

	def assert_one_todo(self, *descriptions):
		query = urlencode({"filters": json.dumps([["description", "in", list(descriptions)]])})
		self.assertEqual(len(self.admin.call("/api/resource/ToDo?" + query)["data"]), 1)

	def denied(self, call):
		with self.assertRaises(HTTPFailure) as failure:
			call()
		self.assertIn(failure.exception.status, (400, 403, 404, 409, 417))
		return failure.exception

	def race(self, *methods):
		barrier = Barrier(len(methods))
		def run(method):
			barrier.wait(timeout=10)
			try:
				return method()
			except HTTPFailure as error:
				self.assertIn(error.status, (409, 417))
				return None
		with ThreadPoolExecutor(max_workers=len(methods)) as pool:
			return list(pool.map(run, methods))

	def test_bound_accept_double_submit_and_double_accept(self):
		case = "success"
		key = uuid4().hex
		other_agent = self.login("process-agent", "agent")
		self.assertTrue(self.race(lambda: self.submit(case, key=key),
			lambda: self.submit(case, key=key, client=other_agent))[0] or self.submit(case, key=key))
		proposal = self.submit(case, key=key)
		self.denied(lambda: self.submit(case, key=key, description="Different request content"))
		cards = self.call(self.reviewer, "cards", case)
		self.assertEqual([p["id"] for p in cards], [proposal["id"]])
		self.assertEqual({x["fieldname"]: (x["value"], x["source"]) for x in cards[0]["fields"]}["priority"], ("High", "payload"))
		other_reviewer = self.login("process-reviewer", "reviewer")
		replies = self.race(lambda: self.accept(case, proposal), lambda: self.accept(case, proposal, client=other_reviewer))
		result = self.accept(case, proposal)
		for reply in replies:
			if reply is not None:
				self.assertEqual(reply, result)
		self.assertEqual(result, self.accept(case, proposal))
		self.assertEqual(result["status"], "Succeeded")
		self.assertEqual(result["result"]["id"], self.assert_created(case, "KI Pilot success"))
		self.assert_one_todo("KI Pilot success")

	def test_manual_and_raw_compete_with_accept(self):
		for case, raw in (("race-raw", True), ("race-ui", False)):
			with self.subTest(case=case):
				proposal = self.submit(case)
				other_reviewer = self.login("process-reviewer", "reviewer")
				self.race(lambda: self.accept(case, proposal, client=other_reviewer), lambda: self.manual(case, raw=raw))
				result = self.accept(case, proposal)
				self.assertIn(result["status"], ("Succeeded", "Stale"))
				label = "KI" if result["status"] == "Succeeded" else "Manuell"
				self.assert_created(case, f"{label} Pilot {case}")
				self.assert_one_todo(f"KI Pilot {case}", f"Manuell Pilot {case}")

	def test_protected_inputs_and_manual_winner(self):
		case = "manual"
		for values in ({"priority": "Low"}, {"doctype": "Mietvertrag"}, {"description": {"x": "y"}}, {"description": "<b>HTML</b>"}):
			self.denied(lambda: self.submit(case, **values))
		for raw in (False, True):
			self.denied(lambda: self.manual(case, raw=raw, values={"description": "Test", "priority": "Low"}))
		self.denied(lambda: self.reviewer.resource(INSTANCE, self.context(case)["instance"],
			data={"payload_json": json.dumps({"priority": "High", "created_todo": "forged"})}, method="PUT"))
		ctx = self.context(case)
		self.denied(lambda: self.reviewer.call(ENGINE + "dispatch_workflow_action", {
			"docname": ctx["instance"], "action": "set_task_status",
			"payload_json": json.dumps({"row_name": ctx["row"], "status": "Erledigt"}),
		}))
		self.denied(lambda: self.reviewer.call("/api/method/frappe.client.set_value", {
			"doctype": "Prozess Aufgabe", "name": ctx["row"], "fieldname": "result_json", "value": '{"created":"forged"}',
		}))
		proposal = self.submit(case)
		self.manual(case)
		self.assertEqual(self.accept(case, proposal)["status"], "Stale")
		self.assert_created(case, "Manuell Pilot manual")
		self.denied(lambda: self.manual(case, raw=True))

	def test_reject_and_rights(self):
		case = "reject"
		proposal = self.submit(case)
		ref = binding(proposal)
		self.denied(lambda: self.accept(case, proposal, client=self.agent))
		self.denied(lambda: self.accept(case, proposal, client=self.reader))
		self.denied(lambda: self.submit(case, client=self.reviewer))
		self.denied(lambda: self.call(self.agent, "cards", "foreign"))
		self.denied(lambda: self.accept("stale", proposal))
		self.denied(lambda: self.call(self.reviewer, "accept", case, binding=ref | {"hash": "0" * 64}))
		ctx = self.context(case)
		package = "PROCESS-" + hashlib.sha256(json.dumps(
			[INSTANCE, ctx["instance"], ctx["row"]], separators=(",", ":"), ensure_ascii=False,
		).encode()).hexdigest()
		for method, data in (
			("execute_ready", {"package": package, "bindings": [ref]}),
			("review", {"binding": ref, "approve": True}), ("execute", {"binding": ref}),
			("review_many", {"bindings": [ref]}), ("view", {"proposal_id": ref["id"]}),
			("request_revision", {"binding": ref, "note": "outside scope"}),
		):
			call = lambda: self.reviewer.call(APP + "frappe_service." + method, data)
			if method == "review_many":
				try:
					self.assertFalse(call()["message"][0]["ok"])
				except HTTPFailure as error:
					self.assertEqual(error.status, 403)
			else:
				self.denied(call)
		self.denied(lambda: self.reviewer.resource("HV Action Proposal", proposal["id"]))
		self.denied(lambda: self.reviewer.resource("HV Proposal Revision", f"{proposal['id']}-{proposal['revision']}"))
		self.reviewer.csrf, csrf = None, self.reviewer.csrf
		try:
			self.denied(lambda: self.accept(case, proposal))
		finally:
			self.reviewer.csrf = csrf
		rejected = self.call(self.reviewer, "reject", case, binding=ref, reason="Synthetischer Ablehnungsgrund")
		self.assertEqual((rejected["status"], rejected["reason"]), ("Rejected", "Synthetischer Ablehnungsgrund"))
		self.assertEqual(self.call(self.reviewer, "cards", case)[0]["reason"], rejected["reason"])
		self.denied(lambda: self.accept(case, proposal))
		self.assertNotIn("created_todo", self.state(case)[0])

	def test_staleness_and_optional_dependency(self):
		case = "stale"
		self.denied(lambda: self.submit("locked"))
		self.denied(lambda: self.manual("locked", raw=True))
		proposal = self.submit(case)
		self.reviewer.resource(INSTANCE, self.context(case)["instance"],
			data={"payload_json": json.dumps({"priority": "Low"})}, method="PUT")
		self.assertEqual(self.call(self.reviewer, "cards", case)[0]["status"], "Stale")
		self.assertEqual(self.accept(case, proposal)["status"], "Stale")
		self.assertEqual(self.state(case)[1]["status"], "Offen")


	def test_rival_proposals(self):
		case = "rival-proposals"
		first, second = [self.submit(case, description=f"KI Rival {index}") for index in (1, 2)]
		other = self.login("process-reviewer", "reviewer")
		self.race(lambda: self.accept(case, first), lambda: self.accept(case, second, client=other))
		results = [self.accept(case, proposal) for proposal in (first, second)]
		self.assertEqual({item["status"] for item in results}, {"Stale", "Succeeded"})
		self.assert_one_todo("KI Rival 1", "KI Rival 2")

	def test_gate_and_create_permission(self):
		self.denied(lambda: self.submit("temporal"))
		self.denied(lambda: self.submit("legacy"))
		self.manual("legacy")
		self.assert_created("legacy", "Manuell Pilot legacy")
		proposal = self.submit("no-create")
		self.denied(lambda: self.accept("no-create", proposal, client=self.no_create))
		self.assertEqual(self.state("no-create")[1]["status"], "Offen")
		self.assertEqual(self.accept("no-create", proposal)["status"], "Succeeded")


	def test_version_freezes_opt_in_and_requires_a_field_allowlist(self):
		doctype = "Prozess Version"
		version = self.admin.resource(INSTANCE, self.context("locked")["instance"])["prozess_version"]
		active = self.admin.resource(doctype, version)
		self.assertTrue(active["wurde_aktiviert"])
		draft_name = self.admin.call(
			"/api/method/process_engine.process_engine.doctype.prozess_version.prozess_version.duplicate_version",
			{"name": version, "new_version_key": "hv-process-proposals-editable"},
		)["message"]
		draft = self.admin.resource(doctype, draft_name)
		step = next(row for row in draft["schritte"] if row["step_key"] == "create")
		config = json.loads(step["konfig_json"])
		self.assertEqual((config["allow_ai_proposals"], config["proposal_fields"]), (1, ["description"]))
		step["konfig_json"] = json.dumps(config | {"proposal_fields": []})
		self.denied(lambda: self.admin.resource(doctype, draft_name, data={"schritte": draft["schritte"]}, method="PUT"))
		step["konfig_json"] = json.dumps(config | {"allow_ai_proposals": 0, "proposal_fields": []})
		self.admin.resource(doctype, draft_name, data={"schritte": draft["schritte"]}, method="PUT")
		reloaded = self.admin.resource(doctype, draft_name)
		stored = next(row for row in reloaded["schritte"] if row["step_key"] == "create")
		self.assertFalse(json.loads(stored["konfig_json"])["allow_ai_proposals"])
		active_step = next(row for row in active["schritte"] if row["step_key"] == "create")
		active_step["konfig_json"] = step["konfig_json"]
		self.denied(lambda: self.admin.resource(doctype, version, data={"schritte": active["schritte"]}, method="PUT"))


	def assert_assignment(self, case, status, assignee="process-reviewer@hv4.invalid"):
		_, row = self.state(case)
		self.assertTrue(row["todo"], "The engine must persist the assignment link")
		todo = self.admin.resource("ToDo", row["todo"])
		self.assertEqual(
			(todo["reference_type"], todo["reference_name"], todo["allocated_to"], todo["status"]),
			(INSTANCE, self.context(case)["instance"], assignee, status),
		)
		return row["todo"]

	def test_engine_links_and_closes_its_assignment(self):
		self.assert_assignment("assign-seeded", "Open")
		for case in ("assign-manual", "assign-proposal"):
			with self.subTest(case=case):
				ctx = self.context(case)
				doc = self.admin.resource(INSTANCE, ctx["instance"])
				row = next(row for row in doc["aufgaben"] if row["name"] == ctx["row"])
				row["verantwortlich"] = "process-reviewer@hv4.invalid"
				row["todo"] = self.state("prelinked-manual")[1]["todo"]
				self.denied(lambda: self.admin.resource(INSTANCE, ctx["instance"], method="PUT", data={"aufgaben": doc["aufgaben"]}))
				row["todo"] = None
				self.admin.resource(INSTANCE, ctx["instance"], method="PUT", data={"aufgaben": doc["aufgaben"]})
				before = self.assert_assignment(case, "Open")
				label = "KI" if case.endswith("proposal") else "Manuell"
				if label == "KI":
					self.assertEqual(self.accept(case, self.submit(case))["status"], "Succeeded")
				else:
					self.manual(case)
				self.assert_created(case, f"{label} Pilot {case}")
				self.assert_one_todo(f"{label} Pilot {case}")
				self.assertEqual(self.assert_assignment(case, "Closed"), before)

	def test_preexisting_open_assignment_does_not_reset_completion(self):
		for case in ("prelinked-manual", "prelinked-proposal"):
			with self.subTest(case=case):
				before = self.assert_assignment(case, "Open")
				if case.endswith("proposal"):
					self.assertEqual(self.accept(case, self.submit(case))["status"], "Succeeded")
					label = "KI"
				else:
					self.manual(case, raw=True)
					label = "Manuell"
				self.assert_created(case, f"{label} Pilot {case}")
				self.assert_one_todo(f"{label} Pilot {case}")
				self.assertEqual(self.assert_assignment(case, "Closed"), before)

	def set_responsible(self, case, user, *, forged_link=None):
		ctx = self.context(case)
		doc = self.admin.resource(INSTANCE, ctx["instance"])
		row = next(row for row in doc["aufgaben"] if row["name"] == ctx["row"])
		row["verantwortlich"] = user
		if forged_link:
			row["todo"] = forged_link
		self.admin.resource(INSTANCE, ctx["instance"], method="PUT", data={"aufgaben": doc["aufgaben"]})

	def assignments(self, case):
		filters = {"reference_type": INSTANCE, "reference_name": self.context(case)["instance"]}
		query = urlencode({"filters": json.dumps(filters), "fields": json.dumps(["name", "status", "allocated_to"])})
		return self.admin.call("/api/resource/ToDo?" + query)["data"]

	def test_clearing_assignment_cancels_old_todo_without_replacement(self):
		for case in ("clear-manual", "clear-proposal"):
			with self.subTest(case=case):
				assignee = "process-reviewer@hv4.invalid"
				self.set_responsible(case, assignee)
				old = self.assert_assignment(case, "Open")
				foreign = self.state("prelinked-manual")[1]["todo"]
				self.denied(lambda: self.set_responsible(case, None, forged_link=foreign))
				self.assertEqual(self.assert_assignment(case, "Open"), old)
				self.set_responsible(case, None)
				expected = [{"name": old, "status": "Cancelled", "allocated_to": assignee}]
				self.assertEqual(self.assignments(case), expected)
				self.assertFalse(self.state(case)[1].get("todo"))
				if case.endswith("proposal"):
					self.assertEqual(self.accept(case, self.submit(case))["status"], "Succeeded")
					label = "KI"
				else:
					self.manual(case)
					label = "Manuell"
				self.assert_created(case, f"{label} Pilot {case}")
				self.assert_one_todo(f"{label} Pilot {case}")
				self.assertFalse(self.state(case)[1].get("todo"))
				self.assertEqual(self.assignments(case), expected)

	def test_reassigning_after_clear_creates_one_new_assignment(self):
		case = "clear-reassign"
		previous, current = "process-reviewer@hv4.invalid", "process-no-create@hv4.invalid"
		self.set_responsible(case, previous)
		old = self.assert_assignment(case, "Open", previous)
		self.set_responsible(case, None)
		self.set_responsible(case, current)
		new = self.assert_assignment(case, "Open", current)
		self.assertNotEqual(old, new)
		self.assertEqual(self.accept(case, self.submit(case))["status"], "Succeeded")
		self.assert_created(case, f"KI Pilot {case}")
		self.assert_one_todo(f"KI Pilot {case}")
		self.assertEqual(self.assert_assignment(case, "Closed", current), new)
		self.assertCountEqual(self.assignments(case), [
			{"name": old, "status": "Cancelled", "allocated_to": previous},
			{"name": new, "status": "Closed", "allocated_to": current},
		])


	def test_request_key_namespace_and_idempotency(self):
		case = "key-namespace"
		key = uuid4().hex
		note = f"SYN-PROCESS-KEY-{key[:12]}"
		self.reviewer.resource("HV Synthetic Note", data={"synthetic_id": note, "label": "Ausgangswert"})
		synthetic_request = {
			"key": key, "package": "namespace-" + key,
			"payload": {"target": note, "label": "Neuer synthetischer Wert"},
		}
		synthetic = self.agent.api("submit", **synthetic_request)
		process = self.submit(case, key=key)
		self.assertNotEqual(synthetic["id"], process["id"])
		self.assertEqual(binding(self.agent.api("submit", **synthetic_request)), binding(synthetic))
		self.assertEqual(binding(self.submit(case, key=key)), binding(process))


if __name__ == "__main__":
	Contracts.base, auth, fixture = sys.argv[1:]
	if not re.fullmatch(r"http://127\.0\.0\.1:\d+", Contracts.base):
		raise RuntimeError("Loopback site required")
	Contracts.auth = json.loads(Path(auth).read_text())
	if Contracts.auth.get("purpose") != "hv-proposals-disposable-testauth":
		raise RuntimeError("Disposable credentials required")
	Contracts.fixture = json.loads(Path(fixture).read_text())
	unittest.main(argv=[sys.argv[0]], verbosity=2)
