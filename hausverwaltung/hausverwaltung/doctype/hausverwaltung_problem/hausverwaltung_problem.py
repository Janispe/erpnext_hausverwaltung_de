from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
import time
from typing import Any

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now_datetime

OPEN_STATUSES = {"Offen", "In Bearbeitung"}


class HausverwaltungProblem(Document):
	def validate(self) -> None:
		if not self.problemtyp_code:
			self.problemtyp_code = _fallback_problem_type_code(self.quelle, self.problemtyp)
		if self.status == "Behoben" and not self.behoben_am:
			self.behoben_am = now_datetime()
		elif self.status in OPEN_STATUSES:
			self.behoben_am = None


def _problem_key(source: str, stable_key: str) -> str:
	payload = f"{source}\0{stable_key}".encode()
	return f"HVP-{hashlib.sha256(payload).hexdigest()[:32]}"


def _fallback_problem_type_code(source: str, problem_type: str) -> str:
	payload = f"{source}\0{problem_type}".encode()
	return f"generic.{hashlib.sha256(payload).hexdigest()[:16]}"


def _sync_source_lock(source: str):
	cache = getattr(frappe, "cache", None)
	lock_fn = getattr(cache, "lock", None)
	if callable(lock_fn):
		return lock_fn(f"hv-problem-sync:{source[:140]}", timeout=30, blocking_timeout=15)
	return nullcontext()


def _sync_detected_problems_locked(
	source: str,
	source_name: str,
	findings: list[dict[str, Any]],
) -> dict[str, int]:
	now = now_datetime()
	detected_keys: set[str] = set()
	created = 0
	reopened = 0
	updated = 0
	resolved = 0

	existing_rows = (
		frappe.db.sql(
			"""
			SELECT name, problem_schluessel, status
			FROM `tabHausverwaltung Problem`
			WHERE quelle = %s
			ORDER BY name ASC
			FOR UPDATE
			""",
			(source_name,),
			as_dict=True,
		)
		or []
	)
	existing_by_key = {row["problem_schluessel"]: row for row in existing_rows}

	for finding in findings:
		stable_key = str(finding.get("key") or "").strip()
		if not stable_key:
			raise ValueError("Jeder Problembefund benötigt einen stabilen Schlüssel.")
		problem_key = _problem_key(source, stable_key)
		detected_keys.add(problem_key)
		values = {
			"titel": str(finding.get("title") or stable_key)[:140],
			"schweregrad": str(finding.get("severity") or "Warnung"),
			"problemtyp": str(finding.get("problem_type") or "Allgemein")[:140],
			"problemtyp_code": str(
				finding.get("problem_code")
				or _fallback_problem_type_code(
					source, str(finding.get("problem_type") or "Allgemein")
				)
			)[:140],
			"quelle": source_name,
			"zuletzt_erkannt_am": now,
			"bezug_doctype": str(finding.get("reference_doctype") or ""),
			"bezug_name": str(finding.get("reference_name") or ""),
			"weiterer_bezug_doctype": str(finding.get("secondary_doctype") or ""),
			"weiterer_bezug_name": str(finding.get("secondary_name") or ""),
			"beschreibung": str(finding.get("description") or finding.get("title") or stable_key),
			"details_json": json.dumps(
				finding.get("details") or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":")
			),
		}
		existing = existing_by_key.get(problem_key)
		if existing is None:
			key_rows = (
				frappe.db.sql(
					"""
					SELECT name, problem_schluessel, status
					FROM `tabHausverwaltung Problem`
					WHERE problem_schluessel = %s
					FOR UPDATE
					""",
					(problem_key,),
					as_dict=True,
				)
				or []
			)
			existing = key_rows[0] if key_rows else None

		if not existing:
			frappe.get_doc(
				{
					"doctype": "Hausverwaltung Problem",
					"problem_schluessel": problem_key,
					"status": "Offen",
					"erkannt_am": now,
					**values,
				}
			).insert(ignore_permissions=True)
			created += 1
			continue

		if existing.get("status") == "Behoben":
			values.update({"status": "Offen", "behoben_am": None, "loesung": ""})
			reopened += 1
		frappe.db.set_value("Hausverwaltung Problem", existing["name"], values, update_modified=False)
		updated += 1

	for row in existing_rows:
		if row.get("status") not in OPEN_STATUSES or row["problem_schluessel"] in detected_keys:
			continue
		frappe.db.set_value(
			"Hausverwaltung Problem",
			row["name"],
			{
				"status": "Behoben",
				"behoben_am": now,
				"loesung": _(
					"Automatisch behoben: Der Befund ist bei der letzten Prüfung nicht mehr aufgetreten."
				),
			},
			update_modified=False,
		)
		resolved += 1

	return {
		"detected": len(findings),
		"created": created,
		"updated": updated,
		"reopened": reopened,
		"resolved": resolved,
	}


def sync_detected_problems(source: str, findings: list[dict[str, Any]]) -> dict[str, int]:
	"""Idempotently synchronize all current findings of one problem source."""
	if not source:
		raise ValueError("Eine Problemquelle ist erforderlich.")

	source_name = source[:140]
	max_attempts = 4
	for attempt in range(max_attempts):
		try:
			with _sync_source_lock(source_name):
				summary = _sync_detected_problems_locked(source, source_name, findings)
				if not getattr(frappe.flags, "in_test", False):
					commit_fn = getattr(frappe.db, "commit", None)
					if callable(commit_fn):
						commit_fn()
				return summary
		except frappe.QueryDeadlockError:
			if getattr(frappe.flags, "in_test", False) or attempt + 1 >= max_attempts:
				raise
			rollback_fn = getattr(frappe.db, "rollback", None)
			if callable(rollback_fn):
				rollback_fn()
			time.sleep(0.05 * (attempt + 1))

	raise RuntimeError("Problem-Synchronisierung fehlgeschlagen.")


@frappe.whitelist()
def run_problem_checks() -> dict[str, Any]:
	frappe.only_for(("System Manager", "Hausverwalter"))
	results: dict[str, Any] = {}
	for checker_path in frappe.get_hooks("hausverwaltung_problem_checks"):
		results[checker_path] = frappe.get_attr(checker_path)()
	return results
