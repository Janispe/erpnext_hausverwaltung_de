from unittest import TestCase
from unittest.mock import patch

from hausverwaltung.hausverwaltung.problem_types import (
	GenericProblemType,
	get_problem_type_handler,
	parse_problem_details,
)

from .hausverwaltung_problem import _fallback_problem_type_code, _problem_key, sync_detected_problems


class TestHausverwaltungProblem(TestCase):
	def test_problem_key_is_stable_and_source_scoped(self) -> None:
		self.assertEqual(_problem_key("Mail-Archiv", "folder:1"), _problem_key("Mail-Archiv", "folder:1"))
		self.assertNotEqual(
			_problem_key("Mail-Archiv", "folder:1"), _problem_key("Andere Quelle", "folder:1")
		)
		self.assertNotEqual(_problem_key("Mail-Archiv", "folder:1"), _problem_key("Mail-Archiv", "folder:2"))

	def test_fallback_problem_type_code_is_stable_and_label_scoped(self) -> None:
		self.assertEqual(
			_fallback_problem_type_code("Mail-Archiv", "Ordner fehlt"),
			_fallback_problem_type_code("Mail-Archiv", "Ordner fehlt"),
		)
		self.assertNotEqual(
			_fallback_problem_type_code("Mail-Archiv", "Ordner fehlt"),
			_fallback_problem_type_code("Mail-Archiv", "Adresse fehlt"),
		)

	def test_problem_details_are_parsed_defensively(self) -> None:
		self.assertEqual(parse_problem_details('{"count":2}'), {"count": 2})
		self.assertEqual(parse_problem_details("invalid"), {})
		self.assertEqual(parse_problem_details("[]"), {})

	@patch("hausverwaltung.hausverwaltung.problem_types.frappe.get_hooks", return_value=[])
	def test_unknown_problem_type_uses_generic_handler(self, _get_hooks) -> None:
		self.assertIsInstance(get_problem_type_handler("unknown"), GenericProblemType)

	def test_sync_detected_problems_uses_cache_lock_and_for_update_read(self) -> None:
		from contextlib import nullcontext
		from unittest.mock import MagicMock

		cache = MagicMock()
		cache.lock.return_value = nullcontext()
		stale_key = _problem_key("Mail-Archiv", "folder:old")
		reopen_key = _problem_key("Mail-Archiv", "folder:reopen")
		locked_rows = [
			{"name": "HVP-1", "problem_schluessel": stale_key, "status": "Offen"},
			{"name": "HVP-2", "problem_schluessel": reopen_key, "status": "Behoben"},
		]

		with (
			patch("hausverwaltung.hausverwaltung.doctype.hausverwaltung_problem.hausverwaltung_problem.frappe.cache", cache),
			patch(
				"hausverwaltung.hausverwaltung.doctype.hausverwaltung_problem.hausverwaltung_problem.frappe.db.sql",
				side_effect=[locked_rows, []],
			) as sql,
			patch("hausverwaltung.hausverwaltung.doctype.hausverwaltung_problem.hausverwaltung_problem.frappe.db.set_value") as set_value,
			patch("hausverwaltung.hausverwaltung.doctype.hausverwaltung_problem.hausverwaltung_problem.frappe.get_doc") as get_doc,
		):
			summary = sync_detected_problems(
				"Mail-Archiv",
				[
					{"key": "folder:reopen", "title": "Ordner fehlt wieder"},
					{"key": "folder:new", "title": "Neues Problem"},
				],
			)

		cache.lock.assert_called_once_with("hv-problem-sync:Mail-Archiv", timeout=30, blocking_timeout=15)
		self.assertIn("FOR UPDATE", sql.call_args_list[0].args[0])
		get_doc.return_value.insert.assert_called_once_with(ignore_permissions=True)
		self.assertEqual(set_value.call_count, 2)
		self.assertEqual(
			summary,
			{"detected": 2, "created": 1, "updated": 1, "reopened": 1, "resolved": 1},
		)

	def test_sync_detected_problems_retries_query_deadlock_with_fresh_transaction(self) -> None:
		from contextlib import nullcontext
		from unittest.mock import MagicMock

		import frappe

		cache = MagicMock()
		cache.lock.return_value = nullcontext()
		key = _problem_key("Mail-Archiv", "folder:1")
		locked_rows = [{"name": "HVP-1", "problem_schluessel": key, "status": "Offen"}]
		flags = frappe._dict(in_test=False)

		with (
			patch("hausverwaltung.hausverwaltung.doctype.hausverwaltung_problem.hausverwaltung_problem.frappe.cache", cache),
			patch("hausverwaltung.hausverwaltung.doctype.hausverwaltung_problem.hausverwaltung_problem.frappe.flags", flags),
			patch(
				"hausverwaltung.hausverwaltung.doctype.hausverwaltung_problem.hausverwaltung_problem.frappe.db.sql",
				side_effect=[frappe.QueryDeadlockError("1020"), locked_rows],
			),
			patch("hausverwaltung.hausverwaltung.doctype.hausverwaltung_problem.hausverwaltung_problem.frappe.db.rollback") as rollback,
			patch("hausverwaltung.hausverwaltung.doctype.hausverwaltung_problem.hausverwaltung_problem.frappe.db.commit") as commit,
			patch("hausverwaltung.hausverwaltung.doctype.hausverwaltung_problem.hausverwaltung_problem.frappe.db.set_value") as set_value,
			patch("hausverwaltung.hausverwaltung.doctype.hausverwaltung_problem.hausverwaltung_problem.time.sleep"),
		):
			summary = sync_detected_problems(
				"Mail-Archiv",
				[{"key": "folder:1", "title": "Ordner fehlt"}],
			)

		rollback.assert_called_once_with()
		commit.assert_called_once_with()
		set_value.assert_called_once()
		self.assertEqual(
			summary,
			{"detected": 1, "created": 0, "updated": 1, "reopened": 0, "resolved": 0},
		)
