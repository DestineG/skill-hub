# Frozen Contract: Test Fixtures & E2E Acceptance (`skill-hub` v1)

> S1 Frozen (Read-Only during S2).

## 1. Self-Contained Test Fixtures (Owned by W1, Read-Only Consumed by K)
All 3 in-repo fixtures live under `D:\Projects\tools\skill-hub\tests\fixtures\` and are pure Python 3.11+ stdlib (zero network, zero PyPI deps, UTF-8 no BOM, LF). `K`'s tests turn each fixture directory into a temporary local `file://` Git repo (or copy) to test the real Git install/update pipeline.

1. **`tests/fixtures/fixture-skill/`** (Type 1 Standalone Skill)
   - Contains `SKILL.md` with frontmatter `name: fixture-skill`, `description <= 200 chars`, and unique verification token `FIXTURE_SKILL_MARKER_V1`.
2. **`tests/fixtures/fixture-stdio-bundle/`** (Type 2 Bundle: Skill + stdio MCP)
   - Contains `skill-bundle.toml` (`name = "fixture-stdio-bundle"`, `skills[0].name = "fixture-stdio"`, `mcp_servers[0].name = "echo"` -> rendered ID `shub-fixture-stdio-bundle--echo`, `transport = "stdio"`, `command = "${PYTHON}"`, `args = ["${INSTALL_DIR}/dist/server.py"]`, `[build]` running `["${PYTHON}", "build.py"]` producing `dist/server.py`).
   - `build.py`: generates `dist/server.py` cleanly inside `${INSTALL_DIR}`.
   - `dist/server.py` (generated): pure stdlib single-line JSON-RPC 2.0 MCP server supporting `initialize` (`2025-11-25` & `2025-03-26`), `notifications/initialized`, `tools/list`, and `tools/call` for tool `ping` returning `{"status": "ok", "marker": "FIXTURE_STDIO_PING_OK"}` (and optionally writing a synthetic invocation record to a test log file if `SHUB_TEST_CALL_LOG` env var is set, NEVER logging secret values!).
   - `skills/fixture-stdio/SKILL.md`: frontmatter `name: fixture-stdio`, instructs calling MCP tool `ping`.
3. **`tests/fixtures/fixture-http-bundle/`** (Type 2 Bundle: Skill + Streamable HTTP MCP)
   - Contains `skill-bundle.toml` (`name = "fixture-http-bundle"`, `skills[0].name = "fixture-http"`, `mcp_servers[0].name = "web"` -> rendered ID `shub-fixture-http-bundle--web`, `transport = "http"`, `url = "http://127.0.0.1:18765/mcp"`, `smoke_expect_tool = "ping"`, no build required or lightweight build).
   - Also provides a standalone runnable `server.py --port <PORT>` pure stdlib HTTP server implementing Streamable HTTP MCP (`POST /mcp`, handles `initialize`, `notifications/initialized`, `tools/list`, `tools/call` for `ping` returning `FIXTURE_HTTP_PING_OK`, supports `application/json` and optional `text/event-stream`, returns `Mcp-Session-Id` header).
   - `skills/fixture-http/SKILL.md`: frontmatter `name: fixture-http`.
4. **`tests/fixtures/test-catalog.toml`**: Template catalog referencing the fixtures (using placeholder URLs or relative markers that test harnesses substitute with `file://` temporary git repo URLs).

## 2. Ordinary Standalone External Skill: `D:\Projects\tools\skills\rules-manager\` (Owned by W1)
- Lives OUTSIDE `skill-hub` in `D:\Projects\tools\skills\rules-manager\` as an ordinary Type 1 Standalone Skill (proving `skill-hub` has ZERO built-in rules engine!).
- Contains:
  - `SKILL.md` (`name: rules-manager`, `description <= 250 chars`): enables user in any chat to list available global & project rule presets with their characteristics/trade-offs, and apply/switch/remove a chosen preset on selected host(s) (`~/.gemini/config/AGENTS.md`, `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`) or current project (`AGENTS.md` / `CLAUDE.md`) via safe managed blocks (`<!-- rules-manager:begin ... -->` .. `<!-- rules-manager:end -->`) without touching external hand-written content.
  - `presets/` (curated global presets: e.g. `minimal-safe.md`, `strict-engineering.md`, `research-ml.md`; project presets: `project-minimal.md`, `project-strict.md` + `presets.toml` index describing each preset's scope,特点/characteristics, and token budget).
  - `scripts/rulesctl.py` (pure Python 3.11+ stdlib CLI: `list`, `show <preset>`, `apply <preset> [--host agy,claude,codex | --project PATH]`, `status`, `remove`, with backup & managed-block protection + `tests/test_rulesctl.py`).

## 3. Real E2E Acceptance Protocol (S5)
1. **Windows Isolated Sandbox (all 3 hosts)**: Full lifecycle `bootstrap -> list -> doctor -> doctor --mcp-smoke -> disable -> enable -> update -> uninstall -> install -> revert` + zero-trust external conflict + `diverged` guard + Windows Junction deletion leaves target files 100% intact.
2. **Remote Linux `545server2` (`agy` 1.6.5, signed in as `destinefut@gmail.com`)**:
   - **Stage A (Fully isolated `HOME=/tmp/shub-e2e-home`, `SKILL_HUB_HOME=/tmp/shub-e2e-hub`)**: Full CLI + MCP smoke + conflict + diverged + revert zero-residue check.
   - **Stage B (Live `agy -p` under `/home/sixfunny` with `SKILL_HUB_HOME=/tmp/shub-e2e-live-hub`)**:
     - Verify baseline clean (`/home/sixfunny/.gemini/config/mcp_config.json` is 0 bytes, no `skills.json`).
     - Install `fixture-skill`, `rules-manager`, `fixture-stdio-bundle`, `fixture-http-bundle` (starting loopback HTTP fixture server during test).
     - Verify `agy -p` discovers Skills AND invokes stdio & HTTP MCP `ping` tools (verified by server-side call log + unique markers!).
     - Test `disable` -> verify gone -> `enable` -> verify back -> `revert --yes` -> stop fixture HTTP server -> verify zero residue (`mcp_config.json` restored to exact 0 bytes, `skills.json` removed, `/tmp/shub-e2e-*` removed, zero orphan processes).
