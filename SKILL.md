---
name: mile201
version: 0.1.0
updated: 2026-12-08
language: de
category: infrastructure
description: "Schlanker, lokaler und öffentlicher Runtime-Host für das mile201-Ökosystem mit SQLite-WAL-Kern, FastAPI-API (:8000), lokaler Control-API (:8081) und ausfallsicheren Adapter-Hooks."
---

# mile201 — Runtime-Host & System-Skill

**mile201** ist der öffentliche, leichtgewichtige Runtime-Host des [`open201miles`](https://github.com/open201miles)-Ökosystems. Er bündelt eine lokale SQLite-WAL-Datenbank (`mile201.db`), eine echte Schreib-/Lese-FastAPI-Anwendung (`:8000` inkl. optionalem statischen `dist/`-Serving für [`201miles-universal-gui`](https://github.com/open201miles/201miles-universal-gui)), eine separate lokale Control-API (`:8081`) sowie ausfallsichere Adapter-Probes für die optionalen öffentlichen `open201miles`-Module.

## Die 3 Zugriffsmodi

| Modus | Einstiegspunkt | Charakter | Empfohlen für |
|---|---|---|---|
| **A — Diagnose & Status** | `mile201 status --json`, `mile201 doctor --json` | Rein lesend (oder schreibgeschützter Health-Check), prüft DB, Web-Stack und optionale Adapter | Umgebungscheck, CI, automatische Bestandsaufnahme |
| **B — Initialisierung & Python-API** | `mile201 init --json`, `Mile201DB`, `AdapterRegistry` | Legt `mile201.db` im WAL-Modus an, synchronisiert Adapter-Status, verwaltet `tasks`/`sessions`/`messages`/`kv_state` | Einbettung in Python-Skripte, lokale Tests, Workspace-Setup |
| **C — HTTP Runtime & Control API** | `mile201 serve --host 127.0.0.1 --port 8000 --control-port 8081` | Startet FastAPI-Host (`:8000`) + Control-API (`:8081`) mit standardmäßiger Geräteanmeldung und optionaler statischer Dateiauslieferung | Lokaler Assistenz-Betrieb und lokale API-Clients |

Für die lokale Geräteverwaltung stehen `mile201 devices pair`, `mile201 devices list` und `mile201 devices revoke GERÄTE_ID` zur Verfügung. Verwende denselben Workspace wie beim Hoststart.

## Wichtige Endpunkte

- `GET /health` — Öffentliche Prüfung der Erreichbarkeit (Status und Dienstname)
- `GET /api/status` — Gesamtzustand, Zähler, Adapter-Statistik, aktiver Modus/Backend
- `GET`, `POST /api/tasks` & `GET`, `PATCH`, `PUT /api/tasks/{id}` — Aufgabenverwaltung mit optionalem `expected_version`-CAS
- `GET /api/modules` & `POST /api/modules/refresh` — Status des Standardkatalogs mit 9 Adaptern; `mile201 serve --profile marker` prüft die 13 Pflichtkomponenten der Marker-Komposition sowie die optionalen Module für Sprache (talk) und Notizen (llm-note), falls installiert. `composition.all_required_available` fasst die Pflichtmodul-Bereitschaft zusammen.
- Sitzungen auflisten und anlegen mit `GET /api/chat/sessions` und `POST /api/chat/sessions`.
- Sitzung und Nachrichten lesen mit `GET /api/chat/sessions/{id}`. Eine Nachricht mit `POST /api/chat/sessions/{id}/messages` hinzufügen.
- `GET`, `POST /api/notes` — Notizen und Logbuch des angemeldeten Geräts (optionales Modul `llm-note`)
- `/api/calendar/*` & `/api/routines` — Termine und persönliche Routinen, gemeinsam für alle gekoppelten Geräte (Bibliothek `assistant-core`)
- `GET`, `POST /api/agent-triggers` & `GET`, `PUT`, `DELETE /api/agent-triggers/{id}` — Zeitpläne verwalten (optionales Modul `201miles-scheduler`). Der Host führt sie nicht aus.
- `GET /api/agenten/library` — Rollen der installierten öffentlichen Module
- `/api/agent-studio/blueprints` — Versionierte Rollenvorlagen des angemeldeten Geräts. Die `chat_slot_id` einer Vorlage ergibt mit `slot:<chat_slot_id>:<32 Hex-Ziffern>` die ID für einen Rollenchat.
- `GET`/`PUT`/`DELETE /api/chat-provider` — lokales Chatmodell (Ollama oder LM Studio) ansehen, wählen und entfernen, ohne Neustart.
- `GET /api/system/core-agents` & `POST /api/agent-studio/blueprints/{id}/materialize` — Agentenprofile aus gespeicherten Rollen.
- `POST /api/agent-studio/blueprints/{id}/start` & `GET /api/agent-studio/blueprints/{id}/runs/{generation}` — Agent auf der nächsten ihm zugewiesenen Aufgabe laufen lassen (lokales Chatmodell, ohne Werkzeuge) und den Lauf lesen. Das Ergebnis steht danach an der Aufgabe, die auf `review` steht.
- `GET /api/gui/capabilities`, `/api/gui/brand`, `/api/gui/backend-origin` — Metadaten für `201miles-universal-gui`
- Control-Endpunkte (`:8081` & `:8000`): `/api/chat`, `/api/history`, `/api/slots`, `/api/backends`, `/api/models`, `/api/mode`, `/api/think`, `/api/fackel`, `/api/permissions`, `/api/talk/config`

## Einbettung im Ökosystem

- **Komposition & Installation:** [`open201miles/201miles-adaptive-installer`](https://github.com/open201miles/201miles-adaptive-installer) + [`open201miles/201miles-bundles`](https://github.com/open201miles/201miles-bundles) (mit der empfohlenen Ausbaustufe **`marker`** als Zielbild)
- **Oberflächen:** [`open201miles/201miles-universal-gui`](https://github.com/open201miles/201miles-universal-gui) & [`open201miles/201miles-tray`](https://github.com/open201miles/201miles-tray)
- **Eigenständige Werkzeuge:** [`13upto200`](https://github.com/13upto200) (über 40 unabhängige Desktop- und CLI-Werkzeuge)
- **Interaktive Übersicht:** [open201miles.github.io](https://open201miles.github.io)
