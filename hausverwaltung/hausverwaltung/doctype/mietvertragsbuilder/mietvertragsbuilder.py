from html import escape
from io import BytesIO
import os
from pathlib import Path

import frappe
from frappe import safe_eval
from frappe.model.document import Document

try:
	from pypdf import PdfReader, PdfWriter
except ImportError:
	from PyPDF2 import PdfReader, PdfWriter


def _render_html_to_pdf_bytes(html: str) -> bytes:
	"""Render an HTML snippet to PDF bytes using the configured Frappe/mail_merge engine."""
	from mail_merge.mail_merge.utils.pdf_engine import render_pdf

	return render_pdf(html)


def _resolve_attachment_path(link_url: str | None) -> str | None:
	"""Resolve a Frappe file URL safely inside the site's public/private directories."""
	clean = (link_url or "").strip()
	if not clean:
		return None

	if clean.startswith("/private/files/"):
		base_dir = os.path.realpath(frappe.get_site_path("private", "files"))
		rel_path = clean[len("/private/files/") :]
	elif clean.startswith("/files/"):
		base_dir = os.path.realpath(frappe.get_site_path("public", "files"))
		rel_path = clean[len("/files/") :]
	else:
		base_dir = os.path.realpath(frappe.get_site_path("public"))
		rel_path = clean.lstrip("/")

	candidate = os.path.realpath(os.path.join(base_dir, rel_path))
	if candidate != base_dir and not candidate.startswith(base_dir + os.sep):
		return None
	return candidate if os.path.isfile(candidate) else None


def _append_pdf_bytes(writer: PdfWriter, pdf_bytes: bytes) -> None:
	reader = PdfReader(BytesIO(pdf_bytes))
	for page in reader.pages:
		writer.add_page(page)


class Mietvertragsbuilder(Document):
	def _build_html_and_attachments(self) -> tuple[str, list[str]]:
		"""Create HTML for all visible text blocks and collect attachments."""

		html_parts: list[str] = []
		attachments: list[str] = []
		paragraph = 1

		for block in self.textbausteine:
			visible = True
			if block.sichtbar_wenn:
				try:
					visible = safe_eval(block.sichtbar_wenn, {"doc": self.as_dict()})
				except Exception:
					visible = False

			if not visible:
				continue

			title = escape(block.name1 or "")
			html_parts.append(f"<h3>§{paragraph} {title}</h3>")
			html_parts.append(block.text_html or "")
			paragraph += 1

			if block.link_auty:
				path = _resolve_attachment_path(block.link_auty)
				if path:
					attachments.append(path)

		return "\n".join(html_parts), attachments

	@frappe.whitelist()
	def generiere_mietvertrag_pdf(self) -> str:
		"""Builds the contract PDF including numbered attachments."""
		self.check_permission("write")
		html, attachments = self._build_html_and_attachments()

		writer = PdfWriter()
		_append_pdf_bytes(writer, _render_html_to_pdf_bytes(html))

		for idx, attachment in enumerate(attachments, start=1):
			_append_pdf_bytes(writer, _render_html_to_pdf_bytes(f"<h2>Anlage {idx}</h2>"))
			_append_pdf_bytes(writer, Path(attachment).read_bytes())

		output = BytesIO()
		writer.write(output)

		file_doc = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": f"{self.name}_vertrag.pdf",
				"attached_to_doctype": "Mietvertragsbuilder",
				"attached_to_name": self.name,
				"content": output.getvalue(),
				"is_private": 0,
			}
		).insert()

		return file_doc.file_url
