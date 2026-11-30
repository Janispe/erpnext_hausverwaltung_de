"""Worker-local document operations for a single assigned receipt source."""

import hashlib
import json
from contextlib import closing
from pathlib import Path

from PIL import Image, ImageOps

from hausverwaltung.receipt_media import _encoded, receipt_attachment

MAX_ATTACHMENT_BYTES = 24 * 1024 * 1024


class ReceiptSource:
	def __init__(self, directory, content, extension, digest, page_count):
		if extension not in {"pdf", "jpg", "png"} or hashlib.sha256(content).hexdigest() != digest:
			raise ValueError("The ERPNext original could not be verified.")
		self.path = Path(directory) / f"original.{extension}"
		self.is_pdf = extension == "pdf"
		self.page_count = page_count
		self.digest = digest
		with self.path.open("xb") as target:
			target.write(content)
		self.path.chmod(0o400)
		self.attachments = {}

	def page(self, number):
		if type(number) is not int or not 1 <= number <= self.page_count:
			raise ValueError("Page is outside the original.")
		return number

	def text(self, number, offset):
		self.page(number)
		if type(offset) is not int or offset < 0:
			raise ValueError("Invalid character offset.")
		value = ""
		next_offset = None
		if self.is_pdf:
			import pypdfium2 as pdfium

			with (
				closing(pdfium.PdfDocument(self.path)) as doc,
				closing(doc[number - 1]) as page,
				closing(page.get_textpage()) as layer,
			):
				count = min(max(layer.count_chars() - offset, 0), 3000)
				if count:
					value = layer.get_text_range(offset, count)[:4000]
					if offset + count < layer.count_chars():
						next_offset = offset + count
		return {"page": number, "text": value, "next_offset": next_offset}

	def region(self, bounds):
		if (
			not isinstance(bounds, list)
			or len(bounds) != 4
			or any(type(item) is not int for item in bounds)
			or not (0 <= bounds[0] < bounds[2] <= 1000 and 0 <= bounds[1] < bounds[3] <= 1000)
		):
			raise ValueError("Invalid normalized crop.")
		return bounds

	def render(self, number, bounds, max_side):
		self.page(number)
		left, top, right, bottom = self.region(bounds)
		if self.is_pdf:
			import pypdfium2 as pdfium

			with closing(pdfium.PdfDocument(self.path)) as doc, closing(doc[number - 1]) as page:
				width, height = page.get_size()
				crop = (
					width * left / 1000,
					height * (1000 - bottom) / 1000,
					width * (1000 - right) / 1000,
					height * top / 1000,
				)
				extent = max(width * (right - left), height * (bottom - top)) / 1000
				scale = min(max_side / extent, 16000 / max(width, height))
				with closing(page.render(scale=scale, crop=crop)) as bitmap:
					image = bitmap.to_pil().convert("RGB")
		else:
			with Image.open(self.path, formats=["PNG", "JPEG"]) as source:
				upright = ImageOps.exif_transpose(source)
				width, height = upright.size
				image = upright.crop(
					(
						width * left // 1000,
						height * top // 1000,
						(width * right + 999) // 1000,
						(height * bottom + 999) // 1000,
					)
				).convert("RGB")
		image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
		return image

	def prepare(self, regions, max_side):
		if not isinstance(regions, list) or not 1 <= len(regions) <= 10:
			raise ValueError("Select one to ten page regions.")
		if any(not isinstance(region, list) or len(region) != 5 for region in regions):
			raise ValueError("Use [page, left, top, right, bottom] per region.")
		crops = []
		total = 0
		for number, *bounds in regions:
			crop = _encoded(self.render(number, bounds, max_side), "PNG")
			total += len(crop)
			if total > MAX_ATTACHMENT_BYTES:
				raise ValueError("Attachment too large. Choose a smaller resolution.")
			crops.append(crop)
		content, extension = receipt_attachment(crops)
		if len(content) > MAX_ATTACHMENT_BYTES:
			raise ValueError("Attachment too large. Choose a smaller resolution.")
		key = hashlib.sha256(json.dumps(regions).encode() + content).hexdigest()
		if key not in self.attachments and len(self.attachments) >= 10:
			raise ValueError("Submit a prepared attachment before creating another.")
		path = self.path.with_name(f"{key}.{extension}")
		path.write_bytes(content)
		self.attachments[key] = (path, regions)
		return {
			"attachment_id": key,
			"path": str(path),
			"format": extension,
			"regions": regions,
			"size": len(content),
		}
