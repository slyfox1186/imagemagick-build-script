"""Subprocess execution, child environments, and the sudo credential cache.

Child environments are composed from an allowlist rather than scrubbed of named
variables. A Conda environment (the launcher runs this build inside one) reaches
a native build through `LD_LIBRARY_PATH`, `CMAKE_PREFIX_PATH`,
`PKG_CONFIG_PATH`, `CONDA_BUILD_SYSROOT`, `SSL_CERT_FILE` and activation-set
`CC`/`CFLAGS`/`LDFLAGS`; starting from a curated base makes that leakage
structurally impossible instead of enumerably unlikely.
"""

from __future__ import annotations

import io
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import IO

from . import shellquote
from .configure_progress import ConfigureProgress, configuration_tool
from .download_progress import DownloadProgress, progress_arguments, terminal_progress
from .errors import BuildError, SignalStop
from .logging import Logger, format_duration, safe_text

# Supported hosts provide the bootstrap toolchain in these administrator-
# controlled locations. Starting from a deterministic base prevents an
# unrelated user-local executable from silently replacing a build tool.
# The conventional order puts /usr/local first, so a compiler the administrator
# installed there wins over the distribution's.
BASE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# The working directory of every command that needs no particular one. The
# invocation directory could hold a Git repository whose config redirects
# fetches, or Python modules that `-m` and `-c` import first.
NEUTRAL_DIRECTORY = "/"

# Variables a build legitimately needs from the invoking session. Everything
# else is dropped, including every variable a Python environment manager sets.
_INHERITED_EXACT = (
    "HOME",
    "USER",
    "LOGNAME",
    "TERM",
    "SHELL",
    "TMPDIR",
    "NO_COLOR",
    "SOURCE_DATE_EPOCH",
    "GIT_TERMINAL_PROMPT",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
)
_INHERITED_PREFIXES = ("LC_", "LANG", "XDG_", "SUDO_")


def base_environment() -> dict[str, str]:
    """The starting environment for every child process this build runs."""
    environment: dict[str, str] = {}
    for name, value in os.environ.items():
        if name in _INHERITED_EXACT or name.startswith(_INHERITED_PREFIXES):
            environment[name] = value
    environment["PATH"] = BASE_PATH
    # Deterministic collation and timestamps: a locale-dependent sort would
    # reorder generated lists between hosts, and a local time zone would change
    # bytes in build output that is otherwise reproducible.
    environment["LC_ALL"] = "C"
    environment["TZ"] = "UTC"
    return environment


class CommandFailed(BuildError):
    """A logged command exited non-zero."""

    def __init__(self, message: str, exit_code: int, command: str) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.command = command


def _is_sudo(arguments: Sequence[str]) -> bool:
    return Path(arguments[0]).name == "sudo"


def _terminate_process(
    process: subprocess.Popen[bytes], sudo: bool, original: BaseException
) -> None:
    if sudo:
        # sudo relays TERM and waits for its privileged command, but cannot
        # relay KILL. Killing sudo could orphan an installer and let it race
        # rollback. Retain locks until sudo confirms command termination.
        process.send_signal(signal.SIGTERM)
        process.wait()
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except PermissionError as error:
        original.add_note(f"Unable to signal every process in group {process.pid}: {error}")
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError as error:
            original.add_note(f"Unable to kill every process in group {process.pid}: {error}")
        process.wait()


@contextmanager
def managed_process(
    arguments: Sequence[str],
    *,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    stdin: int | IO[bytes] | None = None,
    stdout: int | IO[bytes] | None = None,
    stderr: int | None = None,
) -> Iterator[subprocess.Popen[bytes]]:
    """Start the command; reap it and stop its processes before unwinding a build.

    Every command but sudo runs in a new process group: killing only make
    would leave its compiler children writing after locks have been released
    or installation rollback has started.

    sudo stays in the build's own process group, the terminal's foreground
    group. With `use_pty` (the Debian and Ubuntu default) sudo compares its
    group with the terminal's foreground group; from a background group it
    runs the command in the background of a private pty, where apt's
    tcsetattr() on the dpkg front end draws SIGTTOU, the command stops, sudo
    suspends itself, and no shell exists to resume either. In the foreground
    the password prompt is reachable and the terminal's Ctrl+C reaches sudo,
    which relays it.
    """
    sudo = _is_sudo(arguments)
    process = subprocess.Popen(
        list(arguments),
        cwd=cwd,
        env=env,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        process_group=None if sudo else 0,
    )
    try:
        yield process
    except BaseException as original:
        while True:
            try:
                _terminate_process(process, sudo, original)
                break
            except (KeyboardInterrupt, SignalStop):
                # A second cancellation must not release locks or start rollback
                # while the original command can still write. Retry shutdown;
                # the first exception is reported once termination is confirmed.
                continue
        raise
    finally:
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()


CANCELLATION_SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)


@contextmanager
def defer_cancellation() -> Iterator[list[str]]:
    """Hold off cancellation while a recovery must run to its end.

    Yields the names of the signals that arrived. The handler only records
    them: logging from a signal handler can re-enter a buffered stream. The
    terminal's Ctrl+C still reaches a foreground sudo command directly, so a
    step can fail; the caller then continues with the next step.
    """
    if threading.current_thread() is not threading.main_thread():
        yield []
        return
    received: list[str] = []

    def record(signal_number: int, _frame: object) -> None:
        received.append(signal.Signals(signal_number).name)

    previous = {number: signal.signal(number, record) for number in CANCELLATION_SIGNALS}
    try:
        yield received
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


class Runner:
    """Runs commands with this project's logging and environment behavior."""

    def __init__(self, logger: Logger, environment: dict[str, str], *, debug: bool = False) -> None:
        self.logger = logger
        self.environment = environment
        self.debug = debug
        self.log_file: Path | None = None
        self._keepalive_stop = threading.Event()
        self._keepalive_thread: threading.Thread | None = None

    # -- environment -----------------------------------------------------

    def child_environment(self, overrides: Mapping[str, str] | None = None) -> dict[str, str]:
        return {**self.environment, **(overrides or {})}

    # -- logging helpers -------------------------------------------------

    def _log_size(self) -> int | None:
        if self.log_file is None:
            return None
        try:
            return self.log_file.stat().st_size
        except OSError as error:
            self.logger.warn(
                f"Cannot locate the start of command output in '{self.log_file}' ({error}). Check access to the log. Automatic replay is unavailable for this command."
            )
            return None

    def _replay_log(self, start: int | None) -> None:
        """Read the failed command's output without copying it back into the log."""
        if self.log_file is None or start is None:
            return
        try:
            with self.log_file.open("rb") as source:
                source.seek(start)
                with io.TextIOWrapper(
                    source, encoding="utf-8", errors="replace", newline=""
                ) as handle:
                    for payload in iter(lambda: handle.read(65536), ""):
                        sys.stderr.write(safe_text(payload))
                    sys.stderr.flush()
        except OSError as error:
            self.logger.warn(
                f"Could not replay the failed command's output from '{self.log_file}' ({error}). Check read access to the log."
            )

    # -- execution -------------------------------------------------------

    def run_logged(
        self,
        arguments: Sequence[str],
        *,
        cwd: Path | None = None,
        env_overrides: Mapping[str, str] | None = None,
        stdin_text: str | None = None,
        quiet: bool = False,
        display: str | None = None,
        download: str = "",
    ) -> int:
        try:
            return self._run_logged(
                arguments,
                cwd=cwd,
                env_overrides=env_overrides,
                stdin_text=stdin_text,
                quiet=quiet,
                display=display,
                progress_label=download if download and terminal_progress() else "",
            )
        except FileNotFoundError as error:
            self.logger.error(f"Unable to run command: {error}")
            return 127
        except OSError as error:
            raise BuildError(f"Unable to run or record command output: {error}") from error

    def _run_logged(
        self,
        arguments: Sequence[str],
        *,
        cwd: Path | None = None,
        env_overrides: Mapping[str, str] | None = None,
        stdin_text: str | None = None,
        quiet: bool = False,
        display: str | None = None,
        progress_label: str = "",
    ) -> int:
        """Run a command, log it, and return its status instead of raising.

        Callers that recover from a failure rather than abort on it (a download
        that falls back to a mirror, a clone that retries) use this directly;
        `execute` is this plus fail-on-non-zero. `display` replaces the echoed
        argv on the terminal only, for commands whose arguments are long file
        lists; the build log still records the complete command.
        """
        if not arguments:
            raise BuildError("run_logged() called without a command.")
        if progress_label:
            arguments = progress_arguments(arguments)
        self.logger.run(arguments=arguments, quiet=quiet or bool(progress_label), shown=display)
        started = self.logger.elapsed_seconds
        environment = self.child_environment(env_overrides)
        working_directory = str(cwd) if cwd is not None else NEUTRAL_DIRECTORY

        start = self._log_size() if not self.debug and self.log_file is not None else None
        progress: DownloadProgress | ConfigureProgress | None = None
        if progress_label:
            progress = DownloadProgress(
                progress_label, arguments, sys.stderr, verbose=self.debug or self.log_file is None
            )
        elif start is not None and not quiet and (tool := configuration_tool(arguments)):
            if terminal_progress() and sys.stdout.isatty():
                progress = ConfigureProgress(tool, sys.stderr)
        if progress or (self.debug and self.log_file is not None):
            exit_code = self._run_teed(
                arguments, working_directory, environment, stdin_text, progress
            )
        else:
            with ExitStack() as stack:
                # Without a log file, output goes straight to the terminal.
                sink = (
                    None if self.log_file is None else stack.enter_context(self.log_file.open("ab"))
                )
                with managed_process(
                    arguments,
                    cwd=working_directory,
                    env=environment,
                    stdout=sink,
                    stderr=None if sink is None else subprocess.STDOUT,
                    stdin=subprocess.PIPE if stdin_text is not None else None,
                ) as process:
                    process.communicate(stdin_text.encode() if stdin_text is not None else None)
                    exit_code = process.wait()
        if exit_code != 0:
            self._replay_log(start)

        # Only the slow commands get a timing line. A compile that ran for
        # twenty minutes is worth recording; a version probe that took no
        # measurable time would push the useful output off the screen.
        duration = self.logger.elapsed_seconds - started
        if exit_code == 0 and duration >= 30:
            self.logger.time(
                f"finished in {format_duration(duration)}",
                quiet=quiet or isinstance(progress, ConfigureProgress),
            )
        return exit_code

    def _run_teed(
        self,
        arguments: Sequence[str],
        cwd: str | None,
        environment: Mapping[str, str],
        stdin_text: str | None,
        progress: DownloadProgress | ConfigureProgress | None,
    ) -> int:
        """Stream a command's output while also recording it.

        A log write that fails here takes the command down with it: under the
        debug flag the log is the artifact the user asked for, and silently
        producing a partial one would make a bug report misleading.
        """
        log_file = self.log_file or Path(os.devnull)
        # A file-backed input avoids a pipe deadlock when a child produces
        # output before reading all its input. Output remains bounded chunks.
        with log_file.open("ab") as sink, tempfile.TemporaryFile() as source:
            if stdin_text is not None:
                source.write(stdin_text.encode())
                source.seek(0)
            with managed_process(
                arguments,
                cwd=cwd,
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=source if stdin_text is not None else None,
            ) as process:
                assert process.stdout is not None
                output = process.stdout.fileno()
                chunks = iter(lambda: os.read(output, 65536), b"")
                if progress:
                    try:
                        if isinstance(progress, ConfigureProgress):
                            progress.stream(output, sink)
                        else:
                            progress.stream(chunks, sink)
                        exit_code = process.wait()
                    except BaseException:
                        try:
                            progress.draw("stopped")
                        except (OSError, ValueError):
                            pass
                        raise
                    progress.draw("done" if exit_code == 0 else "failed")
                else:
                    for chunk in chunks:
                        sys.stdout.buffer.write(chunk)
                        sys.stdout.flush()
                        sink.write(chunk)
                    exit_code = process.wait()
                sink.flush()
                return exit_code

    def execute(
        self,
        arguments: Sequence[str],
        *,
        cwd: Path | None = None,
        env_overrides: Mapping[str, str] | None = None,
        stdin_text: str | None = None,
        display: str | None = None,
    ) -> None:
        """Run a command and abort the build if it fails."""
        command_display = display or shellquote.join(list(arguments))
        exit_code = self.run_logged(
            arguments,
            cwd=cwd,
            env_overrides=env_overrides,
            stdin_text=stdin_text,
            display=display,
        )
        # Not notified here: the failure reaches main's report, which notifies once.
        if exit_code != 0:
            raise CommandFailed(
                f"Command failed with exit code {exit_code}: '{command_display}'.",
                exit_code,
                command_display,
            )

    def capture(
        self,
        arguments: Sequence[str],
        *,
        cwd: Path | None = None,
        env_overrides: Mapping[str, str] | None = None,
        timeout: float | None = 30,
        stdin_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run a command for its output, never raising.

        Probes decide optional behavior. Turning a missing optional feature
        into an exception would abort builds the recipe deliberately wrote to
        continue, so a missing executable and a non-zero exit are reported the
        same way: through the returned status.
        """
        try:
            with managed_process(
                arguments,
                cwd=str(cwd) if cwd is not None else NEUTRAL_DIRECTORY,
                env=self.child_environment(env_overrides),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.PIPE if stdin_text is not None else None,
            ) as process:
                stdout, stderr = process.communicate(
                    stdin_text.encode() if stdin_text is not None else None, timeout=timeout
                )
                return subprocess.CompletedProcess(
                    list(arguments),
                    process.returncode,
                    stdout.decode(errors="replace"),
                    stderr.decode(errors="replace"),
                )
        except (OSError, subprocess.SubprocessError) as error:
            return subprocess.CompletedProcess(list(arguments), 127, "", str(error))

    def probe(self, arguments: Sequence[str], *, timeout: float | None = 30) -> bool:
        return self.capture(arguments, timeout=timeout).returncode == 0

    def which(self, tool: str) -> str | None:
        return shutil.which(tool, path=self.environment.get("PATH", BASE_PATH))

    # -- sudo ------------------------------------------------------------

    def require_sudo(self) -> None:
        if self.which("sudo") is None:
            raise BuildError("This script requires 'sudo' (run on a system with sudo configured).")
        # Prompt once up front; failing mid-build after an hour of compiling is
        # a worse experience than a password prompt before any work starts.
        completed = subprocess.run(
            ["sudo", "-v"], env=self.child_environment(), check=False, cwd=NEUTRAL_DIRECTORY
        )
        if completed.returncode != 0:
            raise BuildError("Unable to validate 'sudo' credentials.")
        self.start_sudo_keepalive()

    def start_sudo_keepalive(self) -> None:
        """Keep the cached credential fresh for the whole build.

        Without this the single `sudo -v` above expires (sudo's
        `timestamp_timeout`, 15 minutes by default) and every later step
        prompts again in the middle of a compile.
        """
        if self._keepalive_thread is not None and self._keepalive_thread.is_alive():
            return
        # A thread that stopped after a refused refresh is replaced, so a
        # later `require_sudo` keeps the new credential fresh too.
        self._keepalive_stop.clear()

        def refresh() -> None:
            while not self._keepalive_stop.wait(50):
                # -n never prompts. If the credential cannot be refreshed
                # without one, stop instead of spinning.
                if self.capture(["sudo", "-n", "-v"], timeout=10).returncode != 0:
                    return

        self._keepalive_thread = threading.Thread(
            target=refresh, name="sudo-keepalive", daemon=True
        )
        self._keepalive_thread.start()

    def stop_sudo_keepalive(self) -> None:
        if self._keepalive_thread is None:
            return
        self._keepalive_stop.set()
        # A refresh has a ten-second deadline plus process cleanup time.
        self._keepalive_thread.join(timeout=12)
        self._keepalive_thread = None


def notify_failure(message: str) -> None:
    """Desktop notification on failure, when one is available.

    `notify-send` is optional and absent on headless systems, so its absence
    must not itself become a reported error right before the real one.
    """
    if shutil.which("notify-send") is None:
        return
    try:
        subprocess.run(
            ["notify-send", "-t", "5000", "--", message],
            cwd=NEUTRAL_DIRECTORY,
            capture_output=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        # Desktop notification is best-effort and must never mask build failure.
        pass
