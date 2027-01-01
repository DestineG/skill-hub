# skill-hub

Manage standalone skills and bundles of skills and MCP servers on AGY, Claude, and Codex. Each host stores its own source and revision. An update can succeed on one host while another keeps running its previous revision.

Python 3.11 or newer and Git are required. The runtime uses only the Python standard library. Claude MCP support also requires a compatible `claude` executable on `PATH`.

## Try a read-only preview

From the repository root in PowerShell, use an existing Python 3.11 installation with uv. This runs from `src` without installing the package or downloading dependencies.

```powershell
$env:UV_OFFLINE = "1"
$env:UV_NO_PROJECT = "1"
$env:PYTHONPATH = "$PWD\src"
uv run --python 3.11 python -B -m skill_hub catalog --json
uv run --python 3.11 python -B -m skill_hub bootstrap --all-default --to codex --dry-run
```

A package installation provides the equivalent `skill-hub` and `shub` commands. The default catalog selects `skill-hub` from `DestineG/skill-hub` and `rules-manager` from `DestineG/skills` on GitHub. Both use the `main` branch. A real install fetches the selected repositories over HTTPS. For a different checkout or remote, supply a catalog with the appropriate `file://` or `https://` URL.

Use `--user-home PATH` to select host configuration directories, `--hub-home PATH` to select the revision store, and `--catalog PATH` to select a catalog. Without overrides, the hub uses `SKILL_HUB_HOME` or `~/.skill-hub`. The ledger binds the hub to the resolved user home until a successful revert. A mutation with a different home exits 3 before writing anything. Global options work on either side of the subcommand. Add `--json` for the versioned `schema_version`, `command`, `ok`, `results`, and `errors` envelope.

## Commands

| Command | Behavior |
| --- | --- |
| `shub catalog --type bundle --tag local` | Filter available capabilities and check local installation status. |
| `shub list --host agy,codex` | Show installed capabilities and the status and short commit for each binding. |
| `shub bootstrap` | Show choices. Use `--select one,two` or `--all-default` to preview and add `--yes` to install and run doctor. |
| `shub install one --to agy,codex` | Select hosts explicitly. Omit `--to` to use detected hosts allowed by the catalog. |
| `shub install one --dev ./one --to codex` | Snapshot local files. Add `--build` to run an own bundle's build inside its snapshot. |
| `shub disable one --host agy` | Remove managed skills and MCP registrations while retaining the revision. |
| `shub enable one --host agy` | Check for conflicts and restore the saved binding. |
| `shub update one --dry-run` | Show what an own update would change, without installing it. |
| `shub update one` | Install a changed own unit or review a pinned third-party diff. Use `--all` for all installed units. Unchanged units are skipped. |
| `shub rollback one` | Return to the previous version. Repeat it to go back to the newer one. |
| `shub doctor --unit one --host codex` | Check the ledger, links, conflicts, manifests, binaries, environment names and artifacts. |
| `shub doctor --mcp-smoke --smoke-timeout 5` | Start stdio servers or contact HTTP endpoints and verify initialization and tool discovery. No tools are invoked. |
| `shub uninstall one --from agy` | Remove the selected binding. Omit `--from` to remove all bindings, including disabled hosts. |
| `shub revert --dry-run` | Preflight every managed projection. Use `--yes` to remove all managed bindings. |

Install, uninstall, update, rollback, bootstrap, and revert accept `--dry-run`. Install previews list target hosts without fetching or building. Own update previews fetch into a temporary directory to compare. Add `--confirm-sha <full-sha>` to the update to install only the version you previewed.

Each host keeps one previous version. After a rollback, `update` skips the version you left until the unit changes again. A rollback covers only what the hub installed, not separate programs or data that a skill wrote. The design is described in [更新和退回](docs/更新和退回.md) (Chinese). Use `doctor` for an inspection of an existing installation. Live smoke checks execute configured programs or contact configured endpoints, so run them only on reviewed configurations.

With a different `--user-home`, `list` marks the bindings as `diverged` and `doctor` reports failures. When you specify both `--unit` and `--host`, doctor reports a result for every requested host, including hosts where that unit is missing.

Each skill needs a UTF-8 `SKILL.md` with a matching `name` and a nonempty `description` between two `---` lines. Quote descriptions containing a colon followed by a space, or use an indented `|` or `>` block. The standard-library header validator supports scalar fields and indented mappings.

Keep a development source separate from the hub and each target host's managed directories, including `.agents` for Codex. The hub rejects overlapping paths before creating the lock. It fingerprints and copies only the selected subtree, excluding `.git` and `__pycache__`. Repeating `install --dev PATH` reuses an unchanged revision and picks up local edits or a manual build. Without `--build`, installation and enabling can succeed before build artifacts exist. In that case `doctor` reports the missing artifacts. With `--build`, reuse also requires a previously built snapshot with the required artifacts.

## Trust and recovery

- The [schema contract](contracts/schema.md) defines both TOML files. An `own` source can execute build steps with your account's permissions. Treat its Git URL and branch as trusted code.
- Pin a `third_party` source to a lowercase 40-digit commit. Builds and local script execution are blocked. After changing the URL, commit, subpath, manifest or skill name, review `shub update one` even if the SHA stayed the same. The review shows changed source fields and compares the selected Git trees and manifests. A manifest switch also shows added and removed skill trees. Apply with `shub update one --apply-third-party --confirm-sha <full-sha>` or select hosts with `shub install one --to codex --apply-third-party --confirm-sha <full-sha>`. Both review and apply check the diff and newly mounted skill files for secrets.
- Keep secrets out of manifests. Declare environment variable names. A bearer variable for HTTP requires Codex. Claude configuration changes go through its CLI. For an owned server, the hub compares its type, command, arguments, URL and sorted environment variable names. For external servers, it checks IDs for collisions. It never backs up `.claude.json`.
- AGY registers one resolved directory in `.gemini/config/skills.json`. New registries use `{"entries": [{"path": "<hub_home>/mounts/agy/skills"}]}`. Existing `entries`/`skills`/`paths`/`skillPaths` containers retain their format. Codex uses private `.codex/skills` links and a fingerprinted TOML block. External MCP entries and other host settings survive removal.
- The hub allocates `installed/<unit>/revisions/<rev_id>` before building. It keeps revisions referenced by any host, including disabled hosts and previous versions. Only `update` can add a locked revision to `deferred_gc`. Routine mutations retry that queue. Each uninstall must delete revisions it frees, even when other hosts keep the unit. Uninstalling the last host requires cleanup of the entire unit. Revert requires cleanup of all managed revisions and rollback journals. Failed mandatory deletions leave `pending_cleanup` in the ledger and exit 9. JSON output retains completed host actions. Development sources remain untouched.
- Each `deferred_gc` or `pending_cleanup` entry identifies a relative path strictly inside `<hub_home>/installed/` (including locked revision directories and `.tx/<id>-<key>.json` rollback journals when mandatory cleanup is blocked). The optional `cleanup_hosts` mapping associates queued revision paths with host names for diagnostics. Cleanup works without that mapping.
- Mutations take `hub.lock` and record compensating actions in `state.json` (with surgical non-secret span-diff rollback journals strictly under `<hub_home>/installed/.tx/<id>-<key>.json` that never copy external AGY/Codex user settings or secrets) before modifying host files. Windows writers wait up to 120 seconds by default, configurable with `SKILL_HUB_LOCK_TIMEOUT_SEC`. Keep the hub directory private.
- The next mutation recovers a pending transaction and retries cleanup. Revert first checks all committed and pending targets for external changes, then repeats the check under the lock before recovery. If one host file is corrupt and a separate managed target has diverged, preflight reports both and exits 4. Dry runs and read-only commands leave pending work in place.
- For exit 4, inspect the managed entry or link and reconcile the external change before retrying. There is no force option. For exit 9, preserve the ledger and rollback files, resolve the obstruction, then retry with the original homes. A clean revert removes the ledger and managed revisions. The reusable lock file stays in the hub.

See the [CLI contract](contracts/cli.md) for exact flags and exit codes. Success returns 0. Other codes are 1 for unexpected I/O, 2 for usage or schema, 3 for a conflict, 4 for divergence, 5 for a trust violation, 6 for fetch, build or transaction failure, 7 for an incompatible CLI or corrupt host config, 8 for failed diagnostics, 9 for incomplete recovery, and 12 for partial success. Codes 9 and 4 take precedence over 12.

## Tests

Use the environment above. The suites create temporary local Git repositories, isolated host homes, a Claude CLI double, and a loopback HTTP server. They need no remote repositories, host credentials or external services. One end-to-end test reads `rules-manager` from a checkout of `DestineG/skills` next to this repository, at `../skills`.

```powershell
uv run --python 3.11 python -B -W error -m unittest discover -s tests/unit -v
uv run --python 3.11 python -B -W error -m unittest discover -s tests/e2e -v
```

GitHub Actions runs both suites on Windows and Linux for every push and pull request.
