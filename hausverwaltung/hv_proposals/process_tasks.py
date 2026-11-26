"""Hausverwaltung adapter for the local, explicitly synthetic creation pilot."""

import frappe
from frappe.utils import now_datetime

from process_engine.process_engine.processes import ProcessEngine, linked_create

from hausverwaltung.proposals import domain, frappe_service as service, registry

ACTION = registry.PROCESS_CREATE_ACTION
POLICY = registry.ACTIONS[ACTION].policy
PROCESS_TYPE = "hv_synthetic_proposal"
TARGET = "ToDo"
TARGET_FIELDS = {"description", "priority"}


def _scope(doc):
	return (
		doc.prozess_typ == PROCESS_TYPE
		and doc.orchestrator_backend == "local"
	)


def task_detail_extension(doc):
	if not service.process_pilot_enabled() or not _scope(doc):
		return None
	roles = service.roles_of()
	if not roles.intersection({service.AGENT, service.REVIEWER}) or service.RECEIPT_OPERATOR in roles:
		return None
	return {
		"component": "hvProcessProposals",
		"bundle": "/assets/hausverwaltung/js/process_proposals.js",
	}


def _task(instance, row_name, *, lock=False, permission="read"):
	instance = domain.text(instance, "instance", 1, 140)
	row_name = domain.text(row_name, "row", 1, 140)
	doc = frappe.get_doc(linked_create.INSTANCE, instance, for_update=lock)
	doc.check_permission("read")
	if permission == "write":
		doc.check_permission("write")
	if not _scope(doc):
		service._deny()
	row = next((row for row in doc.aufgaben if row.name == row_name), None)
	if not row:
		service._deny()
	return doc, row


def _resolve(doc, row):
	config = linked_create.opted_config(doc, row)
	if not config or config["target_doctype"] != TARGET or doc.quelle_doctype or doc.quelle_name:
		linked_create.unavailable()
	task = linked_create.resolve(doc, row)
	if not task.fields.keys() <= TARGET_FIELDS or not task.context["system_defaults"].keys() <= {"status", "date", "priority"}:
		linked_create.unavailable()
	return task


def _package(doc, row):
	return registry.PROCESS_PACKAGE_PREFIX + domain.digest([doc.doctype, doc.name, row.name])


def _bound(proposal, doc, row, *, lock=False):
	if proposal.action != ACTION or proposal.package != _package(doc, row):
		service._deny()
	body = service._body(proposal, lock=lock)
	bound = body["payload"]["context"]
	if (bound["doctype"], bound["instance"], bound["row"], bound["target"], body["policy"]) != (
		doc.doctype, doc.name, row.name, TARGET, POLICY
	):
		service._deny()
	# Check live read permissions for every recorded field and link before disclosing
	# any part of the revision, including after a change in the process context.
	meta = frappe.get_meta(TARGET)
	for field in body["preview"]["fields"]:
		df = meta.get_field(field["fieldname"])
		if not df or df.hidden or df.get("is_virtual") or (
			df.permlevel and df.permlevel not in meta.get_permlevel_access("read", user=frappe.session.user)
		):
			service._deny()
	if any(bound["source"]) or any(field["fieldtype"] == "Link" for field in bound["fields"].values()):
		service._deny()
	return body


def _fresh(doc, row, body):
	messages = list(frappe.local.message_log)
	try:
		task = _resolve(doc, row)
		if task.context == body["payload"]["context"]:
			values = task.effective_values(body["payload"]["values"], proposal=True)
			if _preview(task, values) == body["preview"]:
				return task
	except (frappe.ValidationError, frappe.DoesNotExistError):
		# Staleness is a normal card state, with no validation popup.
		frappe.local.message_log = messages
	return None


def _preview(task, values):
	return {"fields": [
		{"fieldname": key, "label": field["label"], "source": field["source"], "value": values.get(key)}
		for key, field in task.fields.items()
	] + [
		{"fieldname": key, "label": item["label"], "source": "system", "value": item["value"]}
		for key, item in task.context["system_defaults"].items()
	]}


def _response(proposal, body, *, status=None, can_review=False):
	result = None
	if proposal.status == "Succeeded":
		stored = frappe.parse_json(proposal.result)
		try:
			voucher = frappe.get_doc(stored["doctype"], stored["id"], for_update=service._writing.get())
		except frappe.DoesNotExistError:
			voucher = None
		if voucher and voucher.has_permission("read"):
			result = stored
	state = status or proposal.status
	reason = None
	if state == "Rejected":
		detail = frappe.db.get_value(service.AUDIT, {
			"proposal": proposal.name, "number": proposal.current_revision, "kind": "Rejected",
		}, "detail")
		reason = frappe.parse_json(detail)["reason"] if detail else None
	return {
		"id": proposal.name, "revision": proposal.current_revision, "hash": proposal.revision_hash,
		"status": state, "target": TARGET, "fields": body["preview"]["fields"],
		"can_review": can_review and state == "Pending",
		"reason": reason, "result": result,
	}


@service._api(action=ACTION)
def submit(instance, row, key, values):
	user = frappe.session.user
	roles = service.roles_of(user)
	if service.AGENT not in roles or service.REVIEWER in roles:
		service._deny()
	key = domain.text(key, "key", 1, 120)
	values = service._json(values, dict)
	doc, task_row = _task(instance, row, lock=True)
	if doc.has_permission("write") or frappe.has_permission(TARGET, "create"):
		service._deny()
	package = _package(doc, task_row)
	# The proposal table is shared with surfaces that still use legacy request IDs.
	request_id = domain.digest([ACTION, user, key])
	request_hash = domain.digest([ACTION, package, values])
	existing = frappe.db.get_value(service.PROPOSAL, {"request_id": request_id}, "name", for_update=True)
	if existing:
		proposal = frappe.get_doc(service.PROPOSAL, existing, for_update=True)
		if proposal.request_hash != request_hash:
			frappe.throw("Request key reused with different content")
		body = _bound(proposal, doc, task_row, lock=True)
		state = "Stale" if proposal.status == "Pending" and not _fresh(doc, task_row, body) else None
		return _response(proposal, body, status=state)

	task = _resolve(doc, task_row)
	effective = task.effective_values(values, proposal=True)
	service._lock_package(package, create=True, package_meta={
		"title": "Prozessaufgabe", "reference_doctype": doc.doctype, "reference_name": doc.name,
	})
	if len(frappe.db.get_values(service.PROPOSAL, {"package": package}, "name", for_update=True, limit=128)) >= 128:
		frappe.throw("Package limit is 128 proposals")
	proposal = service._create_proposal(ACTION, doc.name, package, request_id, request_hash)
	body = service._revision(proposal, {"context": task.context, "values": values}, [], {},
		policy=POLICY, preview=_preview(task, effective))
	service._event(proposal, "Created")
	return _response(proposal, body)


@service._api(action=ACTION, read=True)
def cards(instance, row):
	doc, task_row = _task(instance, row)
	roles = service.roles_of()
	can_review = service.REVIEWER in roles and service.AGENT not in roles and doc.has_permission("write")
	records = frappe.get_all(service.PROPOSAL, filters={"package": _package(doc, task_row), "action": ACTION},
		pluck="name", order_by="creation desc", limit=128)
	result = []
	for name in records:
		proposal = frappe.get_doc(service.PROPOSAL, name)
		body = _bound(proposal, doc, task_row)
		state = "Stale" if proposal.status == "Pending" and not _fresh(doc, task_row, body) else None
		result.append(_response(proposal, body, status=state, can_review=can_review))
	return result


def _decision(instance, row, binding):
	user = service._actor(human=True, action=ACTION)
	ref = service._binding(binding)
	doc, task_row = _task(instance, row, lock=True, permission="write")
	proposal = frappe.get_doc(service.PROPOSAL, ref["id"], for_update=True)
	body = _bound(proposal, doc, task_row, lock=True)
	if proposal.submitter == user:
		service._deny()
	if proposal.current_revision != ref["revision"] or proposal.revision_hash != ref["hash"]:
		frappe.throw("Revision/hash changed", service.ConcurrentRevisionRetry)
	return doc, task_row, proposal, body


def _pending(doc, row, proposal, body):
	if proposal.status == "Stale":
		return None
	if proposal.status != "Pending":
		frappe.throw("Decision requires pending revision")
	task = _fresh(doc, row, body)
	if not task:
		proposal.status = "Stale"
		service._event(proposal, "Stale", {"cause": "process_context_changed"})
	return task


@service._api(action=ACTION)
def accept(instance, row, binding):
	with linked_create.request_transaction():
		doc, task_row, proposal, body = _decision(instance, row, binding)
		if proposal.status == "Succeeded":
			return _response(proposal, body)
		task = _pending(doc, task_row, proposal, body)
		if task:
			if not frappe.has_permission(TARGET, "create"):
				service._deny()
			service._approve(proposal)
			result = ProcessEngine.for_instance(doc)._execute_linked_create(
				task, body["payload"]["values"], proposal_context=body["payload"]["context"],
			)
			service._succeed(proposal, {"doctype": result["created_doctype"], "id": result["created_name"]})
		return _response(proposal, body)


@service._api(action=ACTION)
def reject(instance, row, binding, reason):
	reason = domain.text(reason, "reason", 1, 1000)
	doc, task_row, proposal, body = _decision(instance, row, binding)
	if _pending(doc, task_row, proposal, body):
		proposal.status = "Rejected"
		proposal.decision_by, proposal.decision_at = frappe.session.user, now_datetime()
		service._event(proposal, "Rejected", {"reason": reason})
		return _response(proposal, body)
	return _response(proposal, body)
