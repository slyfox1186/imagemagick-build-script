"""One live terminal row for configuration tools with no known check total."""

from __future__ import annotations

import os
import re
import select
import time
from collections.abc import Sequence
from pathlib import Path
from typing import BinaryIO, TextIO

from ..usage import color_enabled
from .logging import Palette, format_elapsed


def configuration_tool(arguments: Sequence[str]) -> str:
    tool = Path(arguments[0]).name
    if tool == "configure" or (
        tool == "sh" and len(arguments) > 1 and Path(arguments[1]).name == "configure"
    ):
        return "configure"
    if tool == "cmake" and ("-S" in arguments or "-B" in arguments):
        return "CMake"
    if tool == "meson" and len(arguments) > 1 and arguments[1] == "setup":
        return "Meson"
    return ""


class ConfigureProgress:
    def __init__(self, tool: str, terminal: TextIO) -> None:
        self.tool = tool
        self.terminal = terminal
        self.palette = Palette(color_enabled(terminal) and "NO_COLOR" not in os.environ)
        self.started = time.monotonic()
        self.last_draw = self.started - 1
        self.last_width = 0
        self.checks = 0
        self.activity = ""
        try:
            "━─".encode(terminal.encoding or "ascii")
            self.solid, self.track = "━", "─"
        except UnicodeEncodeError:
            self.solid, self.track = "#", "-"

    def observe(self, line: bytes, *, complete: bool) -> None:
        if line.startswith(b"checking "):
            self.checks += int(complete)
            topic = line[9:].partition(b"...")[0].removeprefix(b"for ")
        elif line.startswith(b"config.status:"):
            topic = b"Writing configuration"
        elif line.startswith(b"-- "):
            topic = line[3:].split(b" - ", 1)[0]
        elif line.startswith((b"Checking ", b"Run-time dependency ", b"Dependency ")):
            topic = line.split(b" : ", 1)[0]
        elif line.startswith((b"Generating targets", b"Writing build.ninja")):
            topic = b"Generating build files"
        else:
            return
        # Only single-column printable text can enter the fixed-width row.
        self.activity = re.sub(rb"[^ -~]+", b" ", topic[:120]).decode("ascii").strip()

    def stream(self, output: int, log: BinaryIO) -> None:
        poller = select.poll()
        poller.register(output, select.POLLIN)
        pending = b""
        while True:
            self.draw()
            if not poller.poll(100):
                continue
            chunk = os.read(output, 65536)
            if not chunk:
                break
            log.write(chunk)
            log.flush()
            lines = re.split(rb"[\r\n]", pending + chunk)
            pending = lines.pop()[:512]
            for line in lines:
                self.observe(line, complete=True)
            if pending:
                self.observe(pending, complete=False)

    def draw(self, status: str = "") -> None:
        now = time.monotonic()
        if not status and now - self.last_draw < 0.08:
            return
        self.last_draw = now
        elapsed = now - self.started
        try:
            columns = os.get_terminal_size(self.terminal.fileno()).columns or 80
        except (OSError, ValueError):
            columns = 80
        width = max(1, min(112, columns - 1))
        clock = format_elapsed(int(elapsed))
        if elapsed < 3600:
            clock = clock[3:]
        count = f"{self.checks} check" + ("" if self.checks == 1 else "s")
        label = count if self.checks else self.tool
        gap = "  " if width >= 46 else " "
        tag = "[PROGRESS]  " if width >= 58 else ""
        label = label.rjust(11)
        available = width - len(tag + label + clock) - 2 * len(gap)
        # Reserve the same space for the final status so the clock stays put.
        cells = min(32, available)
        if available >= 20:
            cells = min(32, max(11, available // 2))
        elif status:
            label = status
        room = available - cells - len(gap)
        detail = status or self.activity
        if room < 7:
            detail = ""
        elif len(detail) > room:
            detail = detail[: room - 3] + "..."

        p = self.palette
        color = p.cyan if not status else p.green if status == "done" else p.red
        if cells >= 5:
            bar = self._bar(cells, elapsed, status, color)
            row = p.paint(p.cyan, tag) + gap.join(
                [bar, p.paint(color, label, bold=True), p.paint(p.yellow, clock)]
            )
            length = len(tag + label + clock) + cells + 2 * len(gap)
            if detail:
                row += gap + p.paint(color if status else "", detail, bold=bool(status))
                length += len(gap + detail)
        else:
            row = label.strip()[:width]
            length = len(row)
        padding = " " * max(0, min(width, self.last_width) - length)
        self.terminal.write("\r" + row + padding + ("\n" if status else ""))
        self.last_width = length
        self.terminal.flush()

    def _bar(self, cells: int, elapsed: float, status: str, color: str) -> str:
        p = self.palette
        if status:
            return p.paint(color, (self.solid if status == "done" else self.track) * cells)
        span = min(7, cells // 3)
        travel = cells - span
        left = travel - abs(int(elapsed * 10) % (2 * travel) - travel)
        edge = self.solid * (span // 3)
        return (
            p.paint(p.dim, self.track * left)
            + p.paint(p.blue, edge)
            + p.paint(color, self.solid * (span - 2 * len(edge)), bold=True)
            + p.paint(p.blue, edge)
            + p.paint(p.dim, self.track * (travel - left))
        )
