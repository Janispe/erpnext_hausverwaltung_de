#!/usr/bin/env python3
"""Read one assigned statement and publish a reviewed, snapshot-bound set of proposals."""
import argparse
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request


def digest(value):
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def request(path, data=None):
    base = os.environ["HV_BANK_URL"].rstrip("/")
    parts = urllib.parse.urlsplit(base)
    if parts.scheme not in {"https", "http"} or not parts.hostname or parts.path or parts.username or parts.password:
        raise ValueError("HV_BANK_URL muss die Basisadresse der ERPNext-Site sein.")
    headers = {"Authorization": "token " + os.environ["HV_BANK_TOKEN"], "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, headers=headers,
                                 data=None if data is None else json.dumps(data).encode())
    with urllib.request.build_opener(NoRedirect()).open(req, timeout=60) as response:
        return json.load(response)


ROW_FIELDS = ("name", "buchungstag", "betrag", "currency", "richtung", "iban", "auftraggeber",
              "verwendungszweck", "party_type", "party", "bank_transaction", "payment_entry",
              "payment_document", "journal_entry", "row_status", "error")


def read_statement(name, dispatch_id=None):
    assigned = os.environ.get("HV_BANK_ALLOWED_IMPORT")
    if assigned and assigned != name:
        raise ValueError("Dieser Pilotzugang ist an einen anderen Import gebunden.")
    if dispatch_id:
        params = urllib.parse.urlencode({"import_name": name, "dispatch_id": dispatch_id})
        statement = request("/api/method/hausverwaltung.proposals.bank_dispatch.assignment?" + params)["message"]
        if statement["existing_package"]:
            return statement
    else:
        doc = request("/api/resource/Bankauszug%20Import/" + urllib.parse.quote(name, safe=""))["data"]
        rows = [{key: row.get(key) for key in ROW_FIELDS} for row in doc.get("rows", [])]
        if not rows:
            raise ValueError("Der Bankauszug enthält noch keine Importzeilen.")
        snapshot = digest([doc["name"], doc["bank_account"], rows])
        package = "BANK-" + snapshot
        path = "/api/method/hausverwaltung.hausverwaltung.page.bankimport_v2.bankimport_v2.get_overview"
        overview = request(path, {"import_name": doc["name"]})["message"]
        current = (overview["import"].get("ki") or {}).get("package")
        statement = {"import_name": doc["name"], "bank_account": doc["bank_account"], "rows": rows,
                     "snapshot": snapshot, "package": package, "existing_package": current if current == package else None}
    bank = request("/api/resource/Bank%20Account/" + urllib.parse.quote(statement["bank_account"], safe=""))["data"]
    return statement | {"company": bank.get("company")}


def publish(statement, decisions):
    automatic = statement["package"].startswith("BANK-AUTO-")
    if automatic and statement.get("existing_package"):
        return {"package": statement["existing_package"]}
    if decisions.get("snapshot") != statement["snapshot"]:
        raise ValueError("Import geändert. Stand neu einlesen und Vorschläge neu prüfen.")
    if statement.get("existing_package"):
        return {"package": statement["existing_package"]}
    rows = {r["name"]: r for r in statement["rows"]}
    lanes = []
    for decision in decisions["lanes"]:
        row = rows[decision["row"]]
        if "note" in decision:
            if "steps" in decision:
                raise ValueError("Je Zeile entweder Schritte oder eine Enthaltung einreichen.")
            lanes.append({"row": row["name"], "note": decision["note"]})
            continue
        fingerprint = {"date": row["buchungstag"], "amount": float(row["betrag"]), "direction": row["richtung"],
                       "iban": row["iban"] or "", "purpose_hash": digest(row["verwendungszweck"] or "")}
        steps = []
        for step in decision["steps"]:
            meta = {k: step[k] for k in ("title", "summary", "rationale", "confidence", "sources") if k in step}
            meta["lane"] = {"key": row["name"], "label": str(row["buchungstag"]) + " · " + row["name"]}
            steps.append({"action": "hv.bankimport." + step["action"] + "/v1", "metadata": meta,
                          "payload": {"import_name": statement["import_name"], "row": row["name"],
                                      "fingerprint": fingerprint, "parameters": step["parameters"]}})
        lanes.append({"row": row["name"], "steps": steps})
    data = {"import_name": statement["import_name"], "package": statement["package"],
            "lanes": lanes, "reason": decisions.get("reason", "")}
    if automatic:
        data["snapshot"] = statement["snapshot"]
    return request("/api/method/hausverwaltung.proposals.bank_packages.publish", data)["message"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["read", "publish"])
    parser.add_argument("import_name")
    parser.add_argument("--dispatch-id")
    args = parser.parse_args()
    statement = read_statement(args.import_name, args.dispatch_id)
    result = statement if args.command == "read" else publish(statement, json.load(sys.stdin))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as error:
        sys.exit(f"ERPNext antwortet mit HTTP {error.code}.")
    except (OSError, KeyError, TypeError, ValueError) as error:
        sys.exit(f"Bankimport konnte nicht bearbeitet werden ({type(error).__name__}): {error}")
