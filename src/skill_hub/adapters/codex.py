from .base import Adapter, ManagedEdits, digest
from .. import toml_writer as toml
from ..models import HubError, require


class Codex(Adapter):
    def check_baseline(self, key):
        text = (self.read(key) or b"").decode("utf-8")
        toml.split(text, None, self.baseline[key])

    def servers(self, plan, new):
        old, added = self.entries(self.old), self.entries(new)
        if not old and not added:
            return
        raw = self.read("config_toml")
        try:
            edits = ManagedEdits("codex_toml", raw)
        except UnicodeError:
            raise HubError(7, "Invalid host TOML encoding") from None
        base = plan.origin("config_toml", raw)
        managed = {k: v for binding in self.active.values() for k, v in self.entries(binding).items()}
        external, original, start = toml.split(edits.text, managed, base)
        if old == added:
            return
        # The verified block may have an external suffix. Preserve it in place.
        edits.replace(start, start + len(edits.text) - len(external), "")
        for key in old:
            del managed[key]
        require(not (original.get("mcp_servers", {}).keys() | managed.keys()) & added.keys(),
                3, "Occupied Codex MCP name")
        managed.update(added)
        block = toml.encode(managed)
        if block:
            base["added_newline"] = bool(external and not external.endswith("\n"))
            if base["added_newline"]:
                edits.replace(len(external), len(external), "\n")
            base["managed_block_sha256"] = digest(block.encode())
            edits.replace(len(edits.text), len(edits.text), block)
        toml.verify(toml.parse(edits.text), original, managed)
        plan.write("config_toml", edits, not external.strip(), bool(block))
