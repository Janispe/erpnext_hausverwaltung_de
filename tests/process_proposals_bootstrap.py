"""Create only disposable test data and separated pilot permissions."""
import json
import sys

import frappe
from frappe.permissions import add_permission, update_permission_property

from proposals_bootstrap import ensure_account
from hausverwaltung.hv_proposals.process_tasks import PROCESS_TYPE

CASES = (
	"success", "manual", "race-raw", "race-ui", "rival-proposals", "stale", "reject",
	"locked", "rollback", "foreign", "browser", "temporal", "legacy", "no-create", "key-namespace",
	"assign-manual", "assign-proposal", "prelinked-manual", "prelinked-proposal", "assign-seeded",
	"clear-manual", "clear-proposal", "clear-reassign",
)


def setup():
	if not (frappe.conf.allow_tests and frappe.conf.hv_disposable_test_site):
		raise RuntimeError("Disposable test site required")
	auth = json.load(sys.stdin)
	if auth.get("purpose") != "hv-proposals-disposable-testauth":
		raise RuntimeError("Disposable credentials required")
	creator = "HV Synthetic Process Creator"
	frappe.get_doc({"doctype": "Role", "role_name": creator}).insert()
	ensure_account("process-agent", ["HV Proposal Agent"], auth["agent"])
	ensure_account("process-reviewer", ["HV Proposal Reviewer", "Hausverwalter", creator], auth["reviewer"])
	ensure_account("process-no-create", ["HV Proposal Reviewer", "Hausverwalter"], auth["reviewer"])
	ensure_account("process-reader", ["HV Proposal Reviewer"], auth["reviewer"])
	# ToDo normally grants create to All. Limit it to the synthetic reviewer and System Manager.
	add_permission("ToDo", creator, 0)
	update_permission_property("ToDo", "All", 0, "create", 0)
	update_permission_property("ToDo", creator, 0, "create", 1)
	frappe.get_doc({"doctype": "Prozess Typ", "name1": PROCESS_TYPE, "label": "Synthetische KI-Erstellaufgabe"}).insert()
	version = frappe.get_doc({
		"doctype": "Prozess Version", "version_key": "hv-process-proposals-fixture-v1", "titel": "KI-Testversion",
		"runtime_doctype": "Prozess Instanz", "prozess_typ": PROCESS_TYPE, "is_active": 1,
		"schritte": [
			{"step_key": "ready", "titel": "Vorgänger", "task_type": "manual_check", "pflicht": 1},
			{"step_key": "create", "titel": "Synthetisches ToDo anlegen", "task_type": "create_linked_doc",
				"parent_step_key": "ready", "pflicht": 0, "konfig_json": json.dumps({
					"allow_ai_proposals": 1, "target_doctype": "ToDo", "store_in_payload_field": "created_todo",
					"dialog_fields": [{"fieldname": "description", "fieldtype": "Text Editor"}],
					"proposal_fields": ["description"], "prefill_mapping": {"priority": "{{ payload.priority }}"},
				})},
		],
		"payload_field_specs": [{"fieldname": "priority", "label": "Priorität", "fieldtype": "Select", "options": "High\nMedium\nLow"}],
		"schritt_io": [{"step_key": "create", "kind": "step_input", "target": "ready"}],
	}).insert()
	legacy_version = frappe.copy_doc(version)
	legacy_version.version_key = "hv-process-proposals-legacy"
	legacy_version.is_active = 0
	config = json.loads(legacy_version.schritte[1].konfig_json)
	config.pop("allow_ai_proposals")
	config.pop("proposal_fields")
	legacy_version.schritte[1].konfig_json = json.dumps(config)
	legacy_version.insert()
	assigned_version = frappe.copy_doc(version)
	assigned_version.version_key = "hv-process-proposals-assigned"
	assigned_version.is_active = 0
	assigned_version.schritte[1].standard_verantwortlich_rolle = creator
	assigned_version.insert()
	fixture = {}
	for case in CASES:
		bound_version = {"legacy": legacy_version.name, "assign-seeded": assigned_version.name}.get(case, version.name)
		doc = frappe.get_doc({
			"doctype": "Prozess Instanz", "prozess_typ": PROCESS_TYPE, "orchestrator_backend": "local",
			"payload_json": json.dumps({"priority": "High"}),
			"prozess_version": bound_version,
		}).insert()
		doc.reload()
		rows = {row.step_key: row for row in doc.aufgaben}
		if case != "locked":
			rows["ready"].status = "Erledigt"
			doc.save()
		if case != "foreign":
			for who in ("process-agent", "process-reader"):
				frappe.share.add(doc.doctype, doc.name, user=f"{who}@hv4.invalid", read=1)
		if case.startswith("prelinked-"):
			# Model an assignment already present before the guarded creation request.
			row = rows["create"]
			assignee = "process-reviewer@hv4.invalid"
			todo = frappe.get_doc({
				"doctype": "ToDo", "allocated_to": assignee, "description": f"{doc.doctype} {doc.name}: {row.aufgabe}",
				"reference_type": doc.doctype, "reference_name": doc.name, "status": "Open",
			}).insert()
			frappe.db.set_value(row.doctype, row.name, {"todo": todo.name, "verantwortlich": assignee})
		if case == "temporal":
			# Exercise the proposal gate against persisted Temporal state without launching a worker.
			frappe.db.set_value(doc.doctype, doc.name, "orchestrator_backend", "temporal")
		fixture[case] = {"instance": doc.name, "row": rows["create"].name, "predecessor": rows["ready"].name}
	frappe.db.commit()
	return fixture


if __name__ == "__main__":
	frappe.init(site=sys.argv[1], sites_path=".")
	frappe.connect()
	try:
		frappe.set_user("Administrator")
		print(json.dumps(setup()))
	finally:
		frappe.destroy()
