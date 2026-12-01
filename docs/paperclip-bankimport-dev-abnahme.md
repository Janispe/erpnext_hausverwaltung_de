# Dev-Abnahme des Paperclip-Bankagenten

Auftrag [#112](https://github.com/Janispe/hausverwaltung/issues/112), aufbauend auf
[#106](https://github.com/Janispe/hausverwaltung/pull/106).

## Vorbereitung auf Dev

1. Stelle den zu prüfenden ERP-Commit auf Dev bereit, migriere die Site und
   prüfe den Scheduler. Verwende ausschließlich das bereitgestellte synthetische
   Dev-Bankkonto und die vorgesehenen Dev-Testzugänge.
2. Gleiche die [ERP- und Routine-Einrichtung](paperclip-bankimport.md) ab.
   Prüfe in Paperclip den vorgesehenen Bankagenten, dessen Modelladapter,
   die aktive Routine mit `concurrencyPolicy=always_enqueue` und einen
   aktiven Webhook mit `signingMode=app_webhook`. Die Variablen `import_name`
   und `dispatch_id` müssen im Auftrag gerendert werden. Beide Bank-Client-Aufrufe
   müssen dieselbe ID als `--dispatch-id` erhalten. Prüfe, dass beim
   automatischen Worker `HV_BANK_ALLOWED_IMPORT` leer oder ungesetzt ist.
3. Der Bankagent braucht seinen eigenen ERPNext- und FAC-Lesezugang für
   beide Testimporte und die freigegebenen Konten und Belege. Für Upload,
   Parsen und die Sichtprüfung nutze die vorgesehenen menschlichen Dev-Konten.
   Halte bei Änderungen an der laufenden Dev-Konfiguration den Namen der
   Einstellung, die Änderung und gegebenenfalls die Rücknahme fest.
   Trigger-URL, Secret, Token und Rohdaten aus Laufprotokollen bleiben im
   geschützten Dienstkontext.

Paperclip verarbeitet den unveränderten Request-Body für die HMAC-Prüfung
und liest den `Idempotency-Key` als Zustellschlüssel. `always_enqueue` lässt
auch dann einen eigenen Auftrag entstehen, wenn der erste Auftrag noch aktiv
ist. [Webhook-Implementierung](https://github.com/paperclipai/paperclip/blob/master/server/src/routes/routines.ts)
· [Routine-Richtlinien](https://github.com/paperclipai/paperclip/blob/master/skills/paperclip/references/routines.md)

## Zwei CSV-Importe auslösen

Lege zwei getrennte Datensätze **Bankauszug Import** für das Testkonto an.
Wähle zwei vorhandene oder ausdrücklich für diesen Test vorbereitete
synthetische, offene Belege mit eindeutigen Referenzen. Passe Buchungstag,
Beträge und Vorzeichen an Richtung, Währung und offenen Betrag dieser
Belege an. Die zweite Zeile jedes Imports soll keine passende Referenz oder
andere ausreichende Evidenz haben. Verwende für jeden Durchlauf eigene
synthetische Referenzen.

Prüfe vor dem Upload auf dem isolierten Testkonto für jede Zeile, dass
kein vorhandener Bankumsatz erkannt werden kann. Gleiche die CSV-Werte mit
den vorhandenen Banktransaktionen ab, insbesondere Referenz, Datum, Betrag
und Richtung. Lass IBAN und Auftraggeber leer und prüfe den Verwendungszweck
gegen die aktiven Party- und Buchungsregeln. Verwende nur Zeilen ohne Treffer.
Die synthetische Belegreferenz muss bei der FAC-Recherche auffindbar sein.
Ein Party-Treffer kann schon beim Parsen eine Banktransaktion anlegen und
einen Beleg buchen. Falls die Voraussetzungen auf dem Testkonto fehlen,
bereite geeignete synthetische Daten vor, bevor du den Import startest.

`bank-abnahme-a.csv`

```csv
Buchungstag;Betrag;Verwendungszweck
03.04.2026;100,00;HV112-A Eindeutige Referenz TEST-BELEG-A
04.04.2026;17,00;HV112-A Offene Zuordnung
```

`bank-abnahme-b.csv`

```csv
Buchungstag;Betrag;Verwendungszweck
03.04.2026;110,00;HV112-B Eindeutige Referenz TEST-BELEG-B
04.04.2026;18,00;HV112-B Offene Zuordnung
```

1. Lade pro Datensatz eine CSV privat hoch, speichere und wähle jeweils
   **Aktionen → CSV parsen**. Prüfe unmittelbar nach jedem Parsen, dass beide
   Zeilen ohne Party-Zuordnung, Banktransaktion und Buchungsbeleg vorliegen.
   In der Parse-Antwort muss `message.auto_create.attempted` den Wert `0` haben.
   Brich bei einer unzutreffenden Voraussetzung den Prüflauf ab. Parse B,
   während A noch aktiv ist oder bevor der Scheduler A verarbeitet. Der
   reguläre Scheduler übernimmt die Zustellung nach dem Commit.
2. Notiere je Import unter **Aktionen → Bankagent-Auftrag** die
   Paperclip-Auftrags-ID und die Zahl der Zustellversuche. Die Dispatch-ID
   steht im Feld `message.name` der angemeldeten GET-Abfrage
   `/api/method/hausverwaltung.proposals.bank_dispatch.status?import_name=<import_name>`.
   Beide Importe müssen je einen eigenen Auftrag erhalten. Prüfe im Bereich
   der Routine, dass die beiden Aufträge genau die jeweils gebundenen
   Variablen aus ERPNext enthalten.
3. Parse A unverändert erneut. Die Dispatch-ID, Auftrags-ID und der
   ERP-Zustellzähler müssen gleich bleiben. Mit dem ERP-Dienstzugang des
   Bankagenten muss `read` mit Import A und Dispatch B abgewiesen werden.
   Vor der Veröffentlichung muss `read` mit dem passenden Paar den
   Server-Snapshot sowie die Zeilen des jeweiligen Imports liefern.
   Nach Veröffentlichung liefert derselbe Aufruf das bestehende Paket.

## Signatur und Wiederholung prüfen

Warte, bis ERPNext Dispatch A erfolgreich zugestellt und Paperclip dem
Dispatch einen Auftrag zugeordnet hat. Wiederhole die Zustellung nur gegen
denselben vorgesehenen Dev-Trigger. Übergib URL und Secret aus dem
geschützten Dev-Zugang als `HV112_WEBHOOK_URL` und `HV112_WEBHOOK_SECRET`.
Setze `HV112_IMPORT`, `HV112_DISPATCH` und `HV112_ISSUE` auf die IDs von A aus
ERPNext. Die Absicht ist, denselben HTTP-Body und denselben Idempotenzschlüssel
erneut zu verwenden. Der ERP-Retry-Knopf steht für Zustellfehler zur Verfügung.

```bash
python3 - <<'PY'
import hmac
import json
import os

import requests

body = json.dumps({"variables": {
    "import_name": os.environ["HV112_IMPORT"],
    "dispatch_id": os.environ["HV112_DISPATCH"],
}}).encode()
digest = hmac.new(os.environ["HV112_WEBHOOK_SECRET"].encode(), body, "sha256").hexdigest()
bad_digest = ("0" if digest[0] != "0" else "1") + digest[1:]
session = requests.Session()
session.trust_env = False

def send(signature):
    try:
        return session.post(os.environ["HV112_WEBHOOK_URL"], data=body, headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": "sha256=" + signature,
            "Idempotency-Key": os.environ["HV112_DISPATCH"],
        }, timeout=(4, 8), allow_redirects=False)
    except requests.RequestException:
        raise SystemExit("Keine Antwort vom Dev-Trigger.") from None

invalid = send(bad_digest)
print(f"Ungültige Signatur: HTTP {invalid.status_code}")
if invalid.status_code != 401:
    raise SystemExit("Ungültige Signatur wurde nicht wie erwartet mit HTTP 401 abgewiesen.")

valid = send(digest)
print(f"Gültige Wiederholung: HTTP {valid.status_code}")
if valid.status_code != 202:
    raise SystemExit("Wiederholung wurde nicht mit HTTP 202 bestätigt.")
try:
    issue = valid.json()["linkedIssueId"]
except (ValueError, KeyError, TypeError):
    raise SystemExit("Die Antwort enthält keine Auftrags-ID.") from None
if issue != os.environ["HV112_ISSUE"]:
    raise SystemExit("Die Wiederholung verweist auf einen anderen Auftrag.")
print("Paperclip bestätigt die bestehende Auftrags-ID.")
PY
```

Vergleiche danach die Routine-Läufe und Aufträge mit dem Stand nach den
beiden CSV-Importen. Weder die ungültige Signatur noch die gültige
Wiederholung darf einen weiteren Auftrag erzeugen. Eine abgewiesene
Webhook-Zustellung kann im Aktivitätsprotokoll des Triggers sichtbar sein.

## Modell und Vorschläge abnehmen

1. Öffne in Paperclip den Ausführungslauf je Auftrag. Erfasse Lauf-ID,
   Agent, verwendeten Adapter, Modellkennung, Laufstatus und einen
   Nachweis des Modellaufrufs, etwa die registrierte Modellantwort oder
   ausgewiesene Modellnutzung. Eine angelegte Aufgabe oder ein
   konfigurierter Modellname allein belegt keinen Aufruf.
2. Prüfe pro Lauf die erfolgreichen ERP-Lesewerkzeuge. Die Laufdaten müssen
   die Abfrage des zugehörigen Bankimports und die fachlich relevanten
   FAC-Leseaufrufe für Konten und passende Belege zeigen. Halte die
   verwendeten synthetischen Referenzen, die begründete Empfehlung für die
   belegte Zeile, die begründete Enthaltung für die unklare Zeile und die
   veröffentlichte Kennung `BANK-AUTO-<dispatch_id>` fest.
3. Öffne als Prüfer für A und B jeweils **Bankimport öffnen**. Prüfe im
   zugehörigen Paket die ausstehende Empfehlung, die Begründung und den
   Klärgrund an der jeweils richtigen Zeile. Prüfe unter **Vorschläge**
   (`/desk/hv-proposals`) die beiden Buchungspakete und folge jeweils ihrem
   Link zum zugehörigen Import. Prüfe nach dem zweiten Paket A erneut.
   A und B behalten ihre eigenen Pakete und Zeilen. Beide Empfehlungen
   bleiben ausstehend und die Zeilen haben keine neu verknüpften
   Buchungsbelege. Der Lauf endet vor **Übernehmen & buchen**.

Für den Nachweis je Import genügen Zeit, synthetische Import-ID, Dispatch-ID,
Auftrags-ID, Lauf-ID, Modellnachweis, Paketkennung, Ergebnis der
Sichtprüfung und die beiden fachlichen Begründungen. Halte zusätzlich
die HTTP-Status und den Auftragsvergleich der Wiederholung fest.

## Abnahmebericht zu #112

| Prüfschritt | Stand |
| --- | --- |
| ERP-Snapshot und Dispatch | Der ERP-Vertragstest deckt die Bindung an den Import, wiederholtes Parsen, ersetzte Zeilen und die Ablehnung eines fremden Dispatches ab. |
| Zwei ERP-Importe und Vorschläge | Der ergänzte Wegwerf-Site-Test prüft zwei getrennte Dispatches mit simulierten Zustellungen, die Zuordnung in der Bankübersicht und der allgemeinen Vorschlagsliste sowie ausstehende Empfehlungen und Enthaltungen. |
| Dev-Zugang | ERPNext-Ping und Paperclip-Health antworteten mit HTTP 200. Die angemeldeten ERP- und Paperclip-API-Wege antworteten beim anonymen Zugriff jeweils mit HTTP 403. Für diese Sitzung standen keine vorgesehenen Testanmeldungen zur Verfügung. |
| Dev-Routine, Signatur und Zustellwiederholung | Offen. Dafür sind Zugriff auf die vorgesehene Bankroutine und deren Trigger-Secret im geschützten Dev-Kontext erforderlich. |
| Zwei CSV-Importe, echte Modellaufrufe und UI-Sichtprüfung auf Dev | Offen. Der nächste Lauf braucht die Dev-Import- und Prüferkonten, den Paperclip-Zugriff auf Routine, Aufträge und Laufdaten sowie den funktionsfähigen Modelladapter und ERP-/FAC-Lesezugang des Bankagenten. Dann die Schritte oben mit beiden Testimporten ausführen und die Nachweise ergänzen. |
| Laufende Dev-Konfiguration | Keine Änderung vorgenommen. |

Lokale Vertragsprüfung auf einer Rootless-Wegwerf-Site

```bash
HV_TEST_MODULE=hausverwaltung.proposals.test_bank_dispatch HV_PREVIEW_LOCAL_DOCKER=0 ./scripts/agent_ci.sh
python3 -m unittest -v scripts.test_paperclip_bank_import
```
