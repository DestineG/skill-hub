"""Command coordination. Each (unit, host) has a separate commit point."""

import json
import sys
import tempfile
from pathlib import Path

from . import builder, checker, config, doctor, fs_ops, git_ops, runtime, state, tx
from .adapters import adapter
from .models import HubError, Report, require
from .paths import inside
from .security import SHA, identifier


def select(names, requested):
    if not requested:
        return list(names)
    require(set(requested) <= set(names), 2, "Unknown or unavailable target")
    return list(requested)


def install_targets(paths, item, requested):
    return (select(item["hosts"], requested) if requested else
            [h for h in item["hosts"] if paths.detected(h)])


def listing(paths, data, hosts):
    report = Report()
    for name, record in sorted(data["units"].items()):
        view = {}
        for host, binding in record["hosts"].items():
            if not hosts or host in hosts:
                view[host] = dict(status=doctor.status(paths, data, name, host, binding),
                                  commit=(binding["resolved_commit"] or "")[:12] or None)
                if "previous" in binding:
                    view[host].update(previous=binding["previous"]["resolved_commit"][:12],
                                      rolled_back=binding.get("rolled_back", False))
        if view:
            report.results.append(dict(name=name, type=record["type"], mode=record["mode"], hosts=view))
    return report


def browse(paths, data, kind=None, tag=None, *, detail=False):
    items = config.catalog(paths.catalog)
    return Report(results=[
        dict(name=name, type=item["type"], description=item["description"],
             tags=item.get("tags", []), platforms=item.get("platforms"),
             supported=config.supported(item), installed=name in data["units"],
             **(dict(trust=item["trust"], hosts=item["hosts"], source=item["source"]) if detail else {}))
        for name, item in items.items()
        if (not kind or item["type"] == kind) and (not tag or tag in item.get("tags", []))
    ])


class Engine:
    def __init__(self, paths, args, data, preview):
        self.paths = paths
        self.args = args
        self.data = data
        self.preview = preview
        self.report = Report()
        self.targets = set()
        self.scratch = None
        self.latest = {}
        self.checkouts = {}

    def result(self, unit, host, action, **details):
        self.report.results.append(dict(unit=unit, host=host, action=action, preview=self.preview,
                                        **details))
        self.report.successes += 1

    def attempt(self, fn, unit, host=None):
        try:
            fn()
        except (HubError, OSError) as exc:
            if isinstance(exc, HubError) and exc.code == 9:
                raise
            error = exc if isinstance(exc, HubError) else HubError(1, "Filesystem operation failed")
            self.report.fail(error, unit=unit, **({"host": host} if host else {}))

    def resolve(self, source):
        """Ask each repository for a reference once per command."""
        key = source["url"], source.get("ref"), source.get("commit")
        if key not in self.latest:
            self.latest[key] = git_ops.resolve(source)
        return self.latest[key]

    def checkout(self, source, sha):
        """Share one temporary download between units of the same repository."""
        key = source["url"], sha
        if key not in self.checkouts:
            if self.scratch is None:
                self.scratch = tempfile.TemporaryDirectory(prefix="shub-compare-")
            folder = Path(self.scratch.name) / str(len(self.checkouts))
            folder.mkdir()
            git_ops.checkout(source, sha, folder)
            self.checkouts[key] = folder
        return self.checkouts[key]

    def intact(self, unit, host, record, source):
        binding = record["hosts"][host]
        directory = Path(binding["install_dir"])
        try:
            doctor.inspect(self.paths, self.data, unit, host, binding)
            doctor.check_revision(self.paths.revisions(unit) / binding["rev_id"], directory,
                                  unit, record, binding, full=True)
            # A build may rewrite its own sources.
            return builder.same_files(source, directory,
                                      contents=not binding["spec_snapshot"]["artifacts"])
        except HubError as exc:
            if exc.code in (3, 4, 7):
                raise
            return False
        except OSError:
            return False

    def compare(self, unit, item, record, targets):
        """Find the hosts that need an own update, and describe what changes for each."""
        source = item["source"]
        sha = self.resolve(source)
        confirmed = None if self.args.apply_third_party else self.args.confirm_sha
        require(confirmed in (None, sha), 5,
                "Source changed since it was reviewed, run update --dry-run again")
        folder = self.checkout(source, sha)
        directory = builder.selected(folder, item)
        after = dict(source, commit=sha)
        compared = {}

        def changes(binding):
            before = dict(binding["source"], commit=binding["resolved_commit"])
            key = json.dumps(before, sort_keys=True)
            if key not in compared:
                compared[key] = git_ops.compare(folder, before, after) or {
                    "from": before["commit"], "to": sha, "diff": "",
                    "stat": "Cannot compare, the installed commit is no longer available\n"}
            return compared[key]

        def check(host):
            binding = record["hosts"][host]
            if binding.get("rolled_back"):
                # Unrelated commits in the repository do not fix the rejected version.
                rejected = changes(binding["previous"])
                if not rejected["stat"]:
                    self.result(unit, host, "held",
                                reason="Rolled back from this version, waiting for a newer one")
                    return
            change = changes(binding)
            same = not change["stat"] and binding["source"] == source
            if same and binding["spec_snapshot"]["requires_cli"] != item.get("requires_cli", []):
                change = dict(change, stat="requires_cli changed in the catalog\n")
            elif same and self.intact(unit, host, record, directory):
                self.result(unit, host, "unchanged")
                return
            elif same:
                repaired.add(host)
            pending[host] = change

        pending, repaired = {}, set()
        for host in targets:
            self.attempt(lambda: check(host), unit, host)
        if pending and self.preview:
            # Report a version that could not be installed, without building it.
            builder.snapshot(self.paths, unit, item, directory, False, revision=folder)
        return sha, pending, repaired

    def describe(self, unit, changes):
        """Show each distinct change once. Only a preview includes the full text."""
        shown = []
        for change in changes:
            if change["stat"] and change not in shown:
                shown.append(change)
                row = dict(unit=unit, **change)
                if not self.preview:
                    row.pop("diff")
                self.report.results.append(row)

    def project(self, unit, host, record, binding, action):
        client = adapter(self.paths, self.data, unit, host)
        current = self.data["units"].get(unit, {}).get("hosts", {}).get(host)
        plan = client.plan(binding)
        if binding and binding["status"] == "enabled":
            revision = self.paths.revisions(unit) / binding["rev_id"]
            directory = Path(binding["install_dir"])
            spec = binding["spec_snapshot"]
            unbuilt = record["mode"] == "dev" and "dev_source_sha256" not in spec
            if spec.get("runtime") and unbuilt:
                # An intentionally unbuilt snapshot may be mounted, but has no runtime tree.
                fs_ops.plain(revision.parent, directory)
                require(directory == revision / "skill" and "runtime_receipt_sha256" not in spec
                        and {p.name for p in revision.iterdir()} == {"skill"},
                        5, "Invalid unbuilt runtime revision")
                runtime.check_inputs(directory, spec["runtime"])
                builder.tree_check(directory, lint=True, link_root=directory)
            elif action in ("enable", "rollback"):
                doctor.check_revision(revision, directory, unit, record, binding, full=True)
            elif spec.get("runtime"):
                runtime.check(revision, directory, record, binding)
            if record["mode"] != "dev":
                for artifact in spec["artifacts"]:
                    require(inside(directory, artifact).exists(), 6, "Missing build artifact")
        if current == binding:
            action = "unchanged"
        elif not self.preview:
            tx.commit(self.paths, self.data, unit, host, record, binding, plan,
                      defer_gc=action == "update")
        self.result(unit, host, action)

    def change(self, unit, hosts, command):
        record = self.data["units"].get(unit)
        require(record, 2, "Unit not installed")
        for host in select(record["hosts"], hosts):
            self.targets.add(host)
            binding = None
            if command in ("enable", "disable"):
                binding = dict(record["hosts"][host], status=command + "d")
            self.attempt(lambda: self.project(unit, host, record, binding, command), unit, host)

    def rollback(self, unit, hosts):
        record = self.data["units"].get(unit)
        require(record, 2, "Unit not installed")
        selected = select(record["hosts"], hosts)
        available = [h for h in selected if "previous" in record["hosts"][h]]
        require(available and (not hosts or available == selected), 2,
                "No previous version is kept for this unit and host")

        def switch(host):
            current = record["hosts"][host]
            previous = current["previous"]
            binding = state.keep_previous(dict(previous, status=current["status"]), current)
            if not current.get("rolled_back"):
                binding["rolled_back"] = True
            bundle = record["type"] == "bundle"
            state.validate_binding(self.paths, unit, host, binding, bundle=bundle)
            if binding["status"] == "disabled":
                # Nothing is mounted, but never make an unusable version current.
                doctor.check_skills(Path(binding["install_dir"]), binding["spec_snapshot"])
                doctor.check_revision(self.paths.revisions(unit) / binding["rev_id"],
                                      Path(binding["install_dir"]), unit, record, binding, full=True)
            self.project(unit, host, record, binding, "rollback")
            self.report.results[-1].update({"from": current["resolved_commit"],
                                            "to": previous["resolved_commit"]})

        for host in selected:
            self.targets.add(host)
            if host in available:
                self.attempt(lambda: switch(host), unit, host)
            else:
                self.result(unit, host, "skip", reason="No previous version is kept")

    def preflight_revert(self):
        self.report.revert_preflight = True
        view = tx.before_view(self.paths, self.data, self.report)
        for host, key in state.orphan_baselines(self.data):
            if key not in view.unavailable:
                self.report.fail(doctor.orphan_error(self.paths, self.data, host, key, view), host=host)
        if state.manages_host(self.data, "agy"):
            agy = adapter(self.paths, self.data, None, "agy", view)
            self.attempt(lambda: agy.check_occupants(4), None, "agy")
        for unit, record in self.data["units"].items():
            for host in record["hosts"]:
                client = adapter(self.paths, self.data, unit, host, view)
                for check in client.revert_checks():
                    self.attempt(check, unit, host)
        self.report.errors.sort(key=lambda error: error["code"] != 4)
        return self.report

    def revert(self):
        for unit in list(self.data["units"]):
            if self.preview:
                for host in self.data["units"][unit]["hosts"]:
                    self.result(unit, host, "uninstall")
            else:
                self.change(unit, None, "uninstall")

    def review(self, unit, item, bindings, *, display):
        source = item["source"]
        sha = source["commit"]
        with tempfile.TemporaryDirectory(prefix="shub-review-") as tmp:
            folder = Path(tmp)
            directory = builder.checkout(folder, item, sha)
            builder.snapshot(self.paths, unit, item, directory, False, revision=folder)
            reviewed = []
            for binding in bindings:
                previous = dict(binding["source"], commit=binding["resolved_commit"])
                if previous not in reviewed:
                    diff = git_ops.review(folder, previous, source, bundle=item["type"] == "bundle")
                    if display:
                        self.report.results.append(dict(unit=unit, **diff))
                        self.report.successes += 1
                    reviewed.append(previous)

    def allow_third_party(self, unit, item, old, targets, update):
        """Return whether to proceed past the review phase for this source."""
        source = item["source"]
        apply = getattr(self.args, "apply_third_party", False)
        if apply:
            require(self.args.confirm_sha == source["commit"], 5, "Confirmed SHA differs from catalog")
        if not old:
            return True
        hosts = old["hosts"]
        bound = [hosts[h] for h in targets if h in hosts] or list(hosts.values())
        changed = [b for b in bound if b["source"] != source or b["resolved_commit"] != source["commit"]]
        if not update and not changed and old["source"] == source:
            return True
        require(update or apply, 5, "Use update to review and confirm a changed third-party source")
        if self.preview:
            return True
        self.review(unit, item, changed or bound, display=not apply)
        return apply

    def install(self, unit, item, update=False):
        args = self.args
        old = self.data["units"].get(unit)
        dev = None
        if not update:
            targets = install_targets(self.paths, item, args.to)
            if getattr(args, "dev", None) is not None:
                dev = builder.dev_root(args.dev, self.paths, targets, supplied=True)
        if update and old["mode"] == "dev":
            saved = Path(old["dev_source_path"])
            dev = builder.dev_root(saved, self.paths, old["hosts"])
            require(saved == dev, 5, "Development source was redirected")
        require(not dev or item["trust"] == "own", 5, "Development requires an own source")
        if old:
            require(old["trust"] == item["trust"] and old["type"] == item["type"],
                    5, "Cannot change trust or type of an installed unit")
            require(old["dev_source_path"] == (dev.as_posix() if dev else None),
                    2, "Uninstall before changing development mode or path")
        if update:
            self.targets.update(old["hosts"])
            active = [h for h, b in old["hosts"].items() if b["status"] == "enabled"]
            targets = []
            if "agy" in old["hosts"] and "agy" not in active:
                try:
                    adapter(self.paths, self.data, unit, "agy").check_mounts()
                except HubError as exc:
                    self.report.fail(exc, unit=unit, host="agy")
                    if not active:
                        return
            # Detect drift even if fetching or building the replacement would fail.
            for host in active:
                try:
                    adapter(self.paths, self.data, unit, host).plan(None)
                except HubError as exc:
                    self.report.fail(exc, unit=unit, host=host)
                else:
                    targets.append(host)
            if active and not targets:
                return
        else:
            require(targets, 2, "No eligible local hosts detected")
            self.targets.update(targets)
            if "agy" in targets:
                try:
                    adapter(self.paths, self.data, unit, "agy").check_mounts()
                except HubError as exc:
                    self.report.fail(exc, unit=unit, host="agy")
                    targets.remove("agy")
                    if not targets:
                        return
        if item["trust"] == "third_party" and not self.allow_third_party(unit, item, old, targets, update):
            return
        if not targets:
            return
        sha, changes, repaired = None, {}, set()
        if update and not dev and item["trust"] == "own":
            sha, changes, repaired = self.compare(unit, item, old, targets)
            targets = list(changes)
            if not targets:
                return

        source_dir = builder.dev_directory(dev, item, self.paths, targets) if dev else None
        build = not dev or getattr(args, "build", False)
        if not update and old:
            fingerprint = builder.dev_digest(source_dir) if dev else None
            pin = item["source"].get("commit")
            for host in list(targets):
                binding = old["hosts"].get(host)
                if not binding or binding["source"] != item["source"]:
                    continue
                if not dev and pin and binding["resolved_commit"] != pin:
                    continue
                spec = binding["spec_snapshot"]
                if dev and binding.get("dev_digest") != fingerprint:
                    continue
                if dev and build and (spec.get("dev_source_sha256") != fingerprint or any(
                        not inside(Path(binding["install_dir"]), p).exists() for p in spec["artifacts"])):
                    continue
                if spec.get("runtime") and build and not runtime.runtime_ready(
                        self.paths.revisions(unit) / binding["rev_id"], Path(binding["install_dir"]), spec):
                    continue
                refreshed = dict(spec, requires_cli=item.get("requires_cli", []))
                enabled = dict(binding, status="enabled", spec_snapshot=refreshed)
                self.attempt(lambda: self.project(unit, host, old, enabled, "enable"), unit, host)
                targets.remove(host)
        if not targets:
            return
        action = "update" if update else "install"
        if self.preview:
            review = False
            for host in targets:
                binding = old["hosts"][host] if update else None
                if update and item["trust"] == "third_party" and not args.apply_third_party:
                    if (binding["source"] == item["source"]
                            and binding["resolved_commit"] == item["source"]["commit"]):
                        self.result(unit, host, "unchanged")
                        continue
                    review = True
                self.result(unit, host, action)
            self.describe(unit, changes.values())
            if review:
                self.report.results.append(dict(
                    unit=unit, guidance=f"Use update {unit} to review this third-party change."))
            return
        if not dev and sha is None:
            sha = git_ops.resolve(item["source"])
        try:
            with builder.prepared_source(self.paths, unit, item, sha, dev, targets) as (base, source):
                root = state.stage(self.paths, self.data, unit, sha, targets)
                target = "skill" if "runtime" in item["source"] else None
                directory = builder.populate(root, base, source, dev=dev is not None, target_subdir=target)
                if target:
                    require(directory == root / "skill", 5, "Invalid runtime layout")
            # Fingerprint the actual copy before a build can add generated files.
            fingerprint = builder.dev_digest(directory) if dev else None
            spec = builder.snapshot(self.paths, unit, item, directory, build, revision=root)
            if dev and build:
                spec["dev_source_sha256"] = fingerprint
            if update and dev:
                if spec.get("runtime") and not runtime.runtime_ready(root, directory, spec):
                    raise HubError(6, "Development update missing runtime, use install --dev with --build")
                require(all((directory / path).exists() for path in spec["artifacts"]),
                        6, "Development update missing artifacts, use install --dev with --build")
        except OSError:
            raise HubError(6, "Source preparation failed") from None
        record = dict(type=item["type"], trust=item["trust"], mode="dev" if dev else "installed",
                      dev_source_path=dev.as_posix() if dev else None, source=item["source"])

        def switch(host):
            client = adapter(self.paths, self.data, unit, host)
            binding = client.bind(directory, root.name, sha, spec, item["source"])
            if dev:
                binding["dev_digest"] = fingerprint
            current = old["hosts"].get(host) if old else None
            if current and not dev:
                same = current["resolved_commit"] == sha and current["source"] == item["source"]
                if not same and host not in repaired:
                    binding = state.keep_previous(binding, current)
                else:
                    # A damaged copy is no use as the version to return to.
                    binding.update({k: current[k] for k in ("previous", "rolled_back") if k in current})
            self.project(unit, host, record, binding, action)

        for host in targets:
            self.attempt(lambda: switch(host), unit, host)
        switched = self.data["units"].get(unit, {}).get("hosts", {})
        self.describe(unit, [changes[h] for h in targets if h in changes
                             and switched[h]["rev_id"] == root.name])

    def execute(self):
        try:
            return self.dispatch()
        finally:
            if self.scratch is not None:
                self.scratch.cleanup()

    def dispatch(self):
        args = self.args
        cmd = args.command
        if cmd == "revert":
            self.revert()
        elif cmd == "rollback":
            self.rollback(args.name, args.host)
        elif cmd in ("disable", "enable", "uninstall"):
            self.change(args.name, args.host, cmd)
        else:
            items = config.catalog(self.paths.catalog)
            if cmd == "bootstrap":
                names = (select(items, args.select) if args.select else
                         [n for n, item in items.items() if item.get("default_bootstrap")])
            elif cmd == "update":
                names = select(self.data["units"], [args.name] if args.name else None)
            else:
                names = select(items, [args.name])
            for name in names:
                if name in items and not config.supported(items[name]):
                    if cmd == "bootstrap":
                        self.report.results.append(dict(
                            unit=name, action="skip", reason="unsupported_platform",
                            platform=config.current_platform(),
                            platforms=items[name]["platforms"], preview=self.preview,
                        ))
                        continue
                    msg = f"Unsupported platform; uninstall {name}" if cmd == "update" else f"Unsupported platform: {config.current_platform() or sys.platform}"
                    self.report.fail(HubError(2, msg), unit=name)
                    continue
                # Never carry an unpublished revision into another unit's build.
                if not self.preview and self.data["pending_cleanup"]:
                    state.collect(self.paths, self.data, cmd)
                if name not in items:
                    self.report.fail(HubError(2, "Installed unit missing from catalog"), unit=name)
                    continue
                self.attempt(lambda: self.install(name, items[name], cmd == "update"), name)
        return self.report


def run(paths, args):
    cmd = args.command
    if cmd == "list":
        return listing(paths, state.load(paths), args.host)
    if cmd == "catalog":
        return browse(paths, state.load(paths), args.type, args.tag, detail=args.json)
    if cmd == "check":
        return checker.run(paths, args)
    if cmd == "doctor":
        return doctor.run(paths, state.load(paths), args.unit, args.host,
                          args.mcp_smoke, args.smoke_timeout)
    if cmd == "bootstrap" and not (args.select or args.all_default):
        report = browse(paths, state.load(paths))
        report.results.append(dict(guidance="Use --select a,b or --all-default with --yes to install."))
        return report
    # Check the home before creating even the lock directory. Re-read under the
    # lock so another writer cannot change the binding between check and use.
    data = state.load(paths, mutation=True)
    if getattr(args, "name", None) is not None:
        identifier(args.name)
    if cmd == "install":
        recovering = (data["pending_tx"] is not None or data.get("pending_mount_cleanup")
                      or bool(data["pending_cleanup"] or data["deferred_gc"]))
        items = config.catalog(paths.catalog) if (paths.catalog.exists() or not recovering) else None
        if items is not None and args.name in items and not config.supported(items[args.name]):
            allowed = ", ".join(items[args.name]["platforms"])
            plat = config.current_platform() or sys.platform
            raise HubError(2, f"Unsupported platform: {plat} (capability supports {allowed})")
        targets = args.to
        if not targets and (args.dev is not None or not recovering):
            if items is None:
                items = config.catalog(paths.catalog)
            require(args.name in items, 2, "Unknown or unavailable target")
            targets = install_targets(paths, items[args.name], None)
        if args.dev is not None:
            # Reject overlap before taking the lock or retrying any recovery work.
            builder.dev_root(args.dev, paths, targets, supplied=True)
        # Reject an unusable sole target before creating the lock or staging a
        # revision. Planning re-reads the registry under lock for every AGY write.
        if targets == ["agy"] and not recovering:
            check = Engine(paths, args, data, True)
            check.attempt(adapter(paths, data, args.name, "agy").read_registry, args.name, "agy")
            if check.report.errors:
                return check.report
    if cmd == "update":
        require(bool(args.name) != args.all, 2, "Choose one unit or --all")
    if cmd in ("install", "update"):
        if args.confirm_sha is not None and not args.apply_third_party:
            record = data["units"].get(args.name) if cmd == "update" else None
            require(record and record["trust"] == "own" and record["mode"] != "dev", 2,
                    "--confirm-sha requires --apply-third-party or an installed own unit")
            require(SHA.fullmatch(args.confirm_sha), 2, "--confirm-sha requires a full SHA")
        if args.apply_third_party:
            require(args.confirm_sha is not None and SHA.fullmatch(args.confirm_sha),
                    5, "Third-party apply requires a full SHA")
    if cmd == "revert":
        require(args.yes or args.dry_run, 2, "Revert requires --yes or --dry-run")
        check = Engine(paths, args, data, True).preflight_revert()
        if check.errors:
            return check
    preview = getattr(args, "dry_run", False) or (cmd == "bootstrap" and not args.yes)
    if preview:
        return Engine(paths, args, data, True).execute()
    if cmd == "revert" and not paths.hub.exists():
        return Report()
    with state.lock(paths):
        data = state.load(paths, mutation=True)
        if cmd == "revert":
            check = Engine(paths, args, data, True).preflight_revert()
            if check.errors:
                return check
        revert_agy = cmd == "revert" and state.manages_host(data, "agy")
        tx.recover(paths, data)
        if data.get("pending_mount_cleanup"):
            state.prune_mounts(paths, data, required=True)
        if cmd != "revert":
            tx.collect_journals(paths, data)
            state.collect(paths, data, cmd)
        owners = state.revision_hosts(data)
        engine = Engine(paths, args, data, False)
        try:
            engine.execute()
        except HubError as exc:
            engine.report.fail(exc)
        finally:
            if (data["pending_tx"] is None and engine.report.code != 9
                    and not (cmd == "revert" and engine.report.code == 4)):
                removed = args.name if cmd == "uninstall" and args.name not in data["units"] else None
                try:
                    tx.collect_journals(paths, data)
                    state.collect(paths, data, cmd, owners=owners, uninstalled=removed)
                except HubError as exc:
                    engine.report.fail(exc)
                if revert_agy or "agy" in engine.targets:
                    try:
                        required = revert_agy and not state.manages_host(data, "agy")
                        state.prune_mounts(paths, data, required=required)
                    except HubError as exc:
                        engine.report.fail(exc)
                if data["deferred_gc"]:
                    engine.report.results.append(dict(deferred_gc=data["deferred_gc"]))
                if cmd == "revert" and not engine.report.errors:
                    if state.occupied(data):
                        engine.report.fail(HubError(9, "Revert incomplete, managed state remains"))
                    else:
                        paths.ledger.unlink(missing_ok=True)
        if cmd == "bootstrap" and data["pending_tx"] is None:
            # A switched revision is queued at publication until collection above.
            check = doctor.run(paths, data, hosts=engine.targets)
            engine.report.results.extend(check.results)
            if not engine.report.errors:
                engine.report.successes = 0
            engine.report.errors.extend(check.errors)
        return engine.report
