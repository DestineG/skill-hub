# Frozen Contract: Schemas (`skill-hub` v1)

> S1 Frozen (Read-Only during S2). All files UTF-8 without BOM, LF line endings. Python 3.11+ pure stdlib only (`tomllib`).

## 1. Identifier & Path Rules
- Unit IDs (`<unit>`) and MCP local names (`<name>`): `^[a-z0-9]+(?:-[a-z0-9]+)*$`, length 1..64, reject Windows reserved names (`con`, `prn`, `aux`, `nul`, `com1`..`com9`, `lpt1`..`lpt9`).
- Rendered MCP host ID: `shub-<unit>--<name>`.
- Skill names: `^[a-z0-9][a-z0-9_-]{0,62}$`, must match `SKILL.md` YAML frontmatter `name`.
- Relative paths (`subpath`, `manifest`, `skills[].path`, `build.workdir`, `build.artifacts`): must be relative, must not start with `/` or `\`, must not contain `..`, and after `resolve()` must stay strictly inside `install_dir` (`is_relative_to`).
- Env var names: `^[A-Z_][A-Z0-9_]*$`. Secret lint MUST reject token-like values (`ghp_`, `sk-`, `AIza`, `Bearer `, JWTs, high-entropy strings >= 32 chars) and sensitive keys (`secret`, `token`, `key`, `pass`, `password`, `auth`, `cookie`, `credential`, `private`) in `static_env` or `static_headers` or URLs.

## 2. `catalog.toml`
```toml
schema_version = 1

[defaults]
hosts = ["agy", "claude", "codex"]

[capabilities.<id>]
type = "skill"              # "skill" | "bundle"
trust = "own"               # "own" | "third_party"
description = "Concise description"
tags = ["core"]             # optional list[str]
default_bootstrap = true    # optional bool, default false
hosts = ["agy", "claude", "codex"]  # optional override of [defaults].hosts
platforms = ["windows", "linux", "macos"]  # optional OS restriction; omit for all platforms
requires_cli = ["git"]      # optional list[str], CLI names only (no args/shells)

[capabilities.<id>.source]
kind = "git"                # "git" only
url = "https://..."         # https:// (or file:// for local/test catalogs; reject credentials/query params)
ref = "main"                # allowed ONLY when trust = "own" (mutually exclusive with commit)
# commit = "<40-hex-sha>"   # MANDATORY when trust = "third_party" (lowercase 40-hex SHA)
subpath = "rules-manager"   # optional relative path inside repo
skill_name = "rules-manager"# optional for type="skill", defaults to <id>
manifest = "skill-bundle.toml" # optional for type="bundle", defaults to "skill-bundle.toml"
```
- Unknown fields in `catalog.toml` or `skill-bundle.toml` MUST be rejected (exit code 2).
- `trust = "third_party"` without 40-hex `commit` OR with `ref` MUST be rejected (exit code 5).

## 3. `skill-bundle.toml` (Type 2 Bundle Manifest)
```toml
schema_version = 1
name = "<id>"               # must match catalog capability id
version = "0.1.0"
description = "..."

[requires]                  # optional
binaries = []               # list[str], CLI names only
env_vars = []               # list[str], env var names only

[build]                     # optional; FORBIDDEN if catalog trust == "third_party" (exit code 5)
workdir = "."               # optional, default "."
timeout_sec = 120           # optional int 1..600, default 120
venv = ".venv"              # optional relative path; creates stdlib venv in-place inside revision dir
steps = [["${PYTHON}", "build.py"]]  # list[list[str]], shell=False only
artifacts = ["dist/server.py"]       # list[str], verified to exist after build

[[skills]]                  # at least 1
name = "<skill-name>"
path = "skills/<skill-name>" # must contain SKILL.md with matching frontmatter name

[[mcp_servers]]             # at least 1
name = "<mcp-local-name>"   # rendered as shub-<unit>--<name>
transport = "stdio"         # "stdio" | "http" (Streamable HTTP only)
# stdio fields (forbidden on http):
command = "${PYTHON}"       # placeholders: ${PYTHON}, ${INSTALL_DIR}, ${VENV_PYTHON}, ${VENV_BIN}
args = ["${INSTALL_DIR}/dist/server.py"]
env_vars = []               # optional list[str], env var names only
static_env = {}             # optional dict[str, str], non-secret literals only (linted)
# http fields (forbidden on stdio):
# url = "http://127.0.0.1:18765/mcp"  # https:// or loopback http:// only; no creds/query tokens
# bearer_token_env_var = "TOKEN_VAR"  # optional env var name (supported on Codex; fail-closed code 5 on AGY/Claude)
# static_headers = {}                 # optional dict[str, str], non-secret literals only (linted)
smoke_expect_tool = "ping"  # optional expected tool name for doctor --mcp-smoke
```
- `third_party` bundle with `[build]` OR local stdio script execution is rejected (exit code 5).

## 4. `~/.skill-hub/state.json` (Local Non-Git Ledger)
- Root directory: `os.environ.get("SKILL_HUB_HOME")` else `<user_home>/.skill-hub`.
- Immutable revision directory: `<hub_home>/installed/<unit>/revisions/<rev_id>/` where `<rev_id>` is pre-allocated (`<sha12>-<uuid8>` or `dev-<uuid8>`) BEFORE build so `.venv` paths are permanent and NEVER renamed!
- Top-level JSON structure:
```json
{
  "schema_version": 1,
  "hub_home": "<resolved fwd path>",
  "user_home": "<canonical resolved user_home path or null when empty>",
  "updated_at": "<UTC ISO8601>",
  "host_baselines": {
    "agy": {
      "skills_json": {"existed_before": false, "existed_empty": false, "managed_entry_path": "<hub_home>/mounts/agy/skills"},
      "mcp_config": {"existed_before": true, "existed_empty": true}
    },
    "claude": {"mode": "read_only_cli_managed"},
    "codex": {
      "config_toml": {"existed_before": true, "existed_empty": false, "managed_block_sha256": "<sha256>"}
    }
  },
  "units": {
    "<unit>": {
      "type": "skill|bundle",
      "trust": "own|third_party",
      "mode": "installed|dev",
      "dev_source_path": null,
      "source": {"kind": "git", "url": "...", "ref": "...", "commit": "..."},
      "hosts": {
        "<host>": {
          "status": "enabled|disabled",
          "rev_id": "<rev_id>",
          "install_dir": "<abs path>",
          "resolved_commit": "<40hex or null>",
          "spec_snapshot": {},
          "skills": [{"name": "...", "link_path": "...", "target_path": "..."}],
          "mcp_servers": [{"id": "shub-<unit>--<name>", "transport": "stdio|http", "entry_sha256": "<sha256>"}],
          "previous": {},
          "rolled_back": false
        }
      }
    }
  },
  "pending_tx": null,
  "deferred_gc": [],
  "pending_cleanup": []
}
```
- **Ledger `user_home` binding (D-12)**: Whenever `units`, `host_baselines`, `pending_tx`, `deferred_gc`, or `pending_cleanup` is non-empty, `user_home` MUST hold the canonical resolved user home path. Any mutating command invoked with a different resolved `user_home` MUST fail immediately with exit code `3` (`CONFLICT`) and ZERO writes. Binding is cleared only when the ledger is fully emptied on `revert`.
- **Previous version**: `previous` is optional and holds the replaced host binding, without its own `previous` or `rolled_back`. `rolled_back` is optional and true only after `rollback` left the version in `previous`. Both revisions count as referenced. `dev` bindings never have either field. Older hub versions ignore both fields. An update or uninstall with such a version can leave the previous revision directory behind.
- **Deferred GC & mandatory cleanup (D-11)**: `deferred_gc` and `pending_cleanup` hold relative paths inside `<hub_home>/installed/`. Only `update` may defer revision GC into `deferred_gc` (retried on later mutations). If `uninstall` or `revert` cannot remove a managed revision dir (e.g. Windows file lock), it MUST persist `pending_cleanup`, retain `state.json`, and exit `9` (`RECOVERY_REQUIRED`).
- **0-byte host file handling**: Host JSON (`skills.json`, `mcp_config.json`) and TOML (`config.toml`) files that exist with 0 bytes or ANY whitespace-only content (including `\r`, `\n`, `\t`, space) MUST be treated as valid empty configs (`existed_before=true, existed_empty=true`), NEVER as corrupt! On `revert`, if no external entries exist and `existed_empty=true`, restore the exact 0-byte file!
- **NEVER backup or write `~/.claude.json` (D-09)**: For external servers in `~/.claude.json`, inspect `mcpServers` keys ONLY for collision detection. For `state.json`-owned exact IDs (`shub-<unit>--<name>`), read-only compute `entry_sha256` from canonical JSON of non-secret fields ONLY (`type`, `command`, `args`, `url`, sorted `env` key names — NEVER read, hash, log, or print env values or headers!). Missing or mismatched `entry_sha256` is `DIVERGED` (exit `4` on mutations, FAIL exit `8` on `doctor`). Writes go exclusively through `claude mcp add-json -s user <id> -` (stdin) and `claude mcp remove -s user <id>`.
- **Host paths**:
  - `agy`: skills projection `<hub_home>/mounts/agy/skills/<skill_name>` registered in `<user_home>/.gemini/config/skills.json` (actual resolved forward-slash path!); MCP in `<user_home>/.gemini/config/mcp_config.json` (`serverUrl` for HTTP, `command`/`args` for stdio, `"disabled": false`); shadow check `<user_home>/.gemini/config/skills/` + other `skills.json` entries.
  - `claude`: skills in `<user_home>/.claude/skills/<skill_name>`; MCP via `shutil.which("claude")` + stdin CLI.
  - `codex`: skills in `<user_home>/.codex/skills/<skill_name>` (PRIVATE! NEVER write `~/.agents/skills/`); shadow check `<user_home>/.agents/skills/<skill_name>`; MCP in EOF managed block `# >>> skill-hub:managed:start` .. `# <<< skill-hub:managed:end` in `<user_home>/.codex/config.toml` (`env_vars` / `bearer_token_env_var` / `enabled = true`).
