# Frozen Contract: CLI, Transactions & Exit Codes (`skill-hub` v1)

> S1 Frozen (Read-Only during S2).

## 1. Entrypoints & Global Options
- CLI names: `skill-hub` and short alias `shub` (via `pyproject.toml`), plus `python -m skill_hub`.
- Global/common options (accepted before OR after subcommand):
  - `--hub-home PATH` (overrides `SKILL_HUB_HOME` / `~/.skill-hub`)
  - `--user-home PATH` (overrides `HOME`/`USERPROFILE` for sandbox testing)
  - `--catalog PATH` (defaults to `<repo_root>/catalog.toml`)
  - `--json` (outputs stable JSON envelope: `{"schema_version": 1, "command": "<cmd>", "ok": true|false, "results": ..., "errors": [...]}`; NEVER leaks secret values or raw host auth files)

## 2. Commands (6 Core Operation Groups, 11 Subcommands)
1. `list [--host agy,claude,codex]`
   - Lists ONLY capabilities present in `<hub_home>/state.json`, their type, mode (`installed`|`dev`), short commit, per-host status (`enabled`|`disabled`|`diverged`|`broken`), and, when a previous version is kept, its short commit (`previous`) and `rolled_back` (`bool`).
2. `catalog [--type skill|bundle] [--tag TAG]`
   - Read-only listing of `catalog.toml` entries with `platforms` (`null` for all), `supported` (`bool`), and local installed status.
3. `install <name> [--to agy,claude,codex] [--dev LOCAL_PATH] [--build] [--dry-run]`
   - Rejects unsupported `platforms` immediately (exit `2`, before lock/recover/clone/preview, zero writes). Without `--to`: intersects capability's `hosts` with locally detected hosts (error if 0 detected). With `--to`: explicit hosts required.
   - `--dev LOCAL_PATH`: opt-in only, snapshots or links local path cleanly without modifying it, NEVER auto-builds unless `--build` is explicitly passed, NEVER deletes `LOCAL_PATH` on `uninstall`/`revert`.
   - Idempotent if identical binding is already cleanly installed and non-diverged.
4. `uninstall <name> [--from agy,claude,codex] [--dry-run]`
   - Without `--from`: removes from all bound hosts (including `disabled` ones), removes unit from `state.json`, and cleans up unreferenced revision dirs in `<hub_home>/installed/<name>/` (NEVER deletes `--dev` source dir!). If removing a managed revision dir fails (e.g. file lock), MUST persist `pending_cleanup`, keep `state.json`, and exit `9` (`RECOVERY_REQUIRED`) (D-11).
   - With `--from`: removes only specified hosts; if 0 hosts remain, removes unit from `state.json` and enforces the same mandatory cleanup rule.
5. `enable <name> [--host agy,claude,codex]`
   - Re-runs preflight conflict check (blocks with exit code 3 if external item squatted the name while disabled), then re-mounts Skills + MCP from `state.json`'s `spec_snapshot` (`disabled -> enabled`).
6. `disable <name> [--host agy,claude,codex]`
   - Unified across all 3 hosts: atomically removes Skill links AND unregisters MCP servers from host config, keeping `revisions/<rev_id>/` and sanitized `spec_snapshot` in `state.json` (`enabled -> disabled`).
7. `update [<name> | --all] [--apply-third-party] [--confirm-sha <40hex>] [--dry-run]`
   - Rejects units unsupported on the current OS (`exit 2`, prompting `uninstall`, zero clone; under `--all`, other units still update with `exit 12`).
   - `trust = "own"`: resolves latest commit on `ref` (or pinned `commit`), clones & builds into a NEW immutable `revisions/<new_rev_id>/`, atomically switches each `enabled` host (keeping old rev untouched on any host that fails!), then GCs unreferenced old revisions. The replaced revision stays as that host's single previous version.
     - Compares only the unit's own subtree and source fields. Without changes and with an intact installed copy, reports `action: "unchanged"` and builds nothing. A damaged copy is reinstalled.
     - Each changed host set adds a result with `from`, `to` and `stat`. `--dry-run` also fetches into a temporary directory and adds `diff`, without building or writing to the hub. If the installed commit is no longer available, `stat` says so and the update proceeds. A possible secret in the diff leaves only file names, with the reason in `withheld`.
     - `--confirm-sha` without `--apply-third-party` takes one named own unit and exits `5` if the source has moved on.
     - A version left through `rollback` reports `action: "held"` until the unit's own content changes again.
   - `trust = "third_party"`: fetches pinned SHA into temp/isolated cache, runs secret lint, prints `git diff --stat` + full diff without changing active mounts (exit 0). Only switches revision when explicitly invoked with `--apply-third-party --confirm-sha <40hex>`. `--dry-run` fetches nothing and only reports whether the catalog pin differs.
8. `doctor [--unit <name>] [--host <h>] [--mcp-smoke] [--smoke-timeout 5]`
   - Strictly read-only static checks: unsupported `platforms` on installed units, broken links, shadowing duplicates (including AGY `config/skills/` vs `skills.json`, Codex `~/.agents/skills/` vs `~/.codex/skills/`), `diverged` managed entries/blocks (including Claude structural `entry_sha256` per D-09), missing build artifacts, missing `requires_cli` binaries, missing `env_vars` (`var in os.environ` boolean check ONLY, NEVER print values!), secret lint, unresolved `pending_tx` or `pending_cleanup` (D-11).
   - With `--mcp-smoke`: performs live MCP `initialize` (`2025-11-25`) -> `notifications/initialized` -> `tools/list` check on stdio (single-line JSON-RPC + stdin close + process tree kill on timeout) and Streamable HTTP (`POST`, accepts `application/json` & `text/event-stream`, sends negotiated version/session-id). Never invokes business tools during smoke; never prints raw auth headers.
9. `bootstrap [--select a,b | --all-default] [--to agy,claude,codex] [--yes] [--dry-run]`
   - Without `--select`/`--all-default`: displays catalog items & exits cleanly with selection guidance (in non-interactive mode without `--yes`, previews plan without writing).
   - With `--select` or `--all-default` + `--yes`: installs selected capabilities cleanly (skipping entries whose `platforms` excludes the current OS with `action: "skip", reason: "unsupported_platform"` without aborting the batch) and runs `doctor` at the end.
10. `revert [--yes] [--dry-run]`
    - Requires `--yes` (unless `--dry-run`; `--dry-run` NEVER recovers or writes). Order is strictly: `user_home check (exit 3) -> full read-only DIVERGED preflight across all managed targets and pending_tx targets (exit 4, ZERO writes, no lock creation/recover/save!) -> acquire lock & re-verify -> recover pending_tx -> uninstall all units -> mandatory GC of deferred_gc & pending_cleanup` (D-10, D-11, D-12).
    - Surgically removes `skill-hub` managed blocks/entries (preserving external user entries; restoring 0-byte empty file if `existed_empty=true` and no external entries remain; removing newly created files if `existed_before=false` and no external entries remain). If any managed revision dir cannot be removed, retain `state.json` with `pending_cleanup` and exit `9` (`RECOVERY_REQUIRED`); only delete `state.json` when ZERO residue remains.
11. `rollback <name> [--host agy,claude,codex] [--dry-run]`
    - Returns each host to its previous version without the network, the catalog or a build, keeping its `enabled`/`disabled` status. The replaced version becomes the previous one, so a second `rollback` returns to it.
    - Checks the complete retained revision like `enable` before switching, and uses the same transaction. Exits `2` with zero changes if no selected host, or any host named with `--host`, lacks a previous version. Without `--host`, other hosts report `action: "skip"`.

## 3. Exit Codes (Exact)
- `0`: Success / idempotent no-op / third-party diff displayed
- `1`: Internal / unexpected I/O error
- `2`: Usage, argument, or schema validation error
- `3`: Zero-trust naming conflict or external shadowing (`CONFLICT`)
- `4`: Managed config/link externally modified (`DIVERGED`) — NEVER bypassed (no `--force` overwrite!)
- `5`: Security/trust policy rejection (missing SHA, third-party build/script, secret literal, path traversal, unsupported host auth header)
- `6`: Source fetch, build, or host transaction failed and rolled back cleanly
- `7`: Host CLI missing/incompatible or existing non-empty host config file syntactically corrupt
- `8`: `doctor` reported FAIL or `--mcp-smoke` failed
- `9`: Transaction rollback incomplete or mandatory cleanup (`uninstall`/`revert`) incomplete (`RECOVERY_REQUIRED`; `pending_tx` or `pending_cleanup` retained)
- `12`: Multi-target partial success (when some `(unit, host)` succeeded and others failed cleanly; `9` and `4` take precedence over `12`)

## 4. Transaction & Recovery Rules
- Exclusive file lock `<hub_home>/hub.lock` held for all mutating commands (except read-only `revert` preflight when `hub.lock` does not yet exist, then lock & re-verify per D-10).
- Every mutating command verifies `user_home` binding first (exit 3 on mismatch, D-12). Non-`revert` mutating commands recover `pending_tx` & retry `deferred_gc`/`pending_cleanup` before proceeding (`list`/`doctor` NEVER mutate!). `revert` runs full read-only `DIVERGED` preflight BEFORE `pending_tx` recovery (D-10).
- Order: Install mounts MCP first then Skills (so rollback on Skill failure unregisters MCP cleanly); Uninstall removes Skills first then unregisters MCP.
- Windows links: `_winapi.CreateJunction(target, link)` + `lstat` reparse-tag check + `os.rmdir(link)` ONLY. POSIX: `os.symlink` + `os.unlink`. Safe cleanup of `<hub_home>/installed/` verifies `is_relative_to(installed_root)`, clears read-only bits, and NEVER follows reparse points/symlinks.
