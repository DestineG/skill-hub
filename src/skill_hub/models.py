"""Shared contract constants and errors safe to display at the CLI boundary."""

from dataclasses import dataclass, field

HOSTS = ("agy", "claude", "codex")
PLATFORMS = ("windows", "linux", "macos")
LABELS = {
    1: "INTERNAL", 2: "INVALID", 3: "CONFLICT", 4: "DIVERGED", 5: "SECURITY",
    6: "FAILED", 7: "HOST_ERROR", 8: "DOCTOR_FAILED", 9: "RECOVERY_REQUIRED",
    12: "PARTIAL",
}


class HubError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def require(condition, code=2, message="Invalid schema"):
    if not condition:
        raise HubError(code, message)


@dataclass
class Report:
    results: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    successes: int = 0
    revert_preflight: bool = False

    def fail(self, error, **context):
        self.errors.append(dict(code=error.code, kind=LABELS[error.code],
                                message=str(error), **context))

    @property
    def code(self):
        codes = [err["code"] for err in self.errors]
        for code in ((4, 9) if self.revert_preflight else (9, 4)):
            if code in codes:
                return code
        if codes and self.successes:
            return 12
        return codes[0] if codes else 0
