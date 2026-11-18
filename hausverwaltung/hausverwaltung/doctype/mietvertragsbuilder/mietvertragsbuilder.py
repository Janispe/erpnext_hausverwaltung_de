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


def _resolve_file_url_path(file_url: str | None, *, is_private: int = 0) -> str | None:
	"""Resolve a Frappe file_url safely inside the site's public/private files directory."""
	clean = (file_url or "").strip()
	if not clean:
		return None

	if clean.startswith("/private/files/"):
		base_dir = os.path.realpath(frappe.get_site_path("private", "files"))
		rel_path = clean[len("/private/files/") :]
	elif clean.startswith("/files/"):
		subroot = "private" if is_private else "public"
		base_dir = os.path.realpath(frappe.get_site_path(subroot, "files"))
		rel_path = clean[len("/files/") :]
	else:
		return None

	candidate = os.path.realpath(os.path.join(base_dir, rel_path))
	if candidate != base_dir and not candidate.startswith(base_dir + os.sep):
		return None
	return candidate if os.path.isfile(candidate) else None


def _resolve_attachment(link_value: str | None) -> tuple[str, bool] | None:
	"""Resolve TextBaustein.link_auty to ``(disk_path, is_private)`` with File read checks."""
	clean = (link_value or "").strip()
	if not clean:
		return None

	if clean.startswith(("/files/", "/private/files/")):
		file_rows = frappe.get_all(
			"File",
			filters={"file_url": clean},
			fields=["name", "is_private"],
			limit=1,
		)
		if file_rows:
			file_doc = frappe.get_doc("File", file_rows[0]["name"])
			file_doc.check_permission("read")
			is_private = bool(int(getattr(file_doc, "is_private", 0) or 0)) or clean.startswith(
				"/private/files/"
			)
		else:
			is_private = clean.startswith("/private/files/")
			if is_private:
				frappe.has_permission("File", "read", throw=True)
		path = _resolve_file_url_path(clean, is_private=1 if is_private else 0)
		return (path, is_private) if path else None

	if not frappe.db.exists("File", clean):
		return None

	file_doc = frappe.get_doc("File", clean)
	file_doc.check_permission("read")
	file_url = (getattr(file_doc, "file_url", None) or "").strip()
	is_private = bool(int(getattr(file_doc, "is_private", 0) or 0)) or file_url.startswith(
		"/private/files/"
	)
	path = _resolve_file_url_path(file_url, is_private=1 if is_private else 0)
	return (path, is_private) if path else None


def _resolve_attachment_path(link_value: str | None) -> str | None:
	resolved = _resolve_attachment(link_value)
	return resolved[0] if resolved else None


def _append_pdf_bytes(writer: PdfWriter, pdf_bytes: bytes) -> None:
	reader = PdfReader(BytesIO(pdf_bytes))
	for page in reader.pages:
		writer.add_page(page)


class Mietvertragsbuilder(Document):
	def _build_html_and_attachment_specs(self) -> tuple[str, list[tuple[str, bool]]]:
		"""Create HTML for all visible text blocks and collect attachments with privacy."""

		html_parts: list[str] = []
		attachments: list[tuple[str, bool]] = []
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
				resolved = _resolve_attachment(block.link_auty)
				if resolved:
					attachments.append(resolved)

		return "\n".join(html_parts), attachments

	def _build_html_and_attachments(self) -> tuple[str, list[str]]:
		"""Create HTML for all visible text blocks and collect attachment disk paths."""
		html, specs = self._build_html_and_attachment_specs()
		return html, [path for path, _is_private in specs]

	@frappe.whitelist()
	def generiere_mietvertrag_pdf(self) -> str:
		"""Builds the contract PDF including numbered attachments."""
		self.check_permission("write")
		html, attachment_specs = self._build_html_and_attachment_specs()

		writer = PdfWriter()
		_append_pdf_bytes(writer, _render_html_to_pdf_bytes(html))

		has_private = False
		for idx, (attachment, is_private) in enumerate(attachment_specs, start=1):
			if is_private:
				has_private = True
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
				"is_private": 1 if has_private else 0,
			}
		).insert()

		return file_doc.file_url
