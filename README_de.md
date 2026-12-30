<img src="assets/banner-201miles.png" width="100%" alt="mile201 Banner: eine Boje mit der Nummer 201 auf See">

# mile201

**Der schlanke, lokale und öffentliche Runtime-Host für deinen persönlichen KI-Assistenten.**

[English](README.md) | **Deutsch**

[![Version](https://img.shields.io/badge/Version-0.1.0-blue.svg)](pyproject.toml)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%20%7C%203.11%20%7C%203.12%20%7C%203.13-blue.svg)](https://www.python.org/)
[![CI](https://github.com/open201miles/mile201/actions/workflows/ci.yml/badge.svg)](https://github.com/open201miles/mile201/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/Lizenz-MIT-green.svg)](LICENSE)
[![Database: SQLite WAL](https://img.shields.io/badge/SQLite-WAL--Modus-003B57.svg)](src/mile201/db.py)
[![API: FastAPI](https://img.shields.io/badge/API-FastAPI%20%3A8000%20%7C%20%3A8081-009688.svg)](src/mile201/app.py)
[![Local-First](https://img.shields.io/badge/Architektur-Local--First%20%7C%20Zero--Egress-brightgreen.svg)](README_de.md#garantien)
[![LLM Ready](https://img.shields.io/badge/LLM--Ready-llms.txt%20%7C%20SKILL.md-orange.svg)](llms.txt)

> **Schnellnavigation:**
> 1. [Was mile201 ist](#was-mile201-ist)
> 2. [Modulare Architektur](#modulare-architektur)
> 3. [Schnellstart-Installation](#schnellstart-installation)
> 4. [HTTP- und Control-APIs](#http--und-control-apis)
> 5. [Ausbaustufen & Bundles (`marker` empfohlen)](#ausbaustufen--bundles-marker-empfohlen)
> 6. [Ökosystem & Schwester-Werkzeuge](#ökosystem--schwester-werkzeuge)
> 7. [Garantien](#garantien)
> 8. [Entwicklung & Tests](#entwicklung--tests)
> 9. [Lizenz](#lizenz)

> [!NOTE]
> Maschinenlesbarer Index für KI-Agenten: [`llms.txt`](llms.txt) · Agenten-Skill-Definition: [`SKILL.md`](SKILL.md) · Interaktive Ökosystem-Karte: [open201miles.github.io](https://open201miles.github.io) · Änderungen: [`CHANGELOG.md`](CHANGELOG.md).

---

## Was mile201 ist

**mile201** ist der leichtgewichtige, öffentlich installierbare Laufzeitkern des [`open201miles`](https://github.com/open201miles)-Ökosystems. Statt eines unübersichtlichen Monolithen liefert **mile201** ein klares, prüfbares Python- + SQLite- + FastAPI-Fundament, das direkt mit den modularen Einzelpaketen aus `open201miles` zusammenspielt. Diese eigenständige Fassung bietet eine Laufzeit-API, einen separaten lokalen Control-Listener und optionale statische Dateiauslieferung.

- **100 % öffentlich & eigenständig** — installiert sauber aus öffentlichen Abhängigkeiten (`fastapi`, `uvicorn`, `pydantic`), ohne proprietäre oder private Laufzeitpakete.
- **Schlanke SQLite-WAL-Datenbank (`mile201.db`)** — versioniertes Schema mit fünf klaren Kerntabellen (`tasks`, `sessions`, `messages`, `modules`, `kv_state`).
- **Echte Schreib- und Lese-APIs** — bedient `:8000` (Kern-API + optionales statisches GUI-`dist/`) und `:8081` (lokale Control-API) direkt nach dem Start.
- **Ausfallsichere optionale Adapter** — erkennt installierte `open201miles`-Module (`assistant-core`, `201miles-chat`, `usmc`, `lock-master`, `ticket-master`, `policy-registry`, `201miles-scheduler`, `connectors`) sowie `llm-note` und degradiert sauber, wenn ein Paket nicht installiert ist.
- **Deklarativ komponierbar** — wird gemeinsam mit [`201miles-bundles`](https://github.com/open201miles/201miles-bundles) und [`201miles-adaptive-installer`](https://github.com/open201miles/201miles-adaptive-installer) SHA-256-verifiziert und rückrollbar zusammengesetzt.

---

## Modulare Architektur

```mermaid
flowchart TD
    classDef surface fill:#e0f2fe,stroke:#0284c7,stroke-width:2px,color:#0369a1
    classDef kernel fill:#fef3c7,stroke:#d97706,stroke-width:2px,color:#92400e
    classDef adapter fill:#ecfdf5,stroke:#059669,stroke-width:2px,color:#065f46
    classDef recipe fill:#f3e8ff,stroke:#9333ea,stroke-width:2px,color:#6b21a8

    subgraph Surfaces["1. Bedien- & Desktop-Oberflächen"]
        GUI["Optionales statisches dist/\n(auf :8000)"]:::surface
        TRAY["Lokale API-Clients\n(Control-API auf :8081)"]:::surface
        CLI["mile201 CLI\n(init | status | doctor | serve)"]:::surface
    end

    subgraph Kernel["2. mile201 Runtime-Host (src/mile201)"]
        API["FastAPI Runtime-Host :8000\n(/health, /api/tasks, /api/chat/sessions, /api/gui/*)"]:::kernel
        CTRL["Control-Router :8081\n(/api/status, /api/slots, /api/chat, /api/mode)"]:::kernel
        DB["SQLite-WAL-Speicher (mile201.db)\ntasks | sessions | messages | modules | kv_state"]:::kernel
        ADP["AdapterRegistry (adapters.py)\nAusfallsicheres Probing & Degradation"]:::kernel
        API --> DB
        CTRL --> DB
        API --> ADP
        CTRL --> ADP
    end

    subgraph Modules["3. Optionale öffentliche Module"]
        CHAT["201miles-chat & assistant-core\n(Chat-Laufzeit & Benachrichtigungen)"]:::adapter
        MEM["usmc & policy-registry\n(Kuratiertes Gedächtnis & Regeln)"]:::adapter
        COORD["lock-master & ticket-master\n(Dateisperren & Ticket-Erfassung)"]:::adapter
        SCHED["201miles-scheduler & connectors\n(Zeitpläne & Messaging-Bridges)"]:::adapter
        NOTE["llm-note\n(Notizen & Logbuch)"]:::adapter
    end

    subgraph Composition["4. Deklarative Komposition & Einzelwerkzeuge"]
        INST["201miles-adaptive-installer\n(Auflösen, SHA-256-Prüfung, Aktivierung, Rollback)"]:::recipe
        BUND["201miles-bundles\n(Ring 1, Ring 2 & Ausbaustufe marker)"]:::recipe
        TOOLS["13upto200\n(40+ eigenständige Datei-, Doku- & Dev-Tools)"]:::recipe
        BUND --> INST
        INST --> CLI
    end

    GUI --> API
    TRAY --> CTRL
    CLI --> API
    ADP -.->|"Optionaler Hook"| CHAT
    ADP -.->|"Optionaler Hook"| MEM
    ADP -.->|"Optionaler Hook"| COORD
    ADP -.->|"Optionaler Hook"| SCHED
    ADP -.->|"Optionaler Hook"| NOTE
```

---

## Schnellstart-Installation

`mile201` benötigt **Python 3.10+**. Der Host selbst unterstützt Python 3.10+. Starte ihn mit `mile201 serve --profile marker`, um die Marker-Komposition zu prüfen; ohne `--profile` bleibt der Legacy-Adapterkatalog aktiv. Im Profil `marker` verlangen `201miles-chat` und `ocean-resources` mindestens Python 3.11. Unter Python 3.10 läuft der Host weiterhin, meldet für diese Module `requires_python_3_11` und kennzeichnet das Profil als nicht bereit.

### 1. Den `mile201` Runtime-Host direkt starten

```bash
git clone https://github.com/open201miles/mile201.git
cd mile201
pip install -e .

# 1. Lokale mile201.db (WAL-Modus) anlegen und optionale Adapter prüfen
mile201 init --json

# 2. Laufzeit-Diagnose und Status abfragen
mile201 doctor --json
mile201 status --json

# 3. Runtime-Host (:8000) und lokale Control-API (:8081) starten
mile201 serve --host 127.0.0.1 --port 8000 --control-port 8081
```

Du kannst einen verifizierten statischen Build aus [`201miles-universal-gui`](https://github.com/open201miles/201miles-universal-gui) einbinden und den Browser im selben Workspace anmelden:

```bash
mile201 serve --workspace /pfad/zum/workspace --gui-dist /pfad/zu/201miles-universal-gui/dist
# In einem zweiten lokalen Terminal:
mile201 devices pair --workspace /pfad/zum/workspace
```

Das Quellmanifest deklariert `runtime.host`. Eine Instanz im API-Modus lässt sich mit einer ausdrücklich angegebenen Arbeitsdatenbank starten:

```bash
python -m mile201 serve --db ./workspace/state/mile201.db --control-port 0
```

Öffne `http://127.0.0.1:8000/token-dashboard`, gib dem Browser einen Gerätenamen
und füge den Einmalcode innerhalb von zehn Minuten ein. Zeigt dein Startfenster
bereits einen Code an, verwende diesen. Wähle anschließend **Zur Startseite**.
Wechselst du in einem anderen Tab das Gerät, aktualisiert sich die Ansicht.
**Gerät abmelden** bezieht sich auf das beim Klick angezeigte Gerät. Verwende
an der lokalen Adresse einen aktuellen Browser mit lokalem Speicher und Web
Locks. Die Tabs stimmen Änderungen am gespeicherten Gerät über eine gemeinsame
Sperre ab. Kann der Browser eine neue Gerätekennung nicht speichern, fordert
das Dashboard den Widerruf dieser ungenutzten Kennung an.

Der Host startet auch vor der ersten Anmeldung. Seine
knappe Prüfung unter `/health` benötigt keine Gerätekennung. Dieselbe
Gerätekennung gilt für die geschützten Endpunkte am Haupt- und Control-Port.
`mile201 devices list --workspace /pfad/zum/workspace` zeigt die Geräte an.
Mit `mile201 devices revoke GERÄTE_ID --workspace /pfad/zum/workspace` kannst
du ein einzelnes Gerät widerrufen. Im Dashboard kannst du den aktuellen Browser
abmelden und seine Gerätekennung widerrufen.

Host und Gerätebefehle wählen dieselbe Datenbank. Vorrang hat `--db`, danach folgen `--workspace` und die Umgebungsvariable `MILE201_DB_PATH`. Falls ein bestehender Startbefehl einen Workspace angibt und die Umgebungsvariable auf eine andere Datenbank verweist, gib deren Pfad mit `--db` an, um Deine vorhandenen Daten weiterzuverwenden.

Für den Start über den adaptiven Installer fehlen noch die Bindung an einen exakten öffentlichen Quellcommit und der Laufzeitadapter.

### 2. Modulare Bundles über `201miles-adaptive-installer` zusammensetzen

Für eine reproduzierbare, kryptografisch geprüfte Workspace-Installation (`SHA-256`, Dry-Run als Standard, transaktional rückrollbar):

```bash
git clone https://github.com/open201miles/201miles-adaptive-installer.git
git clone https://github.com/open201miles/201miles-bundles.git
cd 201miles-adaptive-installer && pip install -e .

# Vorschau für Ring 1 (reiner Dry-Run ohne Schreibzugriffe)
python tools/ocean_dev.py --bundles-root ../201miles-bundles --ring 1

# Installation in isolierten Workspace
python tools/ocean_dev.py --bundles-root ../201miles-bundles --ring 1 --apply

# Exakter Rollback in umgekehrter Reihenfolge
python tools/ocean_dev.py --rollback <workspace>/ocean-dev.activation-log.json
```

---

## Lokaler Chat der gemeinsamen GUI

Installiere die Bibliothek `201miles-chat` in der Python-Umgebung der Runtime.
Danach wählt ein angemeldetes Gerät das Modell ohne Neustart:

- `GET /api/chat-provider` nennt die Modelle, die Ollama (`127.0.0.1:11434`) und LM Studio
  (`127.0.0.1:1234`) auf diesem Rechner anbieten, und die aktuelle Auswahl.
- `PUT /api/chat-provider` mit `{"backend": "ollama", "model": "<Name>"}` speichert die Auswahl
  im Workspace. Der Anbieter muss das Modell in diesem Moment anbieten. Chat, Rollen und Agenten
  verwenden es sofort, auch in vorhandenen Gesprächen. Adressen nimmt die Route nicht an.
- `DELETE /api/chat-provider` entfernt die Auswahl.

Die Auswahl gilt für den ganzen Host, nicht für ein einzelnes Gerät. Für einen anderen Port
nennst du das Modell im Startbefehl. Es hat dann Vorrang, und `PUT` und `DELETE` antworten mit `409`:

```bash
mile201 serve --gui-dist /pfad/zum/geprüften/dist --control-port 0 \
  --gui-chat-base-url http://127.0.0.1:1234/v1 --gui-chat-model lokales-modell
```

Das Modell muss an der eingestellten Loopback-Adresse eine OpenAI-kompatible API
anbieten. Die GUI sendet über `POST /api/chat-control/chat` und prüft die
Verfügbarkeit über `GET /api/chat-control/readiness`. Beide Routen verlangen
die Gerätekennung. Die gemeinsame GUI leitet die Kennung des angemeldeten
Browsers über `device-fetch.js` weiter. Erfolgreiche Gesprächsbeiträge werden
pro Gerät und Gesprächs-ID in der Workspace-Datenbank gespeichert. Eine erneute
Geräteanmeldung erzeugt eine eigenständige Gerätekennung. Wählst du ein anderes
Modell, gehen vorhandene Gespräche damit weiter. Die Gesprächsliste lässt
sich unter `GET /api/chat-control/history` abrufen. Mit `chat_id` liefert dieselbe Route
die abgeschlossenen Beiträge eines Gesprächs. Beide Ansichten unterstützen `limit`
(1 bis 50, Standardwert 30) und `offset`. Das Feld `has_more` zeigt weitere Seiten an.

Das zuletzt verwendete Gespräch steht oben. Innerhalb einer Seite stehen die Beiträge
in zeitlicher Reihenfolge. Die Datenbank speichert nur die Reihenfolge, deshalb bleiben
Zeitangaben leer. Beim Lesen wird kein Modell aufgerufen. Gerätekennung, Anbieteradresse
und Modell müssen mit dem gespeicherten Gespräch übereinstimmen. Die Verfügbarkeit
steht in `/api/gui/capabilities`.

Bestehende API-Clients können `mile201 serve --legacy-local-auth` mit einem
gemeinsamen Bearer-Token in `MILE201_AUTH_TOKEN` verwenden. Dieser Modus verlangt
das Token bei Lese- und Schreibzugriffen und startet ausschließlich ohne GUI-Distribution.

## Kalender und Routinen austauschen

Öffne die Pfade auf einem gekoppelten Gerät im angemeldeten Arbeitsbereich.
Schütze die heruntergeladenen Dateien wie den Kalender selbst. Der Austausch erfolgt
manuell und ohne Hintergrundabgleich.

Beim PDF-Export meldet der Kalender Zeichen, die seine Schrift nicht darstellen kann.
Öffne in diesem Fall den HTML-Bericht und drucke ihn im Browser als PDF.
Der Download bleibt eine Datei. Wenn die Kalenderbibliothek Hinweise liefert,
enthält der Antwortkopf `X-Mile201-Report-Warnings` eine JSON-Liste mit diesen Texten.
Ältere Bibliotheken liefern weiterhin die Datei ohne diesen Antwortkopf.

- Speichere für UpToday `/api/calendar/export?format=ics&view=month&date=2027-03-01`
  mit dem gewünschten Datum als ICS-Datei und nutze den Kalenderimport. Termine behalten
  ihre lokale Uhrzeit. Eine fällige Routine ist ein ganztägiger Eintrag mit fester Kennung
  je Routine und lokalem Fälligkeitstag. Beim erneuten Import werden gleiche Kennungen
  aktualisiert. Prüfe frühere Importe mit zufälligen Kennungen vorab, da diese sich
  nachträglich nicht zuordnen lassen.
- Speichere für Routinika Desktop `/api/routines/export` als `routinika-bundle-v1.json`.
  Sichere das Ziel vor dem Import. Ein erneuter Import ersetzt passende Bibliothekseinträge
  **und ihre Schritte**. Lokale Änderungen werden dabei überschrieben. Die Datei enthält
  Namen, Beschreibungen, Wiederholungsintervalle und Aktivstatus. Agentenzuweisungen,
  Verlauf, nächste Fälligkeit, Schritte, Einstellungen und Anhänge entfallen. Quartale und
  Halbjahre entsprechen drei bzw. sechs Monaten. Nicht darstellbare feste Tage oder
  Faktoren außerhalb des Desktop-Bereichs 1–365 führen zu HTTP 422.

Nutze für beide Wege einen Stand von assistant-core mit `Life.prepare_exchange`.
Ältere Bibliotheken behalten das bisherige Kalenderverhalten, der Bundle-Export meldet 503.
Bei einer bestehenden Routinen-Datenbank halte den Host an, sichere `state/termine-routinen.db`
und führe im Arbeitsbereich mit der Python-Umgebung des Hosts folgenden Schritt aus.
Starte danach den Host neu. Die wiederholbare Transaktion ergänzt fehlende anonyme
Routine-Kennungen. Exporte führen sie nie selbst aus. Fehlt die Vorbereitung, melden sie HTTP 409.

```python
from assistant_core import Life
print(Life("state/termine-routinen.db").prepare_exchange())
```

## Notizen und Zeitpläne

Zwei Seiten der gemeinsamen GUI verwenden optionale Bibliotheken. Installiere die
geprüften Versionen in der Python-Umgebung der Runtime:

```bash
pip install "git+https://github.com/13upto200/llm-note@641654d378c58c8c492b1da982f4de1901f5159e"
pip install "git+https://github.com/open201miles/201miles-scheduler@db640590c29d1d702e6235e7febbff6988b1c106"
```

**Notizen** (`/notizen`, `llm-note` 1.0.5): Ein angemeldeter Browser kann Notizen und
Logbucheinträge schreiben, durchsuchen, archivieren und wiederherstellen. Jedes Gerät
hat eine eigene SQLite-Datei in `mile201.db.notes/` neben der Workspace-Datenbank.
Eine erneute Anmeldung des Browsers legt ein neues Gerät mit leerer Liste an. Die
Notizen des bisherigen Geräts bleiben auf der Festplatte und werden nicht angezeigt.

**Regeln** (`/governance/regeln`, `policy-registry`): Zeigt die auf diesem Rechner eingetragenen Regeln und
Entscheidungen, nur lesend. Der Host liest `~/.policy-registry/registry.json` oder die Datei aus
`POLICY_REGISTRY_PATH`. Fehlt sie, gilt die Seite als nicht angebunden, denn eine fehlende Datei ist keine leere
Liste. Jedes angemeldete Gerät sieht die Titel, auch die der als `private` markierten Einträge. Pfade, Zitate,
Zusammenfassungen und Besitzer bleiben auf dem Rechner. Der Host prüft die Quelldateien der Regeln nicht und setzt
sie nicht durch.

**Sperren** (`/governance/sperren`, `lock-master`): Zeigt die aktiven `LOCK*.txt`-Dateien in den Ordnern, die du
nennst, nur lesend. Die Ordner stehen in `~/.lock-master/lock_roots.json` oder in der Datei aus `MILE201_LOCK_ROOTS`,
zum Beispiel `{"roots": [{"path": "~/projekte"}]}`. Fehlt die Datei oder gibt es keinen der Ordner, ist der Zustand
unbekannt und nicht null. Fehlen nur einige Ordner, meldet die Antwort `partial`. Ordner wie `node_modules` oder
Bauergebnisse gehören in `skip_dirs`, siehe die Beispieldatei von `lock-master`. Jedes angemeldete Gerät sieht Name,
Bereich und Art einer Sperre. Pfad, Besitzer und Zweck bleiben auf dem Rechner. Ein Suchlauf gilt 30 Sekunden. Wird
keine Sperre angezeigt, ist das keine Erlaubnis zum Schreiben.

**Zeitpläne** (`/routinen`, `201miles-scheduler` 0.3.7): Ein angemeldeter Browser kann
einmalige, tägliche, Intervall- und Cron-Einträge anlegen, bearbeiten und löschen. Sie
liegen in `mile201.scheduler.db`. Bei `agent` legt der Host zum Termin eine Aufgabe mit
Datum für einen Agenten desselben Geräts an. Die Liste offener Aufgaben erhält das Modell
nur mit `include_tasks` am Zeitplan und `allow_task_context` am Agenten. Der Host prüft
beide Freigaben beim Start und übergibt die Liste direkt an das Modell. Die gemeinsame Aufgabe enthält sie nicht.
Einträge mit `noop` werden nur gespeichert. `GET /api/scheduler/status` zeigt den aktuellen Stand.

Fehlt eine Bibliothek oder ist eine andere Version installiert, startet der Host
trotzdem. `/api/gui/capabilities` führt die Seite dann mit Grund als nicht verfügbar auf.

**Übernommene Datensätze** (optional): Hast du Daten aus mile200 übernommen, kann der Host einem gekoppelten
Gerät zeigen, wie viele Kontakte, Abos und Steuerbelege die Kopie enthält. Lege die SQLite-Kopie unter
`<workspace>/state/persoenliches.db` ab und starte den Host mit `MILE201_COUNTS_DEVICE_ID` und der ID dieses
Geräts (`GET /api/device-auth/me`). `GET /api/personal/counts` liefert dann drei Anzahlen und keine Inhalte.
Andere Geräte erhalten `404`. Die Kopie muss ruhen: Bei Journal, WAL-Datei oder Sperre lautet die Antwort `503`.

**Kontakte und Abos** brauchen eine eigene Freigabe. Setze `MILE201_PERSONAL_DEVICE_ID` auf
die ID eines gekoppelten Geräts und starte den Host neu. Die Freigabe für Anzahlen allein erlaubt
keinen Zugriff auf die Einträge. Entferne die Einstellung und starte den Host neu, um den Zugriff
zu entziehen. Nur das ausgewählte Gerät sieht die beiden GET-Routen in `/api/gui/capabilities`.
Sie lesen dieselbe ruhende Kopie und lassen sie unverändert.

- `/api/personal/contacts` liefert `id`, `name`, `organization`, `email` und `phone` (Mobilnummer zuerst).
  Wie die ursprüngliche Kontaktliste zeigt die Ansicht nur Kontakte mit `is_active = 1`.
  Daher kann die Anzahl kleiner sein als die Zahl aller kopierten Kontakte.
- `/api/personal/subscriptions` liefert `id`, `name`, `provider`, `amount` (erfasster Monatsbetrag),
  `currency` (in dieser Quelle null), `interval` (Zahlungsintervall) und `status`.
  Alle Einträge bleiben sichtbar. Deaktivierte Einträge haben den Status `inactive`.
  Bei aktiven Zeilen gibt das Bestätigungsfeld `confirmed` oder `unconfirmed` vor.
  Unbekannter Status und fehlende Werte ergeben null. Ein unbestätigter Eintrag kann ein
  Einzelkauf sein. Der Host leitet daraus keine Verträge oder Summen ab.

Beide Routen akzeptieren `limit` (1–100, Vorgabe 50) und `offset` (0–9999999999, Vorgabe 0).
Die Antwort enthält `items` nach aufsteigender ganzzahliger ID, `total`, `limit`, `offset` und
`next_offset` (null auf der letzten Seite). Leere Seiten liefern 200, ungültige Parameter 400,
fehlende oder widerrufene Anmeldung 401, andere Geräte oder fehlende Freigabe 404 und eine
fehlende oder ungeeignete Kopie 503. Verwirf Einträge bei Sitzungswechsel oder Fehlern.
Steuerinhalte und Belegzuordnung bleiben außerhalb dieser Freigabe.

### Konten, Kredite und Steuerjahre

Beide Ansichten verwenden die geschlossene Kopie `state/persoenliches.db`. Die Freigaben
für Zähler, Kontakte und Abos gelten hier jeweils nur für ihre bisherigen Funktionen.
Richte jede weitere Ansicht für genau ein gekoppeltes Gerät ein und starte den Host neu.
Entferne für den Widerruf die jeweilige Freigabe und starte ihn erneut. Ein abgemeldetes
Gerät erhält keinen Zugriff. Weder der Browser noch ein URL-Parameter wählt das Profil.

* **Konten und Kredite**. Prüfe vorab, dass alle Konten und Kredite in der Kopie für dieses
  Gerät freigegeben sind und zu einem einzigen Bestand gehören. Diese Tabellen haben
  keine Profilspalte. Bei ungeklärter Zuordnung bleibt die Ansicht gesperrt. Setze
  `MILE201_FINANCE_DEVICE_ID` und `MILE201_FINANCE_SNAPSHOT_SHA256` auf die Geräte-ID
  und die 64 kleinen Hexzeichen der SHA-256-Prüfsumme der geprüften Gesamtdatei. Prüfe
  die Zuordnung nach jedem Austausch erneut. Der Host prüft das Abbild in derselben
  Lesetransaktion wie die Abfrage. Dafür sind SQLite mit `Connection.serialize()`
  (Python ab 3.11) und eine Kopie bis 64 MiB nötig. `GET /api/personal/finance`
  liefert Kontostand mit optionalem Stichtag sowie Monatsrate mit Aktivstatus.
  Die Währung ist unbekannt. Namen, Kontonummern, Referenzen und Notizen bleiben lokal.
* **Steuerjahre**. Setze `MILE201_TAX_DEVICE_ID` und `MILE201_TAX_PROFILE` auf die
  Geräte-ID und den exakt passenden Wert der Spalte `username`. Die Großschreibung zählt.
  `GET /api/personal/tax` liefert nur die Anzahl der Belege und Posten je Steuerjahr
  für dieses Profil. Daraus folgt keine Aussage zur steuerlichen Abziehbarkeit.
  Der separat freigegebene bisherige Gesamtzähler bleibt profilübergreifend.

Beide Wege akzeptieren nur `limit` (1–100, Standard 50) und `offset` (ab 0).
Die Antwort enthält `items`, `total`, `limit`, `offset`, `next_offset` und je zwei
Angaben zu vorhandenen Tabellen (`accounts` und `credits` bzw. `documents` und `entries`).
Fehlende Werte sind `null`. Fehlen beide Quelltabellen, ist das Format ungeeignet,
weicht das Finanzabbild ab oder ist die Kopie in Benutzung, kann der Host mit HTTP 503
antworten. Keine Datenbank wird angelegt, migriert oder im Browser benannt.

**Kennzahlen im Life-Bereich.** Für dasselbe Finanzgerät und dieselbe Prüfsumme
liefert `GET /api/life/finance` ohne Parameter die Anzahl der Konten mit erfasstem
Saldo und die Kreditanzahl nach Aktivstatus. Gezählt wird über die gesamte Kopie.
Währung, Budgetziel und Gesamtsaldo werden nicht abgeleitet. Die Abozahlen aus
`abo_subscriptions` benötigen zusätzlich die Freigabe desselben Geräts über
`MILE201_PERSONAL_DEVICE_ID`.

Weitere Zähler sind standardmäßig aus. Prüfe zuerst, wem die Daten in derselben
ruhenden Kopie gehören. Gib erst danach die gewünschten Bereiche einzeln in
`MILE201_FINANCE_EXTRA_COUNTS` an. Trenne sie durch Kommas ohne Leerzeichen.
`mail` zählt lokale Einträge aus `financial_emails` und die darin als ignoriert
markierten Nachrichten. Es gibt keinen Zugriff auf ein Postfach. `household` zählt
Einnahmen- und Ausgabenbuchungen aus `household_finances`. `wishlist` zählt
behaltene Wünsche in `wish_items` sowie fällige Prüfungen zum lokalen Tagesdatum.
Unbekannte oder doppelte Namen sperren die Zusatzbereiche. Entferne die Variable
und starte den Host neu, um sie zu widerrufen. Jeder Bereich meldet getrennt
`measured`, `missing`, `not_granted` oder `unavailable`. Nur gemessene Anzahlen können null sein.

Spaltenvertrag aus den öffentlichen Tabellendefinitionen für
`bank_accounts`, `credit_contracts`, `steuer_dokumente` und `steuer_posten`.
BACH `506beef1aa39e3dc47d9f2d8c08ab42c10fe9d88`, `system/data/schema/schema.sql`.

Ermittle die Prüfsumme der ruhenden Datei lokal mit `shasum -a 256` oder
`Get-FileHash -Algorithm SHA256` und verwende den Hexwert in Kleinbuchstaben.
Der Host vergleicht `SHA-256` über `Connection.serialize()` aus der laufenden
Lesetransaktion. Journal-, WAL- und SHM-Dateien sowie ein Austausch während
der Abfrage sperren die Ausgabe. Fehlt diese SQLite-Funktion, meldet der Host
dem freigegebenen Gerät `finance_snapshot_check_unavailable`. Die Ansicht der
Steuerjahre bleibt unabhängig verwendbar.

## Persönliche Aufgaben, Agenda und Gesundheitsübersicht

`GET /api/tasks?assigned_to=user` filtert vor dem Blättern nach der Textzuordnung `user`.
Der Host meldet den Filter über `assigned_to_filters: ["user"]`. Speichere die Zuständigkeit
mit `assignee: "user"` und `assignee_kind: "text"`, damit ein gleichnamiger Agent
keine Aufgabe übernimmt. Alle gekoppelten Geräte teilen sich die Aufgaben des Arbeitsbereichs.

Agenda und Gesundheitsübersicht sind standardmäßig aus. Sie brauchen eine Geräteanmeldung
und die passenden Lesefunktionen in `assistant-core`. Jede Ansicht ist genau einem Gerät
zugeordnet. Die Einrichtung löst weder einen Import noch eine Suche oder Übertragung aus.

1. Wähle eine ruhende Kopie, deren Inhalt für dieses Gerät bestimmt ist. Verwende einen
   privaten lokalen Arbeitsbereich außerhalb der Synchronisation. Prüfe den Speicherort selbst,
   da sich umbenannte Netzlaufwerke am Pfad allein nicht zuverlässig erkennen lassen.
   Die Kopie muss unverändert bleiben. Andere Programme dürfen sie während der Nutzung
   nicht ersetzen.
2. Lege die Kopie unter dem angegebenen Namen ab. Setze die beiden Variablen in der Umgebung
   des Hosts. Verwende die Geräte-ID der Kopplung, **niemals** das Zugriffstoken, sowie
   den SHA-256-Wert der Datei. Starte den Host neu. Eine geänderte Kopie braucht eine neue Prüfsumme.
3. Um den Zugriff zurückzunehmen, entferne beide Einstellungen und starte den Host neu.
   Kontrolliere nach einer Änderung die Antwort von `/api/gui/capabilities` auf dem gekoppelten Gerät.

| Lokale Datei | Benötigte Einstellungen | Ansicht |
|---|---|---|
| `state/agenda-snapshot.json` bis 2 MiB | `MILE201_AGENDA_DEVICE_ID` und `MILE201_AGENDA_SNAPSHOT_SHA256` | `GET /api/agenda` und `GET /api/agenda/export` |
| `state/health-snapshot.db` bis 64 MiB | `MILE201_HEALTH_DEVICE_ID` und `MILE201_HEALTH_SNAPSHOT_SHA256` | `GET /api/life/overview` |

Die Agenda liest ein ausgewähltes Dokument im Format `agent-agenda.v1` oder ein kompatibles
JSON-Objekt mit der Liste `items`. Filtere mit `horizon=all|short|mid|long`. Für die Ausgabe
gibt es `format=pdf|html|md|txt` und wahlweise `language=de|en`. HTML erhält alle Schriftzeichen,
wenn die eingebaute PDF-Schrift sie nicht darstellen kann. Planverweise und Eigentümer bleiben
ausgeblendet. Es werden keine persönlichen Aufgaben als Ersatz geladen.
Die Gesundheitsübersicht nach U4A nennt nur Zählwerte, Energieangabe und letztes Datum.
Fehlende Messwerte bleiben leer. Eine fehlende Datei meldet `empty_configured`. Der Host
greift auf keine laufende Gesundheitsdatenbank zu.

## Lokale Aufgaben reservieren

Der Host bietet Reservierungen nur für gekoppelte Geräte an `127.0.0.1` an. Prüfe vor dem Anzeigen der Aktionen in `GET /api/gui/capabilities` alle drei Schreibwege mit dem Protokoll `mile201.task-lease.v1`. Ein unabhängiger Host auf einem anderen Rechner hat einen eigenen Datenbestand.

1. Lies die Aufgabe aus `GET /api/tasks/{id}`. Das Feld `lease` liefert den Zustand und die Generation `fence`. Bei einem aktiven Anspruch siehst du ein Gerätekürzel, `mine`, Start, Ablauf und Serverzeit in Unix-Sekunden. Auch am selben Gerät braucht die bearbeitende Sitzung den eigenen Nachweis.
2. Sende `POST /api/tasks/{id}/lease` mit der aktuellen `expected_version`, `expected_fence` und auf Wunsch `ttl_seconds` von 60 bis 86400. Die Voreinstellung beträgt 1800 Sekunden. Abgeschlossene, abgebrochene und von Agenten bearbeitete Aufgaben sind gesperrt. Bewahre die zurückgegebene `lease_id` mit `fence` nur in der übernehmenden Sitzung auf.
3. Sende beide Werte an `POST /api/tasks/{id}/lease/renew` oder `POST /api/tasks/{id}/lease/release`. Für eine reservierte Aufgabe gehört dasselbe Wertepaar in das Feld `lease` der Änderung per PATCH oder PUT. Die Versionsprüfung gilt weiter. Abschluss, Abbruch oder Übergabe an einen Agenten gibt die Reservierung frei.
4. Eine Verlängerung gilt erst nach Bestätigung. Nach Fristende oder HTTP 409 die Aufgabe neu lesen. Die neue Übernahme ist eine eigene Entscheidung. Bei unsicherem Ausgang eines Schreibversuchs zuerst den aktuellen Zustand prüfen.

Für Ticket-Master kann die Kennung ein externes Ticket wie `T-20260101-123` sein. Dann enthält der erste Aufruf allein die gewünschte Laufzeit. Der Host legt keine Aufgabe an und braucht keinen Titel. `GET /api/tasks?limit=1&ticket_lease_after=` liefert unter `ticket_leases` bis zu 25 aktive Reservierungen. Für die nächste Seite dient `next_after` als Wert von `ticket_lease_after`. Lesen gibt keine `lease_id` aus.

Schema 14 hält die letzte Generation in `task_leases` auch nach Ablauf und Freigabe fest. Sichere den geschlossenen Arbeitsbereich vor dem Upgrade. Ein älterer Host braucht für einen Rückweg den passenden vorherigen Datenstand.

## Rollen, Rollenchat und Agentenprofile

Der Reiter **Rollen** (`/agenten/blueprints?tab=roles`) zeigt die Rollen, die installierte
öffentliche Module in ihrem Manifest angeben. Der Host liest sie mit Git aus genau den
Commits, die im Installationsnachweis stehen. Geänderte Dateien in einem Modulordner
wirken sich deshalb nicht aus. In einem Workspace ohne Installationsnachweis gibst du den
Commit eines Moduls in `<workspace>/modules/` an:

```bash
mile201 serve --workspace /pfad/zum/workspace --role-module task-master=COMMIT
```

Ein Paket ohne Modulordner und ohne Git kann die Rollen in einer Datei mitliefern. `export-roles`
prüft die Module wie oben, schreibt die Datei und gibt ihre SHA-256-Prüfsumme aus. Weicht die
Datei von der Prüfsumme ab, startet der Host nicht:

```bash
mile201 export-roles --workspace /pfad/zum/workspace --output rollen.json
mile201 serve --role-library rollen.json --role-library-sha256 SHA256
```

Die Bibliothek zeigt auch Rollen eines Skills, wenn der Installer den Skill
im Arbeitsbereich aktiviert und seine Herkunft bestätigt hat. Ein Eintrag
im Katalog allein genügt dafür nicht. Liefern ein Modul und ein Skill etwa
beide die Rolle PingPong, wählst du die gewünschte Quelle. Jede Vorlage behält
ihre Komponentenkennung, Version, Modi, Anbieter und Rollenanweisung. Ein
Anbietername erteilt keine Rechte. Die Anwendung führt kein Startskript aus
der Rollenbeschreibung aus.

**Eine Rolle für einen Auftrag auswählen**

Wähle die Quellen des Agenten und gib einen Beispielauftrag ein. Die Vorschau
über `POST /api/agent-studio/route-preview` vergleicht nur die gewählten,
geprüften Rollen. Sie zeigt die Quelle und reserviert keinen Lauf. Du kannst
die vorgeschlagene Rolle auch im Chat verwenden, ohne einen Agenten anzulegen.

- `$PingPong prüfen` wählt den installierten Skill. Eine gleichnamige Modulrolle
  kann ihn bei fehlender Installation nicht ersetzen.
- `@PingPong prüfen` fragt bei mehreren passenden Rollen nach. Bei diesen
  Kurzformen ist die Großschreibung egal. Mit `@task-master:pingpong` oder
  `@skill:pingpong:pingpong` gibst du die genaue, angezeigte Kennung an.
- `$PingPong prüfen und @task-master:taskwriter ein Ticket schreiben` zeigt
  zwei Teilaufträge, sofern beide Quellen gewählt sind. Prüfe sie einzeln.
  Mehrdeutige oder aufgeteilte Aufträge starten keinen Modellaufruf.

Der Anzeigename und der Schreibstil haben keinen Einfluss auf die Fachwahl.
Eine Rollenanweisung gewährt keine Werkzeugrechte. Bei erfolgreicher Besetzung
nennt der Laufbeleg Quelle, Revision, Modell und Modelldienst.

Mit einer Modul- oder Skillrolle übernimmst du auch ihre geprüfte Herkunft. Das gilt ebenso
für Kopien. Vor dem Modellaufruf oder einem neuen Terminauftrag prüft der Host
die Version und die ursprüngliche Rollenanweisung. Fehlt die Quelle, hat sie
sich geändert oder lässt sie sich gerade nicht prüfen, pausiert die Rolle.
Vorlage und Gesprächsverlauf bleiben lesbar. Stelle dieselbe geprüfte Version
wieder her oder wähle nach der Prüfung eine neue Vorlage. Im Paket ohne Git
liefert der geprüfte Export die Rollen. Selbst geschriebene Rollen bleiben
unabhängig.

**Als Entwurf verwenden** öffnet eine Rolle im Editor. Du kannst auch ohne Modul eine eigene
Rolle schreiben. Beim Speichern entsteht eine private,
versionierte Vorlage für das angemeldete Gerät. Frühere Versionen lassen sich vergleichen
und als neue Version wiederherstellen. Änderungen brauchen die aktuelle Versionsnummer,
sonst antwortet der Host mit `409`. Löschen gibt den Namen frei, die Versionen bleiben lesbar.

**Rollenchat:** Jede gespeicherte Vorlage hat eine `chat_slot_id`. Anfragen an `/api/chat-control/*` mit der Chat-ID
`slot:<chat_slot_id>:<32 Hex-Ziffern>` verwenden den Prompt genau dieser gespeicherten
Version. `GET /api/chat-control/history?slot_id=<chat_slot_id>` listet ihre Gespräche auf.
Der Host antwortet immer mit seinem eigenen Chatmodell, egal mit welchem Modell die Rolle gespeichert
wurde. Andere Anbieter und Ersatzmodelle lehnt er mit Grund ab. Der Editor nennt den Anbieter `ollama`. Stellt LM Studio ein Modell bereit, das im Startbefehl steht, ergänze
`--gui-chat-backend lmstudio` (oder `MILE201_GUI_CHAT_BACKEND`).

**Agentenprofile:** `Als Agent einrichten` hält fest, welche gespeicherte Version ein Agent
verwendet. Erlaubt sind nur das Modell des lokalen GUI-Chats und der Modus `safe`. Wählst du später ein
anderes Chatmodell, verwendet der Agent dieses. Eine geänderte Rolle lässt den Agenten auf seiner alten Version, bis du ihn
aktualisierst. Wird die Rolle gelöscht, verschwindet auch der Agent.

Pausiere vor dem Wechsel der Rollenversion die aktiven Zeitpläne des Agenten unter **Routinen**.
Ist noch ein Zeitplan aktiv, meldet `/materialize` den Fehler `409 agent_schedule_active`.
Die bisherige Version bleibt eingerichtet. Wird gerade ein Termin gespeichert, warte den Vorgang
ab und versuche es erneut. Abgeschlossene Einzeltermine musst du nicht pausieren. Kann der Host
eine vorhandene Zeitplandatenbank nicht prüfen, meldet er `503 agent_schedule_check_unavailable`.
Stelle vor dem nächsten Versuch den Zugriff auf den passenden Scheduler und seine Datenbank wieder her.
Nach dem Wechsel kannst du am Gerät, das den Agenten eingerichtet hat, die gewünschten Zeitpläne
wieder einschalten. Eine Änderung von `auto_work` allein überträgt keinen Zeitplan.

Ab Schema 10 ist jede Terminaufgabe an die Rollenversion bei ihrer Erstellung gebunden. Ältere
Aufgaben bleiben zur manuellen Prüfung erhalten. Eine andere Version übernimmt sie nicht automatisch.
Beim Update bleiben nur verifizierte frühere Termine von Agenten mit Rollenversion 1 für den
automatischen Start freigegeben. Ältere Datenbanken belegen nicht, welche früheren Rollenversionen
einen Zeitplan verwendet haben. Prüfe deshalb bestehende aktive Zeitpläne, wenn du schon vor dem
Update die Rolle gewechselt hast. Sichere vor dem Update beide Datenbanken.

**Agentenläufe:** Ein Agent bearbeitet mit dem lokalen Chatmodell eine Aufgabe nach der anderen,
ohne Werkzeuge. `Lokal starten` (`POST /api/agent-studio/blueprints/{id}/start`) nimmt die älteste
offene Aufgabe der höchsten Priorität, die fest an die Agenten-ID (`system-blueprint-<id>`) gebunden ist.
Ab Schema 11 sendest du für einen Agenten die ID und `assignee_kind` mit dem Wert `agent`. Für Menschen,
Teams oder eigene Bezeichnungen nimmst du `text`. Freitext bleibt auch bei späterer Namensgleichheit
Freitext. Bei älteren Anwendungen und unerledigten Altaufgaben ordnet der Host einen Namen oder Titel
einmalig über alle Geräte hinweg zu. Großschreibung und äußere Leerzeichen spielen dabei keine Rolle.
Bei Mehrdeutigkeit bleibt die Aufgabe als `ambiguous` stehen, bis jemand die ID auswählt. Ändert sich
die gespeicherte Zuweisung bei der Umstellung, steigt die Aufgabenversion. Eine Umbenennung verschiebt
keine Aufträge.

Ab Schema 12 kannst du den Agenten auf seinem gekoppelten Gerät über
`POST /api/agents/{id}/display-name` umbenennen. Übermittle `configuration_version` aus der
aktuellen Agentenliste und `display_name` mit 1 bis 160 druckbaren Zeichen. Der eigene Name
ersetzt bei neuen Zuweisungen beide bisherigen Bezeichnungen. Mit dem JSON-Wert `null` gilt wieder
der Titel der aktiven Rolle. ID, Rollenversion, Zeitpläne, Modell und Berechtigungen bleiben erhalten.
Eine neue Rollenbindung verlangt weiterhin eine neue Freigabe für Gedächtnis und Aufgabenkontext.

Das eigene Gerät sieht unter `GET /api/system/core-agents` das gewählte Modell für die nächste Anfrage
(`next_execution`) und das tatsächlich angefragte Modell (`active_execution`) getrennt. Der gemeinsame
Laufplatz (`run_slot`) kann nach dem Anhalten schon frei sein, während der Host noch auf eine zu
verwerfende Antwort wartet (`pending_replies`). Der Modellserver kann weiterrechnen. Eine verspätete
Antwort schließt den angehaltenen Lauf nicht ab.
Das Modell antwortet einmal mit dem gespeicherten Rollenprompt. Die Aufgabe steht danach auf `review`.
Enthielt die Eingabe Merksätze oder die zusätzliche Aufgabenliste, bleibt die Antwort im Laufbeleg des
Eigentümergeräts. Sonst ergänzt der Host die Aufgabe um die Antwort mit Agentenname und Zeit.
Ein Mensch nimmt sie ab, der Agent setzt nie `done`. Nicht zugewiesene und
anderen zugewiesene Aufgaben rührt er nie an.

Die automatische Bearbeitung ist standardmäßig aus. Das gekoppelte Gerät schaltet sie je Agent mit
`execution.auto_work: true` im bestehenden `/materialize`-Aufruf ein. Lässt du das Feld beim erneuten
Speichern derselben Rollenversion weg, bleibt die Einstellung erhalten. Wechselst du zu einer
anderen Rollenversion, ist die automatische Bearbeitung aus, bis du sie für diese Version
ausdrücklich mit `true` einschaltest.

Der Worker prüft alle zehn Sekunden auf zugewiesene offene Aufgaben. Die Reihenfolge ist kritisch,
hoch, normal und niedrig, innerhalb jeder Priorität zuerst die älteste Aufgabe. Bei gleichen Namen
im Arbeitsbereich ist eine eindeutige Zuweisung nötig, etwa über die Agenten-ID.
Mit `execution.auto_work: false` übernimmt der Worker keine weiteren
Aufgaben. Den laufenden Durchgang kannst du über die vorhandene Stoppfunktion beenden.
Geplante Aufgaben bleiben bei ihren Routinen. Offene Aufgaben mit Laufbeleg kannst du jederzeit manuell starten.
Von jedem gekoppelten Gerät aus kannst du gemeinsame Aufgaben einem eingeschalteten Agenten zuweisen und unterbrochene, weiterhin offene Aufgaben von Hand neu starten.

**Wenn Chat und Agent dasselbe lokale Modell brauchen**

Der Host lässt jeweils einen Modellaufruf zu. Ein laufender Aufruf endet zuerst.
Wenn ein Agent wartet, haben mit dem mitgelieferten Chat-Modul noch höchstens
drei Aufrufe aus dem Chat Vorrang. Ältere Module behalten die Eingangsreihenfolge.
Das Kürzen eines langen Gesprächs und die Antwort sind getrennte Aufrufe.
Vor jedem Aufruf prüft der Host den Zugriff und die Modellauswahl. Setzt du die
Auswahl zurück, verfallen wartende Anfragen auch bei erneuter Wahl desselben Modells.
Das Speichern der Antwort hält nur die nächste Nachricht im selben Gespräch auf.

Während der Wartezeit behält die Aufgabe ihre Laufkennung, ihren Bearbeitungsstand und ihr
Zeitbudget von insgesamt fünf Minuten. Zum laufenden Zustand kann `model_phase` hinzukommen.
`waiting` bezeichnet die Wartezeit und `resumed` den Zugriff nach erneuter Prüfung.
Der Host prüft Auftrag, Version, Zuordnung, Reservierung, Rolle und Gerätefreigaben.
Bei automatisch gestarteten Aufgaben prüft er zusätzlich den zugehörigen Zeitplan oder die
Freigabe für automatische Arbeit. Wenn sich der Auftrag geändert hat oder die Wartezeit
abläuft, zeigt der Laufbeleg den Grund. Prüfe den Auftrag, bevor du ihn wieder startest.
Nach einer Übergabe darf der bisherige Agent seinen Lauf abschließen.
Die Aufgabe des neuen Empfängers bleibt auch beim Anhalten oder Neustart unverändert.

**Automatische Wiederholung:** Hat das Modell nicht oder nicht rechtzeitig geantwortet oder wurde der Host während des
Laufs beendet, versucht der Host dieselbe Aufgabe nach 1, 5 und 30 Minuten, 2 Stunden und 6 Stunden erneut. Das gilt
für Agenten mit automatischer Bearbeitung und für den letzten Termin eines eingeschalteten Zeitplans.
Dazwischen bleibt die Aufgabe mit unverändertem Text `open`, und `metadata.agent_run` enthält `attempt` und
`next_attempt_at`. Bleibt auch der sechste Versuch ohne Antwort, wird die Aufgabe `blocked`. Eine zu lange Aufgabe,
ein Werkzeugwunsch, ein anderer Fehler oder ein von Hand angehaltener Lauf wird nie von selbst wiederholt.
Den letzten Lauf einer Aufgabe kannst du auch in der Pause anhalten: Das beendet die geplanten Versuche, und die Aufgabe
bleibt für einen Start von Hand `open`. Hat der letzte Lauf vor mehr als 24 Stunden begonnen, etwa weil der Host aus war,
wiederholt der Host ihn nicht. Die Aufgabe wird mit `agent_run_retry_expired` `blocked`. Öffne sie wieder und starte den
Agenten, um weiterzumachen.

**Agenten und Läufe des Hosts:** `GET /api/agent-studio/runs?limit=20` (1–50) zeigt jedem gekoppelten Gerät alle Agenten
und Läufe dieses Hosts, den neuesten Lauf zuerst, mit Aufgabe, Zustand, `reason_code`, Zeiten, Versuch und frühestem
nächsten Versuch. `own` kennzeichnet die Agenten, die dieses Gerät eingerichtet hat. Nur dieses Gerät kann sie starten,
anhalten und ändern und ihre Laufbelege lesen. Die Antwort enthält nie Ergebnisse, Merksätze oder Rollentexte. Solange
`has_more` `true` ist, geht es mit `before=<run>` und dem zuletzt erhaltenen Lauf weiter. Neue Läufe verschieben oder
wiederholen dann keine Seite. Auch `offset` überspringt Läufe, zählt aber ab dem jeweils neuesten Lauf. Jede Aufgabe in
`/api/tasks` sagt mit `has_agent_run`, ob ein Agent daran gearbeitet hat. `task_id=<id>` zeigt nur die Läufe einer
Aufgabe. In der Agentenliste fehlen gelöschte Agenten und Agenten von Geräten mit widerrufener Kopplung, ihre Läufe
bleiben aber sichtbar. Die `agent_id` eines Laufs kann dort also fehlen. Nimm den Namen deshalb aus `agent_name` des
Laufs. Wird die Kopplung eines Geräts während eines Laufs widerrufen, kann diesen niemand mehr anhalten. Er endet nach
höchstens fünf Minuten von selbst.

**Agentenberechtigungen** verwaltest du mit dem gekoppelten Gerät, das den Agenten eingerichtet hat.
Bei `/materialize` stehen `memory_mode` und `allow_task_context` neben `execution`. Bei der Anlage
und beim Wechsel der Rollenversion gelten ohne ausdrückliche Freigabe `none` und `false`.
Vorlagen, Aufgaben und das Modell vergeben keine Rechte.

Beim Update auf Schema 9 prüft der Host, welches Schema dein Arbeitsbereich bisher verwendet hat.
Bei Schema 7 oder 8 behalten bestehende Agenten den Zugriff auf eigene Merksätze (`private`).
Nur bei diesen Agenten bleibt auch die Aufgabenliste freigegeben, wenn der Host einen aktiven
Zeitplan mit dieser Anforderung bestätigt. Bei Schema 5, Schema 6 oder unklarer Herkunft sind beide
Rechte zunächst ausgeschaltet. Deine Merksätze bleiben gespeichert. Du kannst sie wieder freigeben.

Wird die Zeitplanprüfung unterbrochen, starte mile201 erneut. Der Host setzt die ausstehende Prüfung
fort und speichert alle Entscheidungen gemeinsam. Spätere Neustarts erhalten deine Auswahl.
Ein leerer Wert allein erteilt keine Freigabe. Bei widersprüchlichen Migrationsnamen oder unvollständigen
Berechtigungsspalten öffnet der Host die Datenbank nicht. Prüfe die Version und stelle bei Bedarf
eine passende Sicherung wieder her. Eine neuere Datenbank erfordert einen neueren Host.

- `none` gibt keine Merksätze frei, `private` nur die eigenen und `shared` die gemeinsamen der Agenten
  dieses Geräts im selben Arbeitsbereich. `both` übergibt beide Quellen getrennt. Nur du schreibst Merksätze.
- `GET /api/system/core-agents` nennt `memory_modes`, `memory_unavailable_reason`, die aktuellen Rechte
  und `configuration_version`. Ändere eine oder beide Freigaben mit dieser Version über
  `POST /api/agents/system-blueprint-<id>/memory-mode`. Beende vorher einen aktiven Lauf.
  Beim Entzug bleiben die Merksätze erhalten. Gemeinsame Merksätze erfordern USMC mit `read_agent_context`.
- `GET` und `POST /api/agents/system-blueprint-<id>/memory` lesen oder ergänzen eigene Merksätze
  (`content`, bis 1.000 Zeichen je Eintrag und 8.000 je Bereich). Für gemeinsame Merksätze ergänze
  `?scope=shared`, auch bei `DELETE .../memory/<entry>`. Mit der Rolle werden nur eigene Merksätze
  gelöscht. Sichere `mile201.db.memory.db` und `mile201.db` zusammen.
- Rollenprompt und Text der aktuellen Aufgabe bleiben auch ohne Freigaben sichtbar. Prüfe ältere oder
  manuell eingetragene gemeinsame Texte gesondert. Bei alten Terminen entfernt der Host die erzeugte
  Aufgabenliste aus der Modelleingabe und bewahrt nachträgliche Anweisungen. Sind die Grenzen der Liste
  unklar, blockiert er den Lauf und lässt den Aufgabentext unverändert. Der Rollenchat hat einen eigenen Verlauf.
  Meldet `metadata.agent_run` den Wert `result_private`, erhält das Eigentümergerät zusätzlich
  `result_available: true` und kann den unten beschriebenen Laufbeleg abrufen.

- Die GUI zeigt den Startknopf nur, wenn `GET /api/system/core-agents` für den Agenten
  `runtime_verified: true` meldet. Das setzt das lokale Chatmodell, `201miles-chat` und eine
  Rollenart `hintergrund_worker`, `task_worker`, `boss_routing` oder `expert_role` voraus; andere
  Arten bleiben nur eingerichtet.
- Pro Host läuft höchstens ein Lauf (ein zweiter Start ergibt 409). Dieselbe `start_request_id`
  liefert den vorhandenen Beleg. Ein zweiter Host im selben Arbeitsbereich lehnt neue Starts ab
  (`409 agent_run_workspace_busy`). `GET /api/agent-studio/blueprints/{id}/runs/{generation}` liest einen
  Lauf samt vollständigem Ergebnis für das Gerät, das ihn gestartet hat. Frühere Belege bleiben auch
  ohne eingerichtetes Modell lesbar.
- Fehlt das Modell, antwortet es nicht innerhalb von fünf Minuten, will es Werkzeuge nutzen oder ist die
  Aufgabe zu lang für das Modell (über 16.000 Zeichen), wird die Aufgabe `blocked` mit einem kurzen
  Grund und behält ihren Text, sofern keine automatische Wiederholung ansteht. Eine zwischenzeitlich bearbeitete Aufgabe behält die Änderung, ein
  zwischenzeitlich von Hand gesetzter Status bleibt. Der Aufgabentext wird nie gekürzt. Passt das
  Ergebnis nicht in die 20.000 Zeichen der Beschreibung, wird es mit Hinweis gekürzt oder bei fehlendem
  Platz weggelassen und bleibt im Lauf vollständig.
- Ein Host, der mitten im Lauf endet, vermerkt den Lauf beim nächsten Start als `interrupted` und
  öffnet die Aufgabe wieder. Das Beenden des Hosts wartet nicht auf das Modell.
- `POST /api/agent-studio/blueprints/{id}/runs/{generation}/stop` beendet einen Lauf sofort und öffnet
  seine Aufgabe wieder. Das Modell rechnet womöglich noch weiter, seine späte Antwort wird verworfen.
- `GET /api/system/core-agents` nennt je Agent den laufenden oder letzten Lauf (`last_run`, mit der
  Aufgabe) und die Aufgabe, die ein Start nehmen würde (`next_task`).
- Eine Rolle mit laufendem Agenten lässt sich nicht löschen (`409 agent_run_active`). Solange kein Lauf
  aktiv ist, meldet der Agent `deletable: true`. `POST /api/slots` lehnt Agenten-IDs ab (`422`).

Die Agentenseite liest die Profile über `GET /api/system/core-agents`. Die stabile ID
`system-blueprint-{Nummer}` bezeichnet einen Agenten auf seinem gekoppelten Gerät.

### Nachsehen, welche Rolle den Auftrag übernommen hat

Bei einer installierten Rolle erhält das zugehörige Gerät mit der Chatantwort den Beleg
`role_assignment`. Bei Aufgaben findest du den Beleg im einzelnen Lauf und im Verlauf unter
`GET /api/agent-studio/runs`. Ab Schema 13 speichert der Host für den Lauf die Quelle, ihre
Git-Revision, den Auswahlgrund, die Kennung der Besetzung, den Anbieter, das Modell und die
Komponenten für Besetzung und Modellwahl. Gespräch, Anweisungen und private Merksätze bleiben
außerhalb des Belegs. Ältere Läufe haben keinen Beleg. Andere gekoppelte Geräte sehen weiter
den gemeinsamen Laufstatus.

Die Voreinstellung `MILE201_ROLE_DISPATCH=host` verwendet direkt das ausgewählte lokale Modell.
Für die zusätzliche Prüfung installierst du vertrauenswürdige Fassungen von `agents-heart` und
`clutch-router` in der Hostumgebung mit Python ab 3.11 und startest den Host mit
`MILE201_ROLE_DISPATCH=installed`. Geprüft wurden agents-heart 0.2.0 und clutch-router 0.6.3.
Der Importname von clutch-router ist `clutch`. Die Modellwahl erhält die aktuelle Anfrage ohne
Merksätze, Gesprächsverlauf oder ergänzende Terminangaben. Zur Auswahl steht ausschließlich das
bereits am Host eingestellte Modell. Bei einer fehlenden Komponente oder einer ungültigen
Besetzung bricht der Auftrag mit `agent_role_dispatch_unavailable` ab. Prüfe dann die Installation
und starte den Host neu. Die Einstellung erteilt keine Werkzeugrechte.

### Rollenkarte und Skill-Abgleich

Ein Modul kann neben seinem Manifest eine `semantic-persona-routing.map.v1.json`
im selben Git-Stand liefern. Die Einträge in `roles.experts` verwenden die lokale
Rollen-ID und die vollständige `source_ref`. Jede Gruppe in `signals` steht für
Wörter, die zusammen vorkommen müssen. Fachrollen und Koordinatoren verlinken
einander. Ein Modul darf mögliche Skills als `lexical-candidate` nennen. Nur
eine installierte und ausgewählte Skill-Rolle kann einen direkten Skill belegen.
Eine ungültige Karte sperrt die Rollen des betroffenen Moduls. Beim Export der
Rollen bleiben die geprüften Zuordnungen erhalten.

Die Vorschau gibt je Teilauftrag `skill_review` zurück. Die Angabe
`authority: none` gilt auch für einen bestätigten Treffer. `candidates` sind
unbestätigte Vorschläge. Der Abgleich startet weder ein Modell noch ein Werkzeug.
Die Wahl der Rolle funktioniert auch ohne den optionalen Abgleich.

Für den lokalen Vergleich setzt der Betreiber `MILE201_CONTROLCENTER_NODE` auf
den absoluten Pfad zu Node.js und `MILE201_CONTROLCENTER_ROOT` auf das
Paketverzeichnis von [ControlCenter MCP](https://github.com/open201miles/controlcenter-mcp)
0.7.4. Beide Verzeichnisse müssen unter seiner Kontrolle stehen. Der Host
prüft die drei öffentlichen Paketdateien anhand ihrer Prüfsummen und ruft
`findSkills` und `resolveSemanticRoute` lokal auf. Beide teilen eine Textsuche.
Sie liefern deshalb zusammen nur einen Suchhinweis. Die Suche erhält ausschließlich
die gewählte Rollenstruktur, Skill-Metadaten und passende Wörter aus diesem
Bestand. Sie durchsucht keine anderen Skill-Verzeichnisse. Fehlt die Einrichtung,
erscheint `not_configured`, bei einem Fehler `unavailable`. Änderungen am
Paketstand erfordern eine erneute Prüfung.

### Einen einzelnen Lesezugriff anbieten

Ein vertrauenswürdiger Host kann über `app.state.skill_actions.approve(...)` eine feste Leseaktion
für eine gebundene Skill-Rolle anbieten. Dazu übergibt er die ID des berechtigten Geräts, die ID
der Vorlage, Profil- und Vorlagenversion, Quelle, Revision, zulässigen Modus und Anbieter,
eine kurze Bezeichnung und eine geprüfte Python-Funktion. Die Funktion erhält nur die geprüfte
Anleitung dieser Rolle. Sie muss die Laufzeit begrenzen, sich auf den benannten Lesezugriff
beschränken und einen der Werte `idle`, `ready`, `pending`, `available`, `unavailable` oder `ok`
zurückgeben. Die Besetzung benötigt eine vertrauenswürdige Installation von `agents-heart`.
Standardmäßig bietet der Server keine Leseaktionen an. Modelle, Rollentexte und HTTP-Clients
können keine Funktionen registrieren. Die Funktion läuft im Hostprozess mit dessen Rechten.

Auf dem berechtigten Gerät liefert `GET /api/agents/{id}/skill-actions` Angebote und letzte Belege.
Bestätige die gewählte Aktion einmal per `POST` an dieselbe Adresse mit
`{"approval_id":"<ID aus pending>","confirm":true}`. Angebote verfallen nach fünf Minuten.
Solange ein Angebot offen ist, kann der Host es über `revoke(approval_id)` zurückziehen.
Prüfe bei einer verlorenen Antwort zuerst den Beleg. Auch bei unbestätigtem Abschluss kann
die Leseaktion bereits erfolgt sein. Der Prozess hält alle Angebote und geräteübergreifend
die letzten 256 Belege im Arbeitsspeicher. Beim Neustart verfallen sie.

### PingPong-Status einmal lesen

Die eingebaute Prüfung ist ausgeschaltet. Sie benötigt `agents-heart`, die
gebundene Rolle `skill:pingpong:pingpong` aus [skills](https://github.com/open201miles/skills)
im Stand `dccfdd8a8f82979ee730ac968438f4f2b1bd1209` und eine ausdrückliche
Freigabe für genau ein Gerät und eine Rollenversion.

Setze `MILE201_PINGPONG_READER_CONFIG` im Hostprozess auf den absoluten Pfad
einer lokalen JSON-Datei unter deiner Kontrolle. Trage nur diese Felder ein.

- `device` bezeichnet die Geräte-ID der Kopplung. Gib hier kein Zugriffstoken ein.
- `blueprint_id`, `profile_version` und `blueprint_version` sind positive
  Ganzzahlen des geprüften Profils. Prüfe die Zuordnung nach jeder Änderung erneut.
- `slot` benennt den Posteingang. `sync_root` ist der absolute Pfad zum
  lokalen Stamm mit `agents/registry`. Der gesamte Baum muss unter deiner
  Kontrolle liegen. Verwende keine verlinkten Verzeichnisse.
- `reader` ist der absolute Pfad zu `pingpong_runtime.py` aus dem angegebenen
  Stand. Der Host prüft die Datei vor der Verwendung anhand ihrer Prüfsumme.

Öffne das Agentenprofil und wähle **PingPong-Prüfung vorbereiten**.
`POST /api/agents/{id}/skill-actions/offer` übernimmt nur Quelle, Revision
und beide Versionen aus `available_read`. Erst **Einmal lesen** bestätigt das
Angebot und startet die Prüfung im getrennten Prozess. Sie meldet nur `idle`
oder `pending`. Die Prüfung hat fünf Sekunden Zeit. Pro Verzeichnis sind
höchstens 4096 Einträge und insgesamt 4 MiB geprüfte Eingabedateien zulässig.
Entfernst du die Freigabe aus der Hostkonfiguration, werden ausstehende
Angebote bei der Bestätigung erneut geprüft und abgewiesen.

## Einen lokalen Dienst prüfen

Öffne auf einem gekoppelten Gerät `/connectors`, wähle einen Dienst und drücke
**Lokal prüfen**. Die entsprechende Leseabfrage lautet `GET /api/connections/check?service=mail`.
Ersetze `mail` bei Bedarf durch `calendar`, `telegram` oder `briefing`. Die Prüfung
setzt eine Geräteanmeldung voraus und zeigt nur die lokale Unterstützung. Sie liest
keine Zugangsdaten, prüft kein Konto und startet weder Versand noch Agent oder Zeitplan.

- Der interne Kalender unter `/life` funktioniert unabhängig von Mail- und
  Kalenderkonten. Die folgende Kontoprüfung erfordert eine eigene Einrichtung.
- Ein Nachrichtenmodul im lokalen Bestand aktiviert keinen Telegram-Versand.
  Dafür fehlen noch die sichere Ablage der Zugangsdaten sowie Freigabe und Widerruf des Ziels.
- Öffne für die Tagesübersicht `/routinen`, wähle die Vorlage Morgenbriefing und
  prüfe Agent, lokale Uhrzeit, Zeitzone und Tage. Der Agent braucht Zugriff auf Aufgaben.
  Gib auch im Zeitplan die Aufgabenliste frei. Speichern kann die Ausführung aktivieren.
  Für die Vorschau schließe den Dialog ohne Speichern. Ergebnisse bleiben im Arbeitsbereich.

### Ein Postfach oder einen externen Kalender prüfen

Diese Möglichkeit ist standardmäßig ausgeschaltet. Du brauchst einen Host mit
Geräteanmeldung, die optionalen Abhängigkeiten aus `accounts`, das geladene Modul
`connectors` mit `account_check` und einen funktionierenden Zugangsspeicher
(macOS-Schlüsselbund, Windows-Anmeldeinformationsverwaltung oder Secret Service
unter Linux). Der Standardinstaller richtet das nicht ein. Eine bestätigte Prüfung
kontaktiert den gewählten Dienst einmal. Sie startet keine Synchronisierung,
importiert keine Nachrichten oder Termine und versendet nichts.

1. Lege in der privaten Umgebung des Hosts pro Dienst ein gekoppeltes Gerät fest.
   Setze `MILE201_MAIL_DEVICE_ID` (32 kleine Hexadezimalzeichen),
   `MILE201_MAIL_ENDPOINT` (etwa `imaps://mail.example.invalid`) und
   `MILE201_MAIL_LOGIN`. Für Kalender heißen die Einstellungen
   `MILE201_CALENDAR_DEVICE_ID`, `MILE201_CALENDAR_ENDPOINT` (eine Sammlung wie
   `https://calendar.example.invalid/dav/demo/`) und `MILE201_CALENDAR_LOGIN`.
   Verwende den Anmeldenamen und den üblichen TLS-Port. Passwörter gehören
   weder in die Adresse noch in Umgebungsvariablen oder die Befehlszeile.
2. Rufe in dieser Umgebung `python -m mile201.account_access mail` oder
   `python -m mile201.account_access calendar` auf. Die Ausgabe ist der
   Dienstname für den Zugangsspeicher. Hinterlege dort unter diesem Dienstnamen
   und dem genauen Anmeldenamen ein eigenes Passwort für diesen Zugang. Nutze das
   Benutzerkonto des Hostprozesses und beschränke den Dienstzugang auf die nötigen
   Leserechte. Bei einem Wechsel von Adresse, Gerät oder Anmeldename brauchst du
   einen neuen Eintrag. Starte den Host nach der Änderung neu.
3. Prüfe den Dienst auf dem gewählten Gerät lokal. Die Antwort kann jetzt
   `account_check_available` mit einer Kennung `binding` enthalten. Damit steht die
   Prüfung zur Verfügung. Erst nach ausdrücklicher Bestätigung folgt
   `POST /api/connections/read-status` mit
   `{"service":"mail","binding":"<Kennung der lokalen Prüfung>","confirm":true}`
   oder der entsprechenden Kalenderauswahl. Das Betriebssystem kann zur Freigabe
   des Zugangsspeichers auffordern.

Die IMAP-Prüfung zählt alle und die ungelesenen Nachrichten im Posteingang.
CalDAV bestätigt den Lesezugriff auf die ausgewählte Kalendersammlung. Der Host
ruft keine einzelnen Einträge ab. Wenn die Prüfung nicht möglich ist, bleibt der
Zugriff ungeklärt. Der Host lehnt parallele Prüfungen ab und verwirft nach Widerruf
oder geänderter Konfiguration verspätete Ergebnisse. Zum Abschalten entfernst du
die Gerätezuordnung aus der Hostkonfiguration und startest den Host neu. Widerrufe
ein nicht mehr benötigtes App-Passwort beim Anbieter.

### Den privaten Telegram-Eingang im Vordergrund betreiben

Ein eigener Bot kann Text an einen gekoppelten lokalen Host weitergeben. Diese Funktion ist standardmäßig aus. Sie arbeitet unabhängig von der einzelnen Terminmeldung. Der Befehl erzeugt weder Gerätezulassungen noch einen Autostart. Betreibe für denselben Bot nur einen Empfänger. Ein paralleler Dienst oder Webhook kann eingehende Nachrichten übernehmen.

1. Installiere eine geprüfte Fassung von `connectors` mit `TelegramConnector.private_inbox`. Verwende ein eigenes, bereits gekoppeltes Gerät für den Eingang. Die freigegebenen Antworten und Aufgabentitel verlassen den lokalen Rechner über Telegram.
2. Lege in einem privaten lokalen Ordner die Datei `settings.json` an. Unter macOS und Linux muss der Ordner dem ausführenden Nutzer gehören und ausschließlich für ihn zugänglich sein. Verwende unter Windows einen entsprechend geschützten persönlichen Ordner. Trage genau die folgenden Felder mit deinen lokalen Werten ein.

| Feld | Bedeutung |
|---|---|
| `port` | Ganzzahliger Port von mile201 auf `127.0.0.1` |
| `owner` | Positive Nummer des privaten Empfängerchats als Zeichenfolge. Sie muss der Absendernummer entsprechen. |
| `bot_id` | Unabhängig geprüfte Botnummer als positive Ganzzahl |
| `device_id` | Kennung des gekoppelten Geräts mit 32 kleinen Hexadezimalzeichen |
| `slot` | `buddha_chat` für den allgemeinen Chat, `module-role-<Nummer>-v<Version>` für eine eigene gespeicherte Rolle oder `telegram_inbox` für die bestätigte Zuordnung am Gerät |
| `permissions` | Liste der erlaubten Aktionen, zum Beispiel `["chat"]`. Erlaube `create_task` und `list_tasks` jeweils einzeln nach Bedarf. |

3. Stelle die Zugangsdaten ausschließlich dem Prozess als `MILE201_BRIDGE_DEVICE_TOKEN` und `MILE201_BRIDGE_BOT_TOKEN` bereit. Halte sie aus Einstellungen, Argumenten und Protokollen heraus. Prüfe mit `mile201 telegram check --directory ORT` die lokale Einrichtung und das Gerät. Dabei entsteht kein Kontakt zu Telegram. Bot, Modell und Rollenwahl sind damit noch nicht bestätigt.
4. Erst `mile201 telegram run --directory ORT` verbindet den Bot. Der Eingang berücksichtigt auch noch unbestätigte Nachrichten in seiner Warteschlange. Mit `--once` verarbeitet er höchstens ein neues Ereignis. Eine zuvor abgeschlossene Zustellung kann einen weiteren Abruf zur Bestätigung erfordern.

Text führt das private Gespräch fort. `/neu` beginnt ein neues. `/aufgabe Titel` erstellt eine gemeinsame Aufgabe, die auch andere Geräte sehen. Bei mehreren Zeilen bildet die erste Zeile den Titel. `/aufgaben` zeigt bis zu 15 Titel in Arbeit, in Prüfung oder offen. `/hilfe` erklärt die Befehle. Verwende die Befehle ohne Botnamen. Andere Schrägstrichbefehle starten keinen Chat.

**Wenn die Bestätigung ausbleibt**, hält der Eingang an. `mile201 telegram status --directory ORT` zeigt bei `pending` die Aktion und einen lokalen Beleg. Prüfe in mile201 und im Privatchat, ob die Aufgabe oder Antwort bereits angekommen ist. Erst nach dieser Prüfung markiert `mile201 telegram resolve --directory ORT --receipt BELEG` die Zustellung als behandelt. Der nächste Start überspringt dieses Ereignis. Eine fehlende Aktion kannst du anschließend bewusst neu anfordern. Bewahre den privaten Ordner mit dem Beleg und der Gesprächskennung auf. Der Beleg enthält keine Nachrichtentexte. Das Gespräch selbst liegt im gerätegebundenen Chatverlauf von mile201.

#### Privaten Eingang auf der Agentenseite zuordnen

Setze für einen reinen Chat-Eingang `slot` auf `telegram_inbox` und `permissions` auf `["chat"]`.
Gib dem Host mit `MILE201_TELEGRAM_DIRECTORY` den absoluten Pfad zu demselben privaten Ordner.
Der Host prüft das gekoppelte Gerät, seinen lokalen Port, den Installationsbeleg und den installierten
Git-Stand der öffentlichen Deklaration von `connectors`. Er benötigt außerdem den privaten Eingangsadapter,
die Auswahlprüfung aus `agents-heart` und ein eingerichtetes lokales Chatmodell. Auf älteren Hosts und
ohne bestätigte Modulquelle lässt sich diese Betriebsart nicht aktivieren.

Öffne am selben gekoppelten Gerät **Agenten → Systemplätze → Privater Telegram-Eingang**.
Wähle anhand der Kennung, der Rollenversion und des Profils einen Agenten. Bestätige und speichere die Wahl.
Das ändert weder Rechte noch den laufenden Dienst. Mit **Zuordnung lösen** ruht der Eingang.
Nur eingerichtete Agenten mit bestätigter Modulrolle stehen zur Wahl. Beim Einrichten wird keine Nachricht
versendet. Ein Aufruf ohne aktive Zuordnung endet vor dem Kontakt mit Telegram. Starte den Vordergrundbefehl
nach einer neuen Zuordnung erneut. Auch die erneute Wahl desselben Agenten beginnt einen getrennten Verlauf.
Prüfe bei einer unterbrochenen Zustellung zuerst die offene Quittung. Kontonummern, Zugangsdaten und der
private Pfad gehören nicht in die Eingabefelder der Oberfläche.

Achte auf eine synchronisierte Uhr am Host. Eine wartende private Nachricht erreicht den gewählten Agenten
nur, wenn sie nach der Sekunde der Bestätigung gesendet wurde. Bei älteren Nachrichten, derselben Sekunde
oder einem Zeitpunkt in der Zukunft hält der Eingang an. Prüfe vor Ort mit
`mile201 telegram status --directory ORT` die Quittung. Bei `assignment_time` hat der Eingang die Nachricht
zurückgehalten. Es gab weder eine Tippanzeige noch eine Antwort oder einen Modellaufruf. Prüfe zunächst
den ursprünglichen Chat. Mit `resolve` überspringst du diese Nachricht beim nächsten Abruf. Wenn sie noch
wichtig ist, prüfe die Zuordnung und sende sie danach erneut.

### Eine private Telegram-Meldung zum nächsten Termin anfordern

Die Funktion ist standardmäßig aus. Sie nutzt den vorhandenen Zeitplan.
Sie legt keinen Zeitplan an, startet keinen Bot zum Empfang und liest keinen
Chat. Der Host benötigt das Connector-Paket mit `send_private_notice`, den
oben beschriebenen Passwortspeicher des Betriebssystems und drei Einstellungen.

- `MILE201_TELEGRAM_DEVICE_ID` enthält die 32 Hexadezimalzeichen in Kleinschreibung des
  gekoppelten Geräts, dem der Agent gehört.
- `MILE201_TELEGRAM_BOT_ID` und `MILE201_TELEGRAM_CHAT_ID` enthalten die
  Kennungen des Bots und des gewünschten privaten Chats. Verwende positive
  Dezimalzahlen ohne führende Nullen. Benutzername, Gruppe und Kanal sind
  keine zulässigen Ziele.
- Mit diesen Einstellungen zeigt `python -m mile201.routine_notice` den
  Dienstnamen für den Passwortspeicher. Verwende die Bot-Kennung als
  Kontonamen und hinterlege dort den Bot-Token. Trage den Token niemals in
  eine Einstellung, Aufgabe oder die Oberfläche ein.

Öffne die Zeitpläne auf dem freigegebenen Gerät. Wähle einen aktiven Zeitplan
für einen deiner Agenten und eine Meldungsart. Prüfe Zeitpunkt, Bot, privaten
Chat und die möglichen Texte. Bestätige erst, wenn alle Angaben stimmen.
Eine Erinnerung bedeutet, dass die geplante Aufgabe angelegt wurde. Die
Ergebnismeldung informiert über Abschluss oder endgültigen Fehler. Bei der
Auswahl „Nur Fehler“ entfällt die Nachricht nach einem erfolgreichen Lauf.
Ein manueller Stopp zählt nicht als Fehler. Agentenantworten, Aufgabeninhalte,
Namen und Fehlertexte bleiben lokal. Telegram erfährt das Ereignis und seinen
Zeitpunkt.

Auf dem freigegebenen Gerät liest `GET /api/routines/notice` den aktuellen
Status. Für `POST /api/routines/notice` sendest du JSON mit einer Aktion.

1. `preview` nimmt `trigger_id`, `revision`, `agent_id`, `event` (`due`,
   `result`, `error`) und `language` (`de`, `en`). Die Vorschau liest kein Passwort.
2. Innerhalb von 120 Sekunden nimmt `allow` dieselben Felder, das erhaltene
   `offer` und `confirm` mit dem Wert true. Auf dem Host kann genau eine
   Freigabe aktiv sein.
3. `revoke` nimmt die `id` der Freigabe. Du kannst während der Wartezeit und
   Vorbereitung widerrufen. Mit Beginn des Versands ist kein Rückruf mehr möglich.

Die Freigabe gilt für einen künftigen Termin innerhalb von sieben Tagen. Sie ist
an den Stand des Zeitplans, des Agentenprofils und der Vorlage gebunden. Sie
verfällt nach sieben Tagen oder beim Neustart des Hosts. Änderungen an Gerät,
Ziel oder Zeitplan können sie früher beenden. Der Beleg bleibt im Arbeitsspeicher.
Eine Bestätigung durch die API sagt nichts darüber aus, ob jemand die Nachricht
gelesen hat. Auch bei unklarer Rückmeldung kann sie schon angekommen sein.
Der Host wiederholt den Versand deshalb nie automatisch.

## HTTP- und Control-APIs

Beim Start mit `mile201 serve` stellt der Runtime-Host echte datenbankgestützte Lese- und Schreib-Endpunkte bereit:

| Methode | Endpunkt | Port | Funktion |
|---|---|---|---|
| `GET` | `/health` | `:8000`, `:8081` | Öffentliche Prüfung der Erreichbarkeit (Status und Dienstname) |
| `GET` | `/api/status` | `:8000`, `:8081` | Gesamtzustand, Zähler, Adapter-Übersicht, aktives Backend/Modus |
| `GET`, `POST` | `/api/tasks` | `:8000` | Persistente Aufgaben auflisten, filtern oder anlegen |
| `GET`, `PATCH`, `PUT` | `/api/tasks/{id}` | `:8000` | Einzelne Aufgabe lesen oder per `expected_version`-CAS aktualisieren |
| `GET`, `POST` | `/api/modules`, `/api/modules/refresh` | `:8000` | Module lesen oder neu prüfen; `--profile marker` liefert zusätzlich die Pflichtmodul-Bereitschaft |
| `GET`, `POST` | `/api/chat/sessions` | `:8000` | Persistente Chat-Sitzungen auflisten oder anlegen |
| `GET` | `/api/chat/sessions/{id}` | `:8000` | Sitzung und Nachrichten lesen |
| `POST` | `/api/chat/sessions/{id}/messages` | `:8000` | Eine Nachricht zur Sitzung hinzufügen |
| `GET` | `/api/governance/policy-registry`, `/decisions`, `/policies`, `/effective-policy`, `/locks`, `/status` | `:8000` | Regeln, Entscheidungen und Sperren dieses Rechners, ohne Pfade und Zitate |
| `GET`, `POST` | `/api/notes` | `:8000` | Notizen des angemeldeten Geräts auflisten, durchsuchen oder anlegen |
| `POST` | `/api/notes/{id}/archive`, `/api/notes/{id}/unarchive` | `:8000` | Notiz archivieren oder wiederherstellen |
| `GET`, `POST` | `/api/calendar/events`, `/api/routines` | `:8000` | Termine und persönliche Routinen, gemeinsam für alle gekoppelten Geräte |
| `PUT`, `POST`, `DELETE` | `/api/routines/{id}`, `/{id}/complete`, `/api/calendar/events/{id}` | `:8000` | Eintrag ändern, abhaken oder löschen |
| `GET` | `/api/calendar/export`, `/api/calendar/profiles` | `:8000` | Bericht als HTML, PDF, Markdown, Text oder ICS; Liste der Kalender |
| `POST` | `/api/agents/{id}/memory-mode` | `:8000` | Merksätze und Aufgabenliste getrennt freigeben |
| `GET`, `POST` | `/api/agents/{id}/memory` | `:8000` | Merksätze im erlaubten Bereich lesen oder ergänzen |
| `DELETE` | `/api/agents/{id}/memory/{entry}` | `:8000` | Einen Merksatz löschen |
| `GET`, `POST` | `/api/agent-triggers` | `:8000` | Zeitpläne auflisten oder anlegen |
| `GET`, `PUT`, `DELETE` | `/api/agent-triggers/{id}` | `:8000` | Zeitplan lesen, bearbeiten oder löschen, mit `expected_version`-CAS |
| `GET` | `/api/scheduler/status` | `:8000` | Verfügbarkeit des Zeitplanspeichers und Ausführungszustand |
| `GET` | `/api/agenten/library` | `:8000` | Rollen der installierten öffentlichen Module |
| `GET` | `/api/system/core-agents` | `:8000` | Agentenprofile des angemeldeten Geräts, mit `runtime_verified`, `running` und `deletable` |
| `POST` | `/api/agent-studio/blueprints/{id}/start` | `:8000` | Agent auf der nächsten ihm zugewiesenen Aufgabe laufen lassen |
| `GET` | `/api/agent-studio/blueprints/{id}/runs/{generation}` | `:8000` | Einen Lauf und sein Ergebnis lesen |
| `POST` | `/api/agent-studio/blueprints/{id}/runs/{generation}/stop` | `:8000` | Einen Lauf beenden und seine Aufgabe wieder öffnen |
| `POST` | `/api/agent-studio/blueprints/{id}/materialize` | `:8000` | Agenten aus einer gespeicherten Rolle einrichten oder aktualisieren |
| `GET`, `POST` | `/api/agent-studio/blueprints` | `:8000` | Rollenvorlagen des angemeldeten Geräts auflisten oder speichern |
| `GET`, `DELETE` | `/api/agent-studio/blueprints/{id}` | `:8000` | Rollenvorlage lesen oder löschen, mit `expected_version`-CAS |
| `GET`, `POST` | `/api/agent-studio/blueprints/{id}/revisions` | `:8000` | Versionen lesen, vergleichen (`/diff`) und wiederherstellen (`/{version}/restore`) |
| `GET` | `/api/gui/capabilities`, `/api/gui/brand`, `/api/gui/backend-origin` | `:8000` | Laufzeitfähigkeiten, Branding und Herkunftsangaben |
| `GET`, `POST` | `/api/slots`, `/api/permissions`, `/api/talk/config` | `:8000`, `:8081` | Slot-Bindungen, Berechtigungen und Talk-Konfiguration |
| `POST`, `GET` | `/api/chat`, `/api/history` | `:8000`, `:8081` | Chat-Prompt ausführen (`201miles-chat` oder lokaler Fallback) & Verlauf lesen |
| `POST` | `/api/backend`, `/api/model`, `/api/mode`, `/api/think`, `/api/fackel`, `/api/max_tool_rounds` | `:8000`, `:8081` | Lokale Runtime-Steuerung |

---

### Installierte Quellen prüfen

Mit dem integrierten Profil `--profile marker` zeigt `GET /api/modules` unter
`source_commit` den vom Installer erfassten Stand dieses Arbeitsbereichs.
Beim Start gleicht der Host die bestätigte Anbieterkennung, das Repository
und den Commit in `ocean.install.json` ab. Fehlen Nachweise oder widersprechen
sie sich, bleibt die Quelle unbekannt. Die Angabe beschreibt den installierten
Stand. Lokale Änderungen am Quelltext erfordern eine eigene Prüfung.

Bei geprüftem Installationsbeleg ist `installation_kind` gleich `git`.
Beim Start sucht der Host im installierten Commit nach nicht leeren Dateien
`README.md` (Englisch) und `README_de.md` (Deutsch). `readme_languages`
enthält nur die verfügbaren Sprachkürzel. Fehlen die lokalen Git-Objekte, kann
der Stand bekannt sein, der Hilfelink bleibt dann aus. Ein geprüftes GUI-Archiv
trägt die eigene Kennzeichnung `gui_archive`. Die Abfrage liefert weder Inhalte
noch lokale Pfade und stellt keine Netzwerkverbindung her.

Übergib für die Oberfläche die Prüfsumme des veröffentlichten Manifests mit
`--gui-manifest-sha256`. Beim Start und bei `POST /api/modules/refresh` prüft
der Host dieselbe Summe und sämtliche Dateien. Bei älteren Manifesten kann
die Versionsnummer fehlen, obwohl der Commit bekannt ist.

### Ein Katalogmodul lokal installieren oder entfernen

Setze `MILE201_MODULE_INSTALLER_CONFIG` auf eine lokale UTF-8-JSON-Datei mit
drei erforderlichen absoluten Pfaden. `installer` zeigt auf `ocean.py` des
adaptiven Installers, `bundles_root` auf den passenden Bundles-Checkout und
`skills_registry` auf `registry/components.json` im Skills-Checkout.
Der Bundles-Checkout muss `marker/system.v1.json`, `marker/modules.catalog.json`
und `marker/component-bindings.json` enthalten. Im Verzeichnis von `ocean.py`
muss `architecture/marker.source-pins.v1.json` vorhanden sein.
Starte mile201 mit `--workspace` oder seiner Workspace-Datenbank unter
`state/mile201.db`. Bei ungültiger Konfiguration, fehlenden Dateien oder
fehlendem Workspace antworten die Endpunkte mit HTTP 503.

Ein gekoppeltes Gerät kann `GET /api/modules/skill-catalog` ohne Parameter
abrufen. Bei jedem Aufruf vergleicht der Host den Installationsbeleg mit
der festgelegten öffentlichen Quelle und prüft die lokale Katalogdatei.
Der Beleg muss Komponenten mit schlüssigen Namen und Zuordnungen nennen.
Vor der Ausgabe prüft der Host alle drei Quellen erneut. Ändert sich eine
während des Abrufs, meldet er für diese Anfrage HTTP 503.
Die Antwort `mile201.public-skills.v1` nennt den Stand, die Anzahl und
die Einträge mit übersetzten Titeln, Beschreibungen, Versionen und ihrem
Veröffentlichungsstatus. `authority` bleibt `none`. Der Abruf installiert
keine Skills und vergibt keine Rollen oder Werkzeugrechte. Die geprüften
Rollenvorlagen liefert `GET /api/agenten/library`. Ein geprüfter, leerer
Katalog enthält null Einträge. Fehlen Belege oder widersprechen sie sich,
folgt HTTP 503. Der Abruf braucht keine externe Verbindung.

`GET /api/modules/catalog` erfordert ein gekoppeltes Gerätetoken und
funktioniert ohne `Origin`-Header. Der Endpunkt ruft einmal
`ocean module list --json` des konfigurierten Installers auf und liefert
`{ok, modules, blocked?}` mit `Cache-Control: no-store`. Jedes Modul enthält
`catalog_id`, `state`, `pin` und `actions` sowie optional `name` und `reason`.
Der Zustand `absent` bietet `install` an, `installed` bietet `remove` an.
Bei allen übrigen Zuständen bleibt die Aktionsliste leer. Ist der Workspace
gesperrt, enthält die Antwort `blocked` und alle Aktionslisten bleiben leer.
Der Katalog liefert die Auswahl für die GUI. Vorschau und Bestätigung laufen
über die folgenden Endpunkte. Bei ungültigen Installer-Eingaben antwortet
die API mit HTTP 422, bei einer Zeitüberschreitung mit 504 und bei einem
fehlerhaften Bericht mit 500.

Sende mit einem gekoppelten Gerätetoken und dem exakten lokalen `Origin`
`{"catalog_id":"…"}` per POST an `/api/modules/install/preview` oder
`/api/modules/remove/preview`. Bestätige mit derselben ID und dem erhaltenen
`preview_token` am zugehörigen `/apply`-Endpunkt. Das Token ist fünf Minuten
und für eine Verwendung gültig. Apply setzt einen Installer voraus, der
`--expect-commit` für `module install` und `module remove` unterstützt. Der
Installer prüft den Commit aus der Vorschau unter seiner Schreibsperre. Bei
einer Abweichung antwortet die API mit HTTP 409. Nach Abschluss mit gültiger
Quittung wird der Modulstatus aktualisiert. Bei HTTP 504 läuft der Installer
weiter. Mit `POST /api/modules/refresh` kannst du den Modulstatus erneut prüfen,
sobald der Vorgang abgeschlossen ist.

## Ausbaustufen & Bundles (`marker` empfohlen)

Im [`open201miles`](https://github.com/open201miles)-Ökosystem entsteht **mile201** aus deklarativen Bundle-Rezepten in [`201miles-bundles`](https://github.com/open201miles/201miles-bundles) und wird vom [`201miles-adaptive-installer`](https://github.com/open201miles/201miles-adaptive-installer) installiert:

| Ausbaustufe | Umfang | Beschreibung | Status |
|---|---|---|---|
| **`marker` (Empfohlen)** | Runtime-Host + Universal GUI + Kernmodule | Kuratierte Alltags-Ausbaustufe aus `mile201` als `runtime.host`, `201miles-universal-gui`, Ring-1-Kernmodulen und Alltags-Bausteinen | In Vorbereitung in [`201miles-bundles`](https://github.com/open201miles/201miles-bundles) |
| **Kern (Ring 1)** | 5 Kern-Bundles | Working Memory, Memory & Human Context, Agents, Coordination Choice, Knowledge | Verfügbar in `201miles-bundles` |
| **Breite (Ringe 1 + 2)** | 13 Bundles | Ergänzt Document Handler, Media Production, Daily Life, Voice & Media Assist, Health Assist, Finance Assist, Briefing, Knowledge Search Choice | Verfügbar in `201miles-bundles` |

Maßgeschneiderte Fach-Stacks kombinieren den Kern gezielt mit einzelnen Ring-2-Bundles (z. B. Dokumentenverarbeitung, Medienproduktion, Alltag, Sprache & Medien, Gesundheit, Finanzen, Briefing oder Wissenssuche).

---

## Ökosystem & Schwester-Werkzeuge

### Zentrale `open201miles`-Repositories

| Repository | Rolle |
|---|---|
| [`open201miles/mile201`](https://github.com/open201miles/mile201) | Schlanker öffentlicher Runtime-Host (`mile201`-Paket, SQLite WAL, FastAPI `:8000` / `:8081`) |
| [`open201miles/201miles-adaptive-installer`](https://github.com/open201miles/201miles-adaptive-installer) | Prüfbarer Rezept-Resolver, SHA-256-Verifier, isolierter Skill-Aktivator und Rollback-Engine |
| [`open201miles/201miles-bundles`](https://github.com/open201miles/201miles-bundles) | Deklarative Rezeptschicht: Bundle-Manifeste, Kataloge und Kompositionsverträge (`marker`-Ziel) |
| [`open201miles/201miles-universal-gui`](https://github.com/open201miles/201miles-universal-gui) | Gemeinsame Astro- + Tauri-Bedienoberfläche für `mile201` |
| [`open201miles/201miles-tray`](https://github.com/open201miles/201miles-tray) | Plattformübergreifende System-Tray- und Schnellsteuerungs-App (`:8081` / `:8000`) |
| [`open201miles/assistant-core`](https://github.com/open201miles/assistant-core) | Nachrichtenaufträge und Multi-Kanal-Benachrichtigungen |
| [`open201miles/201miles-chat`](https://github.com/open201miles/201miles-chat) | Anbieterunabhängige Chat-Laufzeit und Tool-Schleife |
| [`open201miles/usmc`](https://github.com/open201miles/usmc) | Geteiltes SQLite-Gedächtnis für Fakten, Notizen und Lektionen |
| [`open201miles/gardener`](https://github.com/open201miles/gardener) | Minimalistischer Zwei-Dateien-SQLite-Wissens- und Gedächtnisindex |
| [`open201miles/task-master`](https://github.com/open201miles/task-master) | Deterministische Aufgabenauswahl und Backlog-Verwaltung |
| [`open201miles/lock-master`](https://github.com/open201miles/lock-master) | Portables Multi-Agenten-Dateisperren- und Rechtesystem (`LOCK*.txt`) |
| [`open201miles/ticket-master`](https://github.com/open201miles/ticket-master) | Live-Erfassung von Befunden und Ticket-Routing |
| [`open201miles/policy-registry`](https://github.com/open201miles/policy-registry) | Lokales Register für Richtlinien, Regeln und Entscheidungen |
| [`open201miles/201miles-scheduler`](https://github.com/open201miles/201miles-scheduler) | Deterministischer Intervall- und Cron-Aufgabenplaner |
| [`open201miles/connectors`](https://github.com/open201miles/connectors) | Portable Messaging-Bridges (Telegram, Discord, Signal, WhatsApp, Home Assistant, Webhook) |
| [`open201miles/201miles-resources`](https://github.com/open201miles/201miles-resources) | Lokale RAM-/Compute-Verteilung und Modell-Zeitplanung |
| [`open201miles/skills`](https://github.com/open201miles/skills) | Portable `SKILL.md`-Bibliothek für Agenten-Workflows |
| [`open201miles.github.io`](https://open201miles.github.io) | Interaktiver Schaltplan, Skill-Bibliothek und Stack-Composer |

### Schwester-Organisation: Eigenständige Werkzeuge ([`13upto200`](https://github.com/13upto200))

Neben dem Assistenz-Kern bietet [`13upto200`](https://github.com/13upto200) über 40 eigenständige, lokale Desktop- und CLI-Werkzeuge für Dokumente (`DokuZen`, `DokuReader`, `CleanMarkdown`, `LitZentrum`, `llm-note`), Dateien & Prompts (`ExplorerPro`, `KnowledgeDigest`, `ProFiler`, `ProSync`, `promptboard`, `SQLiteViewer`) sowie Entwicklung (`DevCenter`, `CodeBox`, `ApiProber`, `githubbot-core`, `CareCenter-for-Codex`). Alle Werkzeuge laufen unabhängig ohne `mile201`.

---

## Garantien

- **Local-First & Zero-Telemetry:** Alle Laufzeitdaten liegen lokal in `mile201.db` und den Notiz- und Zeitplandateien daneben; Standard-Bindung ist Loopback (`127.0.0.1`).
- **Kein alter Monolith:** Keine Abhängigkeiten auf private Laufzeiten oder Alt-Monolith-Datenbanken.
- **Ausfallsichere Degradation:** Fehlende optionale Module werden in `/api/modules` und `mile201 doctor --json` sauber als `unavailable` ausgewiesen, ohne die Kern-API zu beeinträchtigen.
- **Optimistische Nebenläufigkeit & Pfadschutz:** Task-Updates unterstützen `expected_version`-CAS (`409` bei Konflikt); statische GUI-Auslieferung prüft jeden Pfad gegen Traversal-Angriffe.
- **Plattformübergreifende CI:** Automatisch getestet auf `ubuntu-latest`, `windows-latest` und `macos-latest` mit Python 3.10–3.13. Pull Requests laufen dort ohne macOS; die Maintainer prüfen sie auf dem eigenen Mac (Commit-Status `schleuse/mac`).

---

## Entwicklung & Tests

```bash
pip install -e ".[test]"
python -m ruff check .
python -m pytest -ra -v
python -m compileall -q src tests
python -m pip wheel --no-deps --wheel-dir dist .
```

---

## Lizenz

Veröffentlicht unter der **MIT-Lizenz** ([`LICENSE`](LICENSE)).

---

<sub>Idee & Abnahme: Geiger · Textassistenz: LLM-gestützt</sub>

### Lokale Sicherungsbelege anzeigen

Setze `MILE201_BACKUP_DIR` auf das absolute, aufgelöste lokale Verzeichnis des Sicherungsdienstes. Ohne weitere Angabe prüft der Host den Beleg seiner eigenen Datenbank. Mit `MILE201_BACKUP_DATABASES=mile201.db,mile201.scheduler.db` fordert er beide Belege an. Die Liste enthält höchstens 16 verschiedene Datenbanknamen aus demselben Verzeichnis einschließlich der Hostdatenbank. Ohne Verzeichnis bleibt die Leseprüfung ausgeschaltet.

Der Sicherungsdienst prüft zunächst die Integrität der Kopie. Sein Beleg `<Stamm>.heartbeat.json` enthält genau `db` (absoluter Ursprungspfad), `name` (Dateistamm), `snapshot` (`<Stamm>.20261226T022505Z.db` als Beispiel), `bytes` (positive ganze Zahl), `integrity` (`ok`) und `utc` (Abschluss sekundengenau mit UTC-Versatz `+00:00`). Die Größe der Kopie muss stimmen. Nach 48 Stunden verfällt der Beleg. Fehlt ein Beleg, ist er widersprüchlich, veraltet oder umgeleitet, bleibt die gesamte Gruppe unbestätigt. Angemeldete Geräte sehen nur die Zahl der Quellen und den ältesten und neuesten Bestätigungszeitpunkt. Der Host öffnet keine Sicherungskopie. Die Wiederherstellung wird separat geprüft.
