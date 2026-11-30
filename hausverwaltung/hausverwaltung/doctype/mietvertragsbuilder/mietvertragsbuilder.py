from html import escape
from io import BytesIO
import os
from pathlib import Path
import posixpath

import frappe
from frappe import _, safe_eval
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


def _authorize_file_url(file_url: str) -> tuple[str, bool] | None:
	"""Normalize a Frappe file_url and require an exact authorized File record for private paths."""
	canonical_url = "/" + posixpath.normpath(file_url).lstrip("/")
	if not canonical_url.startswith(("/files/", "/private/files/")):
		return None

	file_rows = frappe.get_all(
		"File",
		filters={"file_url": canonical_url},
		fields=["name", "file_url", "is_private"],
		limit=0,
	)
	exact_rows = [row for row in file_rows if (row.get("file_url") or "").strip() == canonical_url]
	is_private_url = canonical_url.startswith("/private/files/")
	if not exact_rows:
		# Fail closed: private bytes are never read directly from disk without an exact File record.
		return None if is_private_url else (canonical_url, False)

	last_perm_error: Exception | None = None
	for row in exact_rows:
		file_doc = frappe.get_doc("File", row["name"])
		stored_url = (getattr(file_doc, "file_url", None) or "").strip()
		if stored_url != canonical_url:
			continue
		try:
			file_doc.check_permission("read")
		except frappe.PermissionError as exc:
			last_perm_error = exc
			continue
		is_private = bool(int(getattr(file_doc, "is_private", 0) or 0)) or stored_url.startswith(
			"/private/files/"
		)
		return stored_url, is_private

	if last_perm_error is not None:
		raise last_perm_error
	return None


def _resolve_attachment(link_value: str | None) -> tuple[str, bool] | None:
	"""Resolve TextBaustein.link_auty to ``(disk_path, is_private)`` with File read checks."""
	clean = (link_value or "").strip()
	if not clean:
		return None

	if clean.startswith("/"):
		authorized = _authorize_file_url(clean)
		if not authorized:
			return None
		canonical_url, is_private = authorized
		path = _resolve_file_url_path(canonical_url, is_private=1 if is_private else 0)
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

			link_value = (getattr(block, "link_auty", None) or "").strip()
			if link_value:
				resolved = _resolve_attachment(link_value)
				if not resolved:
					block_label = (getattr(block, "name1", None) or "").strip() or f"§{paragraph - 1}"
					frappe.throw(
						_("Anlage für Baustein '{0}' ({1}) konnte nicht geladen werden.").format(
							block_label, link_value
						)
					)
				attachments.append(resolved)

		return "\n".join(html_parts), attachments

	def _build_html_and_attachments(self) -> tuple[str, list[str]]:
		"""Create HTML for all visible text blocks and collect attachment disk paths."""
		html, specs = self._build_html_and_attachment_specs()
		return html, [path for path, _is_private in specs]

	@frappe.whitelist()
	def generiere_mietvertrag_pdf(self) -> str:
		"""Builds the contract PDF from the saved canonical builder including attachments."""
		docname = (getattr(self, "name", None) or "").strip()
		is_new_fn = getattr(self, "is_new", None)
		if not docname or (callable(is_new_fn) and is_new_fn()):
			frappe.throw(_("Bitte den Mietvertragsbuilder zuerst speichern."))

		canonical_doc = frappe.get_doc("Mietvertragsbuilder", docname)
		canonical_doc.check_permission("write")
		html, attachment_specs = canonical_doc._build_html_and_attachment_specs()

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

		file_payload = {
			"doctype": "File",
			"file_name": f"{canonical_doc.name}_vertrag.pdf",
			"content": output.getvalue(),
			"is_private": 1,
		}
		if not has_private:
			# Do not attach private-annex exports to the builder doc, otherwise any
			# user with read access to Mietvertragsbuilder could download them.
			file_payload["attached_to_doctype"] = "Mietvertragsbuilder"
			file_payload["attached_to_name"] = canonical_doc.name

		file_doc = frappe.get_doc(file_payload).insert()

		return file_doc.file_url
