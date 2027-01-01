---
name: skill-hub
description: Manage local skills and Skill+MCP bundles across Antigravity, Claude Code, and Codex using the skill-hub (shub) CLI for catalog discovery, install, uninstall, enable, disable, update, rollback, doctor, bootstrap, and revert.
---

# skill-hub Companion Skill

Use this skill whenever the user wants to inspect, install, uninstall, enable, disable, update, roll back, diagnose, bootstrap, or revert local Skills and Skill+MCP Bundles across **Antigravity (`agy`)**, **Claude Code (`claude`)**, and **Codex (`codex`)**.

## Strict Security & Zero-Trust Redlines

1. **NEVER bypass `skill-hub` / `shub`**:
   - Do NOT hand-edit host configuration files (`~/.gemini/config/skills.json`, `~/.gemini/config/mcp_config.json`, `~/.claude.json`, `~/.codex/config.toml`).
   - Do NOT manually create, edit, or delete links/junctions in `~/.skill-hub/mounts/`, `~/.claude/skills/`, `~/.codex/skills/`, or `~/.agents/skills/`.
   - Do NOT hand-edit `~/.skill-hub/state.json` or `~/.skill-hub/installed/`.
2. **NEVER read, dump, or print secrets or host auth files**:
   - Do NOT read or display raw contents of `~/.claude.json`, API keys, access tokens, cookies, or environment variable values.
   - Only check environment variable presence via `skill-hub doctor` (boolean check only).
3. **NEVER bypass exit code `3` (`CONFLICT`) or `4` (`DIVERGED`)**:
   - `skill-hub` intentionally has no `--force` overwrite mode. If a conflict (including `user_home` ledger binding mismatch) or external drift is reported, stop and explain the exact path/entry to the user.
4. **Require explicit user approval for high-impact mutations**:
   - Always preview with `--dry-run` first when running `bootstrap` or `revert`.
   - Never pass `--yes` to `bootstrap` or `revert`, and never pass `--apply-third-party --confirm-sha <40hex>` to `update`, without explicit user confirmation in the current conversation.
5. **Scope boundary**:
   - `skill-hub` manages **Skills** (Type 1) and **Skill+MCP Bundles** (Type 2) only.
   - It does NOT manage global or project rule files (`AGENTS.md` / `CLAUDE.md`). Use a standalone skill such as `rules-manager` for rules management.

## CLI Invocation & Global Options

Prefer `skill-hub` or short alias `shub` when installed on `PATH`. When falling back to `python -m skill_hub`, the package must either be installed in that Python environment or run with `PYTHONPATH=<repo>/src`:

- **Linux / macOS**: `PYTHONPATH="<repo>/src" python3 -B -m skill_hub ...`
- **Windows (PowerShell 5.1, offline-safe source run)**:
  ```powershell
  $env:UV_NO_PROJECT = "1"; $env:PYTHONPATH = "<repo>\src"
  uv run --python 3.11 python -B -m skill_hub ...
  ```

Global options are accepted **before or after** any subcommand:

- `--hub-home PATH`: override `SKILL_HUB_HOME` / `~/.skill-hub`
- `--user-home PATH`: override `HOME` / `USERPROFILE` (sandbox isolation; once `<hub_home>/state.json` is non-empty, `user_home` is bound and mismatches abort with exit `3` `CONFLICT`)
- `--catalog PATH`: override the default portable `<repo_root>/catalog.toml` (which references `skill-hub` and `rules-manager` via portable HTTPS Git URLs; for offline/fixture testing, instantiate `tests/fixtures/test-catalog.toml` with temporary `file://` Git repos and pass `--catalog`)
- `--json`: emit stable JSON envelope `{"schema_version": 1, "command": "...", "ok": true|false, "results": ..., "errors": [...]}` (prefer `--json` when parsing output programmatically)

## Commands

Transaction atomicity is guaranteed per **`(unit, host)`** pair: a failure on one `(unit, host)` rolls back cleanly without corrupting already-committed pairs (multi-target runs may exit `12` `PARTIAL`; `9` and `4` take precedence over `12`).

### 1. Discovery & Inventory (`list`, `catalog`, `check`)
- List capabilities currently tracked in `<hub_home>/state.json` (type, mode `installed|dev`, short commit, per-host status `enabled|disabled|diverged|broken`):
  ```bash
  shub list
  shub list --host agy,claude,codex --json
  ```
- Inspect available capabilities in `catalog.toml` alongside OS compatibility (`platforms`, `supported`) and local install status (read-only):
  ```bash
  shub catalog
  shub catalog --type bundle --tag core
  ```

- Check a local folder before registering it (read-only; same rules as `install`; lists every problem with its file; never builds). `--type` is detected from `skill-bundle.toml`, and `--name` defaults to the folder name:
  ```bash
  shub check /path/to/folder --json
  shub check /path/to/folder --trust third_party
  ```

### 2. Lifecycle (`install`, `uninstall`)
- Install a capability (omit `--to` to intersect catalog hosts with locally detected hosts; use `--dry-run` to preview; for changing an installed `third_party` capability's source, pass `--apply-third-party --confirm-sha <40hex>` only after explicit user approval):
  ```bash
  shub install <name> --dry-run
  shub install <name> --to agy,claude,codex
  shub install <third-party-name> --to agy --apply-third-party --confirm-sha <40-hex-sha>
  ```
- Opt-in local development mode (`--dev LOCAL_PATH`): never mutates `LOCAL_PATH`, never auto-builds unless `--build` is explicitly passed, and never deletes `LOCAL_PATH` on `uninstall` or `revert`:
  ```bash
  shub install <name> --dev /path/to/local/repo --to agy
  shub install <name> --dev /path/to/local/repo --build --to agy
  ```
- Uninstall from specific hosts or completely (removes unit from `state.json` and enforces mandatory cleanup of unreferenced revisions when 0 hosts remain; if a revision directory is locked and cannot be removed, `pending_cleanup` is persisted and the command exits `9` `RECOVERY_REQUIRED`):
  ```bash
  shub uninstall <name> --from codex --dry-run
  shub uninstall <name>
  ```

### 3. Activation Toggle (`enable`, `disable`)
- Temporarily deactivate without deleting revisions (atomically removes Skill links and unregisters MCP servers per `(unit, host)`, keeping `spec_snapshot` in `state.json`):
  ```bash
  shub disable <name> --host agy,claude,codex
  ```
- Re-activate from `spec_snapshot` (re-runs zero-trust conflict preflight first):
  ```bash
  shub enable <name> --host agy,claude,codex
  ```

### 4. Updates, Supply-Chain Review & Rollback (`update`, `rollback`)
- Own capabilities (`trust = "own"`): preview first and summarize the changes for the user, then update. Units without changes are skipped. Otherwise resolves latest commit on `ref` (or pinned `commit`), builds into a new immutable revision directory, switches each enabled `(unit, host)` atomically, keeps the replaced version as the single previous one, and GCs older revisions (deferring locked revisions into `deferred_gc` for later retry):
  ```bash
  shub update <name> --dry-run
  shub update <name>
  shub update --all
  ```
- Third-party capabilities (`trust = "third_party"`): **strict two-step review**. Step 1 inspects diff in isolation without modifying active mounts (exit `0`). Step 2 applies ONLY after explicit user review and confirmation of the exact 40-hex commit SHA:
  ```bash
  shub update <third-party-name>
  # After explicit user approval of the diff and SHA:
  shub update <third-party-name> --apply-third-party --confirm-sha <40-hex-sha>
  ```
- Return to the previous version when a new one misbehaves (offline, per host; repeat to switch back). `update` then reports `held` for the rejected version until the unit changes again. Separate programs and data written by a skill are not rolled back:
  ```bash
  shub rollback <name> --dry-run
  shub rollback <name>
  ```

### 5. Diagnostics & Smoke Verification (`doctor`)
- Strictly read-only static health check returning per-`(unit, host)` `PASS`/`FAIL` results and structured `errors` (`code: 8`, `kind: "DOCTOR_FAILED"`): broken links, host shadowing (AGY `config/skills/` vs `skills.json`, Codex `~/.agents/skills/` vs `~/.codex/skills/`), `diverged` managed configs (including read-only Claude structural `entry_sha256` over non-secret fields), missing build artifacts, missing `requires_cli`, boolean `env_vars` presence, secret lint, and unresolved `pending_tx` or `pending_cleanup`:
  ```bash
  shub doctor
  shub doctor --unit <name> --host agy --json
  ```
- Live MCP protocol smoke check (`initialize` `2025-11-25` -> `notifications/initialized` -> `tools/list`; never invokes business tools or prints auth headers):
  ```bash
  shub doctor --mcp-smoke --smoke-timeout 5
  ```

### 6. Onboarding & Full Rollback (`bootstrap`, `revert`)
- Guided machine bootstrap (without `--select`/`--all-default`, lists catalog guidance without mutating; capabilities restricted by `platforms` to another OS are skipped cleanly with `action: "skip"`):
  ```bash
  shub bootstrap
  shub bootstrap --select skill-hub,rules-manager --to agy,claude --dry-run
  shub bootstrap --all-default --to agy,claude,codex --yes
  ```
- **Post-bootstrap discovery (read-only)**: After `bootstrap --yes` and `doctor` succeed, proactively present (1) any remaining uninstalled opt-in capabilities from `shub catalog` and (2) when `rules-manager` is installed, its read-only `rulesctl.py list` preset table (global + project presets with token budgets and characteristics) so the user discovers available presets without having to ask; wait for explicit confirmation before installing opt-in units or applying any preset.
- Full zero-residue rollback: strictly runs `user_home` binding check (exit `3`) -> full read-only `DIVERGED` preflight across all managed and `pending_tx` targets (exit `4`, zero writes, no lock creation/recovery) -> lock & re-verify -> recover `pending_tx` -> uninstall all units -> mandatory GC of `deferred_gc` & `pending_cleanup` (exit `9` if any managed directory stays locked; deletes `state.json` only when zero residue remains):
  ```bash
  shub revert --dry-run
  shub revert --yes
  ```

## Exit Code Handling Guide

| Code | Label | Meaning | Required Agent Action |
| ---: | --- | --- | --- |
| `0` | `OK` | Success / idempotent no-op / third-party diff shown | Summarize result cleanly |
| `1` | `INTERNAL` | Internal or unexpected I/O error | Report error details; do not force manual edits |
| `2` | `INVALID` | Usage, argument, or schema validation error | Fix flags or report invalid `catalog.toml` / `skill-bundle.toml` field |
| `3` | `CONFLICT` | Zero-trust naming collision, external shadowing, or `user_home` binding mismatch | Report conflicting host item or `user_home` mismatch; ask user how to proceed |
| `4` | `DIVERGED` | Managed config/link externally modified (including Claude structural drift) | Stop immediately; explain drift; never overwrite |
| `5` | `SECURITY` | Security/trust policy rejection (missing SHA, third-party build/stdio, secret literal, path traversal, unsupported host auth) | Explain security violation; do not work around security gates |
| `6` | `FAILED` | Fetch, build, or `(unit, host)` transaction failed and rolled back cleanly | Inspect stderr/JSON errors; fix root cause before retrying |
| `7` | `HOST_ERROR` | Host CLI missing/incompatible (e.g. `claude`) or non-empty host config corrupt | Inform user to install CLI or repair host config syntax |
| `8` | `DOCTOR_FAILED` | `doctor` reported `FAIL` or `--mcp-smoke` failed | Report exact failing `(unit, host)` checks and remediation steps |
| `9` | `RECOVERY_REQUIRED` | Incomplete rollback (`pending_tx`) or mandatory cleanup blocked (`pending_cleanup`) | Inspect `doctor --json` (read-only), clear file locks/permissions, then let next mutating command or `revert --yes` recover |
| `12` | `PARTIAL` | Multi-target partial success (some `(unit, host)` succeeded, others cleanly failed; `9` and `4` take precedence) | Report per-`(unit, host)` outcomes clearly from `--json` results |
