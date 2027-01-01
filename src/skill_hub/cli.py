"""Shared parser and stable JSON envelope for both console scripts and -m."""

import argparse
import json
import math
import sys

from . import engine
from .models import HOSTS, HubError, Report, require
from .paths import Paths
from .security import identifier, redact


class _JsonHelp(Exception):
    def __init__(self, command, text):
        self.command = command
        self.text = text


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, command="help", as_json=False, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)
        self.command = command
        self.as_json = as_json
        self.commands = {}

    def print_help(self, file=None):
        if self.as_json:
            # Global help can precede the selected command, e.g. -h --json list.
            target = self.commands.get(self.command, self)
            raise _JsonHelp(target.command, target.format_help())
        super().print_help(file)

    def error(self, message):
        raise HubError(2, "Invalid arguments. See skill-hub --help")


def nonblank(value):
    require(value.strip(), 2, "Empty option value")
    return value


def csv_hosts(value):
    items = value.split(",")
    require(set(items) <= set(HOSTS) and len(items) == len(set(items)), 2, "Invalid host selection")
    return items


def csv_units(value):
    return list(dict.fromkeys(identifier(v) for v in value.split(",")))


def timeout(value):
    seconds = float(value)
    require(math.isfinite(seconds) and seconds > 0, 2, "Invalid timeout")
    return seconds


def parser(*, as_json=False):
    common = Parser(add_help=False, argument_default=argparse.SUPPRESS)
    for flag in ("--user-home", "--hub-home", "--catalog"):
        common.add_argument(flag, metavar="PATH", type=nonblank)
    common.add_argument("--json", action="store_true")
    root = Parser(prog="skill-hub", parents=[common], as_json=as_json)
    commands = root.add_subparsers(dest="command", required=True)
    root.commands = commands.choices

    def sub(name, *flags):
        p = commands.add_parser(name, command=name, parents=[common], as_json=as_json)
        if "name" in flags:
            p.add_argument("name", type=identifier)
        for flag in ("to", "host", "from"):
            if flag in flags:
                p.add_argument("--" + flag, type=csv_hosts, dest="to" if flag == "to" else "host")
        for flag in ("build", "dry-run", "yes", "mcp-smoke", "apply-third-party", "all"):
            if flag in flags:
                p.add_argument("--" + flag, action="store_true")
        return p

    sub("list", "host")
    p = sub("catalog")
    p.add_argument("--type", choices=("skill", "bundle"))
    p.add_argument("--tag", type=nonblank)
    p = sub("check")
    p.add_argument("folder", metavar="LOCAL_PATH", type=nonblank)
    p.add_argument("--type", choices=("skill", "bundle"))
    p.add_argument("--trust", choices=("own", "third_party"), default="own")
    p.add_argument("--name", type=nonblank)
    install = sub("install", "name", "to", "dry-run", "build", "apply-third-party")
    install.add_argument("--dev", metavar="LOCAL_PATH", type=nonblank)
    install.add_argument("--confirm-sha")
    sub("uninstall", "name", "from", "dry-run")
    for cmd in ("enable", "disable"):
        sub(cmd, "name", "host")
    p = sub("update", "dry-run", "apply-third-party", "all")
    p.add_argument("name", nargs="?", type=identifier)
    p.add_argument("--confirm-sha")
    sub("rollback", "name", "host", "dry-run")
    p = sub("doctor", "host", "mcp-smoke")
    p.add_argument("--unit", type=identifier)
    p.add_argument("--smoke-timeout", type=timeout, default=5)
    p = sub("bootstrap", "to", "dry-run", "yes").add_mutually_exclusive_group()
    p.add_argument("--select", type=csv_units)
    p.add_argument("--all-default", action="store_true")
    sub("revert", "yes", "dry-run")
    return root


def _envelope(argv):
    """Recover global output options even when argparse rejects a subcommand."""
    options = argv[:argv.index("--")] if "--" in argv else argv
    # Let the real parser reject malformed repeats such as --json=1. The
    # command probe treats both forms as unknown options and cannot lose --json.
    as_json = "--json" in options
    probe = Parser(add_help=False)
    probe.add_argument("--catalog", "--hub-home", "--user-home", "--dev", "--to", "--from",
                       "--host", "--select", "--confirm-sha", "--tag", "--type", "--unit",
                       "--smoke-timeout", "--trust", "--name", nargs="?", dest="ignored")
    probe.add_argument("command", nargs="?", default="")
    hint, _ = probe.parse_known_args(options)
    return hint.command, as_json


def _print(*parts, file=None, end="\n"):
    stream = sys.stdout if file is None else file
    text = " ".join(map(str, parts)) + end
    try:
        stream.write(text)
    except UnicodeEncodeError:
        encoding = stream.encoding or "ascii"
        stream.write(text.encode(encoding, errors="replace").decode(encoding))


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    command, as_json = "", False
    report = Report()
    help_text = None
    try:
        hint, as_json = _envelope(argv)
        root = parser(as_json=as_json)
        if hint in root.commands:
            command = root.command = hint
        defaults = argparse.Namespace(user_home=None, hub_home=None, catalog=None, json=False)
        args = root.parse_args(argv, namespace=defaults)
        command, as_json = args.command, args.json
        report = engine.run(Paths.from_args(args), args)
    except _JsonHelp as help_request:
        command, help_text = help_request.command, help_request.text
    except HubError as exc:
        report.fail(exc)
    except Exception:
        report.fail(HubError(1, "Unexpected internal or I/O error"))
    for error in report.errors:
        error["message"] = redact(error["message"])
    if as_json:
        results = {"help": help_text} if help_text is not None else report.results
        print(json.dumps(dict(schema_version=1, command=command, ok=not report.code,
                              results=results, errors=report.errors), ensure_ascii=True))
    else:
        for row in report.results:
            if "stat" in row:
                _print(row["unit"], row["from"], "->", row["to"])
                _print(row["stat"] + row.get("diff", ""), end="")
                if "withheld" in row:
                    _print(row["withheld"])
            else:
                _print("  ".join(f"{k}={v}" for k, v in row.items()))
        for error in report.errors:
            _print(error["kind"], error.get("unit", ""), error.get("host", ""),
                   error.get("path", ""),
                   error["message"], file=sys.stderr)
    return report.code
