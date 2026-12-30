"""Write-ahead compensation for one (unit, host), including interrupted switches."""

import copy
import re
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import fs_ops, state
from .adapters import adapter, claude
from .adapters.base import ManagedEdits, RecoveryView, digest
from .models import HOSTS, HubError, require
from .security import identifier


def _journal(paths, pending, step):
    key = step["key"]
    require(key in {"config_toml", "mcp_config", "skills_json"}
            and re.fullmatch("[a-f0-9]{32}", pending["id"]), 9, "Invalid journal")
    return state.journal_path(paths, f".tx/{pending['id']}-{key}.json")


def _restore(paths, pending, step, raw):
    """Reconstruct in memory, identically for read-only preflight and undo."""
    require(digest(raw) == step["after"], 9, "Concurrent file change")
    if step["before"] is None:
        return None
    try:
        journal = fs_ops.read_bytes(_journal(paths, pending, step))
        require(journal is not None, 9, "Missing rollback data")
        require(digest(journal) == step.get("journal_sha256"), 9, "Changed rollback data")
        restored = ManagedEdits.restore(raw, journal)
    except (OSError, ValueError, KeyError, TypeError, IndexError, HubError) as exc:
        if isinstance(exc, HubError) and exc.code == 9:
            raise
        raise HubError(9, "Unreadable rollback data") from None
    require(digest(restored) == step["before"], 9, "Invalid rollback data")
    # Whitespace-only configs have a canonical zero-byte restoration.
    return b"" if step.get("existed_empty") and not restored.decode("utf-8").strip() else restored


def _already_restored(step, raw):
    # A crash can occur between the compensating write and saving 'started'.
    return digest(raw) == step["before"] or (step.get("existed_empty") and raw == b"")


def _retire(paths, data, pending, revisions, *, defer_gc=False):
    """Transfer ownership before clearing the transaction, including on a hard exit."""
    names = {_journal(paths, pending, step).relative_to(paths.installed).as_posix()
             for step in pending["actions"] if step["op"] == "file" and step["before"] is not None}
    data["pending_cleanup"] = sorted(names.union(data["pending_cleanup"]))
    live = state.revision_hosts(data)
    for key in revisions.keys() - live.keys():
        queue = data["deferred_gc" if defer_gc else "pending_cleanup"]
        if key not in queue:
            queue.append(key)
            data.setdefault("cleanup_hosts", {})[key] = revisions[key]
    data["pending_tx"] = None
    state.save(paths, data)


def collect_journals(paths, data):
    """Only retry journals explicitly retired by a completed transaction."""
    if data["pending_tx"] is not None:
        return
    pending = data["pending_cleanup"]
    names = {key for key in pending if state.JOURNAL.fullmatch(key)}
    if not names:
        return
    remaining = [key for key in pending if key not in names]
    for name in sorted(names):
        path = state.journal_path(paths, name)
        try:
            if not fs_ops.indirect(fs_ops.info(path)):
                path.unlink(missing_ok=True)
            if fs_ops.info(path) is not None:
                remaining.append(name)
        except OSError:
            remaining.append(name)
    remaining.sort()
    fs_ops.prune(paths.journals, paths.installed)
    if remaining != pending:
        data["pending_cleanup"] = remaining
        state.save(paths, data)


def _prune_dirs(paths, host, created):
    for directory in paths.host_dirs(host):
        if directory.relative_to(paths.user).as_posix() in created:
            try:
                fs_ops.plain(paths.user, directory)
                directory.rmdir()  # Only empty directories created by the hub.
            except (OSError, HubError):
                pass


def _link(paths, unit, host, step):
    path = paths.skills(host) / identifier(step["name"], skill=True)
    fs_ops.plain(paths.hub if host == "agy" else paths.user, path.parent)
    target = Path(step["target_path"])
    require(path == Path(step["link_path"]) and target.is_relative_to(paths.revisions(unit))
            and ".." not in target.parts, 9, "Invalid journal link")
    return path, target


def _claude_name(unit, host, step):
    prefix = f"shub-{unit}--"
    require(step["op"] == host == "claude" and step["name"].startswith(prefix),
            9, "Invalid CLI operation")
    identifier(step["name"][len(prefix):])
    return step["name"]


def _apply(paths, data, step, plan=None):
    """Undo is idempotent, even if termination occurred just before the system call."""
    pending = data["pending_tx"]
    unit, host = identifier(pending["unit"]), pending["host"]
    undo = plan is None
    on_mutation = fs_ops.untracked if undo else plan.start_mutation
    require(host in HOSTS and Path(pending["user_home"]) == paths.user, 9, "Wrong recovery home")
    if step["op"] == "file":
        key = step["key"]
        _journal(paths, pending, step)
        path = paths.config(key)
        fs_ops.plain(paths.user, path)
        raw = fs_ops.read_bytes(path)
        current = digest(raw)
        if undo:
            if _already_restored(step, raw):
                return
            contents = _restore(paths, pending, step, raw)
        else:
            require(current == step["before"], 4, "Host changed during transaction")
            contents = plan.files[key][1]
        if key == "skills_json" and contents:
            client = adapter(paths, data, unit, host)
            if bool(client.active) == undo:  # about to register the entire root
                # During undo, the original links are restored after this file.
                client.check_occupants()
        fs_ops.atomic(path, contents, expected_before=current, on_mutation=on_mutation)
        return
    add = step["add"] != undo
    if step["op"] == "link":
        path, target = _link(paths, unit, host, step)
        if add:
            if undo and fs_ops.matches(path, target):
                return
            fs_ops.plain(paths.hub, target)
            fs_ops.make_link(path, target, on_mutation=on_mutation)
        elif not undo or fs_ops.exists_raw(path):
            fs_ops.drop_link(path, target, on_mutation=on_mutation)
            require(not fs_ops.exists_raw(path), 9 if undo else 6, "Skill link removal not verified")
    else:
        name = _claude_name(unit, host, step)
        client = adapter(paths, data, unit, host)
        expected = client.fingerprint(step["entry"])
        signatures = client.signatures({name} if undo or not add else set())
        present = name in signatures
        if present and (undo or not add):
            require(signatures[name] == expected, 4, f"Changed Claude mcpServers.{name}")
        if undo and present == add:
            return
        require(present != add, 4, f"Concurrent Claude change for {name}")
        claude.invoke(paths, name, step["entry"] if add else None, on_mutation=on_mutation)
        after = client.signatures({name} if add else set())
        require(after.get(name) == expected if add else name not in after,
                7, f"Claude CLI did not apply change for {name}")


def before_view(paths, data, report=None):
    """Check every pending target, then expose its original value for preflight.

    'started' is saved before each operation and decremented after compensation.
    Only the last started operation can be on either side of its system call.
    A switch may remove and then add the same link or Claude ID.
    """
    view = RecoveryView()
    pending = data["pending_tx"]
    if pending is None:
        return view
    unit, host = identifier(pending["unit"]), pending["host"]
    started = pending["started"]
    require(host in HOSTS and Path(pending["user_home"]) == paths.user
            and 0 <= started <= len(pending["actions"]), 9, "Invalid pending transaction")
    initial, expected, alternate = {}, {}, {}
    file_steps = {}
    for index, step in enumerate(pending["actions"], 1):
        op = step["op"]
        if op == "file":
            key = step["key"]
            _journal(paths, pending, step)
            file_steps[key] = step
            before, after = step["before"], step["after"]
        else:
            if op == "link":
                key, value = _link(paths, unit, host, step)
            else:
                key = _claude_name(unit, host, step)
                value = claude.Claude.fingerprint(step["entry"])
            before, after = (None, value) if step["add"] else (value, None)
        target = (op, key)
        initial.setdefault(target, before)
        expected.setdefault(target, before)
        if index <= started:
            if index == started:
                alternate[target] = before
            expected[target] = after

    @contextmanager
    def inspect_target(file_key=None):
        try:
            yield
        except HubError as exc:
            if report is None or exc.code not in (4, 7, 9):
                raise
            if file_key:
                # The provisional file cannot be compared to the committed baseline.
                view.unavailable.add(file_key)
            report.fail(exc, unit=unit, host=host)

    client = adapter(paths, data, unit, host)
    cli_targets = {key for op, key in initial if op == "claude"}
    signatures = None
    if cli_targets:
        owned = {key for key in cli_targets if expected["claude", key] is not None
                 or alternate.get(("claude", key)) is not None}
        with inspect_target():
            signatures = client.signatures(owned)
    for target, original in initial.items():
        op, key = target
        allowed = {expected[target], alternate.get(target, expected[target])}
        message = f"Changed pending {unit}/{host} {op} {key}"
        with inspect_target(key if op == "file" else None):
            if op == "file":
                raw = client.read(key)
                current = digest(raw)
                file_step = file_steps[key]
                if not (original in allowed and _already_restored(file_step, raw)):
                    require(current in allowed, 4, message)
                    raw = _restore(paths, pending, file_step, raw)
                view.files[key] = raw
            elif op == "link":
                require(any(fs_ops.info(key) is None if path is None else fs_ops.matches(key, path)
                            for path in allowed), 4, message)
                view.links[key] = original
            elif signatures is not None:
                require((key not in signatures or signatures[key] is not None)
                        and signatures.get(key) in allowed, 4, message)
                view.claude[key] = original
    if cli_targets:
        with inspect_target():
            claude.executable()
    return view


def recover(paths, data):
    pending = data["pending_tx"]
    if pending is None:
        return
    try:
        while pending["started"]:
            _apply(paths, data, pending["actions"][pending["started"] - 1])
            pending["started"] -= 1
            state.save(paths, data)
        revisions = {}
        if pending.get("rev_id"):
            key = f"{pending['unit']}/revisions/{pending['rev_id']}"
            revisions[key] = [pending["host"]]
        _retire(paths, data, pending, revisions)
    except Exception:
        data["pending_tx"] = pending
        raise HubError(9, "Rollback incomplete, retry with the original homes") from None
    collect_journals(paths, data)
    _prune_dirs(paths, pending["host"], pending.get("created_dirs", []))


def commit(paths, data, unit, host, record, binding, plan, *, defer_gc=False):
    """Only publish the new binding after every external operation succeeds."""
    candidate = copy.deepcopy(data)
    if binding:
        previous = candidate["units"].get(unit, {}).get("hosts", {})
        candidate["units"][unit] = dict(record, hosts={**previous, host: binding})
        state.unstage(candidate, f"{unit}/revisions/{binding['rev_id']}")
    else:
        targets = candidate["units"][unit]["hosts"]
        del targets[host]
        if not targets:
            del candidate["units"][unit]
    if plan.baseline:
        candidate["host_baselines"][host] = plan.baseline
    else:
        candidate["host_baselines"].pop(host, None)
    pending = dict(id=uuid.uuid4().hex, unit=unit, host=host, user_home=paths.user.as_posix(),
                   rev_id=binding["rev_id"] if binding else None,
                   actions=plan.actions, started=0, created_dirs=plan.created_dirs)
    for step in plan.actions:
        if step["op"] == "file" and step["before"] is not None:
            require(not fs_ops.exists_raw(_journal(paths, pending, step)), 3, "Occupied journal path")
    data["pending_tx"] = pending
    try:
        state.save(paths, data)
        for step in plan.actions:
            if step["op"] == "file" and step["before"] is not None:
                journal, _ = plan.files[step["key"]]
                fs_ops.atomic(_journal(paths, pending, step), journal, expected_before=None)
        for step in plan.actions:
            pending["started"] += 1
            plan.mutation_started = False
            try:
                state.save(paths, data)
                _apply(paths, data, step, plan)
            except Exception:
                if not plan.mutation_started:
                    # This step never reached the host. Compensate only earlier steps.
                    pending["started"] -= 1
                    state.save(paths, data)
                raise
        _retire(paths, candidate, pending, state.revision_hosts(data), defer_gc=defer_gc)
    except Exception as exc:
        recover(paths, data)
        if isinstance(exc, HubError) and exc.code in (3, 4, 5, 7):
            raise
        raise HubError(6, "Host transaction rolled back") from None
    data.clear()
    data.update(candidate)
    collect_journals(paths, data)
    _prune_dirs(paths, host, plan.prune_dirs)
