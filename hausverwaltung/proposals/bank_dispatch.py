"""Transactional outbox for the Paperclip bank routine."""

import hashlib
import hmac
import json
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import frappe
import requests

from . import domain, registry

JOB = "HV Bank Agent Dispatch"
PACKAGE_PREFIX = "BANK-AUTO-"
CSV_FIELDS = (
	"buchungstag", "betrag", "richtung", "iban", "auftraggeber",
	"verwendungszweck", "currency", "transaction_id",
)
REVIEW_FIELDS = (
	"name", *CSV_FIELDS, "party_type", "party", "bank_transaction", "payment_entry",
	"payment_document", "payment_document_type", "journal_entry", "row_status", "error", "reference",
)


def automatic(package):
	return isinstance(package, str) and package.startswith(PACKAGE_PREFIX)


def _review_rows(doc):
	return [{field: row.get(field) for field in REVIEW_FIELDS}
		for row in (child.as_dict(convert_dates_to_str=True) for child in doc.rows)]


def snapshot(doc):
	return domain.digest([doc.name, doc.bank_account, _review_rows(doc)])


def enabled():
	return registry.bank_proposals_enabled(frappe.conf) and frappe.conf.get("hv_bank_agent_dispatch_enabled") is True


def _latest(import_name, *, lock=False):
	name = frappe.db.get_value(
		JOB, {"import_name": import_name}, "name", order_by="creation desc, name desc", for_update=lock,
	)
	return frappe.get_doc(JOB, name, for_update=lock) if name else None


def _matches(job, doc):
	return job.bank_account == doc.bank_account and set(json.loads(job.row_names)) == {row.name for row in doc.rows}


def prepare_rows(doc, rows):
	"""Use the previous identities only for the same CSV data and bank account."""
	digest = domain.digest([[str(row[field]) for field in CSV_FIELDS] for row in rows])
	previous = _latest(doc.name, lock=True)
	if previous and previous.row_digest == digest and _matches(previous, doc):
		by_name = {row.name: row for row in doc.rows}
		names = json.loads(previous.row_names)
		for name, values in zip(names, rows, strict=True):
			by_name[name].update(values)
		return [by_name[name] for name in names], None
	return rows, digest


def record(doc, digest):
	if digest and doc.rows:
		frappe.get_doc({
			"doctype": JOB, "import_name": doc.name,
			"bank_account": doc.bank_account, "row_digest": digest,
			"row_names": json.dumps([row.name for row in doc.rows]),
		}).insert(ignore_permissions=True, set_name=uuid4().hex)


def _deliver(job, url, secret):
	# app_webhook HMAC and the stable key are independent. Timestamped HMAC uses
	# Paperclip's signature as its replay key instead of our Idempotency-Key.
	body = json.dumps({"variables": {"import_name": job.import_name, "dispatch_id": job.name}}).encode()
	signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
	try:
		response = requests.post(url, data=body, headers={
			"Content-Type": "application/json",
			"X-Hub-Signature-256": f"sha256={signature}",
			"Idempotency-Key": job.name,
		}, timeout=(4, 8), allow_redirects=False)
	except requests.RequestException:
		return None, "Paperclip ist nicht erreichbar oder die Antwort ging verloren."
	if response.status_code in {401, 403}:
		return None, "Paperclip hat die Anmeldung abgelehnt."
	if response.status_code != 202:
		return None, f"Paperclip hat den Auftrag nicht angenommen (HTTP {response.status_code})."
	try:
		run = response.json()
		if run["status"] in {"issue_created", "completed"}:
			return str(UUID(run["linkedIssueId"])), None
	except (ValueError, KeyError, TypeError):
		pass
	return None, "Paperclip hat keinen eigenen Auftrag bestätigt."


def _lock_current_job(name, import_name):
	# Like parse_csv, lock the import before the dispatch. Keep both locks
	# through the HTTP attempt so the checked rows cannot be replaced mid-send.
	try:
		doc = frappe.get_doc("Bankauszug Import", import_name, for_update=True)
	except frappe.DoesNotExistError:
		doc = None
	job = frappe.get_doc(JOB, name, for_update=True)
	if job.status != "Queued":
		return None
	if doc is None or not _matches(job, doc):
		job.db_set("status", "Superseded")
		return None
	return job


def _send(job):
	url = frappe.conf.get("hv_bank_agent_webhook_url") or ""
	secret = frappe.conf.get("hv_bank_agent_webhook_secret") or ""
	issue_id = None
	try:
		endpoint = urlsplit(url)
		valid = (
			endpoint.scheme in {"http", "https"} and endpoint.hostname and not endpoint.username
			and not endpoint.password and not endpoint.query and not endpoint.fragment
			and endpoint.path.startswith("/api/routine-triggers/public/") and endpoint.path.endswith("/fire")
		)
	except ValueError:
		valid = False
	trigger_digest = hashlib.sha256(url.encode()).hexdigest()
	if not valid or not secret or not frappe.conf.get("hv_bank_agent_user"):
		error = "Paperclip-Konfiguration für den Bankagenten fehlt oder ist ungültig."
	elif job.trigger_digest and job.trigger_digest != trigger_digest:
		error = "Der Paperclip-Trigger wurde geändert. Für die Wiederholung den ursprünglichen Trigger verwenden."
	else:
		if not job.trigger_digest:
			# Persist the destination before the first network attempt. A later
			# retry must use the same provider deduplication scope.
			job.db_set("trigger_digest", trigger_digest)
			frappe.db.commit()
			job = _lock_current_job(job.name, job.import_name)
			if not job:
				return
		issue_id, error = _deliver(job, url, secret)
	job.db_set({
		"status": "Dispatched" if issue_id else "Delivery Error",
		"attempts": job.attempts + 1,
		"issue_id": issue_id,
		"error_message": error,
	})


def deliver_jobs():
	"""The scheduler can see only committed imports. Serialize attempts per job."""
	if not enabled():
		return
	queued = frappe.get_all(JOB, filters={"status": "Queued"}, fields=["name", "import_name"],
		order_by="creation asc", limit=20)
	for candidate in queued:
		job = _lock_current_job(candidate.name, candidate.import_name)
		if job:
			_send(job)
		frappe.db.commit()


@frappe.whitelist(methods=["GET"])
def status(import_name):
	doc = _check_import(import_name, "read")
	job = _latest(import_name) if enabled() else None
	if job and _matches(job, doc):
		return {key: job.get(key) for key in ("name", "status", "attempts", "issue_id", "error_message")}
	return {}


def _check_import(import_name, permission):
	from .bank_action import import_document

	return import_document(import_name, permission)


@frappe.whitelist(methods=["POST"])
def retry(import_name, dispatch_id):
	from . import frappe_service as core

	doc = _check_import(import_name, "write")
	if not enabled() or core.AGENT in core.roles_of():
		raise frappe.PermissionError
	job = _latest(import_name, lock=True)
	if not job or job.name != dispatch_id or job.status != "Delivery Error" or not _matches(job, doc):
		frappe.throw("Dieser Bankagenten-Auftrag kann nicht wiederholt werden.")
	job.db_set("status", "Queued")


def check_package(agent, doc, package):
	"""Reserve automatic package IDs and reject results for replaced CSV rows."""
	if not automatic(package):
		return
	if agent != frappe.conf.get("hv_bank_agent_user"):
		raise frappe.PermissionError
	job = frappe.get_doc(JOB, package.removeprefix(PACKAGE_PREFIX))
	if job.import_name != doc.name or not _matches(job, doc):
		frappe.throw("Der Bankagenten-Auftrag gehört zu einem anderen Zeilenstand.")


@frappe.whitelist(methods=["GET"])
def assignment(import_name, dispatch_id=None):
	from .bank_packages import BANK_PREFIX, _agent, _latest

	agent = _agent()
	doc = _check_import(import_name, "read" if dispatch_id else "write")
	if not doc.rows:
		frappe.throw("Der Bankauszug enthält noch keine Importzeilen.")
	current_snapshot = snapshot(doc)
	if dispatch_id:
		package = PACKAGE_PREFIX + dispatch_id
		check_package(agent, doc, package)
	else:
		package = BANK_PREFIX + current_snapshot
	existing = (dispatch_id or _latest(import_name) == package) and (
		frappe.db.get_value("HV Proposal Package", package, "agent") == agent
	)
	result = {"import_name": doc.name, "package": package, "existing_package": package if existing else None}
	if not existing or not dispatch_id:
		doc.apply_fieldlevel_read_permissions()
		result.update(snapshot=current_snapshot, bank_account=doc.bank_account, rows=_review_rows(doc))
	return result
