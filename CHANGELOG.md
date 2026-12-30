# Changelog

## Unreleased

- A dedicated Telegram inbox can be assigned to one verified agent revision from the same paired device. The host checks the selection again before each model call. A changed assignment cannot reuse the previous conversation. This optional mode supports chat only. It holds older and same-second messages for manual review before any model call or reply.

- Add an optional foreground Telegram bridge for a dedicated paired device, with explicit chat and task permissions, a pinned role revision and a local receipt for uncertain delivery.

- Share local model access between chat and agent tasks. Recheck access and provider selection between calls, including after history summarization. Keep waiting and resumed phases on the same run. Stop, recovery and late results leave a reassigned task intact.

- Return calendar export warnings from assistant-core in an optional response header alongside the original download.

- Add local task and ticket reservations for paired IPv4 loopback devices. Schema 14 preserves the generation across release and expiry.
- Filter text assignments for personal tasks before pagination. Keep a same-name agent separate.
- Offer two independently granted, read-only views for local aggregate health data and a selected agenda with exports.

- Compare selected roles against optional pinned module hints and a local ControlCenter inventory in route previews.
- Prepare a PingPong status check on one operator-approved profile and confirm the read separately. The check is disabled by default.

- Show whole-snapshot Life finance counts for a paired finance device, with separate grants for additional counters.

- Paired devices can check one local service capability at a time without contacting a provider or starting a schedule.

- Paired devices can export their routine library as a Routinika v1 bundle when the installed calendar library supports stable exchange identifiers.

- The history page (`/agenten/sessions`) has interfaces: `/api/agent-history/sessions`, `/api/agent-history/sessions/{id}` and `/api/agent-history/tasks`. They show the chats and agent runs of the signed-in device, and when agents took and returned tasks. Other devices cannot see these chats and results. The host does not store when a chat took place, so chats have no time.

- The tray and other clients of `/api/status`, `/api/models`, `/api/model` and `/api/slots` now see and change the chat model that is really used. Before, the list of models was empty and a choice had no effect. Without a chosen model, `/api/status` names none. A model set with the start command cannot be changed there and is refused with the reason.

- Calendar and personal routines have interfaces (`/api/calendar/*`, `/api/routines`). The data stays in one local file, `termine-routinen.db` next to the workspace database, and all paired devices see the same entries. The library `assistant-core` does the work. Without its calendar part the host reports the page `/life` as unavailable.

- The device sign-in page is available in the ten languages of the GUI. It uses the language chosen in the GUI, else that of the browser, else English. Before, it was only in German.

- A module counts as available only after it was really imported. Before, a package with missing parts was shown as available. It is now `degraded` with the reason `import_failed:<error>`.

- `/daemon` leads to `/routinen`. The page needs an interface that only mile200 has and stayed empty here.

- Changing a schedule no longer drops an appointment that has just come due, and a change can no longer hold up the schedule for 15 minutes. A task that a person changed after its last run is not blocked again after 24 hours, and the reason of the failed run stays readable.

- If the model or the host was not ready, an agent that works by itself tries the same task again after 1, 5 and 30 minutes, 2 hours and 6 hours. Before, one failed attempt ended the task. A stop ends the planned attempts, and a run that began more than 24 hours ago is handed back as `blocked` (`agent_run_retry_expired`).

- `GET /api/agent-studio/runs` shows every paired device all agents and runs of the host, without results, notes or role texts. Only the device that set up an agent can control it. Tasks carry `has_agent_run`.

- Only the host that holds the workspace can start an agent (`409 agent_run_workspace_busy`), and the automatic worker selects its task without blocking other writers.

- Added a device-authenticated module catalog endpoint that exposes installer states and available install or remove actions to the GUI.

- Added local module install and remove APIs with device-bound preview confirmation and a module status refresh after success.

- A host refuses a database that a newer version has already changed. Before, it opened it and set the schema version back.

- Added optional counts of taken-over contacts, subscriptions and tax documents (`/api/personal/counts`) for one paired device named in `MILE201_COUNTS_DEVICE_ID`. The host reads them from a static copy and returns no contents.

- Uses version 0.2.45 of the shared GUI, the first one with the pages for agents and schedules.

- The module list of a `marker` workspace no longer calls the running host itself missing.

- Cron expressions for agents keep the five minutes between appointments too, a schedule whose agent is gone can be paused, and the host no longer works through missed appointments while it stops.

- Schedules start agents: a definition with the executor `agent` creates one task for an agent at each appointment and starts it (`/api/agent-triggers`, `/api/scheduler/status`). `supported_executor` and `worker_started` in the status gave way to `supported_executors` and `appointments`. Definitions with `noop` stay stored and are not run. The database schema moves to version 7 and only adds a table.

- The host starts while its database is busy and gives back the task of an interrupted run as soon as it can write.

- Added a chat model choice without a restart (`/api/chat-provider`): a paired device picks a model that Ollama or LM Studio offers on this computer. A model named in the start command still takes priority. Chats, roles and agents go on with the new model.

- A paired device can write a role of its own, without a module behind it.

- The agent list names the current or last run and the next task of each agent, and a run can be stopped. `GET /api/slots` no longer reports every agent as disabled.

- Asking a local model no longer loads TLS certificates each time, and a provider that is not running is noticed after half a second.

- Added agent memory (`/api/agents/{id}/memory`, optional `usmc`): short notes of the user that an agent follows at every run.

- Agent runs are more robust: a second host on the same workspace no longer interrupts a run of the first, the model gets the full five minutes, a busy database delays the result instead of blocking all further runs, a run uses the role version checked at its start, and a role titled like another agent's ID does not receive that agent's tasks. The host holds `mile201.db.host.lock` next to the database while it runs.

- Added agent runs: `Lokal starten` runs an agent on the oldest open task of the highest priority that is assigned to it, with the local chat model and no tools. The result is appended to the task, which moves to `review`; a failed run blocks the task with a reason. One run at a time per host, an interrupted run reopens its task, and a role with a running agent cannot be deleted. Agents report `deletable`. `POST /api/slots` refuses agent IDs. The database schema moves to version 6 and only adds a table.

- Added agent profiles: a paired device can set up an agent from a saved role with the local chat model (`/api/system/core-agents`). The host does not start agents yet. The database schema moves to version 5 and only adds a table.

- Added the roles of installed public modules (`/api/agenten/library`) and private, versioned role definitions per paired device (`/api/agent-studio/blueprints`). The database schema moves to version 4 and only adds tables.

- Added `export-roles` and `serve --role-library FILE --role-library-sha256 HASH`: a package that ships no module checkouts offers the same roles from one verified file, without Git. The export fails if a role has no readable text and names the module or role that stopped it.

- Added role chats: a chat ID can name a saved role version, and the local model then answers with that prompt. New option `--gui-chat-backend`.

- Added personal notes and a logbook per paired device (`/api/notes`, optional `llm-note` 1.0.5).

- Added managed schedule definitions (`/api/agent-triggers`, `/api/scheduler/status`, optional `201miles-scheduler` 0.3.7). The host stores them and does not run them.

- The host starts faster with many modules: it no longer runs Git for installed modules that declare no roles. These modules also no longer appear under `unavailable_modules`. If no role can be read and a module failed, the role library answers 503 with the reason instead of an empty list. At startup it also checks the GUI files once instead of twice.

- `/api/gui/capabilities` now lists the notes and schedules pages with their availability and reason.

- Updated device enrollment with code guidance, retry and keyboard focus. A stale dashboard can no longer sign out a different device after a tab switch or remove a newer local session on a delayed response.

- The rules page is connected: `/api/governance/*` shows the rules and decisions of this computer's `policy-registry`, read-only and without paths, quotes or owners.

- The locks page is connected: `/api/governance/locks` shows the active locks in the folders named in `~/.lock-master/lock_roots.json`. It needs a `lock-master` package that contains its scan.

- Added paged GUI chat history for a paired device and its configured model. List and detail reads use the existing completed turns and leave the control chat separate.

## 2026-12-08

- Built the slim, publicly installable `mile201` runtime host package (`pyproject.toml`, `src/mile201/`):
  - `db.py`: SQLite WAL store (`mile201.db`) with schema versioning (`schema_migrations`) and core tables (`tasks`, `sessions`, `messages`, `modules`, `kv_state`).
  - `app.py`: FastAPI runtime host (`:8000`) with optional static GUI `dist/` serving and `:8081`-compatible control router (`/health`, `/api/status`, `/api/tasks`, `/api/modules`, `/api/chat/sessions`, `/api/gui/capabilities`, `/api/chat`, `/api/slots`, `/api/permissions`, `/api/talk/config`, optional Bearer auth).
  - `adapters.py`: fail-safe probes and degradation hooks for `assistant-core`, `201miles-chat`, `usmc`, `lock-master`, `ticket-master`, `policy-registry`, `201miles-scheduler`, and `connectors`.
  - `cli.py`: `mile201 init|status|doctor|serve` CLI.
- Overhauled showroom documentation (`README.md`, `README_de.md`, `llms.txt`, `SKILL.md`, `TODO.md`), removed legacy logo/brand references, added Mermaid `flowchart TD` architecture diagrams, and added cross-platform GitHub Actions CI + pytest/ruff test suite.

## 2026-08-12

- Linked interactive ecosystem architecture maps at `ellmos-ai.github.io` (`skills.html`, `stack-composer.html`) in `README.md` and `README_de.md`. [0d3a8a1]
- Synchronized documentation parity and verified live links.

## 2026-08-01

- Clarified `n8n-workflow-manager` description to reflect operational capabilities and safe execution boundaries rather than creation GUI. [a1ad84a]

## 2026-07-30

- Generated and embedded missing banner assets in `assets/banner.png` and updated `README.md` / `README_de.md`. [ec317e7]

## 2026-07-29

- Performed Path B Discoverability, README, SEO & Visibility Check.
- Updated `llms.txt` Last-checked timestamp to 2026-07-29.
- Enhanced `README.md` and `README_de.md` with explicit MCP Ecosystem badges (`MCP-Supported` / `MCP-Unterstützt`). [G 2026-07-29]

## 2026-07-27

- Performed Path A Technical Hygiene & Maintenance Check.
- Updated `llms.txt` Last-checked timestamp to 2026-07-27.
- Verified organization profile repository documentation, bilingual README alignment, and repository structure. [G 2026-07-27]

## 2026-07-26

- Performed Path A Technical Hygiene & Maintenance Check.
- Updated `llms.txt` Last-checked timestamp to 2026-07-26.
- Verified organization profile repository documentation, bilingual README alignment, and link consistency.

## 2026-07-25

- Updated `llms.txt` Last-checked timestamp to 2026-07-25.
- Added bilingual documentation switcher (`README.md` / `README_de.md`) and created `README_de.md`.
- Integrated expanded Shields.io badges (LLM-Ready, Local-First, SQLite, Python 3.10+).
- Added AI/LLM GitHub Alert callout note (`> [!NOTE]`) for machine-readable context discovery.
- Corrected the BACH figures against BACH's own README instead of carrying them forward:
  109+ -> 113+ handlers, 373+ -> 550+ tools, 932+ -> 1870+ skills, 5 -> 11 boss agents,
  28 -> 22 experts, 145+ -> 210+ database tables, 5 -> 6 memory types; added the 71 workflow
  templates.
- Recounted the MCP tool numbers in the published npm packages: CodeCommander 18 -> 22,
  FileCommander 45 -> 46. The other seven servers were confirmed unchanged. The previous
  count came from a running MCP session whose installed packages were several versions behind
  the release, so the numbers were measured on stale code.
- Described gardener's two database files (`gardener.db`, `user.db`) that a single query
  searches together.
- Linked the sibling organizations the hub belongs to. All four of them already pointed at
  `ellmos-ai`; only the way back was missing.
- Added a German README, mirroring the organization profile, which has had one for a while.
- Pinned line endings via `.gitattributes` so a Windows clone stops reporting a phantom
  full-repository diff.

## 2026-07-24

- Indexed 15 projects the hub did not know yet (stacks, agent-ops-stack, connectors, open-compute,
  web-scraper, taskplan, anonymizer, report-forge, project-docs-template, clirec, ai-media-editor,
  law-checker, steuer-assistent, worksheet-generator, build-your-users-mind).
- Counted MCP tools against a live `tools/list` instead of carrying the old numbers forward:
  CodeCommander 17 -> 18, FileCommander 44 -> 45; filled in Clatcher (12), ControlCenter (20),
  Homebase (45) and ServerCommander (8), and added Blender-Use (3) and open-compute-mcp (10).
- Documented gardener's two concurrent roles: minimal OS tier when run standalone, organic
  cross-source index of the .MEMORY pillar when composed with usmc and taskplan.
- Refreshed `llms.txt` with stacks, domain-tool and media sections; `Last-checked` now 2026-07-24.

## 2026-06-11

- Refreshed README and `llms.txt` discovery metadata for the current MCP family.
- Updated FileCommander to 44 tools and added legacy namespace disambiguation for search/indexing.
- Added a `Last-checked` marker for AI assistants and crawlers.

## 2026-06-05

- Improved the README entry path for the ellmos project family.
- Added search and disambiguation context for local-first LLM OS, SQLite agent memory, and MCP tooling.
- Added `llms.txt` so AI assistants and search tools can identify the canonical ellmos-ai project family.

