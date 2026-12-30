<img src="assets/banner-201miles.png" width="100%" alt="mile201 banner: a buoy marked 201 at sea">

# mile201

**The slim, local-first public runtime host for your personal LLM assistant.**

**English** | [Deutsch](README_de.md)

[![Version](https://img.shields.io/badge/version-0.1.0-blue.svg)](pyproject.toml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12%20%7C%203.13-blue.svg)](https://www.python.org/)
[![CI](https://github.com/open201miles/mile201/actions/workflows/ci.yml/badge.svg)](https://github.com/open201miles/mile201/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Database: SQLite WAL](https://img.shields.io/badge/SQLite-WAL%20Mode-003B57.svg)](src/mile201/db.py)
[![API: FastAPI](https://img.shields.io/badge/API-FastAPI%20%3A8000%20%7C%20%3A8081-009688.svg)](src/mile201/app.py)
[![Local-First](https://img.shields.io/badge/architecture-Local--First%20%7C%20Zero--Egress-brightgreen.svg)](README.md#guarantees)
[![LLM Ready](https://img.shields.io/badge/LLM--Ready-llms.txt%20%7C%20SKILL.md-orange.svg)](llms.txt)

> **Quick Navigation:**
> 1. [What mile201 is](#what-mile201-is)
> 2. [Modular Architecture](#modular-architecture)
> 3. [Quickstart Installation](#quickstart-installation)
> 4. [HTTP & Control APIs](#http--control-apis)
> 5. [Stages & Bundles (`marker` Recommended)](#stages--bundles-marker-recommended)
> 6. [Core Ecosystem & Sister Utilities](#core-ecosystem--sister-utilities)
> 7. [Guarantees](#guarantees)
> 8. [Development & Testing](#development--testing)
> 9. [License](#license)

> [!NOTE]
> Machine-readable index for AI agents: [`llms.txt`](llms.txt) · Agent skill definition: [`SKILL.md`](SKILL.md) · Interactive ecosystem map: [open201miles.github.io](https://open201miles.github.io) · Changes: [`CHANGELOG.md`](CHANGELOG.md).

---

## What mile201 is

**mile201** is the lightweight, publicly installable runtime kernel of the [`open201miles`](https://github.com/open201miles) ecosystem. Instead of forcing you into a large monolith, **mile201** gives you a clean, inspectable Python + SQLite + FastAPI foundation that connects directly to modular, standalone `open201miles` packages. This standalone release provides a runtime API, a separate local control listener, and optional static file serving.

- **100% public & self-contained** — installs cleanly from public dependencies (`fastapi`, `uvicorn`, `pydantic`) with zero proprietary or private runtime requirements.
- **Slim SQLite WAL state (`mile201.db`)** — versioned schema across five clear core tables (`tasks`, `sessions`, `messages`, `modules`, `kv_state`).
- **Real read/write runtime APIs** — serves `:8000` (core REST API + optional static GUI `dist/`) and `:8081` (local control API) out of the box.
- **Fail-safe modular adapters** — discovers optional public `open201miles` modules (`assistant-core`, `201miles-chat`, `usmc`, `lock-master`, `ticket-master`, `policy-registry`, `201miles-scheduler`, `connectors`) plus `llm-note` and degrades cleanly when a module is not installed.
- **Composable via recipes** — assembled alongside [`201miles-bundles`](https://github.com/open201miles/201miles-bundles) and [`201miles-adaptive-installer`](https://github.com/open201miles/201miles-adaptive-installer) with SHA-256 verification and exact rollback.

---

## Modular Architecture

```mermaid
flowchart TD
    classDef surface fill:#e0f2fe,stroke:#0284c7,stroke-width:2px,color:#0369a1
    classDef kernel fill:#fef3c7,stroke:#d97706,stroke-width:2px,color:#92400e
    classDef adapter fill:#ecfdf5,stroke:#059669,stroke-width:2px,color:#065f46
    classDef recipe fill:#f3e8ff,stroke:#9333ea,stroke-width:2px,color:#6b21a8

    subgraph Surfaces["1. Operator & Desktop Surfaces"]
        GUI["Optional static dist/\n(via :8000)"]:::surface
        TRAY["Local API clients\n(Control API via :8081)"]:::surface
        CLI["mile201 CLI\n(init | status | doctor | serve)"]:::surface
    end

    subgraph Kernel["2. mile201 Runtime Host (src/mile201)"]
        API["FastAPI Runtime Host :8000\n(/health, /api/tasks, /api/chat/sessions, /api/gui/*)"]:::kernel
        CTRL["Control Router :8081\n(/api/status, /api/slots, /api/chat, /api/mode)"]:::kernel
        DB["SQLite WAL State (mile201.db)\ntasks | sessions | messages | modules | kv_state"]:::kernel
        ADP["AdapterRegistry (adapters.py)\nFail-safe probe & degradation"]:::kernel
        API --> DB
        CTRL --> DB
        API --> ADP
        CTRL --> ADP
    end

    subgraph Modules["3. Optional Public Modules"]
        CHAT["201miles-chat & assistant-core\n(Chat Runtime & Notifications)"]:::adapter
        MEM["usmc & policy-registry\n(Curated Memory & Policies)"]:::adapter
        COORD["lock-master & ticket-master\n(Locks & Live Issue Capture)"]:::adapter
        SCHED["201miles-scheduler & connectors\n(Schedules & Messaging Bridges)"]:::adapter
        NOTE["llm-note\n(Notes & Logbook)"]:::adapter
    end

    subgraph Composition["4. Declarative Composition & Standalone Tools"]
        INST["201miles-adaptive-installer\n(Resolve, Verify SHA-256, Activate, Rollback)"]:::recipe
        BUND["201miles-bundles\n(Ring 1, Ring 2 & marker Stage)"]:::recipe
        TOOLS["13upto200\n(40+ Standalone File, Doc & Dev Utilities)"]:::recipe
        BUND --> INST
        INST --> CLI
    end

    GUI --> API
    TRAY --> CTRL
    CLI --> API
    ADP -.->|"Optional hook"| CHAT
    ADP -.->|"Optional hook"| MEM
    ADP -.->|"Optional hook"| COORD
    ADP -.->|"Optional hook"| SCHED
    ADP -.->|"Optional hook"| NOTE
```

---

## Quickstart Installation

`mile201` requires **Python 3.10+**. The host itself supports Python 3.10+. Start with `mile201 serve --profile marker` to probe the marker composition; without `--profile`, the legacy adapter catalog remains active. The `marker` profile includes `201miles-chat` and `ocean-resources`, which require Python 3.11+. On Python 3.10 the host still runs and reports `requires_python_3_11` for those modules, so the profile readiness value remains false.

### 1. Run the `mile201` Runtime Host directly

```bash
git clone https://github.com/open201miles/mile201.git
cd mile201
pip install -e .

# 1. Initialize user-local mile201.db (WAL mode) and probe installed adapters
mile201 init --json

# 2. Check runtime health and optional ecosystem modules
mile201 doctor --json
mile201 status --json

# 3. Start the runtime host (:8000) and local control API (:8081)
mile201 serve --host 127.0.0.1 --port 8000 --control-port 8081
```

Optionally mount a verified static build from [`201miles-universal-gui`](https://github.com/open201miles/201miles-universal-gui) and pair a browser from the same workspace:

```bash
mile201 serve --workspace /path/to/workspace --gui-dist /path/to/201miles-universal-gui/dist
# In a second local terminal:
mile201 devices pair --workspace /path/to/workspace
```

Open `http://127.0.0.1:8000/token-dashboard`, give this browser a device name and
paste the one-time code within ten minutes. If your launcher already shows a
code, use that one. After enrollment, select **Zur Startseite**. Changing the
device in another tab refreshes the dashboard. Signing out applies to the
device shown when you select **Gerät abmelden**. Use a current browser with
local storage and Web Locks enabled on the loopback address. Dashboard tabs
use a shared lock when changing the stored device. If a new credential cannot
be saved, the dashboard requests revocation of that unused credential.
The host starts before any device is paired. Its minimal `/health` check is available without
a device credential. The same credential authorizes protected endpoints on the main
and Control ports. Use `mile201 devices list --workspace /path/to/workspace` to identify a
device and `mile201 devices revoke DEVICE_ID --workspace /path/to/workspace` to revoke it.
The dashboard also lets the current browser revoke its own credential.

Database selection is the same for the host and all device commands. An explicit `--db` takes priority, followed by `--workspace`, then `MILE201_DB_PATH`. If an existing launch specifies both a workspace and an environment database elsewhere, pass that database with `--db` to keep using its existing data.

The source manifest declares `runtime.host`. Start an API-only instance with an explicit workspace database:

```bash
python -m mile201 serve --db ./workspace/state/mile201.db --control-port 0
```

Starting this host through the adaptive installer still requires an exact public source binding and a runtime adapter.

### 2. Compose modular bundles with `201miles-adaptive-installer`

To assemble a reproducible workspace from cryptographic recipes (`SHA-256` pinned, dry-run first, transactionally reversible):

```bash
git clone https://github.com/open201miles/201miles-adaptive-installer.git
git clone https://github.com/open201miles/201miles-bundles.git
cd 201miles-adaptive-installer && pip install -e .

# Preview Ring 1 composition (dry-run, zero filesystem mutations)
python tools/ocean_dev.py --bundles-root ../201miles-bundles --ring 1

# Apply into a sandboxed workspace
python tools/ocean_dev.py --bundles-root ../201miles-bundles --ring 1 --apply

# Roll back in strict reverse order
python tools/ocean_dev.py --rollback <workspace>/ocean-dev.activation-log.json
```

---

## Local shared GUI chat

Install the `201miles-chat` library in the runtime's Python environment. A paired
device then chooses the model without a restart:

- `GET /api/chat-provider` lists the models that Ollama (`127.0.0.1:11434`) and LM Studio
  (`127.0.0.1:1234`) offer on this computer, and the current choice.
- `PUT /api/chat-provider` with `{"backend": "ollama", "model": "<name>"}` saves the choice
  in the workspace. The provider must offer this model at that moment. Chat, roles and agents
  use it at once, also in existing conversations. The route does not accept addresses.
- `DELETE /api/chat-provider` removes the choice.

The choice applies to the whole host, not to one device. For another port, name the model in
the start command. It then takes priority, and the two routes above answer `409`:

```bash
mile201 serve --gui-dist /path/to/verified/dist --control-port 0 \
  --gui-chat-base-url http://127.0.0.1:1234/v1 --gui-chat-model your-local-model
```

The model must expose an OpenAI-compatible API on the configured loopback
address. The GUI sends to `POST /api/chat-control/chat` and checks
`GET /api/chat-control/readiness`. The shared GUI forwards the paired browser's
credential via its `device-fetch.js` helper. Completed turns are stored by
device and conversation ID in the workspace database. Re-pairing the browser
creates a new device identity. A conversation goes on when you choose another model.

A paired browser can use `GET /api/chat-control/history` to list its conversations.
Pass `chat_id` for the completed turns in a single conversation. Both views accept
`limit` (1–50, default 30) and `offset` and return `has_more`. The newest conversations
appear first. Within each turn page the oldest turn comes first. The current schema
stores sequence numbers only, so time fields are null. Reading history does not call
the model. The device, provider address and model must match the saved conversation.
Clients can check availability in `/api/gui/capabilities`.

Existing API-only clients can use an explicitly enabled
`mile201 serve --legacy-local-auth` instance with `MILE201_AUTH_TOKEN`.
This mode requires the shared Bearer on reads and writes and starts only
without a GUI distribution.

## Calendar and routine exchange

On a paired device, use the signed-in workspace origin. Save the downloads locally and
protect them like the calendar itself. These are manual transfers, without background sync.

PDF exports can flag characters the built-in font cannot display. In that case,
open the HTML report and print it to PDF from the browser. The response body
remains the file. When the calendar library provides warnings, the
`X-Mile201-Report-Warnings` response header carries them as a JSON array of strings.
Older libraries still serve the file without this header.

- For UpToday, save `/api/calendar/export?format=ics&view=month&date=2027-03-01`
  as an ICS file and use its calendar import. Choose your own date. Appointments
  keep their local wall time. A due routine is an all-day entry with a stable UID per
  routine and local due date. Repeating an import updates matching UIDs. Older random
  UIDs cannot be matched retrospectively. Check old imports first.
- For Routinika Desktop, save `/api/routines/export` as `routinika-bundle-v1.json`.
  Back up the destination before importing. A repeat import replaces matching library
  entries **and their steps**. It does not merge local edits. The file contains names,
  descriptions, recurrence and active flags. It omits agent assignments, completion
  history, next due dates, steps, settings and attachments. Quarters and half years
  use monthly intervals of three and six. Unsupported fixed days or multipliers outside
  the desktop range 1–365 return HTTP 422 instead of silently changing the schedule.

Use an assistant-core revision with `Life.prepare_exchange` for both transfers.
Older libraries retain their old calendar behavior and the bundle route returns 503.
For an existing routine database, stop the host, back up `state/termine-routinen.db`
and run the following in the host environment, from the workspace directory.
Then restart the host. This explicit transaction adds missing anonymous routine IDs
and can be repeated. Exports never run it. Missing preparation returns HTTP 409.

```python
from assistant_core import Life
print(Life("state/termine-routinen.db").prepare_exchange())
```

## Notes and schedules

Two pages of the shared GUI use optional libraries. Install the tested versions
in the runtime's Python environment:

```bash
pip install "git+https://github.com/13upto200/llm-note@641654d378c58c8c492b1da982f4de1901f5159e"
pip install "git+https://github.com/open201miles/201miles-scheduler@db640590c29d1d702e6235e7febbff6988b1c106"
```

**Notes** (`/notizen`, `llm-note` 1.0.5): a paired browser can write, search, archive
and restore notes and logbook entries. Each device has its own SQLite file in
`mile201.db.notes/` next to the workspace database. Pairing the browser again
creates a new device with an empty list. Notes of the previous device stay on
disk and are not shown.

**Rules** (`/governance/regeln`, `policy-registry`): shows the rules and decisions registered on this computer, read-only.
The host reads `~/.policy-registry/registry.json` or the file named in `POLICY_REGISTRY_PATH`. Without that file the page
stays unconnected, because a missing registry is not an empty one. Every paired device sees the titles, also of entries
marked `private`. Paths, quotes, summaries and owners stay on the computer. The host does not check the source files of
the rules and does not enforce them.

**Locks** (`/governance/sperren`, `lock-master`): shows the active `LOCK*.txt` files in the folders you name, read-only.
List the folders in `~/.lock-master/lock_roots.json` or in the file named in `MILE201_LOCK_ROOTS`, for example
`{"roots": [{"path": "~/projects"}]}`. Without that file, or if none of the folders exists, the state is unknown and not
zero. If only some folders are missing, the answer says `partial`. Add `skip_dirs` for folders such as `node_modules` or
build output, as in the example file of `lock-master`. Every paired device sees the name, area and kind of a
lock. Path, owner and purpose stay on the computer. A scan is reused for 30 seconds. No lock shown is not a permission to
write.

**Schedules** (`/routinen`, `201miles-scheduler` 0.3.7): a paired browser can create,
edit and delete one-time, daily, interval and cron definitions. They are stored in
`mile201.scheduler.db`, which the host creates at startup. A definition with the executor
`agent` names an agent of the same device and an order (`title`, `text`, optional
`include_tasks`). At each appointment the host creates one task for this agent and starts
it. The task text includes the date. To add the current list of open tasks to the model input,
enable both `include_tasks` on the schedule and `allow_task_context` on the agent. The host checks
both at execution time. It keeps the list out of the shared task description.

- An appointment creates its task once, also after a crash or a restart.
- Of several missed appointments only the last one is made up for, and none from before
  the schedule was last changed. An appointment that is due when the change arrives still counts.
- While the task of an earlier appointment waits or runs, the next one is skipped.
- If the model or the host was not ready, the task of the last appointment is tried again after a pause (see agent runs below).
  Until then the next appointments are skipped. A run that was stopped or failed for another reason is not repeated by itself.
- Appointments are at least five minutes apart, with intervals and with cron expressions. With two hosts on one workspace, the first one runs
  the schedules.

`GET /api/scheduler/status` reports per schedule the next appointment and what came of the
last one. Definitions with the executor `noop` are stored and never run. Event triggers,
other executors and authorities are rejected.

Without a library, or with another version of it, the host still starts and
`/api/gui/capabilities` lists the page as unavailable with a reason.

**Taken-over records** (optional): if you moved data over from mile200, the host can show one paired device
how many contacts, subscriptions and tax documents the copy holds. Place the SQLite copy at
`<workspace>/state/persoenliches.db` and start the host with `MILE201_COUNTS_DEVICE_ID` set to the ID of
that device (`GET /api/device-auth/me`). `GET /api/personal/counts` then returns three numbers and no contents.
Other devices get `404`. The copy must be at rest: with a journal, a WAL file or a lock on it, the answer is `503`.

**Contact and subscription pages** use a separate grant. Set `MILE201_PERSONAL_DEVICE_ID`
to one paired device ID and restart the host. A counts grant alone does not grant access to rows.
Removing the setting and restarting withdraws the grant. Only that device sees the two GET routes
in `/api/gui/capabilities`. They read the same static copy without changing it.

- `/api/personal/contacts` returns `id`, `name`, `organization`, `email` and `phone` (mobile first).
  As in the source contact list, only `is_active = 1` is visible. Its total may be smaller than the
  count of all copied contacts.
- `/api/personal/subscriptions` returns `id`, `name`, `provider`, `amount` (recorded monthly amount),
  `currency` (null in this source), `interval` (billing interval) and `status`.
  All rows are included. Inactive records are `inactive`. Active rows are `confirmed` or
  `unconfirmed` according to the source flag. Unknown status and unavailable fields are null.
  An unconfirmed entry may be a single purchase. The host infers no contracts or totals.

Both routes accept `limit` (1–100, default 50) and `offset` (0–9999999999, default 0).
The response contains `items` ordered by ascending integer ID, `total`, `limit`, `offset` and
`next_offset` (null on the last page). Empty pages return 200. Invalid parameters return 400,
missing or revoked authentication 401, a different device or no grant 404, and an unavailable
or incompatible copy 503. Discard rows when the session changes or a request fails.
Tax document contents and receipt matching are outside this grant.

### Accounts, credit and tax years

Both views use the closed snapshot at `state/persoenliches.db`. Existing count, contact
and subscription grants do not enable either view. Authorize one paired device per view
and restart the host. To revoke access, remove that grant and restart. Signed-out devices
have no access. The browser cannot select a profile, including via query parameters.

* **Accounts and credit**. First confirm that all accounts and loans in the snapshot belong
  to a single approved source for this device. These tables have no profile column.
  Leave access disabled if ownership is uncertain. Set `MILE201_FINANCE_DEVICE_ID` and
  `MILE201_FINANCE_SNAPSHOT_SHA256` to the device ID and the 64 lowercase hexadecimal
  digits of the SHA-256 digest of the entire reviewed file. Repeat the review after each
  replacement. The host checks the image within the same read transaction as the query.
  This requires SQLite with `Connection.serialize()` (Python 3.11 or later) and a snapshot
  up to 64 MiB. `GET /api/personal/finance` returns balances with optional dates and
  monthly payments with active status. Currency is unknown. Names, account numbers,
  references and notes remain local.
* **Tax years**. Set `MILE201_TAX_DEVICE_ID` and `MILE201_TAX_PROFILE` to the device ID
  and an exact, case-sensitive match for the `username` column. `GET /api/personal/tax`
  returns only document and entry counts by tax year for that profile. Counts do not
  indicate deductibility. The separately granted existing overall count spans profiles.

Both routes accept only `limit` (1–100, default 50) and `offset` (starting at 0).
Responses include `items`, `total`, `limit`, `offset`, `next_offset` and two source flags
(`accounts` and `credits` or `documents` and `entries`). Unavailable values are `null`.
Two missing sources, an unsupported schema, a different financial snapshot or a busy
database can yield HTTP 503. Neither route creates, migrates or discloses a database path.

**Life counts.** The same finance device and image digest allow `GET /api/life/finance`
without parameters. It counts accounts with recorded balances and credit agreements
by activity across the entire copy. Currency, a budget target and the sum of balances
are never inferred. Subscription counts from `abo_subscriptions` require the same
device to be explicitly selected for `MILE201_PERSONAL_DEVICE_ID`.

Additional counters are off by default. Only after inspecting the same offline
snapshot and confirming ownership, list individual names in
`MILE201_FINANCE_EXTRA_COUNTS`, separated by commas without spaces.
`mail` counts local `financial_emails` records and ignored messages. It never
contacts a mailbox. `household` counts income and expense entries in
`household_finances`. `wishlist` counts retained `wish_items` and reviews
due as of the host's local date. Unknown or repeated names disable these extras.
Remove the setting and restart to revoke them. Each section reports
`measured`, `missing`, `not_granted` or `unavailable`. Only measured counts can be zero.

The columns follow the public definitions of
`bank_accounts`, `credit_contracts`, `steuer_dokumente` and `steuer_posten`.
BACH `506beef1aa39e3dc47d9f2d8c08ab42c10fe9d88`, `system/data/schema/schema.sql`.

Compute the digest of the closed file locally with `shasum -a 256` or
`Get-FileHash -Algorithm SHA256` and use the lowercase hex value.
The host checks `SHA-256` over `Connection.serialize()` from the open read
transaction. Journal, WAL and SHM sidecars or a replacement during the read
block the response. Without this SQLite feature, the device receives
`finance_snapshot_check_unavailable`. Tax years remain independently available.

## Personal task filter, agenda and aggregate health view

`GET /api/tasks?assigned_to=user` returns the text assignment `user` before pagination.
The endpoint advertises `assigned_to_filters: ["user"]`. Save an assignment with
`assignee: "user"` and `assignee_kind: "text"` to keep it separate from an agent
with the same display name. Workspace tasks are shared by paired devices.

The two read-only views below are disabled by default. They require a workspace with
device sign-in and the corresponding `assistant-core` readers. Each view is granted
to one specific paired device. No import, file search, background process or
external transmission is started.

1. Choose an offline snapshot intended for this device. Use a private local workspace
   outside sync services. Verify its contents before granting access. A renamed mount
   cannot always be identified by its path. Keep the approved copy unchanged and
   prevent other processes from replacing it while it is in use.
2. Place the copy under the exact name below. Set the corresponding device ID
   from the enrolled device, **never** its token, and the SHA-256 of the file bytes
   in the host environment. Restart the host. A changed copy requires a new digest.
3. Revoke a view by removing both settings and restarting the host.
   Check the paired device's `/api/gui/capabilities` response after a change.

| Local file | Two required settings | View |
|---|---|---|
| `state/agenda-snapshot.json` up to 2 MiB | `MILE201_AGENDA_DEVICE_ID` and `MILE201_AGENDA_SNAPSHOT_SHA256` | `GET /api/agenda` and `GET /api/agenda/export` |
| `state/health-snapshot.db` up to 64 MiB | `MILE201_HEALTH_DEVICE_ID` and `MILE201_HEALTH_SNAPSHOT_SHA256` | `GET /api/life/overview` |

The agenda accepts a selected `agent-agenda.v1` document or a compatible items list in a JSON object.
Filter with `horizon=all|short|mid|long`. Export with `format=pdf|html|md|txt` and optional
`language=de|en`. HTML retains Unicode if a PDF font cannot represent a character.
Linked plans, owner fields and personal task fallbacks are excluded.
The U4A health view returns counts, the recorded energy level and the last date only.
An unmeasured value is null. A missing file reports `empty_configured`.
The host does not run queries against a live health database.

## Reserve local tasks

Reservations require a paired device on `127.0.0.1`. Before showing the actions, check that `GET /api/gui/capabilities` lists all three writes with protocol `mile201.task-lease.v1`. Independent hosts on different computers have separate stores.

1. Read the task with `GET /api/tasks/{id}`. Its `lease` field includes the state and generation (`fence`). Active reservations show a device alias, `mine`, issue time, expiry and server time in Unix seconds. Even on the same device, the editing session needs its own receipt.
2. Send `POST /api/tasks/{id}/lease` with the current `expected_version`, `expected_fence` and optional `ttl_seconds` from 60 through 86400. The default is 1800 seconds. Completed, cancelled, agent-assigned and running agent tasks are ineligible. Keep the returned `lease_id` and `fence` in the claiming session only.
3. Send this pair to `POST /api/tasks/{id}/lease/renew` or `POST /api/tasks/{id}/lease/release`. To edit a reserved task, include the same pair under `lease` in the PATCH or PUT body. The task version check still applies. Completion, cancellation or assignment to an agent releases the reservation.
4. Renewal takes effect only after confirmation. Read the task again after expiry or HTTP 409. Make a fresh claim explicitly. If a write has an uncertain outcome, check current state before taking further action.

Ticket Master can use an external ticket key such as `T-20260101-123`. The initial request then needs only the requested duration. The host creates no task and needs no title. `GET /api/tasks?limit=1&ticket_lease_after=` returns up to 25 active reservations in `ticket_leases`. Pass `next_after` as `ticket_lease_after` for the next page. Reads never expose a `lease_id`.

Schema 14 retains the last generation in `task_leases` after expiry and release. Back up the stopped workspace before upgrading. An older host needs the matching previous data snapshot to roll back.

## Roles, role chat and agent profiles

The **Rollen** tab (`/agenten/blueprints?tab=roles`) lists the roles that installed
public modules declare in their manifest. The host reads them with Git from the exact
commits in the installer's receipt, so edited files in a module folder have no effect.
In a workspace without a receipt, name the commit of a module in
`<workspace>/modules/`:

```bash
mile201 serve --workspace /path/to/workspace --role-module task-master=COMMIT
```

A package without module checkouts and Git can ship the roles in one file. `export-roles`
verifies the modules as above, writes the file and prints its SHA-256. The host does not
start if the file differs from this hash:

```bash
mile201 export-roles --workspace /path/to/workspace --output roles.json
mile201 serve --role-library roles.json --role-library-sha256 SHA256
```

The library also lists roles from a skill when the installer has activated
that skill in the workspace and recorded a verified source. A registry entry
alone does not qualify. A module and a skill can both supply a role called
PingPong. Choose by source. Each template keeps its own component ID,
revision, modes, providers and prompt. A provider name grants no permissions
and the host never invokes a starter from the declaration.

**Choose a role for a request**

Select the agent's sources and try a sample request. The preview at
`POST /api/agent-studio/route-preview` compares only the selected, verified
roles. It shows the source without scheduling work. You can use a suggested
role in chat without creating an agent.

- `$PingPong check` selects the installed skill. If the skill is missing, a
  module role of the same name cannot take its place.
- `@PingPong check` asks you to choose when several roles match. These
  short forms ignore case. Use the exact source ID shown in the library,
  such as `@task-master:pingpong` or `@skill:pingpong:pingpong`, to specify one.
- `$PingPong check and @task-master:taskwriter write a ticket` shows two
  parts when both sources are selected. Review them separately. An ambiguous
  or split request cannot start a model call.

Display names and writing styles do not affect role selection. A role prompt
grants no tools. When a role is assigned, the run receipt includes its source,
revision, model and model server.

Each role tied to a module or skill keeps its verified source, including copies. Before
a model call or a scheduled assignment, the host checks the registered revision
and the original prompt again. If the source was removed, changed or cannot be
verified, the role pauses. Its definition and chat history stay readable. Restore
the same verified version or select a reviewed replacement. For a package without
Git the verified export supplies the roles. Roles you write from scratch remain
independent.

**Als Entwurf verwenden** opens a role in the editor. You can also write a role of your own,
without any module. Saving creates a private,
versioned definition for the paired device. Earlier versions can be compared and
restored as a new version. Changes need the current version number, otherwise the
host answers `409`. Deleting a definition frees its name and keeps its versions readable.

**Role chat:** every saved
definition has a `chat_slot_id`. Requests to `/api/chat-control/*` with the chat ID
`slot:<chat_slot_id>:<32 hex digits>` use the prompt of exactly this saved version.
`GET /api/chat-control/history?slot_id=<chat_slot_id>` lists its conversations. The host
always answers with its own chat model, whatever model the role was saved with. It refuses other
providers and fallback models with a reason. The editor calls the provider `ollama`. If LM Studio
serves a model named in the start command, add
`--gui-chat-backend lmstudio` (or `MILE201_GUI_CHAT_BACKEND`).

**Agent profiles:** `Als Agent einrichten` records which saved version an
agent uses. It accepts only the model of the local GUI chat and the mode `safe`. If you choose another
chat model later, the agent uses that one. An edited role
leaves the agent on its old version until you update it. Deleting the role removes the agent.

Before switching an agent to a different role version, pause its active schedules in **Routinen**.
If a schedule is still active, `/materialize` returns `409 agent_schedule_active` and keeps the old
version. Let an appointment already being saved finish, then retry. Completed one-time schedules
need no pause. If the host cannot verify an existing schedule store, it returns
`503 agent_schedule_check_unavailable`. Restore access to the matching scheduler and its database
before trying again. After the switch, the agent's owner can resume the schedules they want.
Changing `auto_work` alone never transfers a schedule.

Schema 10 binds each appointment to the role version in use when the task was created. Older tasks
stay available for manual review and cannot run automatically under another version. On upgrade,
only verified appointments for agents still bound to role version 1 retain automatic pickup.
Earlier databases do not record which previous versions used a schedule. Check existing active
schedules if you switched roles before the upgrade. Back up both databases before updating.

**Agent runs:** An agent works on one task at a time with the local chat model, without any tools.
`Lokal starten` (`POST /api/agent-studio/blueprints/{id}/start`) takes the oldest open task of the
highest priority bound to the agent's permanent ID (`system-blueprint-<id>`).
With schema 11, set `assignee_kind` to `agent` with that ID, or `text` for a person, team or label.
Text stays text even if an agent later takes that name. For old clients and unfinished legacy tasks the
host resolves a name or title once across all devices, ignoring case and surrounding whitespace.
Conflicting labels stay `ambiguous` until someone explicitly selects an ID. A change to the stored
assignee during migration increments the task version. A rename never moves an assigned task.

With schema 12, use `POST /api/agents/{id}/display-name` on the owner device with
`configuration_version` from the current agent list and `display_name` (1–160 printable characters).
A custom name replaces both legacy labels for new assignments. Use JSON `null` to return to the
active role title. The profile keeps its ID, role version, schedules, model and permissions.
A new role binding still requires fresh consent for memory and task context.

The owner sees the current host choice (`next_execution`) and the model actually receiving the current
request (`active_execution`) separately at `GET /api/system/core-agents`. The shared logical `run_slot`
can be free after a stop while the host still awaits a discarded reply (`pending_replies`). A stop
cannot guarantee that a model server has stopped computing. A late reply cannot complete a stopped run.
The model answers once with the saved role prompt. The task moves to `review`.
If the prompt included notes or the scheduled task list, the answer stays in the owner's run receipt.
Otherwise the host appends it below the agent name and time on the task. A person accepts
it, the agent never sets `done`. Unassigned tasks and tasks assigned to someone else are never touched.

Automatic work is off by default. To enable it for an agent, its paired device sets
`execution.auto_work: true` on the existing `/materialize` request. If you omit the field when saving
the same role version, the setting stays unchanged. When you switch the agent to another version,
automatic work turns off unless you explicitly set it to `true` for that version.

The worker checks for assigned open tasks every ten seconds. Priority is critical, high, normal,
then low, with oldest first within each priority. Shared names across the workspace require an
unambiguous assignee such as the agent ID.
Setting `execution.auto_work: false` stops new claims. The existing stop action can end the current
run. Scheduled tasks stay with their triggers, and open tasks with a run receipt can be started manually at any time.
Tasks are shared across paired devices, so any paired device can assign one to an enabled agent, and interrupted tasks stay open for manual restart.

**When chat and a worker need the same local model**

The host gives the local model to one request at a time. An active model call
finishes first. When a worker is waiting, at most three more foreground calls
can go first with the bundled chat policy. Older modules use arrival order.
Shortening a long conversation and answering the user are separate calls.
The host checks access and the selected model before each one. Resetting the
model cancels pending use of that selection, even if you pick it again.
Saving the reply holds back the next message in that conversation only.

The task keeps its run ID, progress and five-minute budget while it waits.
A running receipt can include `model_phase`. The value `waiting` indicates a
queued worker and `resumed` indicates that the same run passed its checks
and can now use the model. The host checks the task version, assignee,
reservation, role and device permissions again. Automatic claims also depend on
the same active schedule revision or continued permission for automatic work.
If the task changed or the wait timed out, check the reason on the receipt
before starting another run. After a handoff, the previous agent may finish
its own run but cannot change the new owner's task, even on stop or restart.

**Automatic retries:** If the model did not answer, timed out or the host stopped during the run, the host tries the same task
again after 1, 5 and 30 minutes, 2 hours and 6 hours. This applies to agents with automatic work and to the last
appointment of an active schedule. In between the task stays `open` with its text unchanged, and
`metadata.agent_run` holds `attempt` and `next_attempt_at`. If the sixth attempt gets no answer either, the task
becomes `blocked`. A task that is too long, a request for tools, any other fault or a stop by a person is never
repeated by itself. Stopping the last run of a task also works during the pause: it ends the planned attempts, and the
task stays `open` for a manual start. If the last run began more than 24 hours ago, for example because the host was off,
the host does not repeat it. The task becomes `blocked` with `agent_run_retry_expired`. Open it again and start the
agent to continue.

**Agents and runs of the host:** `GET /api/agent-studio/runs?limit=20` (1–50) shows every paired device all agents and
runs of this host, the newest run first, with task, state, `reason_code`, times, attempt and the earliest next attempt.
`own` marks the agents this device set up. Only that device can start, stop or change them and read their receipts. The response
never contains results, notes or role texts. While `has_more` is `true`, continue with `before=<run>` and the last run
you received. New runs then neither shift nor repeat a page. `offset` also skips runs, but it counts from the newest run
at that moment. Every task in `/api/tasks` says with `has_agent_run` whether an agent worked on it.
`task_id=<id>` shows only the runs of one task. The agent list leaves out deleted agents and agents of devices whose
pairing was revoked, but their runs remain. A run's `agent_id` can therefore be missing from that list, so take the name
from the run's own `agent_name`. Nobody can stop a run whose device is revoked while it is going. It ends by itself
after at most five minutes.

**Agent permissions** belong to the paired device that configured the agent. On `/materialize`,
set `memory_mode` and `allow_task_context` alongside `execution`. New agents and changed role
bindings start with `none` and `false` unless the owner explicitly grants access. Templates, tasks and the
model cannot grant access.

When upgrading to schema 9, agents from verified schema 7 or 8 workspaces keep `private` access.
Only these agents can also keep access to the task list if the host verifies an active schedule
that already requested it. Agents from schemas 5 and 6 or with no verifiable origin start with both
permissions off. Notes remain stored and can be used again after the owner grants access.

If the schedule check is interrupted, restart mile201. The host resumes the pending check and saves
all decisions together. Later restarts preserve your choices. A blank permission alone never restores
access. If migration names conflict or permission columns are incomplete, the host refuses to open
the database. Check the version and restore a consistent backup if needed. A newer database requires
a newer host.

- `none` reads no notes. `private` reads this agent's notes. `shared` reads notes shared by agents of
  this device in this workspace. `both` supplies the two sources separately. Only the owner writes notes.
- `GET /api/system/core-agents` lists `memory_modes`, `memory_unavailable_reason`, the current grants
  and `configuration_version`. Change one or both permissions using this version and
  `POST /api/agents/system-blueprint-<id>/memory-mode`. Stop an active run before changing permissions.
  Revoking access keeps the notes. Shared access requires USMC with `read_agent_context`.
- Use `GET` or `POST /api/agents/system-blueprint-<id>/memory` (`content`, up to 1,000 characters
  per note and 8,000 per scope). For a shared note add `?scope=shared`, also for `DELETE .../memory/<entry>`.
  Otherwise the scope is private. Deleting a role removes only its private notes. Back up
  `mile201.db.memory.db` together with `mile201.db`.
- Current task text and the bound role remain inputs even with both permissions off. Check old and
  manually entered shared text separately. For older appointments the host filters the generated list
  from model input while retaining later instructions. If it cannot identify the list boundaries safely,
  it blocks the run for inspection and leaves the original text intact. The role chat keeps its own history.
  When `metadata.agent_run`
  reports `result_private`, the owning device gets `result_available: true` and can read the run below.

- The GUI shows the start button only when `GET /api/system/core-agents` reports `runtime_verified: true`
  for the agent. That needs the local chat model, `201miles-chat` and a role kind `hintergrund_worker`,
  `task_worker`, `boss_routing` or `expert_role`; other kinds stay configured only.
- One run at a time per host (a second start gives 409). The same `start_request_id` returns the
  existing receipt. A second host on the same workspace refuses new starts (`409 agent_run_workspace_busy`).
  `GET /api/agent-studio/blueprints/{id}/runs/{generation}` reads a run, including the
  full result, for the device that started it. Earlier receipts remain readable without a configured model.
- If the model is missing, does not answer within five minutes, wants tools or the task is too long
  for it (over 16,000 characters), the task becomes `blocked` with a short reason and keeps its text, unless an
  automatic retry is planned.
  A task edited meanwhile keeps the edit, and a status a person set meanwhile stays. The task text is
  never cut. A result that does not fit the 20,000 characters of a task description is cut with a note,
  or left out if there is no room, and stays complete in the run.
- A host that dies mid-run marks the run `interrupted` on its next start and opens the task again.
  Stopping the host does not wait for the model.
- `POST /api/agent-studio/blueprints/{id}/runs/{generation}/stop` ends a run at once and opens its task
  again. The model may go on for a while, its late answer is dropped.
- `GET /api/system/core-agents` names for each agent its current or last run (`last_run`, with the task)
  and the task a start would take (`next_task`).
- A role with a running agent cannot be deleted (`409 agent_run_active`). While no run is active the
  agent reports `deletable: true`. `POST /api/slots` refuses agent IDs (`422`).

The agents page reads profiles from `GET /api/system/core-agents`. Use the stable ID
`system-blueprint-{number}` to address one agent on its paired device.

### Check which role handled a request

When an installed role answers, its owning device gets a `role_assignment` in the chat response.
For a task, read the run or its entry in `GET /api/agent-studio/runs`. Schema 13 keeps the
source reference, Git revision, choice reason, assignment ID, backend, model, controller and
selector with the run. The receipt excludes the conversation, instructions and private notes.
Older runs have no receipt. Other paired devices still see the shared run status.

The default `MILE201_ROLE_DISPATCH=host` uses the selected local model directly. To require
the external libraries, install trusted builds of `agents-heart` and `clutch-router` in the
host environment on Python 3.11 or newer and start with `MILE201_ROLE_DISPATCH=installed`.
Tested with agents-heart 0.2.0 and clutch-router 0.6.3. The latter imports as `clutch`.
The selector receives the current request without private memory, conversation history or
scheduled context. Its only candidate is the model already selected on the host. A missing
provider or invalid assignment stops the request with `agent_role_dispatch_unavailable`.
Check the installation and restart the host. Changing the setting grants no tool access.

### Module routing and skill checks

A module may include `semantic-persona-routing.map.v1.json` next to its manifest
at the same Git revision. Use the local role ID and full `source_ref` in
`roles.experts`. The words in each group in `signals` must occur together.
Experts and coordinators link to each other. A module can suggest skills as
`lexical-candidate`. Only a selected installed skill role can supply a direct
endpoint. An invalid map disables the affected module's roles. Role exports
retain the verified relationships.

The preview includes a `skill_review` per part. Even a verified endpoint has
`authority: none`. The `candidates` list contains unconfirmed suggestions.
The comparison never starts a model or invokes a skill. Role selection also
works without this optional check.

To enable local comparison, set `MILE201_CONTROLCENTER_NODE` to an absolute
Node.js executable path and `MILE201_CONTROLCENTER_ROOT` to the package root
of [ControlCenter MCP](https://github.com/open201miles/controlcenter-mcp)
0.7.4. Keep both locations under operator control. The host checks three public
package files by digest and calls `findSkills` and `resolveSemanticRoute`
locally. They share the same search algorithm and count as a single signal.
The comparison sees only the selected role relationships, skill metadata and
matching words from that inventory. It never searches other skill directories.
The preview reports `not_configured` when disabled and `unavailable` on failure.
A package update requires a fresh review.

### Offer a single skill read

A trusted native host can offer a preconfigured read for a bound skill role via
`app.state.skill_actions.approve(...)`. The host supplies the owner device ID, blueprint ID,
profile and blueprint versions, source reference, revision, allowed mode and provider, a short label,
and a reviewed Python reader. The reader receives only the verified instructions for that role.
It must implement its own timeout, restrict the operation to the named read and return one of
`idle`, `ready`, `pending`, `available`, `unavailable` or `ok`. Run with a trusted installation of
`agents-heart` for the assignment. By default the server registers no readers. Models, prompts and
HTTP clients cannot register them. A reader runs in the host process with its privileges.

On the owner device, `GET /api/agents/{id}/skill-actions` lists pending offers and recent receipts.
Confirm the exact offer once using `POST` to the same path with
`{"approval_id":"<id from pending>","confirm":true}`. Offers expire in five minutes.
The host can call `revoke(approval_id)` while an offer is pending. Recheck the receipt after a
lost reply. An unconfirmed completion may already have performed the read. All offers and the
last 256 receipts across devices live in this process only. Restarting clears them.

### Check PingPong status once

The built-in check is off by default. It requires `agents-heart`, a bound
`skill:pingpong:pingpong` role from [skills](https://github.com/open201miles/skills)
at `dccfdd8a8f82979ee730ac968438f4f2b1bd1209` and operator approval for
one specific device and profile version.

Set `MILE201_PINGPONG_READER_CONFIG` in the host process to the absolute path
of a local JSON file under your control. Include only the following fields.

- `device` is the paired device ID. Keep access tokens out of this file.
- `blueprint_id`, `profile_version` and `blueprint_version` are positive
  integers from the reviewed profile. Recheck the assignment after each change.
- `slot` identifies the inbox. `sync_root` is an absolute path to the
  local tree containing `agents/registry`. Keep the whole tree under your
  control and avoid linked directories.
- `reader` is the absolute path to `pingpong_runtime.py` from the revision
  above. The host checks its digest before use.

Open the agent profile and select **Prepare PingPong check**.
`POST /api/agents/{id}/skill-actions/offer` takes only the source, revision
and both versions from `available_read`. Only **Read once** confirms the offer
and starts the check in a separate process. The result is either `idle` or
`pending`. The check has five seconds, a limit of 4,096 entries per directory
and a total input file budget of 4 MiB. Revoking the operator configuration
blocks pending checks at confirmation time.

## Check a local service

On a paired device open `/connectors`, choose one service and select **Check locally**.
The equivalent read is `GET /api/connections/check?service=mail`. Replace `mail` with
`calendar`, `telegram` or `briefing` as needed. This requires device sign-in.
The result describes local support only. No account is verified, no credentials are
read and no message, agent or schedule is started.

- The internal calendar at `/life` is independent of mail and calendar accounts.
  The optional check below needs separate configuration.
- A messaging module in the local inventory does not enable Telegram delivery.
  The host still needs private credential storage, destination approval and revocation.
- For a morning briefing open `/routinen`, choose the morning briefing template and
  review the agent, local time, time zone and days. The agent needs task access and
  the schedule must include the task list. Saving can activate execution. Close the
  dialog without saving to preview only. Review results in the workspace.

### Check one external inbox or calendar

This option is off by default. It requires a device-authenticated host, the optional
`accounts` dependencies, a loaded `connectors` module with `account_check` and an
operational native credential store (macOS Keychain, Windows Credential Manager or
Linux Secret Service). The standard installer does not provision this setup. A check
contacts the configured service once. It does not start synchronization, import
messages or events, or send messages.

1. In the private host environment choose one paired device per service. Set
   `MILE201_MAIL_DEVICE_ID` (32 lowercase hex digits), `MILE201_MAIL_ENDPOINT`
   (for example `imaps://mail.example.invalid`) and `MILE201_MAIL_LOGIN`.
   For a calendar use `MILE201_CALENDAR_DEVICE_ID`, `MILE201_CALENDAR_ENDPOINT`
   (a collection such as `https://calendar.example.invalid/dav/demo/`) and
   `MILE201_CALENDAR_LOGIN`. Use a bare login and the standard TLS port. Never
   put a password in an address, environment variable or command line.
2. In that environment run `python -m mile201.account_access mail` or
   `python -m mile201.account_access calendar`. The output is the credential
   service name for this configuration. Store the dedicated account password
   using this service name and the exact login in the host user's native store.
   Use an account with minimal read access. Endpoint, device or login changes
   require a new entry. Restart the host after configuration changes.
3. On the chosen device run the local check. The response may now offer
   `account_check_available` and an opaque `binding`. This is not a successful
   sign-in. Only after explicit confirmation submit `POST /api/connections/read-status`
   with JSON `{"service":"mail","binding":"<value from the local check>","confirm":true}`
   or the corresponding calendar choice. The OS may ask to unlock its credential store.

An IMAP check returns total and unread counts for INBOX. A CalDAV check confirms
read permission for that collection. Neither retrieves individual items.
Treat an unavailable response as inconclusive. The host rejects overlapping
checks and discards results after revocation or a configuration change. To turn
the feature off, unset the corresponding device setting and restart the host.
Revoke the separate app password at the provider when it is no longer needed.

### Run a dedicated private Telegram inbox in the foreground

A dedicated bot can forward private text to a paired local host. The feature starts disabled and operates independently of a one-time appointment notice. It creates no device grants or autostart entries. Use one consumer per bot. A second poller or webhook can take its messages.

1. Install a reviewed `connectors` build with `TelegramConnector.private_inbox` and provide an already paired, dedicated device. Replies and task titles that you authorize will leave the machine via Telegram.
2. Create `settings.json` in a private local directory. On macOS and Linux, only the running user may own and access that directory. Use an equivalently restricted location on Windows. Set exactly these fields with your local values.

| Field | Meaning |
|---|---|
| `port` | Integer port of mile201 on `127.0.0.1` |
| `owner` | Positive private chat ID as decimal text. It must match the sender ID. |
| `bot_id` | Independently verified positive integer bot ID |
| `device_id` | Paired device ID of 32 lowercase hexadecimal characters |
| `slot` | `buddha_chat` for general chat, `module-role-<number>-v<version>` for your saved role revision, or `telegram_inbox` for a device-confirmed assignment |
| `permissions` | Explicit list such as `["chat"]`. Grant `create_task` and `list_tasks` independently as needed. |

3. Provide `MILE201_BRIDGE_DEVICE_TOKEN` and `MILE201_BRIDGE_BOT_TOKEN` only in the process environment. Keep them out of settings, arguments and logs. Run `mile201 telegram check --directory DIR` to validate the local setup and device. This does not contact Telegram or verify the bot, model or selected role.
4. Only `mile201 telegram run --directory DIR` connects the bot. This includes any unconfirmed messages still in its queue. Add `--once` to handle at most one new event. A previously completed delivery may require another poll to confirm it.

Text continues your private chat. `/neu` starts a new one. `/aufgabe Title` creates a shared task visible to other devices. The first line supplies the title. `/aufgaben` lists up to 15 titles in progress, in review or open. `/hilfe` explains the commands. Use bare commands without a bot username. Unknown slash commands never start a chat. Replies to commands are in German.

**If a receipt is missing**, the bridge stops. `mile201 telegram status --directory DIR` shows the pending action and a local receipt. Inspect mile201 and the private chat to see if the task or message already arrived. Only after inspection, use `mile201 telegram resolve --directory DIR --receipt RECEIPT` to mark the delivery handled. On restart, the bridge skips that event. If needed, request the missing action explicitly. Preserve the private directory with the delivery receipt and chat ID. The receipt contains no message text. Chat history stays with the paired device in mile201.

#### Assign a private inbox on the agents page

For a chat-only inbox, set `slot` to `telegram_inbox` and `permissions` to `["chat"]`. Point the host's
`MILE201_TELEGRAM_DIRECTORY` at the absolute path of this same private settings directory. The host checks
the paired device, its local port and the installed Git revision and receipt for the public `connectors`
declaration. It also needs the private inbox adapter, the interface choice support in `agents-heart` and
a configured local chat model. Older hosts and installations without the verified source cannot enable this mode.

On the same paired device, open **Agents → System slots → Private Telegram inbox**. Choose an agent by ID,
role revision and profile version. Confirm and save. This changes neither permissions nor the running service.
Use **Remove assignment** to make the inbox idle. Only previously set up agents with a verified module role
are offered. Setup never sends a message and an idle foreground invocation exits without contacting Telegram.
Restart the foreground command after a new assignment. A new choice starts a separate chat history even when
you pick the same agent. If a change interrupts delivery, inspect the pending receipt before continuing.
Do not pass account numbers, credentials or the private path to the browser.

Keep the host clock synchronized. A queued private message can go to the selected agent only if Telegram's
send time is strictly later than the second when you confirmed the assignment. Older messages, messages from
that same second and future timestamps stop delivery. Check `mile201 telegram status --directory DIR` locally.
The action `assignment_time` means the bridge withheld the message before typing, answering or calling the model.
Check the original chat before using `resolve`. Resolving skips this message on the next poll. It never forwards
it. If it is still needed, send it again after checking which agent is assigned.

### Request one private Telegram notice for the next appointment

This optional feature is off by default. It uses the existing schedule runner.
It never creates a schedule, starts a bot listener or reads a personal chat.
An operator needs the connectors package with `send_private_notice`, the native
keyring backend described above and three host settings.

- Set `MILE201_TELEGRAM_DEVICE_ID` to the 32 lowercase hexadecimal characters
  of the paired device that owns the agent.
- Set `MILE201_TELEGRAM_BOT_ID` and `MILE201_TELEGRAM_CHAT_ID` to the bot ID
  and the intended private owner's chat ID. Use positive decimal IDs without
  leading zeroes. A username, group or channel is not a valid destination.
- With these settings, run `python -m mile201.routine_notice` to see the service
  name in the native credential store. Use the bot ID as the account and store
  the bot token there. Never put the token in a setting, a task or the GUI.

On the authorized device, open the schedule page. Choose an enabled schedule
that belongs to one of your agents, then choose a notice and review the exact
time, bot, private chat and possible messages. Confirm only if these are correct.
A due notice means the scheduled task was created. A result notice reports
completion or final failure. Error-only notices skip successful runs.
Manual cancellation is not a failure. No agent reply, task content, name or
error text is sent. Telegram still learns about the event and its timing.

When enabled, the device can query `GET /api/routines/notice`. For
`POST /api/routines/notice`, use JSON and the following actions.

1. `preview` takes `trigger_id`, `revision`, `agent_id`, `event` (`due`,
   `result`, `error`) and `language` (`de`, `en`). It does not read the keyring.
2. Within 120 seconds, `allow` takes the same fields, the returned `offer`
   and `confirm` set to true. Only one grant can be active on this host.
3. `revoke` takes its `id`. You can cancel when waiting or preparing.
   Once dispatch begins the message cannot be recalled here.

The grant binds one future appointment within seven days, including the
schedule revision and the agent's profile and blueprint versions. It expires
after seven days or on host restart. Changes to the target, device or schedule
can invalidate it earlier. The receipt is held in memory. An API confirmation
does not show that a person read the message. An uncertain result may mean the
message already arrived. The host never automatically repeats a delivery.

## HTTP & Control APIs

When running `mile201 serve`, the runtime exposes real, database-backed read and write endpoints:

| Method | Endpoint | Port | Purpose |
|---|---|---|---|
| `GET` | `/health` | `:8000`, `:8081` | Public liveness check (status and service name) |
| `GET` | `/api/status` | `:8000`, `:8081` | Combined runtime state, counts, adapter summary, active backend/mode |
| `GET`, `POST` | `/api/tasks` | `:8000` | List/filter or create persistent tasks |
| `GET`, `PATCH`, `PUT` | `/api/tasks/{id}` | `:8000` | Inspect or update tasks with optimistic `expected_version` CAS |
| `GET`, `POST` | `/api/modules`, `/api/modules/refresh` | `:8000` | Read or re-probe modules; `--profile marker` also reports required-module readiness |
| `GET`, `POST` | `/api/chat/sessions` | `:8000` | List or create persistent chat sessions |
| `GET` | `/api/chat/sessions/{id}` | `:8000` | Read a session and its messages |
| `POST` | `/api/chat/sessions/{id}/messages` | `:8000` | Append a session message |
| `GET` | `/api/governance/policy-registry`, `/decisions`, `/policies`, `/effective-policy`, `/locks`, `/status` | `:8000` | Rules, decisions and locks of this computer, without paths or quotes |
| `GET`, `POST` | `/api/notes` | `:8000` | List, search or create notes of the paired device |
| `POST` | `/api/notes/{id}/archive`, `/api/notes/{id}/unarchive` | `:8000` | Archive or restore a note |
| `GET`, `POST` | `/api/calendar/events`, `/api/routines` | `:8000` | Appointments and personal routines, shared by all paired devices |
| `PUT`, `POST`, `DELETE` | `/api/routines/{id}`, `/{id}/complete`, `/api/calendar/events/{id}` | `:8000` | Change, complete or delete an entry |
| `GET` | `/api/calendar/export`, `/api/calendar/profiles` | `:8000` | Report as HTML, PDF, Markdown, text or ICS; list of calendars |
| `POST` | `/api/agents/{id}/memory-mode` | `:8000` | Set the agent's memory and task-list grants |
| `GET`, `POST` | `/api/agents/{id}/memory` | `:8000` | Read or add notes in one permitted scope |
| `DELETE` | `/api/agents/{id}/memory/{entry}` | `:8000` | Delete one of these notes |
| `GET`, `POST` | `/api/agent-triggers` | `:8000` | List or create schedule definitions (managed, not run) |
| `GET`, `PUT`, `DELETE` | `/api/agent-triggers/{id}` | `:8000` | Read, edit or delete a definition with `expected_version` CAS |
| `GET` | `/api/scheduler/status` | `:8000` | Availability of the schedule store, next and last appointments |
| `GET` | `/api/agenten/library` | `:8000` | Roles of installed public modules |
| `GET` | `/api/system/core-agents` | `:8000` | Agent profiles of the paired device, with `runtime_verified`, `running` and `deletable` |
| `POST` | `/api/agent-studio/blueprints/{id}/start` | `:8000` | Run the agent on the next task assigned to it |
| `GET` | `/api/agent-studio/blueprints/{id}/runs/{generation}` | `:8000` | Read one run and its result |
| `POST` | `/api/agent-studio/blueprints/{id}/runs/{generation}/stop` | `:8000` | End a run and open its task again |
| `POST` | `/api/agent-studio/blueprints/{id}/materialize` | `:8000` | Set up or update an agent from a saved role |
| `GET`, `POST` | `/api/agent-studio/blueprints` | `:8000` | List or save role definitions of the paired device |
| `GET`, `DELETE` | `/api/agent-studio/blueprints/{id}` | `:8000` | Read or delete a role definition with `expected_version` CAS |
| `GET`, `POST` | `/api/agent-studio/blueprints/{id}/revisions` | `:8000` | Read, compare (`/diff`) and restore (`/{version}/restore`) versions |
| `GET` | `/api/gui/capabilities`, `/api/gui/brand`, `/api/gui/backend-origin` | `:8000` | Runtime capability, branding, and origin metadata |
| `GET`, `POST` | `/api/slots`, `/api/permissions`, `/api/talk/config` | `:8000`, `:8081` | Runtime slot bindings, capability permissions, and talk settings |
| `POST`, `GET` | `/api/chat`, `/api/history` | `:8000`, `:8081` | Dispatch chat prompt (`201miles-chat` or local fallback) and fetch history |
| `POST` | `/api/backend`, `/api/model`, `/api/mode`, `/api/think`, `/api/fackel`, `/api/max_tool_rounds` | `:8000`, `:8081` | Local runtime control endpoints |

---

### Check installed sources

With the built-in `--profile marker`, `GET /api/modules` reports the
`source_commit` recorded by the installer for this workspace. The host checks
the verified provider ID, repository and revision in `ocean.install.json` at
startup. Missing or inconsistent evidence leaves the source unknown. This field
describes the installed revision. It does not certify local edits to a checkout.

With a verified receipt, `installation_kind` is `git`. At launch the host checks
the installed commit for nonempty README files in English (`README.md`) and
German (`README_de.md`). Only the available codes appear in `readme_languages`.
If the local Git objects are missing, the revision can still be known, but no
help link is offered. A verified GUI archive is marked `gui_archive` separately.
The inventory sends no README content or local paths and makes no network requests.

For the GUI, supply the release manifest digest with `--gui-manifest-sha256`.
Startup and `POST /api/modules/refresh` check the same digest and all files.
Older manifests may identify the commit without a version number.

### Install or remove a catalog module locally

Set `MILE201_MODULE_INSTALLER_CONFIG` to a local UTF-8 JSON file with three
required absolute paths. Set `installer` to the adaptive installer's `ocean.py`,
`bundles_root` to the compatible bundles checkout, and `skills_registry` to
`registry/components.json` in the skills checkout. The bundles checkout must
contain `marker/system.v1.json`, `marker/modules.catalog.json` and
`marker/component-bindings.json`. The directory containing `ocean.py` must
contain `architecture/marker.source-pins.v1.json`.
Start mile201 with `--workspace` or its workspace database at `state/mile201.db`.
The endpoints return HTTP 503 if the configuration is invalid, a required
file is missing, or the workspace is unavailable.

A paired device can call `GET /api/modules/skill-catalog` without any
parameters. The host checks the installed receipt against the operator’s
source pin and the exact local public registry bytes on each request.
The receipt must list components with consistent names and bindings.
The host rechecks all three inputs after preparing the response. A change
during the read makes this request unavailable (HTTP 503). The
`mile201.public-skills.v1` response contains a revision, count and entries
with translated labels, descriptions, versions and publication states.
`authority` is always `none`. An entry does not install a skill, supply a
prompt, select a role or grant a tool. Use `GET /api/agenten/library` for
verified role templates. A verified empty catalog returns zero entries.
Missing or inconsistent inputs return HTTP 503. No network lookup runs.

`GET /api/modules/catalog` requires a paired device bearer and works without
an `Origin` header. It calls the configured installer's `ocean module list --json`
once and returns `{ok, modules, blocked?}` with `Cache-Control: no-store`.
Each module includes `catalog_id`, `state`, `pin` and `actions`, plus `name`
and `reason` when supplied. An `absent` module offers `install`, an
`installed` module offers `remove`, and all other states offer no actions.
A workspace lock adds `blocked` and clears every action list. Use the catalog
to display choices and the preview and apply endpoints to confirm changes.
Installer input errors return HTTP 422, timeouts return 504, and malformed
reports return 500.

With a paired device bearer and the local host's exact `Origin`, POST
`{"catalog_id":"…"}` to `/api/modules/install/preview` or
`/api/modules/remove/preview`. To confirm, POST the same ID and the returned
`preview_token` to the corresponding `/apply` endpoint. The token is valid
for five minutes and one use. Apply requires an installer that supports
`--expect-commit` for `module install` and `module remove`. The installer
checks the preview commit under its write lock and a mismatch returns HTTP 409.
A completed apply with a valid receipt refreshes module status. If apply
returns HTTP 504, the installer continues running. Call
`POST /api/modules/refresh` to recheck the module status as the operation finishes.

## Stages & Bundles (`marker` Recommended)

In the [`open201miles`](https://github.com/open201miles) ecosystem, **mile201** is assembled from declarative recipe bundles in [`201miles-bundles`](https://github.com/open201miles/201miles-bundles) and installed via [`201miles-adaptive-installer`](https://github.com/open201miles/201miles-adaptive-installer):

| Stage | Scope | Description | Status |
|---|---|---|---|
| **`marker` (Recommended)** | Runtime host + Universal GUI + Core modules | Curated full-experience tier combining `mile201` as `runtime.host`, `201miles-universal-gui`, Ring-1 core modules, and everyday integrations | In preparation in [`201miles-bundles`](https://github.com/open201miles/201miles-bundles) |
| **Core (Ring 1)** | 5 core bundles | Working Memory, Memory & Human Context, Agents, Coordination Choice, Knowledge | Available in `201miles-bundles` |
| **Breadth (Rings 1 + 2)** | 13 bundles | Adds Document Handler, Media Production, Daily Life, Voice & Media Assist, Health Assist, Finance Assist, Briefing, Knowledge Search Choice | Available in `201miles-bundles` |

Tailored domain stacks combine the core with single Ring-2 bundles (such as Document Handling, Media Production, Daily Life, Voice & Media Assist, Health Assist, Finance Assist, Briefing, or Knowledge Search).

---

## Core Ecosystem & Sister Utilities

### Core `open201miles` Repositories

| Repository | Role |
|---|---|
| [`open201miles/mile201`](https://github.com/open201miles/mile201) | Slim public runtime host (`mile201` Python package, SQLite WAL state, FastAPI `:8000` / `:8081`) |
| [`open201miles/201miles-adaptive-installer`](https://github.com/open201miles/201miles-adaptive-installer) | Verifiable recipe resolver, SHA-256 fetcher, sandboxed skill activator, and rollback engine |
| [`open201miles/201miles-bundles`](https://github.com/open201miles/201miles-bundles) | Declarative recipe layer: bundle manifests, catalogs, and composition contracts (`marker` stage target) |
| [`open201miles/201miles-universal-gui`](https://github.com/open201miles/201miles-universal-gui) | Shared Astro + Tauri desktop/web user interface for `mile201` |
| [`open201miles/201miles-tray`](https://github.com/open201miles/201miles-tray) | Cross-platform system tray & quick-control client (`:8081` / `:8000`) |
| [`open201miles/assistant-core`](https://github.com/open201miles/assistant-core) | Message orders and multi-channel notifications |
| [`open201miles/201miles-chat`](https://github.com/open201miles/201miles-chat) | Provider-agnostic chat runtime and tool-use loop |
| [`open201miles/usmc`](https://github.com/open201miles/usmc) | Shared SQLite memory for facts, notes, and lessons across agents |
| [`open201miles/gardener`](https://github.com/open201miles/gardener) | Minimalist two-file SQLite knowledge & memory index |
| [`open201miles/task-master`](https://github.com/open201miles/task-master) | Deterministic task selection and backlog tracking |
| [`open201miles/lock-master`](https://github.com/open201miles/lock-master) | Portable multi-agent `LOCK*.txt` file-lock coordination and permissions |
| [`open201miles/ticket-master`](https://github.com/open201miles/ticket-master) | Live issue capture and ticket routing |
| [`open201miles/policy-registry`](https://github.com/open201miles/policy-registry) | Local-first policy, rule, and decision registry |
| [`open201miles/201miles-scheduler`](https://github.com/open201miles/201miles-scheduler) | Deterministic interval and cron task scheduler |
| [`open201miles/connectors`](https://github.com/open201miles/connectors) | Portable messaging bridges (Telegram, Discord, Signal, WhatsApp, Home Assistant, Webhook) |
| [`open201miles/201miles-resources`](https://github.com/open201miles/201miles-resources) | Local RAM/compute arbitration and workload scheduling |
| [`open201miles/skills`](https://github.com/open201miles/skills) | Portable `SKILL.md` library for agent workflows |
| [`open201miles.github.io`](https://open201miles.github.io) | Interactive ecosystem circuit map, skill library, and stack composer |

### Sister Organization: Standalone Tools ([`13upto200`](https://github.com/13upto200))

Outside the assistant core, [`13upto200`](https://github.com/13upto200) provides 40+ standalone, local-first desktop and CLI utilities for documents (`DokuZen`, `DokuReader`, `CleanMarkdown`, `LitZentrum`, `llm-note`), files & prompts (`ExplorerPro`, `KnowledgeDigest`, `ProFiler`, `ProSync`, `promptboard`, `SQLiteViewer`), and developer tooling (`DevCenter`, `CodeBox`, `ApiProber`, `githubbot-core`, `CareCenter-for-Codex`). Every tool runs independently without requiring `mile201`.

---

## Guarantees

- **Local-First & Zero-Telemetry:** Runtime state lives in your local `mile201.db` and the note and schedule files next to it; binds to loopback (`127.0.0.1`) by default.
- **No Unbounded Legacy Monolith:** Zero dependencies on private runtimes or legacy monolith databases.
- **Fail-Safe Degradation:** Missing optional ecosystem modules are reported cleanly as `unavailable` in `/api/modules` and `mile201 doctor --json` without breaking core APIs.
- **Optimistic Concurrency & Path Safety:** Task updates support `expected_version` CAS (`409` on conflict); optional static GUI serving validates resolved paths against traversal.
- **Cross-Platform CI:** Verified via GitHub Actions across `ubuntu-latest`, `windows-latest`, and `macos-latest` on Python 3.10–3.13. Pull requests run there without macOS; the maintainers check them on their own Mac (commit status `schleuse/mac`).

---

## Development & Testing

```bash
pip install -e ".[test]"
python -m ruff check .
python -m pytest -ra -v
python -m compileall -q src tests
python -m pip wheel --no-deps --wheel-dir dist .
```

---

## License

Released under the **MIT License** ([`LICENSE`](LICENSE)).

---

<sub>Idea & review: Geiger · Text assistance: LLM-assisted</sub>

### Showing local snapshot receipts

Set `MILE201_BACKUP_DIR` to an absolute, resolved local directory owned by your backup service. The default source is the current host database. With `MILE201_BACKUP_DATABASES=mile201.db,mile201.scheduler.db` the host requires both receipts. List at most 16 distinct sibling database names including the current host. Leave the directory unset to disable this read-only check.

The snapshot writer must first check the integrity of each copy. Its `<stem>.heartbeat.json` contains exactly `db` (absolute original path), `name` (stem), `snapshot` (`<stem>.YYYYMMDDTHHMMSSZ.db`), `bytes` (positive integer), `integrity` (`ok`) and `utc` (completion time in seconds, UTC offset `+00:00`). The copy must have the recorded size. A receipt expires after 48 hours. A missing, conflicting, stale or redirected receipt keeps the complete set unconfirmed. The authenticated maintenance endpoint returns only the number of sources and the oldest and newest confirmation times. It neither opens the copies nor performs a restore test. Keep that test separate.
