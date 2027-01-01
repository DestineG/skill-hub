# skill-hub

Install skills and MCP servers once, and use them in AGY, Claude and Codex. Every install can be disabled, rolled back or removed without leaving anything behind, and the hub never overwrites what you or another tool wrote.

It needs Python 3.11 or newer and Git, and uses only the Python standard library.

## Start

```bash
git clone https://github.com/DestineG/skill-hub.git
cd skill-hub
uv tool install --python 3.11 --editable .
shub catalog
shub install rules-manager
```

See [BOOTSTRAP.md](BOOTSTRAP.md) for other ways to install, setting up a new machine, and fixing problems.

## Everyday commands

| Command | What it does |
| --- | --- |
| `shub catalog` | Show what is available and what is installed. |
| `shub list` | Show installed units and their status in each agent. |
| `shub install one --to agy,codex` | Install. Without `--to`, use the agents found on this machine. |
| `shub update --all --dry-run` | Show what would change. |
| `shub update --all` | Update. Units without changes are skipped. |
| `shub rollback one` | Return to the previous version. Repeat to go back to the newer one. |
| `shub disable one`, `shub enable one` | Turn a unit off and on. |
| `shub doctor --mcp-smoke` | Check every installed unit and start its MCP servers. |
| `shub uninstall one` | Remove a unit. |
| `shub revert --yes` | Remove everything the hub installed. |

Installing an `own` unit means trusting its author to run code with your account. `third_party` units are pinned, cannot bring their own programs, and show you every change before you apply it:

```bash
shub update one
shub update one --apply-third-party --confirm-sha FULL_SHA
```

## Design

The design documents are in Chinese:

1. [目标和取舍](docs/01-目标和取舍.md): goals, non-goals and the reasons
2. [怎么运作](docs/02-怎么运作.md): install, update, rollback, removal and recovery
3. [信任和安全](docs/03-信任和安全.md): trust levels and what is rejected
4. [格式和命令](docs/04-格式和命令.md): `catalog.toml`, `skill-bundle.toml`, commands and exit codes
5. [怎样算合格](docs/05-怎样算合格.md): which test covers each rule

Change the rule first, then the code and its test.

## Tests

```bash
uv run --no-project --python 3.11 python -B -W error -m unittest discover -s tests/unit
uv run --no-project --python 3.11 python -B -W error -m unittest discover -s tests/e2e
```

The tests need no network or host accounts, and never touch your settings. One end-to-end test reads `rules-manager` from a checkout of `DestineG/skills` next to this repository, at `../skills`. GitHub Actions runs both suites on Windows and Linux for every push and pull request.
