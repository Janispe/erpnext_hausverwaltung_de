from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import frappe
from pypdf import PdfReader, PdfWriter

from . import mietvertragsbuilder


def _blank_pdf_bytes() -> bytes:
	writer = PdfWriter()
	writer.add_blank_page(width=200, height=200)
	buf = BytesIO()
	writer.write(buf)
	return buf.getvalue()


class TestMietvertragsbuilder(unittest.TestCase):
	def test_resolve_attachment_path_resolves_file_docname_and_blocks_traversal(self) -> None:
		with TemporaryDirectory() as tmpdir:
			site = Path(tmpdir)
			public_files = site / "public" / "files"
			private_files = site / "private" / "files"
			public_files.mkdir(parents=True)
			private_files.mkdir(parents=True)

			public_attachment = public_files / "hausordnung.pdf"
			public_attachment.write_bytes(_blank_pdf_bytes())
			private_attachment = private_files / "nachtrag.pdf"
			private_attachment.write_bytes(_blank_pdf_bytes())

			# Guard against treating File docnames as relative paths on disk
			(site / "public" / "FILE-83F21A").write_bytes(_blank_pdf_bytes())

			public_file_doc = SimpleNamespace(
				name="FILE-83F21A",
				file_url="/files/hausordnung.pdf",
				is_private=0,
				check_permission=Mock(),
			)
			private_file_doc = SimpleNamespace(
				name="FILE-PRIV-01",
				file_url="/private/files/nachtrag.pdf",
				is_private=1,
				check_permission=Mock(),
			)
			file_docs = {
				"FILE-83F21A": public_file_doc,
				"FILE-PRIV-01": private_file_doc,
			}

			def fake_get_site_path(*parts):
				return str(site.joinpath(*parts))

			with (
				patch.object(mietvertragsbuilder.frappe, "get_site_path", side_effect=fake_get_site_path),
				patch.object(
					mietvertragsbuilder.frappe.db,
					"exists",
					side_effect=lambda doctype, name: doctype == "File" and name in file_docs,
				),
				patch.object(
					mietvertragsbuilder.frappe,
					"get_all",
					return_value=[],
				),
				patch.object(
					mietvertragsbuilder.frappe,
					"get_doc",
					side_effect=lambda doctype, name: file_docs[name],
				),
			):
				self.assertEqual(
					Path(mietvertragsbuilder._resolve_attachment_path("FILE-83F21A")),
					public_attachment.resolve(),
				)
				public_file_doc.check_permission.assert_called_once_with("read")
				self.assertEqual(
					Path(mietvertragsbuilder._resolve_attachment_path("FILE-PRIV-01")),
					private_attachment.resolve(),
				)
				private_file_doc.check_permission.assert_called_once_with("read")
				self.assertEqual(
					Path(mietvertragsbuilder._resolve_attachment_path("/files/hausordnung.pdf")),
					public_attachment.resolve(),
				)
				# Private URLs without a matching File record must fail closed even if present on disk.
				self.assertIsNone(mietvertragsbuilder._resolve_attachment_path("/private/files/nachtrag.pdf"))
				self.assertIsNone(
					mietvertragsbuilder._resolve_attachment_path("/files/../private/files/nachtrag.pdf")
				)
				self.assertIsNone(mietvertragsbuilder._resolve_attachment_path("FILE-MISSING"))
				self.assertIsNone(mietvertragsbuilder._resolve_attachment_path("/files/../../etc/passwd"))

			# Normalized private legacy URLs with a matching authorized File record do resolve cleanly.
			private_file_doc.check_permission.reset_mock()
			with (
				patch.object(mietvertragsbuilder.frappe, "get_site_path", side_effect=fake_get_site_path),
				patch.object(
					mietvertragsbuilder.frappe,
					"get_all",
					return_value=[{"name": "FILE-PRIV-01", "file_url": "/private/files/nachtrag.pdf", "is_private": 1}],
				) as get_all,
				patch.object(
					mietvertragsbuilder.frappe,
					"get_doc",
					return_value=private_file_doc,
				),
			):
				self.assertEqual(
					mietvertragsbuilder._resolve_attachment("/private/files/./nachtrag.pdf"),
					(str(private_attachment.resolve()), True),
				)
			get_all.assert_called_once_with(
				"File",
				filters={"file_url": "/private/files/nachtrag.pdf"},
				fields=["name", "file_url", "is_private"],
				limit=0,
			)
			private_file_doc.check_permission.assert_called_once_with("read")

			# Case-mismatched File record returned by case-insensitive DB collation must not authorize read.
			mismatched_doc = SimpleNamespace(
				name="FILE-PRIV-CASE",
				file_url="/private/files/Nachtrag.pdf",
				is_private=1,
				check_permission=Mock(),
			)
			with (
				patch.object(mietvertragsbuilder.frappe, "get_site_path", side_effect=fake_get_site_path),
				patch.object(
					mietvertragsbuilder.frappe,
					"get_all",
					return_value=[{"name": "FILE-PRIV-CASE", "file_url": "/private/files/Nachtrag.pdf", "is_private": 1}],
				),
				patch.object(
					mietvertragsbuilder.frappe,
					"get_doc",
					return_value=mismatched_doc,
				),
			):
				self.assertIsNone(mietvertragsbuilder._resolve_attachment("/private/files/nachtrag.pdf"))
			mismatched_doc.check_permission.assert_not_called()

	def test_resolve_attachment_path_propagates_file_read_permission_error(self) -> None:
		private_doc = SimpleNamespace(
			name="FILE-DENIED",
			file_url="/private/files/secret.pdf",
			is_private=1,
			check_permission=Mock(side_effect=frappe.PermissionError),
		)
		with (
			patch.object(mietvertragsbuilder.frappe.db, "exists", return_value="FILE-DENIED"),
			patch.object(mietvertragsbuilder.frappe, "get_doc", return_value=private_doc),
		):
			with self.assertRaises(frappe.PermissionError):
				mietvertragsbuilder._resolve_attachment_path("FILE-DENIED")

	def test_generiere_mietvertrag_pdf_checks_write_perm_and_merges_file_link_attachments(self) -> None:
		with TemporaryDirectory() as tmpdir:
			site = Path(tmpdir)
			public_files = site / "public" / "files"
			public_files.mkdir(parents=True)
			attachment = public_files / "anlage.pdf"
			attachment.write_bytes(_blank_pdf_bytes())

			doc = mietvertragsbuilder.Mietvertragsbuilder.__new__(
				mietvertragsbuilder.Mietvertragsbuilder
			)
			doc.name = "MVB-0001"
			doc.is_new = lambda: False
			doc.textbausteine = [
				SimpleNamespace(
					sichtbar_wenn="",
					name1="Mietbeginn & Ende",
					text_html="<p>Text</p>",
					link_auty="FILE-ANLAGE-9F8E",
				),
				SimpleNamespace(
					sichtbar_wenn="False",
					name1="Versteckt",
					text_html="<p>Hide</p>",
					link_auty="",
				),
			]
			doc.as_dict = lambda: {"name": "MVB-0001"}
			doc.check_permission = Mock()

			attachment_file_doc = SimpleNamespace(
				name="FILE-ANLAGE-9F8E",
				file_url="/files/anlage.pdf",
				is_private=0,
				check_permission=Mock(),
			)
			inserted = SimpleNamespace(file_url="/private/files/MVB-0001_vertrag.pdf")
			output_file_doc = SimpleNamespace(insert=Mock(return_value=inserted))
			sample_pdf = _blank_pdf_bytes()

			def fake_get_doc(arg1, arg2=None):
				if arg1 == "Mietvertragsbuilder" and arg2 == "MVB-0001":
					return doc
				if arg1 == "File" and arg2 == "FILE-ANLAGE-9F8E":
					return attachment_file_doc
				return output_file_doc

			with (
				patch.object(
					mietvertragsbuilder.frappe,
					"get_site_path",
					side_effect=lambda *parts: str(site.joinpath(*parts)),
				),
				patch.object(
					mietvertragsbuilder.frappe.db,
					"exists",
					side_effect=lambda doctype, name: doctype == "File" and name == "FILE-ANLAGE-9F8E",
				),
				patch.object(
					mietvertragsbuilder,
					"_render_html_to_pdf_bytes",
					return_value=sample_pdf,
				) as render_mock,
				patch.object(
					mietvertragsbuilder.frappe,
					"get_doc",
					side_effect=fake_get_doc,
				) as get_doc,
			):
				url = doc.generiere_mietvertrag_pdf()

			doc.check_permission.assert_called_once_with("write")
			attachment_file_doc.check_permission.assert_called_once_with("read")
			self.assertEqual(url, "/private/files/MVB-0001_vertrag.pdf")
			self.assertEqual(render_mock.call_count, 2)
			payload = get_doc.call_args_list[-1].args[0]
			self.assertEqual(payload["file_name"], "MVB-0001_vertrag.pdf")
			self.assertEqual(payload["is_private"], 1)
			self.assertEqual(payload["attached_to_doctype"], "Mietvertragsbuilder")
			self.assertEqual(payload["attached_to_name"], "MVB-0001")
			self.assertEqual(len(PdfReader(BytesIO(payload["content"])).pages), 3)

	def test_generiere_mietvertrag_pdf_marks_output_private_when_private_annex_included(self) -> None:
		with TemporaryDirectory() as tmpdir:
			site = Path(tmpdir)
			private_files = site / "private" / "files"
			private_files.mkdir(parents=True)
			attachment = private_files / "geheim.pdf"
			attachment.write_bytes(_blank_pdf_bytes())

			doc = mietvertragsbuilder.Mietvertragsbuilder.__new__(
				mietvertragsbuilder.Mietvertragsbuilder
			)
			doc.name = "MVB-0002"
			doc.is_new = lambda: False
			doc.textbausteine = [
				SimpleNamespace(
					sichtbar_wenn="",
					name1="Geheimer Anhang",
					text_html="<p>Text</p>",
					link_auty="FILE-PRIV-42",
				),
			]
			doc.as_dict = lambda: {"name": "MVB-0002"}
			doc.check_permission = Mock()

			private_file_doc = SimpleNamespace(
				name="FILE-PRIV-42",
				file_url="/private/files/geheim.pdf",
				is_private=1,
				check_permission=Mock(),
			)
			inserted = SimpleNamespace(file_url="/private/files/MVB-0002_vertrag.pdf")
			output_file_doc = SimpleNamespace(insert=Mock(return_value=inserted))
			sample_pdf = _blank_pdf_bytes()

			def fake_get_doc(arg1, arg2=None):
				if arg1 == "Mietvertragsbuilder" and arg2 == "MVB-0002":
					return doc
				if arg1 == "File" and arg2 == "FILE-PRIV-42":
					return private_file_doc
				return output_file_doc

			with (
				patch.object(
					mietvertragsbuilder.frappe,
					"get_site_path",
					side_effect=lambda *parts: str(site.joinpath(*parts)),
				),
				patch.object(
					mietvertragsbuilder.frappe.db,
					"exists",
					side_effect=lambda doctype, name: doctype == "File" and name == "FILE-PRIV-42",
				),
				patch.object(
					mietvertragsbuilder,
					"_render_html_to_pdf_bytes",
					return_value=sample_pdf,
				),
				patch.object(
					mietvertragsbuilder.frappe,
					"get_doc",
					side_effect=fake_get_doc,
				) as get_doc,
			):
				url = doc.generiere_mietvertrag_pdf()

			private_file_doc.check_permission.assert_called_once_with("read")
			self.assertEqual(url, "/private/files/MVB-0002_vertrag.pdf")
			payload = get_doc.call_args_list[-1].args[0]
			self.assertEqual(payload["is_private"], 1)
			self.assertNotIn("attached_to_doctype", payload)
			self.assertNotIn("attached_to_name", payload)

	def test_generiere_mietvertrag_pdf_propagates_permission_error(self) -> None:
		submitted_doc = mietvertragsbuilder.Mietvertragsbuilder.__new__(
			mietvertragsbuilder.Mietvertragsbuilder
		)
		submitted_doc.name = "MVB-0001"
		submitted_doc.is_new = lambda: False
		submitted_doc.check_permission = Mock()

		canonical_doc = mietvertragsbuilder.Mietvertragsbuilder.__new__(
			mietvertragsbuilder.Mietvertragsbuilder
		)
		canonical_doc.name = "MVB-0001"
		canonical_doc.check_permission = Mock(side_effect=frappe.PermissionError)

		with patch.object(
			mietvertragsbuilder.frappe, "get_doc", return_value=canonical_doc
		) as get_doc:
			with self.assertRaises(frappe.PermissionError):
				submitted_doc.generiere_mietvertrag_pdf()

		get_doc.assert_called_once_with("Mietvertragsbuilder", "MVB-0001")
		submitted_doc.check_permission.assert_not_called()
		canonical_doc.check_permission.assert_called_once_with("write")

	def test_generiere_mietvertrag_pdf_uses_saved_canonical_doc_not_submitted_payload(self) -> None:
		submitted_doc = mietvertragsbuilder.Mietvertragsbuilder.__new__(
			mietvertragsbuilder.Mietvertragsbuilder
		)
		submitted_doc.name = "MVB-0003"
		submitted_doc.owner = "spoofed@example.invalid"
		submitted_doc.is_new = lambda: False
		submitted_doc.textbausteine = [
			SimpleNamespace(
				sichtbar_wenn="",
				name1="Gefälscht",
				text_html="<p>Manipulation</p>",
				link_auty="",
			),
		]
		submitted_doc.as_dict = lambda: {"name": "MVB-0003"}
		submitted_doc.check_permission = Mock()

		canonical_doc = mietvertragsbuilder.Mietvertragsbuilder.__new__(
			mietvertragsbuilder.Mietvertragsbuilder
		)
		canonical_doc.name = "MVB-0003"
		canonical_doc.owner = "real@example.invalid"
		canonical_doc.textbausteine = [
			SimpleNamespace(
				sichtbar_wenn="",
				name1="Kanonisch",
				text_html="<p>Gespeichert</p>",
				link_auty="",
			),
		]
		canonical_doc.as_dict = lambda: {"name": "MVB-0003"}
		canonical_doc.check_permission = Mock()

		inserted = SimpleNamespace(file_url="/private/files/MVB-0003_vertrag.pdf")
		output_file_doc = SimpleNamespace(insert=Mock(return_value=inserted))
		sample_pdf = _blank_pdf_bytes()

		def fake_get_doc(arg1, arg2=None):
			if arg1 == "Mietvertragsbuilder" and arg2 == "MVB-0003":
				return canonical_doc
			return output_file_doc

		with (
			patch.object(
				mietvertragsbuilder,
				"_render_html_to_pdf_bytes",
				return_value=sample_pdf,
			) as render_mock,
			patch.object(
				mietvertragsbuilder.frappe,
				"get_doc",
				side_effect=fake_get_doc,
			) as get_doc,
		):
			url = submitted_doc.generiere_mietvertrag_pdf()

		self.assertEqual(url, "/private/files/MVB-0003_vertrag.pdf")
		submitted_doc.check_permission.assert_not_called()
		canonical_doc.check_permission.assert_called_once_with("write")
		rendered_html = render_mock.call_args.args[0]
		self.assertIn("Kanonisch", rendered_html)
		self.assertIn("Gespeichert", rendered_html)
		self.assertNotIn("Gefälscht", rendered_html)
		self.assertNotIn("Manipulation", rendered_html)
		payload = get_doc.call_args_list[-1].args[0]
		self.assertEqual(payload["is_private"], 1)
		self.assertEqual(payload["attached_to_doctype"], "Mietvertragsbuilder")
		self.assertEqual(payload["attached_to_name"], "MVB-0003")

	def test_generiere_mietvertrag_pdf_aborts_when_selected_attachment_missing_on_disk(self) -> None:
		with TemporaryDirectory() as tmpdir:
			site = Path(tmpdir)
			(site / "public" / "files").mkdir(parents=True)

			canonical_doc = mietvertragsbuilder.Mietvertragsbuilder.__new__(
				mietvertragsbuilder.Mietvertragsbuilder
			)
			canonical_doc.name = "MVB-MISSING"
			canonical_doc.is_new = lambda: False
			canonical_doc.textbausteine = [
				SimpleNamespace(
					sichtbar_wenn="",
					name1="Hausordnung",
					text_html="<p>Text</p>",
					link_auty="FILE-MISSING-DISK",
				),
			]
			canonical_doc.as_dict = lambda: {"name": "MVB-MISSING"}
			canonical_doc.check_permission = Mock()

			missing_disk_file_doc = SimpleNamespace(
				name="FILE-MISSING-DISK",
				file_url="/files/deleted.pdf",
				is_private=0,
				check_permission=Mock(),
			)

			def fake_get_doc(arg1, arg2=None):
				if arg1 == "Mietvertragsbuilder" and arg2 == "MVB-MISSING":
					return canonical_doc
				if arg1 == "File" and arg2 == "FILE-MISSING-DISK":
					return missing_disk_file_doc
				raise AssertionError(f"Unexpected get_doc insert when attachment missing: {arg1}")

			with (
				patch.object(
					mietvertragsbuilder.frappe,
					"get_site_path",
					side_effect=lambda *parts: str(site.joinpath(*parts)),
				),
				patch.object(
					mietvertragsbuilder.frappe.db,
					"exists",
					side_effect=lambda doctype, name: doctype == "File" and name == "FILE-MISSING-DISK",
				),
				patch.object(
					mietvertragsbuilder.frappe,
					"get_doc",
					side_effect=fake_get_doc,
				),
			):
				with self.assertRaises(frappe.ValidationError):
					canonical_doc.generiere_mietvertrag_pdf()

			missing_disk_file_doc.check_permission.assert_called_once_with("read")

	def _setup_builder_test_roles(self, suffix: str) -> tuple[str, str]:
		from frappe.permissions import add_permission, update_permission_property

		exporter_role = f"MVB Exporter {suffix}"
		reader_role = f"MVB Reader {suffix}"
		for role_name in (exporter_role, reader_role):
			frappe.get_doc({"doctype": "Role", "role_name": role_name}).insert(ignore_permissions=True)

		add_permission("Mietvertragsbuilder", exporter_role, 0, ptype="read")
		for ptype in ("read", "write", "create"):
			update_permission_property("Mietvertragsbuilder", exporter_role, 0, ptype, 1)

		add_permission("File", exporter_role, 0, ptype="read")
		for ptype in ("read", "write", "create"):
			update_permission_property("File", exporter_role, 0, ptype, 1)

		add_permission("Mietvertragsbuilder", reader_role, 0, ptype="read")
		update_permission_property("Mietvertragsbuilder", reader_role, 0, "read", 1)
		update_permission_property("Mietvertragsbuilder", reader_role, 0, "write", 0)
		update_permission_property("Mietvertragsbuilder", reader_role, 0, "create", 0)

		frappe.clear_cache(doctype="Mietvertragsbuilder")
		frappe.clear_cache(doctype="File")
		return exporter_role, reader_role

	def test_second_builder_cannot_read_private_generated_pdf_with_private_annex(self) -> None:
		suffix = frappe.generate_hash(length=8)
		savepoint = f"mvb_privacy_{suffix}"
		original_user = frappe.session.user
		frappe.db.savepoint(savepoint)
		created_files: list[str] = []
		try:
			frappe.set_user("Administrator")
			exporter_role, reader_role = self._setup_builder_test_roles(suffix)
			user_a = frappe.get_doc({
				"doctype": "User",
				"email": f"mvb-a-{suffix}@example.invalid",
				"first_name": "Builder A",
				"user_type": "System User",
				"enabled": 1,
				"send_welcome_email": 0,
				"roles": [{"role": exporter_role}],
			}).insert(ignore_permissions=True)
			user_b = frappe.get_doc({
				"doctype": "User",
				"email": f"mvb-b-{suffix}@example.invalid",
				"first_name": "Builder B",
				"user_type": "System User",
				"enabled": 1,
				"send_welcome_email": 0,
				"roles": [{"role": reader_role}],
			}).insert(ignore_permissions=True)

			frappe.set_user(user_a.name)
			private_annex = frappe.get_doc({
				"doctype": "File",
				"file_name": f"annex_{suffix}.pdf",
				"content": _blank_pdf_bytes(),
				"is_private": 1,
			}).insert()
			created_files.append(private_annex.name)

			builder = frappe.get_doc({
				"doctype": "Mietvertragsbuilder",
				"textbausteine": [
					{
						"name1": "Privater Anhang",
						"text_html": "<p>Text</p>",
						"link_auty": private_annex.name,
					}
				],
			}).insert()

			with patch.object(
				mietvertragsbuilder, "_render_html_to_pdf_bytes", return_value=_blank_pdf_bytes()
			):
				url = builder.generiere_mietvertrag_pdf()

			generated_file = frappe.get_doc("File", {"file_url": url})
			created_files.append(generated_file.name)
			self.assertEqual(generated_file.is_private, 1)
			self.assertFalse(generated_file.attached_to_name)
			self.assertTrue(generated_file.is_downloadable())

			frappe.set_user(user_b.name)
			self.assertTrue(frappe.has_permission("Mietvertragsbuilder", "read", doc=builder))
			self.assertFalse(frappe.has_permission("Mietvertragsbuilder", "write", doc=builder))
			self.assertFalse(frappe.has_permission("File", "read", doc=private_annex))
			self.assertFalse(generated_file.is_downloadable())
			with self.assertRaises(frappe.PermissionError):
				builder.generiere_mietvertrag_pdf()
		finally:
			frappe.set_user("Administrator")
			for fname in created_files:
				if frappe.db.exists("File", fname):
					frappe.delete_doc("File", fname, ignore_permissions=True, force=True)
			frappe.db.rollback(save_point=savepoint)
			frappe.clear_cache(doctype="Mietvertragsbuilder")
			frappe.clear_cache(doctype="File")
			frappe.set_user(original_user)

	def test_export_without_private_annex_is_private_and_blocked_without_builder_read(self) -> None:
		suffix = frappe.generate_hash(length=8)
		savepoint = f"mvb_public_export_priv_{suffix}"
		original_user = frappe.session.user
		frappe.db.savepoint(savepoint)
		created_files: list[str] = []
		try:
			frappe.set_user("Administrator")
			exporter_role, reader_role = self._setup_builder_test_roles(suffix)
			owner_user = frappe.get_doc({
				"doctype": "User",
				"email": f"mvb-owner-{suffix}@example.invalid",
				"first_name": "Builder Owner",
				"user_type": "System User",
				"enabled": 1,
				"send_welcome_email": 0,
				"roles": [{"role": exporter_role}],
			}).insert(ignore_permissions=True)
			reader_user = frappe.get_doc({
				"doctype": "User",
				"email": f"mvb-reader-{suffix}@example.invalid",
				"first_name": "Builder Reader",
				"user_type": "System User",
				"enabled": 1,
				"send_welcome_email": 0,
				"roles": [{"role": reader_role}],
			}).insert(ignore_permissions=True)
			outsider_user = frappe.get_doc({
				"doctype": "User",
				"email": f"mvb-outsider-{suffix}@example.invalid",
				"first_name": "No Builder Access",
				"user_type": "System User",
				"enabled": 1,
				"send_welcome_email": 0,
				"roles": [],
			}).insert(ignore_permissions=True)

			frappe.set_user(owner_user.name)
			builder = frappe.get_doc({
				"doctype": "Mietvertragsbuilder",
				"textbausteine": [
					{
						"name1": "Vertragsdaten",
						"text_html": "<p>Vertraulicher Vertrag ohne Anlage</p>",
						"link_auty": "",
					}
				],
			}).insert()

			with patch.object(
				mietvertragsbuilder, "_render_html_to_pdf_bytes", return_value=_blank_pdf_bytes()
			):
				url = builder.generiere_mietvertrag_pdf()

			generated_file = frappe.get_doc("File", {"file_url": url})
			created_files.append(generated_file.name)
			self.assertEqual(generated_file.is_private, 1)
			self.assertTrue(generated_file.file_url.startswith("/private/files/"))
			self.assertEqual(generated_file.attached_to_doctype, "Mietvertragsbuilder")
			self.assertEqual(generated_file.attached_to_name, builder.name)
			self.assertTrue(generated_file.is_downloadable())

			frappe.set_user(reader_user.name)
			self.assertTrue(frappe.has_permission("Mietvertragsbuilder", "read", doc=builder))
			self.assertFalse(frappe.has_permission("Mietvertragsbuilder", "write", doc=builder))
			self.assertTrue(generated_file.is_downloadable())
			with self.assertRaises(frappe.PermissionError):
				builder.generiere_mietvertrag_pdf()

			frappe.set_user(outsider_user.name)
			self.assertFalse(frappe.has_permission("Mietvertragsbuilder", "read", doc=builder))
			self.assertFalse(generated_file.is_downloadable())
			with self.assertRaises(frappe.PermissionError):
				builder.generiere_mietvertrag_pdf()
		finally:
			frappe.set_user("Administrator")
			for fname in created_files:
				if frappe.db.exists("File", fname):
					frappe.delete_doc("File", fname, ignore_permissions=True, force=True)
			frappe.db.rollback(save_point=savepoint)
			frappe.clear_cache(doctype="Mietvertragsbuilder")
			frappe.clear_cache(doctype="File")
			frappe.set_user(original_user)
