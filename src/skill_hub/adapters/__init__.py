from .agy import Agy
from .claude import Claude
from .codex import Codex


def adapter(paths, state, unit, host, view=None):
    return {"agy": Agy, "claude": Claude, "codex": Codex}[host](paths, state, unit, host, view)
