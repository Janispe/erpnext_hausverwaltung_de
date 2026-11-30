from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import frappe

from hausverwaltung.hausverwaltung.integrations import paperless


class TestPaperlessPermissions(unittest.TestCase):
	def test_trigger_manual_paperless_export_requires_communication_write_permission(self):
		with (
			patch.object(paperless, "protected_issue", return_value=None),
			patch.object(
				paperless.frappe, "has_permission", side_effect=frappe.PermissionError
			) as has_perm,
		):
			with self.assertRaises(frappe.PermissionError):
				paperless.trigger_manual_paperless_export("COMM-1")
		has_perm.assert_called_once_with("Communication", "write", throw=True)

	def test_trigger_manual_paperless_export_checks_doc_write_permission(self):
		doc = SimpleNamespace(name="COMM-1", check_permission=Mock(side_effect=frappe.PermissionError))
		with (
			patch.object(paperless, "protected_issue", return_value=None),
			patch.object(paperless.frappe, "has_permission", return_value=True),
			patch.object(paperless.PaperlessConfig, "from_conf", return_value=object()),
			patch.object(paperless.frappe, "get_doc", return_value=doc),
		):
			with self.assertRaises(frappe.PermissionError):
				paperless.trigger_manual_paperless_export("COMM-1")
		doc.check_permission.assert_called_once_with("write")

	def test_trigger_manual_paperless_export_preserves_read_permission_for_protected_issue(self):
		doc = SimpleNamespace(
			name="COMM-DAMAGE",
			check_permission=Mock(side_effect=frappe.PermissionError),
		)
		with (
			patch.object(paperless, "protected_issue", return_value="ISS-1"),
			patch.object(paperless.frappe, "has_permission", return_value=True) as has_perm,
			patch.object(paperless.PaperlessConfig, "from_conf", return_value=object()),
			patch.object(paperless.frappe, "get_doc", return_value=doc),
		):
			with self.assertRaises(frappe.PermissionError):
				paperless.trigger_manual_paperless_export("COMM-DAMAGE")
		has_perm.assert_called_once_with("Communication", "read", throw=True)
		doc.check_permission.assert_called_once_with("read")

	def test_get_paperless_link_requires_communication_read_permission(self):
		with patch.object(
			paperless.frappe, "has_permission", side_effect=frappe.PermissionError
		) as has_perm:
			with self.assertRaises(frappe.PermissionError):
				paperless.get_paperless_link("COMM-1")
		has_perm.assert_called_once_with("Communication", "read", throw=True)

	def test_get_paperless_link_checks_doc_read_permission_when_communication_exists(self):
		doc = SimpleNamespace(check_permission=Mock(side_effect=frappe.PermissionError))
		with (
			patch.object(paperless.frappe, "has_permission", return_value=True),
			patch.object(paperless, "protected_issue", return_value=None),
			patch.object(paperless.frappe.db, "exists", return_value="COMM-1"),
			patch.object(paperless.frappe, "get_doc", return_value=doc),
		):
			with self.assertRaises(frappe.PermissionError):
				paperless.get_paperless_link("COMM-1")
		doc.check_permission.assert_called_once_with("read")

	def test_get_paperless_link_checks_protected_issue_read_permission(self):
		doc = SimpleNamespace(check_permission=Mock(side_effect=frappe.PermissionError))
		with (
			patch.object(paperless.frappe, "has_permission", return_value=True),
			patch.object(paperless, "protected_issue", return_value="ISS-1"),
			patch.object(paperless.frappe, "get_doc", return_value=doc),
		):
			with self.assertRaises(frappe.PermissionError):
				paperless.get_paperless_link("COMM-DAMAGE")
		doc.check_permission.assert_called_once_with("read")
