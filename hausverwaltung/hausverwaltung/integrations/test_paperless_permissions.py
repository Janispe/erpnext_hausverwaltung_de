from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import frappe

from hausverwaltung.hausverwaltung.integrations import paperless


class TestPaperlessPermissions(unittest.TestCase):
	def test_trigger_manual_paperless_export_requires_communication_write_permission(self):
		with patch.object(
			paperless.frappe, "has_permission", side_effect=frappe.PermissionError
		) as has_perm:
			with self.assertRaises(frappe.PermissionError):
				paperless.trigger_manual_paperless_export("COMM-1")
		has_perm.assert_called_once_with("Communication", "write", throw=True)

	def test_trigger_manual_paperless_export_checks_doc_write_permission(self):
		doc = SimpleNamespace(check_permission=Mock(side_effect=frappe.PermissionError))
		with (
			patch.object(paperless.frappe, "has_permission", return_value=True),
			patch.object(paperless.PaperlessConfig, "from_conf", return_value=object()),
			patch.object(paperless.frappe, "get_doc", return_value=doc),
		):
			with self.assertRaises(frappe.PermissionError):
				paperless.trigger_manual_paperless_export("COMM-1")
		doc.check_permission.assert_called_once_with("write")

	def test_get_paperless_link_requires_communication_read_permission(self):
		with patch.object(
			paperless.frappe, "has_permission", side_effect=frappe.PermissionError
		) as has_perm:
			with self.assertRaises(frappe.PermissionError):
				paperless.get_paperless_link("COMM-1")
		has_perm.assert_called_once_with("Communication", "read", throw=True)

	def test_get_paperless_link_checks_doc_read_permission_when_communication_exists(self):
		def fake_has_permission(doctype, ptype="read", doc=None, throw=False):
			if doc is not None:
				raise frappe.PermissionError("doc denied")
			return True

		with (
			patch.object(paperless.frappe, "has_permission", side_effect=fake_has_permission) as has_perm,
			patch.object(paperless.frappe.db, "exists", return_value="COMM-1"),
		):
			with self.assertRaises(frappe.PermissionError):
				paperless.get_paperless_link("COMM-1")

		self.assertEqual(
			has_perm.call_args_list[-1].kwargs,
			{"doc": "COMM-1", "throw": True},
		)
