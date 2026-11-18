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
			inserted = SimpleNamespace(file_url="/files/MVB-0001_vertrag.pdf")
			output_file_doc = SimpleNamespace(insert=Mock(return_value=inserted))
			sample_pdf = _blank_pdf_bytes()

			def fake_get_doc(arg1, arg2=None):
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
			self.assertEqual(url, "/files/MVB-0001_vertrag.pdf")
			self.assertEqual(render_mock.call_count, 2)
			payload = get_doc.call_args_list[-1].args[0]
			self.assertEqual(payload["file_name"], "MVB-0001_vertrag.pdf")
			self.assertEqual(payload["is_private"], 0)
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
		doc = mietvertragsbuilder.Mietvertragsbuilder.__new__(mietvertragsbuilder.Mietvertragsbuilder)
		doc.name = "MVB-0001"
		doc.check_permission = Mock(side_effect=frappe.PermissionError)
		with self.assertRaises(frappe.PermissionError):
			doc.generiere_mietvertrag_pdf()

	def test_second_builder_cannot_read_private_generated_pdf_with_private_annex(self) -> None:
		suffix = frappe.generate_hash(length=8)
		savepoint = f"mvb_privacy_{suffix}"
		original_user = frappe.session.user
		frappe.db.savepoint(savepoint)
		created_files: list[str] = []
		try:
			frappe.set_user("Administrator")
			user_a = frappe.get_doc({
				"doctype": "User",
				"email": f"mvb-a-{suffix}@example.invalid",
				"first_name": "Builder A",
				"user_type": "System User",
				"enabled": 1,
				"send_welcome_email": 0,
				"roles": [{"role": "System Manager"}],
			}).insert(ignore_permissions=True)
			user_b = frappe.get_doc({
				"doctype": "User",
				"email": f"mvb-b-{suffix}@example.invalid",
				"first_name": "Builder B",
				"user_type": "System User",
				"enabled": 1,
				"send_welcome_email": 0,
				"roles": [{"role": "System Manager"}],
			}).insert(ignore_permissions=True)

			frappe.set_user(user_a.name)
			private_annex = frappe.get_doc({
				"doctype": "File",
				"file_name": f"annex_{suffix}.pdf",
				"content": _blank_pdf_bytes(),
				"is_private": 1,
			}).insert(ignore_permissions=True)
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
			}).insert(ignore_permissions=True)

			with patch.object(
				mietvertragsbuilder, "_render_html_to_pdf_bytes", return_value=_blank_pdf_bytes()
			):
				url = builder.generiere_mietvertrag_pdf()

			generated_file = frappe.get_doc("File", {"file_url": url})
			created_files.append(generated_file.name)
			self.assertEqual(generated_file.is_private, 1)
			self.assertFalse(generated_file.attached_to_name)
			self.assertTrue(generated_file.is_downloadable())

			frappe.set_user("Administrator")
			frappe.share.add("Mietvertragsbuilder", builder.name, user_b.name, read=1, notify=0)
			frappe.set_user(user_b.name)
			self.assertTrue(frappe.has_permission("Mietvertragsbuilder", "read", doc=builder))
			self.assertFalse(frappe.has_permission("File", "read", doc=private_annex))
			self.assertFalse(generated_file.is_downloadable())
		finally:
			frappe.set_user("Administrator")
			for fname in created_files:
				if frappe.db.exists("File", fname):
					frappe.delete_doc("File", fname, ignore_permissions=True, force=True)
			frappe.db.rollback(save_point=savepoint)
			frappe.set_user(original_user)
