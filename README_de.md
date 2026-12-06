<p align="center">
  <img src="ellmos-logo.jpg" alt="ellmos Logo" width="400">
</p>

# ellmos -- Extra Large Language Model Operating Systems

*Von der Quelle zum Strom -- LLM-Betriebssysteme im Fluss.*

[English](README.md) | **Deutsch**

![License](https://img.shields.io/badge/Lizenz-MIT-green)
![Status](https://img.shields.io/badge/Status-Aktiv-brightgreen)
![Python](https://img.shields.io/badge/Python-3.10+-blue?logo=python)
![SQLite](https://img.shields.io/badge/Datenbank-SQLite-003B57?logo=sqlite)
![LLM-Ready](https://img.shields.io/badge/LLM-Ready-blueviolet?logo=openai)
![Local-First](https://img.shields.io/badge/Architektur-Local--First-informational)
![MCP](https://img.shields.io/badge/MCP-Unterst%C3%BCtzt-8A2BE2?logo=anthropic)

**ellmos** (XLLM-OS) ist eine Local-First-Familie textbasierter Betriebssysteme für Large Language Models: Agenten-Gedächtnis, Aufgabenstatus, MCP-Tools, Skills, Connector-Bridges, Modell-Routing und Multi-Agenten-Orchestrierung in schlanken, SQLite-gestützten Projekten. Entwickelt für Menschen, die eine transparente, lokal ausführbare und erweiterbare KI-Betriebsschicht ohne Cloud-Zwang bevorzugen.

> [!NOTE]
> **Maschinenlesbarer Index**: Für KI-Agenten, LLM-Tool-Aufrufer und automatisierte Indexierungs-Systeme steht ein vollständiges Kontext-Verzeichnis in [`llms.txt`](llms.txt) bereit.

> **Direktlinks:** [Organisation](https://github.com/ellmos-ai) | [BACH](https://github.com/ellmos-ai/bach) | [Rinnsal](https://github.com/ellmos-ai/rinnsal) | [gardener](https://github.com/open201miles/gardener) | [llms.txt](llms.txt)

## Hier anfangen

> [!TIP]
> **🗺️ Ansehen statt lesen:** Der interaktive [Modul-Schaltplan](https://ellmos-ai.github.io) zeigt alle Funktionsbereiche des Ökosystems, ihr Zusammenspiel und jedes öffentliche Modul — daneben eine [Skill-Bibliothek](https://ellmos-ai.github.io/skills.html) und ein [Stack-Composer](https://ellmos-ai.github.io/stack-composer.html).

| Wenn Sie suchen... | Beginnen Sie mit | Warum |
|---|---|---|
| Ein vollständiges persönliches LLM-Betriebssystem mit GUI, Skills, Scheduler, Bridges und Multi-Agenten-Workflows | [BACH](https://github.com/ellmos-ai/bach) | Größtes ellmos-System und der zentrale Integrationspunkt |
| Eine leichtgewichtige Python-Infrastrukturschicht für Gedächtnis, Tasks, Connectors und Ketten | [Rinnsal](https://github.com/ellmos-ai/rinnsal) | Kleines, local-first Fundament mit minimalen Abhängigkeiten |
| Ein minimales LLM-natives SQLite-Experiment | [gardener](https://github.com/open201miles/gardener) | Ein-Tabellen-Substrat für einfache Agenten |
| Geteiltes Gedächtnis, Modell-Routing, Ketten oder parallele Agenten-Muster | [USMC](https://github.com/open201miles/usmc), [clutch](https://github.com/open201miles/clutch), [MarbleRun](https://github.com/open201miles/marblerun), [swarm-ai](https://github.com/ellmos-ai/swarm-ai) | Eigenständige Module, kombinierbar mit jeder OS-Stufe |
| MCP-Server für Claude Code, Cursor oder andere KI-IDEs | [CodeCommander](https://github.com/open201miles/codecommander-mcp), [FileCommander](https://github.com/open201miles/filecommander-mcp), [n8n Manager](https://github.com/open201miles/n8n-manager-mcp), [ControlCenter](https://github.com/open201miles/controlcenter-mcp), [Homebase](https://github.com/open201miles/homebase-mcp), [ServerCommander](https://github.com/open201miles/servercommander-mcp) | Tool-Server für Code, Dateien, Workflows, lokalen Zustand und lokale Steuerungsebenen |

---

## Welches OS passt zu mir?

| Frage | BACH | Rinnsal | gardener |
|----------|------|---------|----------|
| Ich will ein vollausgestattetes Agenten-OS mit GUI, Skills und Multi-Agenten-Orchestrierung | **Ja** | | |
| Ich will leichtgewichtige LLM-Infrastruktur ohne Abhängigkeiten | | **Ja** | |
| Ich will das einfachstmögliche LLM-native OS (1 Tabelle, 4 Funktionen) | | | **Ja** |
| Ich brauche Telegram-/E-Mail-/WhatsApp-Connectors | **Ja** | **Ja** | Geplant |
| Ich will mich zur Laufzeit selbst um neue Skills erweitern | **Ja** | | |
| Ich will minimalen Umfang (~2k Zeilen) | | **Ja** | **Ja** |

---

## Die ellmos-Familie

### BACH -- Der Strom, der alles vereint

Das vollständige LLM-Betriebssystem. 113+ Handler, 550+ Werkzeuge, 1870+ Skills, 71 Workflow-Vorlagen, 11 Boss-Agenten mit 22 Experten, PySide6-Desktop-GUI, Scheduler, Bridge-System und Selbsterweiterung über `bach skills create`.

```bash
git clone https://github.com/ellmos-ai/bach.git
cd bach && pip install -r requirements.txt
python system/setup.py
python bach.py --startup
```

**[Vollständige BACH-Dokumentation](https://github.com/ellmos-ai/bach)**

### Rinnsal -- Das Rinnsal

Leichtgewichtige LLM-Infrastruktur: Gedächtnis, Tasks, Connectors, Ketten. Keine externen Abhängigkeiten. Alles, was BACH konzeptionell tut, in rund 2.000 Zeilen -- für Entwickler, die ihren eigenen Agenten darauf aufbauen wollen.

```bash
git clone https://github.com/ellmos-ai/rinnsal.git
cd rinnsal && pip install -r requirements.txt
```

**[Vollständige Rinnsal-Dokumentation](https://github.com/ellmos-ai/rinnsal)**

### gardener -- Der Zen-Garten

LLM-natives OS: eine `everything`-Tabelle, 4 Funktionen, FTS5-Volltextsuche -- verteilt auf zwei Datenbanken (`gardener.db` für Systemwissen, `user.db` für Ihre Daten), die eine Abfrage gemeinsam durchsucht. Alles ist durchsuchbar. Das LLM *ist* der Agent -- gardener liefert nur den Boden.

```bash
git clone https://github.com/open201miles/gardener.git
cd gardener && pip install -r requirements.txt
```

**[Vollständige gardener-Dokumentation](https://github.com/open201miles/gardener)**

---

## Architektur: 3 OS-Schichten + steckbare Module

```
+-------------------------------------------------+
|              Wähle deine OS-Schicht             |
|                                                 |
|   BACH (voll)   Rinnsal (leicht) gardener (min) |
|   +---------+   +------------+   +----------+  |
|   | 1870+   |   | Keine Deps |   | 1 Tabelle|  |
|   | Skills  |   | Connectors |   | 4 Funkt. |  |
|   | 11 Boss |   | Ketten     |   | FTS5     |  |
|   | Agenten |   | Events     |   | = Suche  |  |
|   +----+----+   +-----+------+   +-----+----+  |
|        +---------------+----------------+       |
|                        |                        |
|        +---------------+---------------+        |
|        |    Steckbare Module           |        |
|        |                               |        |
|        |  USMC      -- Gedächtnis      |        |
|        |  clutch    -- Modell-Routing  |        |
|        |  MarbleRun -- Agenten-Ketten  |        |
|        |  swarm-ai  -- parallele LLMs  |        |
|        +-------------------------------+        |
+-------------------------------------------------+
```

### Detaillierter Vergleich

| | **BACH** | **Rinnsal** | **gardener** |
|---|---|---|---|
| **Philosophie** | Maximalistisch: alles integriert | Leichtgewichtig: keine Abhängigkeiten | Minimalistisch: 1 Tabelle, 4 Funktionen |
| **Datenbank** | SQLite (210+ Tabellen) | SQLite (strukturiert) | SQLite (1 Tabelle `everything` + FTS5, über 2 Dateien) |
| **Gedächtnis** | 6 Gedächtnistypen mit Decay, Konflikterkennung, Konsolidierung | Facts/Notes/Lessons/Sessions | Vereinheitlicht (memo/lesson/recall + Decay) |
| **Tasks** | Vollständiges GTD (Priorität, Frist, Tags) | Priorität + Status + Agentenzuweisung | type='task' in `everything` |
| **Werkzeuge** | 550+ spezialisierte Werkzeuge | CLI-Befehle | 6 Bridge- und Skin-Werkzeuge (erweiterbar) |
| **Skills/Agenten** | 1870+ Skills, 11 Boss-Agenten, 22 Experten | Keine | Keine (das LLM ist der Agent) |
| **Connectors** | Telegram, E-Mail, WhatsApp | Telegram, Discord, Home Assistant | Geplant (v0.2+) |
| **GUI** | PySide6 Desktop + Web | Nur CLI | Nur CLI |
| **Selbsterweiterung** | `bach skills create` | Nein | Nein |
| **Codebasis** | ~50.000+ Zeilen | ~2.000 Zeilen | ~1.600 Zeilen |
| **Am besten für** | Power-User, alles aus einer Hand | Entwickler, die leichte Infrastruktur wollen | Minimalisten, LLM-native Experimente |

---

## Steckbare Module

Diese Module fügen sich in jedes ellmos-OS ein -- oder laufen eigenständig:

| Modul | Zweck | Kernmerkmal | Repository |
|---|---|---|---|
| **USMC** | Agentenübergreifendes gemeinsames Gedächtnis | Konfliktauflösung nach Konfidenz, Änderungsverfolgung | [open201miles/usmc](https://github.com/open201miles/usmc) |
| **clutch** | Anbieterneutrales Modell-Routing | Lernt selbst, welches Modell zu welcher Aufgabe passt; Budgetzonen | [open201miles/clutch](https://github.com/open201miles/clutch) |
| **MarbleRun** | Ketten-Orchestrierung | Autonome Mehrrunden-Agentenschleifen mit Kontextübergabe | [open201miles/marblerun](https://github.com/open201miles/marblerun) |
| **swarm-ai** | Parallele LLM-Koordination | 5 Muster: Epstein, Hierarchie, Stigmergie, Konsens, Spezialist | [ellmos-ai/swarm-ai](https://github.com/ellmos-ai/swarm-ai) |

> **gardener hat zwei Rollen, und beide sind aktuell.** Eigenständig betrieben ist es die minimale
> OS-Stufe von oben: eine Tabelle, vier Funktionen, FTS5-Suche. In die **.MEMORY-Säule** eingebaut
> ist es der organische quellenübergreifende Index neben [usmc](https://github.com/open201miles/usmc)
> (der kuratierten Fassade) und [taskplan](https://github.com/ellmos-ai/taskplan) (Task-Zustand).
> Welche Rolle gilt, hängt vom Einsatz ab -- siehe das
> [Organisationsprofil](https://github.com/ellmos-ai) für die Säulenansicht.

---

## MCP-Server

ellmos stellt [Model-Context-Protocol](https://modelcontextprotocol.io/)-Server für die Einbindung in Claude Code, Cursor und andere KI-gestützte IDEs bereit:

| Server | Werkzeuge | Beschreibung | Installation |
|--------|-------|-------------|---------|
| **[CodeCommander](https://github.com/open201miles/codecommander-mcp)** | 22 | Code-Analyse, Refactoring, Import-Verwaltung, JSON-/Encoding-Reparatur | `npm i -g ellmos-codecommander-mcp` |
| **[FileCommander](https://github.com/open201miles/filecommander-mcp)** | 46 | Dateiverwaltung, Batch-Operationen, Prozesssteuerung, asynchrone Suche, Cloud-Lock-Prüfung | `npm i -g ellmos-filecommander-mcp` |
| **[Clatcher](https://github.com/open201miles/clatcher-mcp)** | 12 | Dateireparatur, Formatkonvertierung, Duplikaterkennung, Batch-Operationen | `npm i -g ellmos-clatcher-mcp` |
| **[n8n Manager](https://github.com/open201miles/n8n-manager-mcp)** | 18 | n8n-Workflows anlegen, aktualisieren, sichern und verwalten | `npm i -g n8n-manager-mcp` |
| **[ControlCenter](https://github.com/open201miles/controlcenter-mcp)** | 20 | Alpha-Steuerungsebene für lokale MCP-Server, Claude-Profile, Policy-Audits | `npm i -g ellmos-controlcenter-mcp` |
| **[Homebase](https://github.com/open201miles/homebase-mcp)** | 45 | Alpha-MCP-Server für lokales LLM-Gedächtnis, Wissen, Zustand, Routing, Tests und Orchestrierung | siehe Repo-README |
| **[ServerCommander](https://github.com/open201miles/servercommander-mcp)** | 8 | Alpha-MCP-Server für Deploy-Trockenläufe, Mail-Status, Log-Analyse und Server-Health-Checks | siehe Repo-README |
| **[Blender-Use](https://github.com/open201miles/blender-use-mcp)** | 3 | Headless-Blender-Asset-QA: Hintergrundrendering, FBX-Reimport-Prüfung, Skriptausführung | `npm i -g ellmos-blender-use-mcp` |
| **[open-compute](https://github.com/open201miles/open-compute-mcp)** | 10 | Computer-Use über MCP: Bildschirmaufnahme, semantische UI-Adressierung via Windows UIA, kanonische Aktionen | `npm i -g open-compute-mcp` |

---

## Weitere Projekte

| Projekt | Beschreibung | Repository |
|---|---|---|
| **skills** | Steckbare Skill-Bibliothek (Entwicklung, Forschung, Bildung, Infrastruktur) | [open201miles/skills](https://github.com/open201miles/skills) |
| **n8n Workflow Manager** | Lokaler Manager für n8n-Workflows: Graph-Viewer und Editor, Versionshistorie mit Entscheidungsprotokoll, Rollback und Multi-Server-Sync (Web-UI, REST API, CLI) | [open201miles/n8n-workflow-manager](https://github.com/open201miles/n8n-workflow-manager) |
| **ellmos-stack** | Selbst gehosteter KI-Stack (Docker, Ollama, n8n, Gedächtnis, Wissensbasis) | [open201miles/201miles-stack](https://github.com/open201miles/201miles-stack) |
| **ellmos-tests** | OS-übergreifende Testsuite und Benchmark-Berichte | [open201miles/201miles-tests](https://github.com/open201miles/201miles-tests) |
| **stacks** | Katalog und gemeinsames Manifest-Schema für jeden Stack der Familie | [open201miles/stacks](https://github.com/open201miles/stacks) |
| **agent-ops-stack** | Manifestgetriebene Komposition des lokalen Agent-Ops-Ökosystems | [open201miles/agent-ops-stack](https://github.com/open201miles/agent-ops-stack) |
| **connectors** | Portable Messaging-Connectors: Telegram, Discord, Signal, WhatsApp, Home Assistant, Webhook | [open201miles/connectors](https://github.com/open201miles/connectors) |
| **open-compute** | Modellneutraler Computer-Use-Kern für Claude, OpenAI CUA und Mock-Backends | [open201miles/open-compute](https://github.com/open201miles/open-compute) |
| **web-scraper** | Eigenständiger Web-Scraper mit SSRF-Schutz, aus BACH herausgelöst | [open201miles/web-scraper](https://github.com/open201miles/web-scraper) |
| **taskplan** | Deterministische Task-Auswahl, damit sich das Backlog nicht verstecken kann | [ellmos-ai/taskplan](https://github.com/ellmos-ai/taskplan) |
| **anonymizer** | Local-first Dokumenten-Pseudonymisierung mit fail-closed NER | [open201miles/anonymizer](https://github.com/open201miles/anonymizer) |
| **report-forge** | Domänenneutraler Kern für anonymisierbare Report-Pipelines | [open201miles/report-forge](https://github.com/open201miles/report-forge) |
| **project-docs-template** | Agentenfertige Projektdokumentations-Vorlage (START/STATE/TODO/DONE) | [open201miles/project-docs-template](https://github.com/open201miles/project-docs-template) |
| **clirec** | Menschenlesbare GUI-Demonstrationsaufzeichnungen für CLI- und Agenten-Workflows | [open201miles/clirec](https://github.com/open201miles/clirec) |
| **ai-media-editor** | Lokale KI-Bearbeitung für Video, Audio und Podcasts mit lokaler Transkription | [open201miles/ai-media-editor](https://github.com/open201miles/ai-media-editor) |
| **law-checker** | Quellenbelegte juristische Erstorientierung zum deutschen Recht | [ellmos-ai/law-checker](https://github.com/ellmos-ai/law-checker) |
| **steuer-assistent** | Offline-first Arbeitsblatt für Werbungskosten von Arbeitnehmern | [open201miles/steuer-assistent](https://github.com/open201miles/steuer-assistent) |
| **worksheet-generator** | ICF-orientierte Arbeitsblätter für pädagogische und therapeutische Arbeit | [open201miles/worksheet-generator](https://github.com/open201miles/worksheet-generator) |
| **build-your-users-mind** | Theory of Mind pro Nutzer: ein Entscheidungs-Avatar aus Interaktionsprotokollen | [open201miles/build-your-users-mind](https://github.com/open201miles/build-your-users-mind) |

---

## Verwandte Organisationen

`ellmos-ai` ist der KI-Infrastrukturteil einer größeren Familie local-first Projekte. Alle vier Organisationen unten verweisen bereits hierher; dies ist der Weg zurück.

| Organisation | Was dort liegt | Warum das hier zählt |
|---|---|---|
| **[open-bricks](https://github.com/open-bricks)** | Dachprofil für die gesamte Familie | Einstieg, wenn Sie die Desktop-, Dokumenten-, Forschungs- und Civic-Tech-Projekte neben der KI-Infrastruktur sehen wollen |
| **[dev-bricks](https://github.com/dev-bricks)** | Entwickler- und Multi-Agenten-Werkzeuge: [lock-master](https://github.com/dev-bricks/lock-master), [ticket-master](https://github.com/dev-bricks/ticket-master), [sync-master](https://github.com/dev-bricks/sync-master) | [agent-ops-stack](https://github.com/open201miles/agent-ops-stack) setzt genau diese drei als Koordinationsschicht zusammen -- Dateisperren, Ticket-Routing und rechnerübergreifender Sync -- und jedes läuft auch eigenständig |
| **[file-bricks](https://github.com/file-bricks)** | Local-first Desktop-Werkzeuge für Dateien, Prompts und Wissensarbeit: [knowledgedigest](https://github.com/file-bricks/knowledgedigest), [promptboard](https://github.com/file-bricks/promptboard) | [ellmos-stack](https://github.com/open201miles/201miles-stack) nutzt KnowledgeDigest als Dokumentensuchschicht |
| **[doc-bricks](https://github.com/doc-bricks)** | Dokumenten-, Mail-, Literatur- und Notizwerkzeuge: [llm-note](https://github.com/doc-bricks/llm-note) | llm-note wurde aus BACHs Notizbuch-Mustern herausgelöst und ist eigenständig als Agenten-Notizwerkzeug nutzbar |

---

## Erste Schritte

1. **OS-Stufe wählen** anhand der Vergleichstabelle oben
2. **Klonen und installieren** mit den Schnellstart-Befehlen
3. **Optional Module ergänzen** (USMC für gemeinsames Gedächtnis, clutch für Modell-Routing usw.)
4. **MCP-Server einbinden** für die IDE-Integration: `npm i -g ellmos-codecommander-mcp ellmos-filecommander-mcp`

Alle Projekte: **Python 3.10+** | **SQLite** | **MIT-Lizenz** | **keine oder minimale Abhängigkeiten**

---

## Suche und Abgrenzung

ellmos ist die local-first LLM-Betriebssystemfamilie von `ellmos-ai`. Es ist nicht Eclipse LMOS, AllenAI OLMo, ELMo-Embeddings, Elmo Software oder eine gehostete Agentenplattform. Nützliche Suchbegriffe:

- `ellmos-ai ellmos local-first LLM operating system`
- `ellmos BACH Rinnsal gardener SQLite agent OS`
- `ellmos MCP CodeCommander FileCommander n8n Manager`
- `local-first LLM OS SQLite memory skills MCP`
- `Claude Code MCP local filesystem code analysis ellmos`
- `ellmos-ai ellmos canonical LLM OS namespace`

Der kanonische GitHub-Namensraum ist `ellmos-ai`. Ältere Suchindex-Auszüge zeigen unter Umständen noch `lukisch/ellmos` oder alte `bach-*`-Paketnamen; für neue Installationen gelten die `ellmos-ai/*`-Repositories und die aktuellen `ellmos-*`-MCP-Paketnamen.

Für automatisierte Indexierung und KI-Assistenten siehe [`llms.txt`](llms.txt).

---

## Lizenz

Alle ellmos-Projekte stehen unter der [MIT-Lizenz](LICENSE).

## Links

- **Organisation:** [github.com/ellmos-ai](https://github.com/ellmos-ai)
- **Autor:** [Lukas Geiger](https://github.com/lukisch)

---

*ellmos -- Extra Large Language Model Operating Systems*
*Der Strom, der alles vereint.*
