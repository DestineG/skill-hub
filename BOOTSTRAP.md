# Setting up and troubleshooting skill-hub

Install the hub on a new machine, install your capabilities, and fix problems. The rules behind this behavior are in [docs](docs/01-目标和取舍.md) (Chinese).

## Install the hub

You need Git and Python 3.11 or newer. Claude MCP support also needs the `claude` command.

```bash
git clone https://github.com/DestineG/skill-hub.git
cd skill-hub
uv tool install --python 3.11 --editable .
shub catalog
```

Without uv, use `python3 -m pip install --no-deps -e .` in a Python 3.11 environment.

To run from the checkout without installing anything:

```bash
PYTHONPATH="$PWD/src" python3 -B -m skill_hub catalog
```

```powershell
$env:UV_NO_PROJECT = "1"; $env:PYTHONPATH = "$PWD\src"
uv run --python 3.11 python -B -m skill_hub catalog
```

Update the hub and its catalog with `git pull`.

## Install capabilities

```bash
shub bootstrap                                               # list what is available
shub bootstrap --select skill-hub,rules-manager              # preview
shub bootstrap --select skill-hub,rules-manager --yes        # install, then run doctor
```

Without `--to agy,claude,codex`, the hub uses the agents it finds on this machine. `--all-default` selects the entries marked `default_bootstrap`.

Agents helping with a new machine should then show the user the remaining entries from `shub catalog`. If `rules-manager` is installed, also show its presets (`rulesctl.py list`). Install or apply nothing without the user's confirmation.

## Try a local folder

```bash
shub install my-unit --dev /path/to/my-unit --to codex           # copy it without building
shub install my-unit --dev /path/to/my-unit --build --to codex   # also run its [build] steps
```

The entry must exist in the catalog. Pass `--catalog FILE` to use your own. The hub installs a copy, so repeat the command after editing. It never changes or deletes your folder.

To test without touching your real settings, add `--user-home DIR --hub-home DIR` with two temporary directories.

## Fix problems

Start with `shub doctor --json`. It changes nothing and names the unit, the host and the first failing check.

| Exit code | What to do |
| --- | --- |
| 2 `INVALID` | Check the command with `shub COMMAND --help`. Look for typos in `catalog.toml` or `skill-bundle.toml`. Unknown fields are errors. |
| 3 `CONFLICT` | A skill or MCP server with that name already exists. Rename or remove it yourself, then retry. Look in `~/.gemini/config/skills/` for AGY and `~/.agents/skills/` for Codex. If the message names the user home, use the original `--user-home` or a separate `--hub-home`. |
| 4 `DIVERGED` | Something changed a link or setting that the hub wrote. Restore it, or move your edit outside the managed part, then retry. There is no force option. |
| 5 `SECURITY` | Remove literal secrets and use environment variables. Third-party entries need a full `commit`, no `[build]`, and an already installed command. |
| 6 `FAILED` | Everything was restored. Check network access, the branch or commit, and the required build tools, then retry. |
| 7 `HOST_ERROR` | Install the `claude` command, or repair the syntax of the agent's settings file. |
| 8 `DOCTOR_FAILED` | Set a missing variable, install a missing command, or rebuild a `--dev` copy with `--build`. For a live check, make sure the server is running, or raise `--smoke-timeout`. |
| 9 `RECOVERY_REQUIRED` | Close programs using files under `~/.skill-hub/installed/`, such as a running MCP server, then repeat the command. Keep `state.json`. |
| 12 `PARTIAL` | Fix the hosts listed in `errors`, then repeat the command for them. |

If a new version misbehaves, run `shub rollback NAME`.

## Remove everything

```bash
shub revert --dry-run
shub revert --yes
```

This removes what the hub installed and restores the agents' settings files. Your own entries stay.
