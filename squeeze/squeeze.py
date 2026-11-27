#!/usr/bin/env python3
"""squeeze - run a command and condense its output for a reader with a small context budget.

Keeps what matters (errors, failures, tracebacks, the end of the output),
collapses noise (progress bars, ANSI colours, repeated lines) and writes the
full cleaned log to a file. Every shown line carries its line number in that
log, so anything omitted can be fetched later with e.g. `sed -n 120,180p LOG`.

Usage:
    squeeze [options] -- COMMAND [ARGS...]
    COMMAND 2>&1 | squeeze [options]

The exit code of COMMAND is passed through.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Z0-9]")

ERROR_RE = re.compile(
    r"(?i)(\berror(s)?\b|\bfail(ed|ure|ures|ing)?\b|\bfatal\b|\bexception\b|^traceback\b|"
    r"\bpanic(ked)?\b|\bassert(ion)?(error)?\b|segmentation fault|core dumped|"
    r"undefined reference|cannot find|no such file|not found|permission denied|"
    r"\bERR!|✗|✘|❌|^E\s{2,}|^E\s*$)"
)
# Words that look like errors but usually report success ("0 errors", "no failures").
BENIGN_RE = re.compile(
    r"(?i)\b(0|no|zero)\s+(errors?|failures?|failed)\b|\bfailed:?\s*0\b|\berrors?:?\s*0\b"
)
WARNING_RE = re.compile(r"(?i)(\bwarn|warning\b|deprecat)")
# Exception class names such as ZeroDivisionError, NullPointerException, KeyError: ...
EXC_NAME_RE = re.compile(r"\b[A-Z]\w*(Error|Exception)\b")

LOCATION_RES = [
    re.compile(r'File "([^"]+)", line (\d+)'),  # Python
    re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+\.[A-Za-z][A-Za-z0-9]{0,5}):(\d+)(?::\d+)?"),  # path:line[:col]
    re.compile(r"((?:[\w.-]+/)*[\w.-]+\.[A-Za-z][A-Za-z0-9]{0,5})\((\d+),\d+\)"),  # tsc / msbuild
]
LOCATION_IGNORE = re.compile(r"^(https?|localhost|\d+\.\d+)|site-packages|node_modules|<frozen|^/usr/lib")

DIGITS_RE = re.compile(r"\d+")

# Priorities: lower = more important.
P_ERROR, P_ERROR_CTX, P_TAIL, P_HEAD, P_WARN, P_WARN_CTX = range(6)


@dataclass
class Entry:
    """One line, or a run of consecutive lines that only differ in their numbers."""

    first: int  # 0-based index of first line
    last: int  # 0-based index of last line
    text: str
    last_text: str
    kind: str = "plain"  # plain | error | warning

    @property
    def count(self) -> int:
        return self.last - self.first + 1


@dataclass
class Report:
    lines: list[str]
    entries: list[Entry]
    shown: list[int]  # indices into entries
    errors: int = 0
    warnings: int = 0
    locations: list[str] = field(default_factory=list)


def clean(raw: str) -> list[str]:
    """Strip ANSI codes and resolve carriage returns (progress bars) per line."""
    out = []
    for line in raw.split("\n"):
        if "\r" in line:
            parts = [p for p in line.split("\r") if p.strip()]
            line = parts[-1] if parts else ""
        out.append(ANSI_RE.sub("", line).rstrip())
    if out and out[-1] == "":
        out.pop()
    return out


def classify(text: str) -> str:
    if (ERROR_RE.search(text) or EXC_NAME_RE.search(text)) and not BENIGN_RE.search(text):
        return "error"
    if WARNING_RE.search(text):
        return "warning"
    return "plain"


def group(lines: list[str]) -> list[Entry]:
    """Collapse runs of lines that are identical once digits are ignored."""
    entries: list[Entry] = []
    prev_key = None
    for i, line in enumerate(lines):
        kind = classify(line)
        # Error lines are only merged when exactly identical: distinct failures must stay visible.
        key = (kind, line) if kind == "error" else (kind, DIGITS_RE.sub("#", line))
        if entries and key == prev_key and line.strip():
            entries[-1].last = i
            entries[-1].last_text = line
        else:
            entries.append(Entry(i, i, line, line, kind))
        prev_key = key
    return entries


def traceback_spans(entries: list[Entry]) -> set[int]:
    """Entries belonging to a Python traceback: header, indented frames, final message."""
    keep: set[int] = set()
    i = 0
    while i < len(entries):
        if entries[i].text.lstrip().startswith("Traceback (most recent call last)"):
            indent = len(entries[i].text) - len(entries[i].text.lstrip())
            keep.add(i)
            j = i + 1
            while j < len(entries):
                t = entries[j].text
                keep.add(j)
                inner = len(t) - len(t.lstrip())
                if t.strip() and inner <= indent and not t.lstrip().startswith(
                    ("Traceback", "During handling", "The above exception")
                ):
                    break  # the exception message line ends the block
                j += 1
            i = j
        i += 1
    return keep


def find_locations(lines: list[str], entries: list[Entry], tb: set[int], limit: int = 12) -> list[str]:
    seen: dict[str, None] = {}
    for ei, e in enumerate(entries):
        if e.kind != "error" and ei not in tb:
            continue
        # look at the error line and two lines around it, where locations usually live
        for idx in range(max(0, e.first - 2), min(len(lines), e.last + 3)):
            for rx in LOCATION_RES:
                for m in rx.finditer(lines[idx]):
                    path, line_no = m.group(1), m.group(2)
                    if LOCATION_IGNORE.search(path):
                        continue
                    seen.setdefault(f"{path}:{line_no}", None)
    return list(seen)[:limit]


def analyse(lines: list[str], head: int, tail: int, context: int, budget: int) -> Report:
    entries = group(lines)
    n = len(entries)
    prio: dict[int, int] = {}

    def want(i: int, p: int) -> None:
        if 0 <= i < n and p < prio.get(i, 99):
            prio[i] = p

    for i in range(min(head, n)):
        want(i, P_HEAD)
    for i in range(max(0, n - tail), n):
        want(i, P_TAIL)
    tb = traceback_spans(entries)
    for i in tb:
        want(i, P_ERROR)
    for i, e in enumerate(entries):
        if e.kind == "error":
            want(i, P_ERROR)
            for d in range(1, context + 1):
                want(i - d, P_ERROR_CTX)
                want(i + d, P_ERROR_CTX)
        elif e.kind == "warning":
            want(i, P_WARN)
            want(i + 1, P_WARN_CTX)

    # Fill the budget by priority; within a priority, prefer later output (closer to the verdict).
    ranked = sorted(prio, key=lambda i: (prio[i], -i))
    shown = sorted(ranked[:budget])

    return Report(
        lines=lines,
        entries=entries,
        shown=shown,
        errors=sum(1 for e in entries if e.kind == "error"),
        warnings=sum(1 for e in entries if e.kind == "warning"),
        locations=find_locations(lines, entries, tb),
    )


def render(rep: Report, max_chars: int) -> str:
    out: list[str] = []
    num_w = len(str(len(rep.lines)))

    def clip(s: str) -> str:
        return s if len(s) <= max_chars else s[: max_chars - 12] + f" …(+{len(s) - max_chars + 12} chars)"

    def gap(a: int, b: int) -> None:  # a, b are 0-based line indices, inclusive
        if b >= a:
            out.append(f"{'':>{num_w}} ┆ … {b - a + 1} lines omitted (L{a + 1}–L{b + 1}) …")

    cursor = 0
    for ei in rep.shown:
        e = rep.entries[ei]
        gap(cursor, e.first - 1)
        mark = {"error": "!", "warning": "~"}.get(e.kind, " ")
        out.append(f"{e.first + 1:>{num_w}}{mark}│ {clip(e.text)}")
        if e.count > 1:
            if e.count > 2:
                out.append(f"{'':>{num_w}} ┆ … {e.count - 2} similar lines …")
            out.append(f"{e.last + 1:>{num_w}}{mark}│ {clip(e.last_text)}")
        cursor = e.last + 1
    gap(cursor, len(rep.lines) - 1)
    return "\n".join(out)


def summary(rep: Report, shown_lines: int) -> str:
    parts = [f"errors: {rep.errors}", f"warnings: {rep.warnings}", f"shown {shown_lines}/{len(rep.lines)} lines"]
    s = " · ".join(parts)
    if rep.locations:
        s += "\nlocations: " + ", ".join(rep.locations)
    return s


def default_log_path() -> str:
    base = os.environ.get("SQUEEZE_DIR") or os.path.join(tempfile.gettempdir(), "squeeze")
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}.log")


def run_command(cmd: list[str], log_path: str, timeout: float | None) -> tuple[str, int | None, bool]:
    """Run cmd with stdout+stderr merged, streaming raw bytes to log_path. Returns (text, exit, timed_out)."""
    chunks: list[bytes] = []
    timed_out = False
    with open(log_path, "wb") as raw_log:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        assert proc.stdout is not None
        out = proc.stdout

        def pump() -> None:  # in a thread, so a silent process cannot block the timeout
            for chunk in iter(lambda: out.read1(65536), b""):
                chunks.append(chunk)
                raw_log.write(chunk)
                raw_log.flush()

        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        try:
            code = proc.wait(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            proc.kill()
            code = proc.wait()
            timed_out = True
        reader.join(timeout=2)  # grandchildren may hold the pipe open; don't hang on them
    return b"".join(chunks).decode("utf-8", errors="replace"), code, timed_out


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd: list[str] = []
    if "--" in argv:
        k = argv.index("--")
        argv, cmd = argv[:k], argv[k + 1 :]

    ap = argparse.ArgumentParser(
        prog="squeeze",
        description="Run a command (after --) or read stdin, and print a condensed view of its output.",
    )
    ap.add_argument("-n", "--budget", type=int, default=60, help="max entries to show (default 60)")
    ap.add_argument("--head", type=int, default=5, help="lines always kept from the start (default 5)")
    ap.add_argument("--tail", type=int, default=15, help="lines always kept from the end (default 15)")
    ap.add_argument("-C", "--context", type=int, default=2, help="context lines around errors (default 2)")
    ap.add_argument("--max-chars", type=int, default=300, help="truncate very long lines (default 300)")
    ap.add_argument("--log", help="where to write the full cleaned log (default: $SQUEEZE_DIR or /tmp/squeeze)")
    ap.add_argument("--timeout", type=float, help="kill the command after this many seconds")
    ap.add_argument("--full-under", type=int, default=40, help="print everything if output has at most this many lines")
    args = ap.parse_args(argv)

    log_path = args.log or default_log_path()
    started = time.monotonic()
    code: int | None = None
    timed_out = False

    if cmd:
        try:
            text, code, timed_out = run_command(cmd, log_path, args.timeout)
        except FileNotFoundError:
            print(f"squeeze: command not found: {cmd[0]}", file=sys.stderr)
            return 127
        label = " ".join(cmd)
    else:
        if sys.stdin.isatty():
            ap.print_help()
            return 2
        text = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        label = "<stdin>"
    elapsed = time.monotonic() - started

    lines = clean(text)
    with open(log_path, "w", encoding="utf-8") as f:  # replace raw log with the cleaned one
        f.write("\n".join(lines) + ("\n" if lines else ""))

    status = "timeout" if timed_out else (f"exit {code}" if code is not None else "stdin")
    header = f"$ {label}  → {status} · {elapsed:.1f}s · {len(lines)} lines · log: {log_path}"

    if len(lines) <= args.full_under:
        rep = analyse(lines, head=len(lines), tail=0, context=0, budget=len(lines) or 1)
    else:
        rep = analyse(lines, args.head, args.tail, args.context, args.budget)
    body = render(rep, args.max_chars)
    shown_lines = sum(min(rep.entries[i].count, 2) for i in rep.shown)

    print(header)
    print(summary(rep, shown_lines))
    if body:
        print(body)
    if code is None:
        return 0
    return 124 if timed_out else code


if __name__ == "__main__":
    sys.exit(main())
