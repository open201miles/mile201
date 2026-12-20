# mile201 Roadmap & Next Steps

## Milestone 1 (Current PR)

- [x] Slim public Python package `mile201` (`pyproject.toml`, `src/mile201/`)
- [x] SQLite WAL state store (`mile201.db`) with `tasks`, `sessions`, `messages`, `modules`, `kv_state`
- [x] FastAPI runtime host (`:8000`) with optional static `gui_dist_dir` serving and `:8081`-compatible control router
- [x] Fail-safe optional adapter probes for public `open201miles` modules (`assistant-core`, `201miles-chat`, `usmc`, `lock-master`, `ticket-master`, `policy-registry`, `201miles-scheduler`, `connectors`)
- [x] CLI (`mile201 init`, `mile201 status`, `mile201 doctor`, `mile201 serve`)
- [x] Showroom overhaul (`README.md`, `README_de.md`, `llms.txt`, `SKILL.md`) and cross-platform CI

## Notes and Schedules

- [x] Personal notes per paired device and managed schedule definitions for the shared GUI
- [ ] Run enabled schedule definitions (the host only manages them so far)
- [ ] Keep notes and role definitions reachable after a browser is paired again

## Roles

- [x] Roles of installed modules, versioned role definitions and role chat per paired device
- [x] Agent profiles from a saved role
- [x] Run a configured agent on one assigned task, with a check of its role rights before each start
- [ ] Agent runs: abort, retries, several tasks per start, tools in `full` mode (each needs its own rights check)
- [ ] Unknown fields in a profile's `execution` are dropped without a message. The GUI sends the whole role execution plus instance fields there, so refusing them needs a field list agreed with `201miles-universal-gui` first

## Next Milestones (Follow-up Repositories)

- [ ] `open201miles/201miles-bundles`: add the `marker` bundle referencing `module:mile201` as `runtime.host` + `201miles-universal-gui` + Ring-1 core modules, and update `modules.catalog.json` URLs to `open201miles`
- [ ] `open201miles/201miles-adaptive-installer`: register `mile201` as default `runtime.host` adapter in lifecycle tooling and remove legacy private pins
- [ ] `open201miles/201miles-bundles`: offer `llm-note` as an optional module of `marker`, so installations get the notes page
- [ ] `open201miles/201miles-universal-gui`: show the notes, schedules and roles pages in the mile201 menu from `pages` in `/api/gui/capabilities`, open role chats from a saved role, and show the names of agent profiles on the agents page
- [ ] `open201miles/201miles-universal-gui` + `open201miles/201miles-tray`: align capability/brand endpoints and ship unified MSIX/WACK desktop packaging
