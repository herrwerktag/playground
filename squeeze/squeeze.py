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

# A severity the tool states itself beats keyword guessing:
#   compiler diagnostics  "main.cpp:14:35: note: ... failed"  -> note, not an error
#   verbose log levels    "gyp verb `which` failed ..."       -> chatter, not an error
DIAG_RE = re.compile(r"^\S+?:\d+(?::\d+)?:\s+(fatal error|error|warning|note|remark)\b")
QUIET_LEVEL_RE = re.compile(
    r"^(?:\S+ )?(?:verb|verbose|sill|silly|timing|http|info|debug|trace)\s|^\[?(?:DEBUG|TRACE|VERBOSE)\]?[:\s]"
)
# A diagnostic without a severity word, as Go prints them: "./main.go:5:14: undefined: y".
BARE_DIAG_RE = re.compile(r"^\.{0,2}/?[\w./+-]+\.\w+:\d+:\d+: \S")
# Stack frames inside runtimes and libraries, as opposed to the user's own code.
LIB_FRAME_RE = re.compile(
    r"\bat (?:java\.|javax\.|jdk\.|sun\.|com\.sun\.|kotlin\.|scala\.|org\.junit\.|org\.apache\.maven\.)|"
    r"\bat node:|\(node:|node_modules|internal/|\((native|<anonymous>)\)|/usr/|/opt/"
)
# Lines that point from deep inside a library back to the user's code.
CAUSE_RE = re.compile(r"required from here|^\s*--> \S+:\d+")
# Result lines worth keeping even when nothing failed.
SUMMARY_RE = re.compile(
    r"(?i)\b(added|removed|changed|audited|up to date)\b.*\bpackages?\b|"
    r"\b\d+ (passed|failed|tests?|errors?|warnings?)\b|\bran \d+ tests?\b|"
    r"\b(build|compilation|compiled)\b.*\b(succeeded|successful|finished|failed)\b"
)

LOCATION_RES = [
    re.compile(r'File "([^"]+)", line (\d+)'),  # Python
    re.compile(r"(?<![\w/.+-])(/?(?:[\w.+-]+/)*[\w.+-]+\.[A-Za-z][A-Za-z0-9]{0,5}):(\d+)(?::\d+)?"),  # path:line[:col]
    re.compile(r"(/?(?:[\w.+-]+/)*[\w.+-]+\.[A-Za-z][A-Za-z0-9]{0,5})\((\d+),\d+\)"),  # tsc / msbuild
]
# Not the user's code: system headers, installed packages, runtimes, pseudo-files.
LOCATION_IGNORE = re.compile(
    r"^(https?|localhost|\d+\.\d+|<|node:)|site-packages|dist-packages|node_modules|^/(usr|opt|Library|nix)/"
)

# A stack frame as printed by JS/Java/C#/Go: "at fn (file.js:12:3)", "at com.x.Y(Y.java:9)", "at node:fs:196:21".
FRAME_RE = re.compile(r"(^|\s)at\s+\S.*(:\d+(:\d+)?\)?|\((native|<anonymous>)\))\s*\{?$")

DIGITS_RE = re.compile(r"\d+")

# Priorities: lower = more important.
P_KEY = 0  # first error, last error block, errors located in the user's own files
P_KEY_CTX = P_TAIL = 1
P_ERROR = 2
P_ERROR_CTX = P_HEAD = P_SUMMARY = 3
P_WARN = 4
P_WARN_CTX = 5


@dataclass
class Entry:
    """One line, or a run of consecutive lines collapsed into one entry.

    mode "same":   lines that only differ in their numbers (shown: first, last)
    mode "frames": a stack trace's frames                  (shown: first, count, frames in user code)
    mode "prefix": one-line warnings sharing a prefix,
                   e.g. "npm warn deprecated X: ..."        (shown: first, names of the rest)
    """

    first: int  # 0-based index of first line
    last: int  # 0-based index of last line
    text: str
    last_text: str
    kind: str = "plain"  # plain | error | warning
    mode: str = "same"
    prefix: str = ""
    items: list[str] = field(default_factory=list)
    user_frames: list[int] = field(default_factory=list)  # line indices of frames in the user's code

    @property
    def count(self) -> int:
        return self.last - self.first + 1


@dataclass
class Report:
    lines: list[str]
    entries: list[Entry]
    shown: list[int]  # indices into entries
    errors: int = 0
    error_blocks: int = 0
    warnings: int = 0
    first_error: int | None = None  # 0-based line index
    last_error: int | None = None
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


def classify(text: str, failed: bool = True) -> str:
    m = DIAG_RE.match(text)
    if m:
        sev = m.group(1)
        return "error" if "error" in sev else "warning" if sev == "warning" else "plain"
    if QUIET_LEVEL_RE.match(text):
        return "plain"
    if failed and BARE_DIAG_RE.match(text):
        return "error"
    if (ERROR_RE.search(text) or EXC_NAME_RE.search(text)) and not BENIGN_RE.search(text):
        return "error"
    if WARNING_RE.search(text):
        return "warning"
    return "plain"


def split_prefix(line: str) -> tuple[str, str] | None:
    """For a self-contained one-line message, return (first three words, distinguishing word)."""
    parts = line.split(None, 3)
    if len(parts) < 4 or line[:1].isspace():
        return None
    rest = line.split(parts[2], 1)[1]
    if rest[:1] != " " or rest[1:2].isspace() or line.rstrip()[-1] in "{[(":
        return None  # indented continuation or the opening line of a multi-line block
    return " ".join(parts[:3]), parts[3].split()[0].rstrip(":,")


def prefix_of(e: Entry) -> str | None:
    """The prefix a run of one-line warnings shares, if e can start or extend such a run."""
    if e.kind != "warning":
        return None
    if e.mode == "prefix":
        return e.prefix
    if e.mode == "same" and e.count == 1:
        p = split_prefix(e.text)
        return p[0] if p else None
    return None


def group(lines: list[str], failed: bool = True) -> list[Entry]:
    entries: list[Entry] = []
    prev_key = None
    for i, line in enumerate(lines):
        kind = classify(line, failed)
        # Error lines are only merged when exactly identical: distinct failures must stay visible.
        key = (kind, line) if kind == "error" else (kind, DIGITS_RE.sub("#", line))
        cur = entries[-1] if entries else None
        is_frame = bool(FRAME_RE.search(line))
        pre = split_prefix(line) if kind == "warning" else None

        if cur and is_frame and (cur.mode == "frames" or (cur.count == 1 and FRAME_RE.search(cur.text))):
            if cur.mode != "frames":
                cur.mode = "frames"
                cur.user_frames = [cur.first] if not LIB_FRAME_RE.search(cur.text) else []
            if not LIB_FRAME_RE.search(line):
                cur.user_frames.append(i)
        elif cur and cur.mode == "same" and key == prev_key and line.strip():
            pass
        elif cur and pre and prefix_of(cur) == pre[0]:
            if cur.mode != "prefix":
                cur.mode, cur.prefix = "prefix", pre[0]
                cur.items = [split_prefix(cur.text)[1]]  # type: ignore[index]
            cur.items.append(pre[1])
        else:
            entries.append(Entry(i, i, line, line, kind))
            prev_key = key
            continue
        cur.last, cur.last_text = i, line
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


def user_location(text: str) -> bool:
    for rx in LOCATION_RES:
        for m in rx.finditer(text):
            if not LOCATION_IGNORE.search(m.group(1)):
                return True
    return False


def key_errors(entries: list[Entry], max_gap: int = 3) -> set[int]:
    """The errors most likely to matter: the first one (compilers: everything after is fallout),
    the last block (build tools: the verdict) and any that point into the user's own files."""
    errs = [i for i, e in enumerate(entries) if e.kind == "error"]
    if not errs:
        return set()
    key = {errs[0], errs[-1]}
    for a, b in zip(reversed(errs[:-1]), reversed(errs[1:])):
        if entries[b].first - entries[a].last - 1 > max_gap:  # measured in lines, not entries
            break
        key.add(a)
    key.update(i for i in errs if user_location(entries[i].text))
    return key


def find_locations(lines: list[str], entries: list[Entry], tb: set[int], limit: int = 12) -> list[str]:
    seen: dict[str, None] = {}
    for ei, e in enumerate(entries):
        if e.kind != "error" and ei not in tb and e.mode != "frames":
            continue
        if e.mode == "frames":  # only the frames in the user's code
            idxs = e.user_frames
        else:  # the error line and two lines around it, where locations usually live
            idxs = list(range(max(0, e.first - 2), min(len(lines), e.last + 3)))
        for idx in idxs:
            if LIB_FRAME_RE.search(lines[idx]) or classify(lines[idx]) == "warning":
                continue  # library internals and warnings that merely sit next to an error
            for rx in LOCATION_RES:
                for m in rx.finditer(lines[idx]):
                    path, line_no = m.group(1), m.group(2)
                    if LOCATION_IGNORE.search(path):
                        continue
                    seen.setdefault(f"{path.removeprefix('./')}:{line_no}", None)
    return list(seen)[:limit]


def analyse(lines: list[str], head: int, tail: int, context: int, budget: int, failed: bool = True) -> Report:
    entries = group(lines, failed)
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
        want(i, P_KEY_CTX)
    key = key_errors(entries)
    for i, e in enumerate(entries):
        if e.kind == "error":
            want(i, P_KEY if i in key else P_ERROR)
            for d in range(1, context + 1):
                want(i - d, P_KEY_CTX if i in key else P_ERROR_CTX)
                want(i + d, P_KEY_CTX if i in key else P_ERROR_CTX)
        elif CAUSE_RE.search(e.text):
            want(i, P_KEY_CTX)
        elif SUMMARY_RE.search(e.text):
            want(i, P_SUMMARY)
        elif e.kind == "warning":
            want(i, P_WARN)
            want(i + 1, P_WARN_CTX)

    # Fill the budget by priority; within a priority, prefer later output (closer to the verdict).
    if n <= budget:
        shown = list(range(n))  # everything fits: hide nothing
    else:
        ranked = sorted(prio, key=lambda i: (prio[i], -i))
        shown = sorted(ranked[:budget])
    errs = [e for e in entries if e.kind == "error"]

    return Report(
        lines=lines,
        entries=entries,
        shown=shown,
        errors=sum(1 for e in entries if e.kind == "error"),
        warnings=sum(1 for e in entries if e.kind == "warning"),
        error_blocks=sum(1 for i, e in enumerate(entries)
                         if e.kind == "error" and (i == 0 or entries[i - 1].kind != "error")),
        first_error=errs[0].first if errs else None,
        last_error=errs[-1].first if errs else None,
        locations=find_locations(lines, entries, tb),
    )


def render(rep: Report, max_chars: int) -> str:
    out: list[str] = []
    num_w = len(str(len(rep.lines)))

    def clip(s: str) -> str:
        return s if len(s) <= max_chars else s[: max_chars - 12] + f" …(+{len(s) - max_chars + 12} chars)"

    def gap(a: int, b: int) -> None:  # a, b are 0-based line indices, inclusive
        if b == a:  # a one-line hint would cost as much as the line itself
            out.append(f"{a + 1:>{num_w}} │ {clip(rep.lines[a])}")
        elif b > a:
            out.append(f"{'':>{num_w}} ┆ … {b - a + 1} lines omitted (L{a + 1}–L{b + 1}) …")

    cursor = 0
    for ei in rep.shown:
        e = rep.entries[ei]
        gap(cursor, e.first - 1)
        mark = {"error": "!", "warning": "~"}.get(e.kind, " ")
        out.append(f"{e.first + 1:>{num_w}}{mark}│ {clip(e.text)}")
        if e.mode == "frames" and e.count > 1:
            mine = [k for k in e.user_frames if k != e.first]
            note = ", in your code:" if mine else ""
            out.append(f"{'':>{num_w}} ┆ … {e.count - 1} more stack frames (L{e.first + 2}–L{e.last + 1}){note} …")
            seen: dict[str, list[int]] = {}
            for k in mine:
                seen.setdefault(rep.lines[k].strip(), []).append(k)
            for text, ks in list(seen.items())[:4]:
                times = f"  (×{len(ks)})" if len(ks) > 1 else ""
                out.append(f"{ks[0] + 1:>{num_w}}{mark}│ {clip(rep.lines[ks[0]])}{times}")
        elif e.mode == "prefix" and e.count > 2:
            names = ", ".join(e.items[1:])
            out.append(f"{'':>{num_w}} ┆ … {e.count - 1} more '{e.prefix}' (L{e.first + 2}–L{e.last + 1}): {clip(names)}")
        elif e.count > 1:
            if e.count > 2:
                out.append(f"{'':>{num_w}} ┆ … {e.count - 2} similar lines …")
            out.append(f"{e.last + 1:>{num_w}}{mark}│ {clip(e.last_text)}")
        cursor = e.last + 1
    gap(cursor, len(rep.lines) - 1)
    return "\n".join(out)


def summary(rep: Report, shown_lines: int) -> str:
    err = f"errors: {rep.errors}"
    if rep.error_blocks and rep.error_blocks != rep.errors:
        err = f"errors: {rep.error_blocks} block{'s' * (rep.error_blocks > 1)} ({rep.errors} lines)"
    if rep.first_error is not None:
        err += f" (first L{rep.first_error + 1}, last L{rep.last_error + 1})"  # type: ignore[operator]
    parts = [err, f"warnings: {rep.warnings}", f"shown {shown_lines}/{len(rep.lines)} lines"]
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

    # From stdin the exit code is unknown; then assume failure so bare diagnostics still count.
    rep = analyse(lines, args.head, args.tail, args.context, args.budget, failed=code != 0)
    body = render(rep, args.max_chars)
    shown_lines = sum(1 for line in body.splitlines() if "│" in line)

    print(header)
    print(summary(rep, shown_lines))
    if body:
        print(body)
    if code is None:
        return 0
    return 124 if timed_out else code


if __name__ == "__main__":
    sys.exit(main())
