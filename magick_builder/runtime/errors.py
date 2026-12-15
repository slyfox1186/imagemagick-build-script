"""Failure types shared by every module.

`BuildError` replaces the Bash `fail()` helper. Raising rather than exiting is
what makes the recovery sites (a download that falls back to a mirror, a probe
whose failure is expected) expressible at all: Bash had to choose between
`fail`, which exits, and `warn` plus a return code, which callers could forget
to check.
"""

from __future__ import annotations

import errno

REPOSITORY_URL = "https://github.com/slyfox1186/imagemagick-build-script"
ISSUE_TRACKER_URL = f"{REPOSITORY_URL}/issues"


class SignalStop(BaseException):
    """A termination signal, carrying the exit status it should produce."""

    def __init__(self, name: str, exit_code: int) -> None:
        super().__init__(name)
        self.name = name
        self.exit_code = exit_code


class BuildError(Exception):
    """A fatal, reportable build failure."""


class UsageError(BuildError):
    """An invalid command line or configuration file.

    Separate from `BuildError` so the launcher can report it without the
    bug-report footer: a mistyped option is not a defect worth filing.
    """


def failure_details(error: BaseException) -> list[str]:
    """Preserve explicit causes and recovery notes without repeating wrapped diagnostics."""
    details = [str(error).strip() or type(error).__name__]
    cause: BaseException | None = error
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if str(cause) and not any(str(cause) in line for line in details):
            details.append(f"Cause: {cause}")
        details.extend(getattr(cause, "__notes__", ()))
        if isinstance(cause, OSError):
            if cause.errno in (errno.ENOSPC, errno.EDQUOT):
                details.append(
                    "Free space on the affected filesystem and check your disk quota before retrying."
                )
            elif cause.errno in (errno.EACCES, errno.EPERM):
                details.append(
                    "Check ownership and access permissions on the path and its parent directory. Run the builder as your normal user."
                )
            elif cause.errno == errno.EROFS:
                details.append(
                    "The filesystem is read-only. Choose a writable location or restore write access."
                )
            elif cause.errno == errno.ENOENT:
                details.append(
                    "Check that the named path exists and that any symbolic links point to existing files."
                )
            elif cause.errno == errno.ENOMEM:
                details.append(
                    "Free memory or reduce parallel jobs with '--jobs 1' before retrying."
                )
        cause = cause.__cause__
    return details
