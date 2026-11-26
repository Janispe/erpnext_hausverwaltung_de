"""Exercise the real Frappe HTTP transaction with controlled server-side failures."""
import json
from pathlib import Path
import re
import sys
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.app import application
from werkzeug.test import Client

from hausverwaltung.proposals import frappe_service as service
from hausverwaltung.hv_proposals.process_tasks import TARGET
from process_engine.process_engine.doctype.prozess_instanz.prozess_instanz import ProzessInstanz

API = "/api/method/hausverwaltung.hv_proposals.process_tasks."
DESCRIPTION = "Synthetische Rollback-Prüfung"


def login(site, user, password):
	client = Client(application)
	base = f"http://{site}"
	reply = client.post("/api/method/login", base_url=base, json={"usr": user, "pwd": password})
	assert reply.status_code == 200, f"Login failed ({reply.status_code})"
	html = client.get("/desk/hv-proposals", base_url=base)
	match = re.search(r'frappe\.csrf_token\s*=\s*["\']([^"\']+)', html.get_data(as_text=True))
	assert match, "No browser CSRF token"

	def post(method, data):
		return client.post(API + method, base_url=base, json=data, headers={"X-Frappe-CSRF-Token": match.group(1)})

	return post


def database_state(site, context, ref):
	frappe.init(site=site, sites_path=".", force=True)
	frappe.connect()
	try:
		frappe.set_user("Administrator")
		instance = frappe.get_doc("Prozess Instanz", context["instance"])
		task = next(row for row in instance.aufgaben if row.name == context["row"])
		proposal = frappe.get_doc(service.PROPOSAL, ref["id"])
		audit = frappe.get_all(service.AUDIT, filters={"proposal": ref["id"]},
			fields=["kind", "actor", "number", "revision_hash"], order_by="sequence asc")
		assert all((event.number, event.revision_hash) == (ref["revision"], ref["hash"]) for event in audit)
		return (
			instance.payload("created_todo"), task.status, task.result_json,
			proposal.status, proposal.decision_by, frappe.db.count(TARGET, {"description": DESCRIPTION}),
			[(event.kind, event.actor) for event in audit],
		)
	finally:
		frappe.destroy()


def exercised_failure():
	frappe.throw("Injected synthetic rollback")


def main(site, auth_path, fixture_path):
	auth = json.loads(Path(auth_path).read_text())
	assert auth["purpose"] == "hv-proposals-disposable-testauth"
	frappe.init(site=site, sites_path=".")
	assert frappe.conf.allow_tests and frappe.conf.hv_disposable_test_site
	frappe.destroy()
	fixture = json.loads(Path(fixture_path).read_text())["rollback"]
	context = {key: fixture[key] for key in ("instance", "row")}
	agent = login(site, "process-agent@hv4.invalid", auth["agent"])
	reviewer = login(site, "process-reviewer@hv4.invalid", auth["reviewer"])
	reply = agent("submit", context | {"key": uuid4().hex, "values": {"description": DESCRIPTION}})
	assert reply.status_code == 200, f"Submit failed ({reply.status_code})"
	ref = {key: reply.json["message"][key] for key in ("id", "revision", "hash")}
	decision = context | {"binding": ref}
	created_event = [("Created", "process-agent@hv4.invalid")]

	def after_insert(*args, **kwargs):
		assert frappe.db.exists(TARGET, {"description": DESCRIPTION})
		exercised_failure()

	def after_process_save(*args, **kwargs):
		assert frappe.db.get_value("Prozess Aufgabe", context["row"], "status") == "Erledigt"
		exercised_failure()

	def premature_commit(*args, **kwargs):
		frappe.db.commit()
		raise AssertionError("Premature commit was allowed")

	for owner, method, side_effect in (
		(ProzessInstanz, "save", after_insert),
		(service, "_succeed", after_process_save),
		(service, "_succeed", premature_commit),
	):
		with patch.object(owner, method, side_effect=side_effect) as fault:
			reply = reviewer("accept", decision)
		assert fault.called and reply.status_code == 417, f"{side_effect.__name__}: HTTP {reply.status_code}, reached={fault.called}"
		output, status, result, proposal, actor, count, events = database_state(site, context, ref)
		assert not output and status == "Offen" and not result and proposal == "Pending" and not actor and count == 0, side_effect.__name__
		assert events == created_event
		print(f"{side_effect.__name__}: rollback verified")

	reply = reviewer("accept", decision)
	assert reply.status_code == 200, f"Retry failed ({reply.status_code})"
	output, status, result, proposal, actor, count, events = database_state(site, context, ref)
	assert (status, proposal, actor, count) == ("Erledigt", "Succeeded", "process-reviewer@hv4.invalid", 1)
	assert json.loads(result)["created"] == output == reply.json["message"]["result"]["id"]
	assert events == created_event + [(kind, actor) for kind in ("Approved", "Succeeded")]
	assert reviewer("accept", decision).json["message"] == reply.json["message"]
	assert database_state(site, context, ref)[-2:] == (1, events)
	print("Retry: exactly one ToDo, exact revision, browser decision actor and one execution audit")


if __name__ == "__main__":
	main(*sys.argv[1:])
