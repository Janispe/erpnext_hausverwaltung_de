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
	def test_resolve_attachment_path_handles_public_files_and_blocks_traversal(self) -> None:
		with TemporaryDirectory() as tmpdir:
			site = Path(tmpdir)
			public_files = site / "public" / "files"
			public_files.mkdir(parents=True)
			attachment = public_files / "hausordnung.pdf"
			attachment.write_bytes(_blank_pdf_bytes())

			def fake_get_site_path(*parts):
				return str(site.joinpath(*parts))

			with patch.object(mietvertragsbuilder.frappe, "get_site_path", side_effect=fake_get_site_path):
				self.assertEqual(
					Path(mietvertragsbuilder._resolve_attachment_path("/files/hausordnung.pdf")),
					attachment.resolve(),
				)
				self.assertIsNone(mietvertragsbuilder._resolve_attachment_path("/files/../../etc/passwd"))

	def test_generiere_mietvertrag_pdf_checks_write_perm_and_merges_attachments(self) -> None:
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
					link_auty="/files/anlage.pdf",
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

			inserted = SimpleNamespace(file_url="/files/MVB-0001_vertrag.pdf")
			file_doc = SimpleNamespace(insert=Mock(return_value=inserted))
			sample_pdf = _blank_pdf_bytes()

			with (
				patch.object(
					mietvertragsbuilder.frappe,
					"get_site_path",
					side_effect=lambda *parts: str(site.joinpath(*parts)),
				),
				patch.object(
					mietvertragsbuilder,
					"_render_html_to_pdf_bytes",
					return_value=sample_pdf,
				) as render_mock,
				patch.object(
					mietvertragsbuilder.frappe,
					"get_doc",
					return_value=file_doc,
				) as get_doc,
			):
				url = doc.generiere_mietvertrag_pdf()

			doc.check_permission.assert_called_once_with("write")
			self.assertEqual(url, "/files/MVB-0001_vertrag.pdf")
			self.assertEqual(render_mock.call_count, 2)
			payload = get_doc.call_args.args[0]
			self.assertEqual(payload["file_name"], "MVB-0001_vertrag.pdf")
			self.assertEqual(len(PdfReader(BytesIO(payload["content"])).pages), 3)

	def test_generiere_mietvertrag_pdf_propagates_permission_error(self) -> None:
		doc = mietvertragsbuilder.Mietvertragsbuilder.__new__(mietvertragsbuilder.Mietvertragsbuilder)
		doc.name = "MVB-0001"
		doc.check_permission = Mock(side_effect=frappe.PermissionError)
		with self.assertRaises(frappe.PermissionError):
			doc.generiere_mietvertrag_pdf()
