"""Browser acceptance of the task card on the disposable Frappe site."""
import json
from pathlib import Path
import re
import sys
from urllib.parse import quote
from uuid import uuid4

from proposals_http_contracts import Client


def main(base, auth_path, fixture_path, dependencies, chromium):
	assert re.fullmatch(r"http://127\.0\.0\.1:\d+", base)
	auth = json.loads(Path(auth_path).read_text())
	assert auth["purpose"] == "hv-proposals-disposable-testauth"
	sys.path.insert(0, dependencies)
	from playwright.sync_api import expect, sync_playwright

	fixture = json.loads(Path(fixture_path).read_text())["browser"]
	context = {key: fixture[key] for key in ("instance", "row")}
	reviewer = Client(base)
	reviewer.login("process-reviewer@hv4.invalid", auth["reviewer"])
	legacy = json.loads(Path(fixture_path).read_text())["legacy"]
	legacy_version = reviewer.resource("Prozess Instanz", legacy["instance"])["prozess_version"]
	draft = reviewer.call(
		"/api/method/process_engine.process_engine.doctype.prozess_version.prozess_version.duplicate_version",
		{"name": legacy_version, "new_version_key": "hv-process-proposals-editor"},
	)["message"]
	agent = Client(base)
	agent.login("process-agent@hv4.invalid", auth["agent"])
	agent.call("/api/method/hausverwaltung.hv_proposals.process_tasks.submit",
		context | {"key": uuid4().hex, "values": {"description": "Synthetische Browser-Abnahme"}})
	with sync_playwright() as playwright:
		browser = playwright.chromium.launch(executable_path=chromium, args=["--no-sandbox"])
		page = browser.new_page(viewport={"width": 1440, "height": 1050})
		page.goto(base + "/login")
		page.locator("#login_email:visible").fill("process-reviewer@hv4.invalid")
		page.locator("#login_password:visible").fill(auth["reviewer"])
		page.locator(".for-login button[type=submit]:visible").click()
		page.wait_for_url("**/desk**", timeout=30000)
		editor_url = base + "/desk/prozess-version/" + quote(draft)
		page.goto(editor_url)
		node = page.locator(".node-header").filter(has_text="Synthetisches ToDo anlegen")
		node.click(timeout=30000)
		opt_in = page.locator(".insp-toggle").filter(has_text="KI-Vorschläge zulassen")
		expect(opt_in).not_to_have_class(re.compile(r"\bon\b"))
		opt_in.click()
		page.get_by_role("button", name=re.compile("Feld-Mapping bearbeiten")).click()
		field = page.locator(".mapping-table tr").filter(has=page.get_by_text("description", exact=True))
		proposable = field.get_by_role("checkbox", name="KI darf dieses Feld vorschlagen")
		proposable.check()
		page.get_by_role("button", name="Übernehmen", exact=True).click()
		with page.expect_response(lambda response: response.url.endswith("frappe.desk.form.save.savedocs")) as save:
			page.locator(".page-actions .primary-action:visible").click()
		assert save.value.status == 200, f"Editor save failed ({save.value.status})"
		page.reload()
		node.click(timeout=30000)
		expect(opt_in).to_have_class(re.compile(r"\bon\b"))
		page.get_by_role("button", name=re.compile("Feld-Mapping bearbeiten")).click()
		expect(proposable).to_be_checked()
		saved = reviewer.resource("Prozess Version", draft)
		config = json.loads(next(row["konfig_json"] for row in saved["schritte"] if row["step_key"] == "create"))
		assert config["allow_ai_proposals"] == 1 and config["proposal_fields"] == ["description"]
		print("Browser editor: opt-in and proposed field saved through the editor and verified after reload")

		page.goto(base + "/desk/prozess-instanz/" + quote(context["instance"]))
		card = page.locator(".td article").filter(has_text="Synthetische Browser-Abnahme")
		expect(card).to_be_visible(timeout=30000)
		expect(card.get_by_text("Prozess-Input", exact=False)).to_be_visible()
		expect(card.get_by_text("High", exact=True)).to_be_visible()
		expect(page.locator(".td").get_by_role("button", name="Anlegen", exact=True)).to_be_visible()
		with page.expect_response(lambda response: response.url.endswith("process_tasks.accept")) as response:
			card.get_by_role("button", name="Annehmen und ausführen").click()
		assert response.value.status == 200, f"Browser accept failed ({response.value.status})"
		result = response.value.json()["message"]
		assert result["status"] == "Succeeded" and result["result"]["id"]
		page.reload()
		page.get_by_role("button", name="Alle Schritte").click()
		page.locator(".tp-step-row").filter(has_text="Synthetisches ToDo anlegen").click()
		expect(card.get_by_role("link", name="Erstellten Beleg öffnen")).to_be_visible(timeout=15000)
		browser.close()
	print("Browser: manual creation remains visible; card renders bound input and links to the accepted result")


if __name__ == "__main__":
	main(*sys.argv[1:])
