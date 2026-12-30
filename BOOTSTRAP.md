# `skill-hub` Cross-Machine Bootstrap & Operations Guide

`skill-hub` (short alias: `shub`) is a zero-dependency Python 3.11+ local manager for **Type 1 Standalone Skills** and **Type 2 Skill+MCP Bundles** across **Antigravity (`agy`)**, **Claude Code (`claude`)**, and **Codex (`codex`)**.

This document is the single authoritative runbook for onboarding a new machine, migrating environments, running health checks and offline/live verification, and performing clean rollbacks.

---

## 1. Architecture & Scope Boundaries

### What `skill-hub` Manages
- **Type 1 Standalone Skills** (`type = "skill"`): directories containing `SKILL.md` with valid frontmatter (`name` matching `^[a-z0-9][a-z0-9_-]{0,62}$`).
- **Type 2 Skill+MCP Bundles** (`type = "bundle"`): repositories containing `skill-bundle.toml`, one or more `skills/`, optional local `[build]` steps (for `trust = "own"` only), and one or more `mcp_servers` (`stdio` or Streamable HTTP `http`). Rendered host MCP IDs always use the deterministic namespace `shub-<unit>--<name>`.
- **Portable Default Catalog (`catalog.toml`)**: The repository's default `catalog.toml` is portable across Windows, Linux, and macOS and references core capabilities (`skill-hub` and `rules-manager`) via portable HTTPS Git URLs (customize URLs for your fork/remotes, or override at runtime with `--catalog PATH`).
- **Local Non-Git Ledger**: `<hub_home>/state.json` (default `~/.skill-hub`, overridable via `SKILL_HUB_HOME` or `--hub-home`), immutable revision directories `<hub_home>/installed/<unit>/revisions/<rev_id>/` (pre-allocated before build so `.venv` paths are permanent and never renamed), and exclusive mutation lock `<hub_home>/hub.lock`.

### What `skill-hub` Deliberately Does NOT Manage
- **Agent Rules (`AGENTS.md` / `CLAUDE.md`)**: `skill-hub` has zero built-in rules engine. Manage rules with an ordinary standalone skill such as `rules-manager`.
- **Host Auth & Secrets**: `skill-hub` never stores, prints, or copies API keys, tokens, cookies, or host credential files. Claude's `~/.claude.json` is never copied, backed up, or written directly; for `agy` and `codex`, active transactions use surgical non-secret span-diff rollback journals strictly under `<hub_home>/installed/.tx/<id>-<key>.json` (never copying external user settings or secrets), which are cleaned up on commit, rollback, or `revert`.
- **Shared `~/.agents/skills/`**: `skill-hub` never writes to `~/.agents/skills/`; Codex skills stay strictly private under `~/.codex/skills/`.

### Host Integration Map

| Host | Skills Mount Path | MCP Registration Mechanism | Shadowing & Safety Rules |
| --- | --- | --- | --- |
| `agy` | `<hub_home>/mounts/agy/skills/<skill>` registered in `~/.gemini/config/skills.json` as `{"entries": [{"path": "<hub_home>/mounts/agy/skills"}]}` | `~/.gemini/config/mcp_config.json` (`serverUrl` for HTTP, `command`/`args` for stdio, `"disabled": false`) | Checks `~/.gemini/config/skills/` and other `skills.json` entries for duplicates; preserves 0-byte / whitespace-only empty JSON baselines |
| `claude` | `~/.claude/skills/<skill>` | Exclusively via `claude mcp add-json -s user <id> -` (stdin) and `claude mcp remove -s user <id>` | **NEVER writes or backs up `~/.claude.json`**; external servers are inspected by key only for collision checks; owned `shub-<unit>--<name>` IDs use read-only structural `entry_sha256` over non-secret fields (`type`, `command`, `args`, `url`, sorted `env` key names — never values or headers) |
| `codex` | `~/.codex/skills/<skill>` | EOF managed block `# >>> skill-hub:managed:start` .. `# <<< skill-hub:managed:end` in `~/.codex/config.toml` | Never writes `~/.agents/skills/`; checks `~/.agents/skills/<skill>` for shadowing; preserves 0-byte / whitespace-only empty TOML baselines |

---

## 2. Prerequisites & Running `skill-hub`

### Requirements
- **Python 3.11+** (pure standard library only, including `tomllib` — zero third-party PyPI runtime dependencies).
- **`git`** on `PATH`.
- Target host CLIs/directories as applicable (for `claude` MCP management, `claude` must be installed and discoverable on `PATH`).

### Windows (PowerShell 5.1+)
PowerShell 5.1 does not support `&&` or `||`; separate commands with `;` and check `$LASTEXITCODE`.

1. Verify `uv`, Python 3.11, and `git`:
   ```powershell
   uv --version; uv run --no-project --python 3.11 python --version; git --version
   ```
2. Run directly from the repository root without global installation (**always set `UV_NO_PROJECT=1` and `PYTHONPATH`** so offline runs inside the repo never attempt to create a `.venv` or download `setuptools` from PyPI):
   ```powershell
   $env:UV_NO_PROJECT = "1"
   $env:PYTHONPATH = (Join-Path (Get-Location).Path "src")
   uv run --python 3.11 python -B -m skill_hub catalog
   ```
3. Optional: install `skill-hub` and `shub` entrypoints locally when network or local build wheel is available:
   ```powershell
   uv tool install --python 3.11 --editable (Get-Location).Path
   shub --help
   ```
4. **Windows Link Semantics**:
   - Directory links use NTFS Junctions via `_winapi.CreateJunction(target, link)` — no Administrator privilege or Windows Developer Mode is required.
   - Removal strictly verifies the reparse-point tag via `lstat` and uses `os.rmdir(link)` only, guaranteeing target files are never deleted or traversed.

### Linux / macOS (`bash` / `zsh`)
1. Verify Python 3.11+ and `git`:
   ```bash
   python3 --version && git --version
   ```
2. Run directly from the repository:
   ```bash
   PYTHONPATH="$PWD/src" python3 -B -m skill_hub catalog
   ```
3. Optional: install `skill-hub` and `shub` entrypoints:
   ```bash
   uv tool install --python 3.11 --editable "$PWD"
   # or inside a Python 3.11+ environment with setuptools available:
   python3 -m pip install --no-build-isolation --no-deps -e "$PWD"
   shub --help
   ```
4. **POSIX Link Semantics**:
   - Directory links use `os.symlink` and are removed exclusively with `os.unlink`.

---

## 3. Zero-Trust Security & Transaction Guardrails

1. **Zero-Trust Naming Conflicts & `user_home` Ledger Binding (`CONFLICT`, exit `3`)**:
   - Before mounting any skill or MCP server, `skill-hub` checks whether an unmanaged skill directory, shadow directory (AGY `config/skills/`, Codex `~/.agents/skills/`), or MCP server ID already exists.
   - **Ledger `user_home` binding**: Whenever `<hub_home>/state.json` is non-empty (`units`, `host_baselines`, `pending_tx`, `deferred_gc`, or `pending_cleanup`), `state.json` binds to the canonical resolved `user_home` path. Invoking any mutating command against that ledger with a different resolved `--user-home` aborts immediately with exit `3` (`CONFLICT`) and zero writes. Binding clears only after a clean zero-residue `revert`.
2. **External Modification Guard (`DIVERGED`, exit `4`)**:
   - Managed **links** (Skills) are verified by link type (NTFS Junction on Windows / POSIX symlink) plus `os.readlink()` target path; managed **config files, AGY JSON entries, Codex managed blocks, and Claude owned structural fields** (`type`, `command`, `args`, `url`, sorted `env` key names — never secret values or headers) are verified by SHA-256.
   - If a user or external tool modifies a managed link or entry, `skill-hub` refuses to overwrite it (`DIVERGED`, exit `4`). There is intentionally **no `--force` flag**.
3. **Third-Party Supply-Chain Security (`SECURITY`, exit `5`)**:
   - `trust = "third_party"` entries in `catalog.toml` MUST pin a lowercase 40-hex `commit` SHA and MUST NOT specify `ref`.
   - `third_party` bundles are forbidden from declaring `[build]` steps or executing local `stdio` scripts.
   - `update` for `third_party` is strictly two-phase: first inspects diff in isolation without switching active mounts (exit `0`), and only switches when explicitly invoked with `--apply-third-party --confirm-sha <40hex>`.
4. **Secret Lint & Credential Boundaries (`SECURITY`, exit `5`)**:
   - Rejects token-like values (`ghp_`, `sk-`, `AIza`, `Bearer `, JWTs, high-entropy `>= 32`-char strings) and sensitive key names (`secret`, `token`, `key`, `pass`, `password`, `auth`, `cookie`, `credential`, `private`) in `static_env`, `static_headers`, or URLs.
   - `bearer_token_env_var` on HTTP MCP servers is supported on `codex` and fails closed (exit `5`) on `agy` and `claude`.
   - `doctor` checks required `env_vars` via `var in os.environ` (boolean only) and never logs or prints secret values.
5. **0-Byte & Whitespace-Only Host File Preservation**:
   - Existing 0-byte or whitespace-only host configs (`skills.json`, `mcp_config.json`, `config.toml`) are recorded as `existed_before=true, existed_empty=true` and treated as valid empty configs (never corrupt).
   - On `revert`, if no external entries remain, `existed_empty=true` files are restored to exact 0 bytes, and `existed_before=false` newly created files are removed.
6. **Per-`(unit, host)` Transaction Atomicity, Locking & Mandatory Cleanup**:
   - **Atomicity unit**: Each **`(unit, host)`** binding is executed as an atomic transaction with write-ahead logging (`pending_tx`). Multi-target commands (`install --to a,b`, `update --all`, `bootstrap`) execute per `(unit, host)` pair; if some pairs succeed while others fail cleanly, the CLI reports all outcomes and exits `12` (`PARTIAL`), with `9` (`RECOVERY_REQUIRED`) and `4` (`DIVERGED`) taking precedence over `12`.
   - **Mount / unmount order**: Install mounts **MCP first, then Skills**; uninstall removes **Skills first, then MCP** so partial failures roll back cleanly.
   - **Locking & recovery**: Mutating commands verify `user_home` binding first (exit `3`), acquire `<hub_home>/hub.lock`, and (for non-`revert` mutations) recover any `pending_tx` and retry `deferred_gc`/`pending_cleanup` before proceeding. `list` and `doctor` never mutate.
   - **Mandatory cleanup vs deferred GC**: Only `update` may defer old locked revision cleanup into `deferred_gc` (retried on later mutations). If `uninstall` or `revert` cannot delete a managed revision directory (e.g. a Windows file lock), it MUST persist `pending_cleanup`, retain `state.json`, and exit `9` (`RECOVERY_REQUIRED`).
   - **`revert` preflight-first order**: `revert --yes` strictly executes: `user_home check (exit 3)` -> `full read-only DIVERGED preflight across all managed and pending_tx targets (exit 4, ZERO writes, no lock creation/recovery)` -> `acquire lock & re-verify` -> `recover pending_tx` -> `uninstall all units` -> `mandatory GC of deferred_gc & pending_cleanup`. `state.json` is deleted only when zero residue remains.

---

## 4. Complete CLI Reference

### Entrypoints & Global Options
Entrypoints: `skill-hub`, `shub`, or `python -m skill_hub` (with package installed or `PYTHONPATH=<repo>/src`).

Global options may appear **before or after** any subcommand:

| Option | Description |
| --- | --- |
| `--hub-home PATH` | Override `SKILL_HUB_HOME` / `~/.skill-hub` |
| `--user-home PATH` | Override `HOME` / `USERPROFILE` (for sandbox isolation) |
| `--catalog PATH` | Override default portable `<repo_root>/catalog.toml` |
| `--json` | Emit stable JSON envelope: `{"schema_version": 1, "command": "<cmd>", "ok": true|false, "results": ..., "errors": [...]}` |

### 6 Core Operation Groups (10 Subcommands)

| Group | Command | Purpose |
| --- | --- | --- |
| 1. Discovery | `list [--host agy,claude,codex]` | List capabilities recorded in `<hub_home>/state.json` with type, mode (`installed\|dev`), short commit, and per-host status (`enabled\|disabled\|diverged\|broken`) |
| 1. Discovery | `catalog [--type skill\|bundle] [--tag TAG]` | Read-only catalog listing from `catalog.toml` with local installed status |
| 2. Lifecycle | `install <name> [--to agy,claude,codex] [--dev LOCAL_PATH] [--build] [--apply-third-party --confirm-sha <40hex>] [--dry-run]` | Install capability per `(unit, host)` (default `--to` intersects capability hosts with detected hosts); `--dev` opts into local source without modifying it, builds only with `--build`, and never deletes `LOCAL_PATH`; `--apply-third-party --confirm-sha <40hex>` explicitly confirms third-party source changes |
| 2. Lifecycle | `uninstall <name> [--from agy,claude,codex] [--dry-run]` | Remove from specified hosts (or all hosts if omitted); when 0 hosts remain, removes state entry and enforces mandatory revision cleanup (`pending_cleanup` + exit `9` if locked) |
| 3. Activation | `enable <name> [--host agy,claude,codex]` | Re-run conflict preflight and re-mount Skills + MCP from `spec_snapshot` (`disabled -> enabled`) |
| 3. Activation | `disable <name> [--host agy,claude,codex]` | Atomically unlink Skills and unregister MCP per `(unit, host)` while keeping revisions and `spec_snapshot` (`enabled -> disabled`) |
| 4. Updates | `update [<name> \| --all] [--apply-third-party --confirm-sha <40hex>] [--dry-run]` | Update `own` capabilities into a new immutable revision + per-`(unit, host)` atomic switch + GC (`deferred_gc` on locked old revs); inspect `third_party` diff safely before explicit SHA-confirmed apply |
| 5. Diagnostics | `doctor [--unit <name>] [--host <h>] [--mcp-smoke] [--smoke-timeout 5]` | Read-only static verification returning per-`(unit, host)` `PASS`/`FAIL` and structured `DOCTOR_FAILED` errors; with `--mcp-smoke`, performs live MCP `initialize` (`2025-11-25`) -> `notifications/initialized` -> `tools/list` without calling business tools |
| 6. Onboarding | `bootstrap [--select a,b \| --all-default] [--to agy,claude,codex] [--yes] [--dry-run]` | Guided machine onboarding; runs `doctor` after installing selected capabilities |
| 6. Rollback | `revert [--yes] [--dry-run]` | `user_home` check -> read-only `DIVERGED` preflight -> lock & re-verify -> recover `pending_tx` -> uninstall all units -> mandatory GC (`--dry-run` never recovers or writes) |

### Exit Codes (Exact)

| Exit Code | Label | Meaning |
| ---: | --- | --- |
| `0` | `OK` | Success / idempotent no-op / third-party diff displayed |
| `1` | `INTERNAL` | Internal or unexpected I/O error |
| `2` | `INVALID` | Usage, argument, or schema validation error (including unknown TOML keys) |
| `3` | `CONFLICT` | Zero-trust naming conflict, external shadowing, or `user_home` ledger binding mismatch |
| `4` | `DIVERGED` | Managed config/link externally modified (including Claude structural drift) — never bypassed |
| `5` | `SECURITY` | Security/trust policy rejection (missing SHA, third-party build/stdio script, secret literal, path traversal, unsupported host auth header) |
| `6` | `FAILED` | Source fetch, build, or `(unit, host)` transaction failed and rolled back cleanly |
| `7` | `HOST_ERROR` | Host CLI missing/incompatible or existing non-empty host config syntactically corrupt |
| `8` | `DOCTOR_FAILED` | `doctor` reported `FAIL` or `--mcp-smoke` failed |
| `9` | `RECOVERY_REQUIRED` | Transaction rollback incomplete (`pending_tx`) or mandatory cleanup (`uninstall`/`revert`) incomplete (`pending_cleanup` retained) |
| `12` | `PARTIAL` | Multi-target partial success (some `(unit, host)` succeeded while others failed cleanly; `9` and `4` take precedence over `12`) |

---

## 5. New Machine Bootstrap Workflow

### Step 1: Clone Repository
```bash
git clone <your-skill-hub-repo-url> skill-hub
cd skill-hub
```

### Step 2: Inspect the Portable Default Catalog (Read-Only)
The default `catalog.toml` ships with portable HTTPS Git URLs for `skill-hub` and `rules-manager` (or pass `--catalog /path/to/custom-catalog.toml`):
```bash
shub catalog
```
Or view bootstrap guidance without making any writes:
```bash
shub bootstrap
```

### Step 3: Preview Your Selected Manifest (`--dry-run`)
Choose explicit capabilities with `--select` (or use `--all-default` for items marked `default_bootstrap = true`):
```bash
shub bootstrap --select skill-hub,rules-manager --to agy,claude,codex --dry-run
```
Omitting `--to` automatically intersects each capability's allowed hosts with the hosts detected locally on this machine.

### Step 4: Execute Bootstrap (`--yes`)
```bash
shub bootstrap --select skill-hub,rules-manager --to agy,claude,codex --yes
```
`bootstrap` installs each selected `(unit, host)` cleanly and automatically executes `doctor` at the end.

### Step 5: Verify Installed Inventory & Environment Variables
```bash
shub list
shub doctor --json
```
If any bundle fails `doctor` with `Required variable missing: <NAME>`, set that variable in your shell profile or secret manager externally — never store credentials in `catalog.toml` or `skill-bundle.toml` — and re-run `shub doctor`.

### Step 6: Post-Bootstrap Guided Discovery (Read-Only Menus for the User)
After `bootstrap` and `doctor` succeed, proactively surface both opt-in menus so the user never has to remember what exists or inspect source files:
1. **Opt-in catalog capabilities**: Show any not-yet-installed capabilities from `shub catalog` (e.g., `intake-router`, `verify`, `repo-docs`) with their descriptions and ask whether the user wants to install any of them now.
2. **Selectable rule presets (when `rules-manager` is installed)**: Run `rules-manager`'s read-only `rulesctl.py list` and present all available **global** and **project** rule presets (`id`, `scope`, `token_estimate`, summary, characteristics) so the user immediately knows they can pick a preset. **Never** auto-apply a rule preset or install opt-in capabilities without explicit user confirmation.

### Optional: Local Development Mode (`--dev`)
To test a local Skill or Bundle repository without committing or pushing:
```bash
# Snapshot local repo into an isolated revision without running [build]
shub install my-bundle --dev /path/to/my-bundle --to agy

# Snapshot local repo and explicitly opt in to running [build] steps inside the revision
shub install my-bundle --dev /path/to/my-bundle --build --to agy
```
`--dev` installs an **isolated snapshot** under `<hub_home>/installed/<unit>/revisions/<rev_id>/` without mutating your `LOCAL_PATH`. If you later edit files or build artifacts manually in your original development directory, re-run `shub install my-bundle --dev /path/to/my-bundle` (adding `--build` if you want `skill-hub` to execute `[build]` steps) or `shub update my-bundle` so the new revision ingests the updated files and build artifacts. `uninstall` and `revert` remove only host mounts and state ledger entries; your `--dev` source directory is never deleted.

---

## 6. Health Checks, Offline Fixture Verification & Live Host Acceptance

### Routine Health Check
```bash
# Fast read-only static checks (links, shadowing, drift, Claude structural SHA,
# artifacts, CLI deps, env presence, secret lint, pending_tx, pending_cleanup)
shub doctor --json

# Live MCP protocol smoke check (stdio + Streamable HTTP)
shub doctor --mcp-smoke --smoke-timeout 5
```

### Offline / Fixture Sandbox Verification (Instantiating `test-catalog.toml`)
`tests/fixtures/test-catalog.toml` is a **template** with placeholder URLs (`file:///__FIXTURE_SKILL_REPO__`, `file:///__FIXTURE_STDIO_REPO__`, `file:///__FIXTURE_HTTP_REPO__`). For offline or fixture sandbox testing, you MUST instantiate all 3 fixtures into temporary local `file://` Git repos, generate a concrete catalog file, pass `--catalog`, and start `fixture-http-bundle/server.py` before running `--mcp-smoke`.

#### Linux / macOS (`bash`)
```bash
WORK="$(mktemp -d /tmp/shub-sandbox.XXXXXX)"
REPO="$PWD"

# 1. Create temporary local Git repos for all 3 fixtures + local rules-manager skill
RULES_MANAGER_SRC="${RULES_MANAGER_SRC:-$(dirname "$REPO")/skills/rules-manager}"
for pair in \
  "fixture-skill:skill" \
  "fixture-stdio-bundle:stdio" \
  "fixture-http-bundle:http"; do
  src="${pair%%:*}"; tag="${pair##*:}"
  cp -r "$REPO/tests/fixtures/$src" "$WORK/$tag-repo"
  git -C "$WORK/$tag-repo" init -b main -q
  git -C "$WORK/$tag-repo" config user.email "test@example.invalid"
  git -C "$WORK/$tag-repo" config user.name "Fixture"
  git -C "$WORK/$tag-repo" add -A
  git -C "$WORK/$tag-repo" commit -m "init" -q
done
cp -r "$RULES_MANAGER_SRC" "$WORK/rules-repo"
rm -rf "$WORK/rules-repo/.git"
git -C "$WORK/rules-repo" init -b main -q
git -C "$WORK/rules-repo" config user.email "test@example.invalid"
git -C "$WORK/rules-repo" config user.name "Fixture"
git -C "$WORK/rules-repo" add -A
git -C "$WORK/rules-repo" commit -m "init" -q

# 2. Instantiate test-catalog.toml with concrete file:// URIs + rules-manager entry
python3 - "$REPO/tests/fixtures/test-catalog.toml" "$WORK" <<'PY'
import pathlib, sys
tpl, work = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
text = tpl.read_text(encoding="utf-8")
for token, folder in (
    ("file:///__FIXTURE_SKILL_REPO__", "skill-repo"),
    ("file:///__FIXTURE_STDIO_REPO__", "stdio-repo"),
    ("file:///__FIXTURE_HTTP_REPO__", "http-repo"),
):
    text = text.replace(token, (work / folder).resolve().as_uri())
rules_uri = (work / "rules-repo").resolve().as_uri()
text += f"""
[capabilities.rules-manager]
type = "skill"
trust = "own"
description = "Curated global and project rules manager skill."
tags = ["rules", "skill"]
default_bootstrap = false

[capabilities.rules-manager.source]
kind = "git"
url = "{rules_uri}"
ref = "main"
skill_name = "rules-manager"
"""
(work / "catalog.toml").write_text(text, encoding="utf-8")
PY

# 3. Start the loopback Streamable HTTP fixture server
python3 -B "$REPO/tests/fixtures/fixture-http-bundle/server.py" --port 18765 >"$WORK/http.log" 2>&1 &
HTTP_PID=$!

# 4. Run full isolated sandbox lifecycle (including rules-manager + fixture-http-bundle + --mcp-smoke)
SHUB=(env PYTHONPATH="$REPO/src" python3 -B -m skill_hub \
  --user-home "$WORK/home" --hub-home "$WORK/hub" --catalog "$WORK/catalog.toml")
"${SHUB[@]}" bootstrap --select fixture-skill,rules-manager,fixture-stdio-bundle,fixture-http-bundle --to agy,codex --yes
"${SHUB[@]}" doctor --mcp-smoke --smoke-timeout 5 --json
"${SHUB[@]}" revert --yes

# 5. Stop HTTP fixture server and clean up sandbox
kill "$HTTP_PID" 2>/dev/null || true
rm -rf "$WORK"
```

#### Windows (PowerShell 5.1, run from the `skill-hub` repository root)
```powershell
$Repo = (Get-Location).Path
$Work = Join-Path $env:TEMP ("shub-sandbox-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
New-Item -ItemType Directory -Path $Work | Out-Null

# 1. Initialize temporary local Git repos for all 3 fixtures + local rules-manager skill
$RulesManagerSrc = Join-Path (Split-Path $Repo -Parent) "skills\rules-manager"
$Pairs = @(
  @{ Src = (Join-Path $Repo "tests\fixtures\fixture-skill"); Tag = "skill-repo" },
  @{ Src = (Join-Path $Repo "tests\fixtures\fixture-stdio-bundle"); Tag = "stdio-repo" },
  @{ Src = (Join-Path $Repo "tests\fixtures\fixture-http-bundle"); Tag = "http-repo" },
  @{ Src = $RulesManagerSrc; Tag = "rules-repo" }
)
foreach ($p in $Pairs) {
  $dst = Join-Path $Work $p.Tag
  Copy-Item -Recurse $p.Src $dst
  if (Test-Path (Join-Path $dst ".git")) { Remove-Item -Recurse -Force (Join-Path $dst ".git") }
  git -C $dst init -b main -q; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
  git -C $dst config user.email "test@example.invalid"
  git -C $dst config user.name "Fixture"
  git -C $dst add -A
  git -C $dst commit -m "init" -q; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

# 2. Instantiate concrete catalog.toml with fixtures + rules-manager (UTF-8 without BOM, LF)
$env:UV_NO_PROJECT = "1"
$env:PYTHONPATH = Join-Path $Repo "src"
$PyExe = (uv run --python 3.11 python -B -c "import sys; print(sys.executable)").Trim()
$TemplateCatalog = Join-Path $Repo "tests\fixtures\test-catalog.toml"
@'
import pathlib, sys
tpl, work = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
text = tpl.read_text(encoding="utf-8")
for tok, name in (
    ("file:///__FIXTURE_SKILL_REPO__", "skill-repo"),
    ("file:///__FIXTURE_STDIO_REPO__", "stdio-repo"),
    ("file:///__FIXTURE_HTTP_REPO__", "http-repo"),
):
    text = text.replace(tok, (work / name).resolve().as_uri())
rules_uri = (work / "rules-repo").resolve().as_uri()
text += (
    "\n[capabilities.rules-manager]\n"
    'type = "skill"\n'
    'trust = "own"\n'
    'description = "Curated global and project rules manager skill."\n'
    'tags = ["rules", "skill"]\n'
    "default_bootstrap = false\n\n"
    "[capabilities.rules-manager.source]\n"
    'kind = "git"\n'
    f'url = "{rules_uri}"\n'
    'ref = "main"\n'
    'skill_name = "rules-manager"\n'
)
(work / "catalog.toml").write_bytes(text.encode("utf-8"))
'@ | & $PyExe -B - $TemplateCatalog $Work

# 3. Start Streamable HTTP fixture server directly with resolved Python 3.11
#    (quotes preserve spaces in paths; taskkill /T terminates the server process tree cleanly)
$ServerPy = Join-Path $Repo "tests\fixtures\fixture-http-bundle\server.py"
$HttpProc = Start-Process -PassThru -WindowStyle Hidden -FilePath $PyExe `
  -ArgumentList @("-B", "`"$ServerPy`"", "--port", "18765")

# 4. Run isolated sandbox install + doctor --mcp-smoke + revert
$Common = @("--user-home", (Join-Path $Work "home"), "--hub-home", (Join-Path $Work "hub"), "--catalog", (Join-Path $Work "catalog.toml"))
& $PyExe -B -m skill_hub @Common bootstrap --select fixture-skill,rules-manager,fixture-stdio-bundle,fixture-http-bundle --to agy,codex --yes
& $PyExe -B -m skill_hub @Common doctor --mcp-smoke --smoke-timeout 5 --json
& $PyExe -B -m skill_hub @Common revert --yes

# 5. Stop the HTTP server process tree and clean up sandbox
if ($HttpProc -and -not $HttpProc.HasExited) {
  & taskkill /PID $HttpProc.Id /T /F | Out-Null
}
Remove-Item -Recurse -Force $Work
```

### Live Host Acceptance Checklist (e.g. `agy -p`)
1. **Confirm clean baseline**: record whether host config files exist or are 0 bytes (e.g., `~/.gemini/config/mcp_config.json` is 0 bytes and `~/.gemini/config/skills.json` does not exist).
2. **Use isolated hub home** (`SKILL_HUB_HOME=/tmp/shub-e2e-live-hub`) when running temporary live acceptance.
3. **Install verification set** via the instantiated `catalog.toml` above (which includes `[capabilities.rules-manager]` alongside the 3 fixtures): `shub --catalog <path-to-instantiated-catalog.toml> bootstrap --select fixture-skill,rules-manager,fixture-stdio-bundle,fixture-http-bundle --to agy --yes` (with `fixture-http-bundle/server.py --port 18765` running on loopback).
4. **Run static + live MCP smoke**: `shub doctor --mcp-smoke --smoke-timeout 5` must exit `0` with all `(unit, host)` entries `PASS`.
5. **Verify real host discovery & tool execution**: invoke the host CLI (e.g., `agy -p`) to confirm Skills are discovered (`FIXTURE_SKILL_MARKER_V1`) and both stdio/HTTP `ping` tools execute (`FIXTURE_STDIO_PING_OK`, `FIXTURE_HTTP_PING_OK` + sanitized `SHUB_TEST_CALL_LOG`).
6. **Verify lifecycle toggles**: `shub disable <unit>` -> confirm absent -> `shub enable <unit>` -> confirm restored.
7. **Zero-residue teardown**: `shub revert --yes`, stop the loopback fixture HTTP server, remove temporary hub/log directories, and verify host configs match exact pre-test baseline (e.g. 0-byte `mcp_config.json` restored, newly created `skills.json` removed, zero orphan processes).

---

## 7. Troubleshooting & Rollback

### Diagnosing `doctor --json` Output
`doctor --json` emits:
```json
{
  "schema_version": 1,
  "command": "doctor",
  "ok": false,
  "results": [{"unit": "demo", "host": "agy", "status": "FAIL"}],
  "errors": [{"code": 8, "kind": "DOCTOR_FAILED", "message": "...", "unit": "demo", "host": "agy"}]
}
```
Each failing `(unit, host)` binding produces a `FAIL` result and an error entry (at its first failing check) with `code: 8`, `kind: "DOCTOR_FAILED"`, a specific diagnostic `message` (such as `Missing build artifact`, `Required binary missing`, `Missing MCP executable`, `Required variable missing: <NAME>`, or underlying `CONFLICT`/`DIVERGED`/smoke messages), and unit-scoped `unit` and `host` fields. Global checks (such as `Unresolved pending_tx`, `Unresolved pending_cleanup`, catalog validation errors, `Unit not installed`, or `Unit not bound to host`) emit top-level `DOCTOR_FAILED` entries in `errors`.

### Common Failure Modes by Exit Code

- **Exit `2` (`INVALID` — Usage / Schema Error)**:
  - Check command syntax with `shub <cmd> --help`.
  - Inspect `catalog.toml` or `skill-bundle.toml` for typos, type mismatches, or unknown keys (unknown fields are strictly rejected).
- **Exit `3` (`CONFLICT` — Naming Collision, Shadowing, or `user_home` Binding Mismatch)**:
  - **External conflict / shadowing**: Identify the pre-existing unmanaged skill directory or MCP server ID (on `agy`, check `~/.gemini/config/skills/` and other `skills.json` entries; on `codex`, check `~/.agents/skills/`). Rename or remove the unmanaged item manually, then retry.
  - **`user_home` ledger binding mismatch**: The target `<hub_home>/state.json` is currently bound to a different resolved `user_home`. Either pass the original `--user-home`, use a separate `--hub-home` for the other user home, or cleanly `revert --yes` under the original `--user-home` first.
- **Exit `4` (`DIVERGED` — Managed Entry Externally Modified)**:
  - Someone externally edited a `skill-hub`-managed link, AGY JSON entry, Codex `# >>> skill-hub:managed:start` .. `# <<< skill-hub:managed:end` block, or a Claude `shub-<unit>--<name>` entry's structural fields (`type`, `command`, `args`, `url`, sorted `env` key names).
  - Run `shub doctor --json` (read-only) to inspect which `(unit, host)` diverged, reconcile your manual edit outside the managed surface (or restore the managed entry), then retry. Note that `revert --yes` always runs full read-only `DIVERGED` preflight BEFORE touching disk or acquiring a lock to recover `pending_tx`.
- **Exit `5` (`SECURITY` — Security / Trust Rejection)**:
  - For `third_party` entries: replace `ref` with a lowercase 40-hex `commit` SHA; ensure no `[build]` section or local `stdio` script execution is declared.
  - For secret lint errors: remove literal secrets, high-entropy strings, or sensitive key names from `static_env`, `static_headers`, or URLs; pass secrets via runtime environment variables instead.
  - For `bearer_token_env_var` on `agy`/`claude`: restrict the capability's hosts to `["codex"]` or use a supported host auth mechanism.
- **Exit `6` (`FAILED` — Fetch / Build / `(unit, host)` Transaction Rolled Back)**:
  - Verify network/Git access, branch/commit existence, and required build tools (`requires.binaries`). Because the `(unit, host)` transaction rolled back cleanly, retry safely once fixed.
- **Exit `7` (`HOST_ERROR` — Missing Host CLI or Corrupt Host Config)**:
  - Install/repair `claude` on `PATH` (for Claude MCP operations), or fix invalid JSON/TOML syntax in the pre-existing non-empty host configuration file.
- **Exit `8` (`DOCTOR_FAILED` — Static or `--mcp-smoke` Failure)**:
  - Inspect `errors[].message` (and `unit`/`host` when present) in `shub doctor --json`.
  - For `Missing build artifact` on `--dev` installs, re-run `shub install <name> --dev <LOCAL_PATH> --build` (or build manually in `LOCAL_PATH` and re-run `shub install <name> --dev <LOCAL_PATH>` so the isolated snapshot ingests the newly built artifacts).
  - For `Required variable missing: <NAME>`, export `<NAME>` in your environment and re-run.
  - For `Unresolved pending_tx` or `Unresolved pending_cleanup`, see Exit `9` below.
  - For `--mcp-smoke` failures, verify loopback HTTP servers are running, increase `--smoke-timeout` if startup is slow, and confirm stdio servers speak newline-delimited JSON-RPC 2.0 with no stray stdout noise.
- **Exit `9` (`RECOVERY_REQUIRED` — `pending_tx` or `pending_cleanup` Retained)**:
  - Either an earlier transaction rollback could not complete (`pending_tx`) or a mandatory revision deletion during `uninstall`/`revert` was blocked by a filesystem/file lock (`pending_cleanup`, retaining `state.json`).
  - Run `shub doctor --json` (read-only) to inspect the unresolved state, close any process holding open handles inside `<hub_home>/installed/` (e.g., an active stdio MCP server on Windows) and fix directory permissions, then re-run `shub revert --yes` or the next mutating command to finish recovery and mandatory cleanup.
- **Exit `12` (`PARTIAL` — Multi-Target Partial Success)**:
  - Inspect `--json` `results` and `errors` to see which `(unit, host)` pairs succeeded and which failed cleanly, resolve the failing host(s), and re-run for the remaining target(s). Note that exit `9` and exit `4` always take precedence over `12`.

### Complete Rollback (`revert`)
To cleanly remove every capability managed by `skill-hub` across all hosts while preserving external user entries:
```bash
# 1. Always preview first (--dry-run never recovers or writes)
shub revert --dry-run

# 2. Execute full zero-residue rollback
shub revert --yes
```
`revert --yes` enforces strict preflight order: it verifies `user_home` binding (exit `3`) and runs a complete read-only `DIVERGED` check across all managed targets and `pending_tx` targets (exit `4`, zero writes) BEFORE acquiring the lock or running `pending_tx` recovery. Once clean, it uninstalls every unit, removes `skill-hub` managed entries/blocks, restores 0-byte empty baseline files, deletes newly created empty host config files, and executes mandatory GC of `<hub_home>/installed/`, `<hub_home>/mounts/`, `deferred_gc`, and `pending_cleanup`. `state.json` is deleted only when zero residue remains (otherwise `pending_cleanup` is kept and `revert` exits `9`).
