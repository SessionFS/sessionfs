"""DLP for the review runner: scan, block or redact, with a hard deadline.

Built-in secret / PHI patterns are SessionFS's own and run in this process.
An org's custom patterns are arbitrary regexes run against attacker-
controlled text (a diff), and Python's ``re`` can't be interrupted (and the
``regex`` package, which has timeouts, is not a dependency), so any scan
that includes custom patterns runs in a separate worker process that is
killed when it misses the deadline. A timeout is treated like BLOCK by
the caller (nothing is sent).

Redaction works on character spans: every occurrence of every match is
collected, overlapping spans are merged into their union (the same rule as
the server's ``dlp._apply_redactions``) and the text is rewritten by offset,
so one match inside another can never leave a fragment behind.
"""

from __future__ import annotations

import atexit
import json
import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Any

from sessionfs.security.secrets import scan_dlp

# Seconds one scan may take before the worker is killed.
DLP_TIMEOUT = 30.0

DEFAULT_POLICY: dict[str, Any] = {"enabled": True, "mode": "redact", "categories": ["secrets"]}


class DlpTimeout(Exception):
    """A DLP scan did not finish before its deadline (treated as BLOCK)."""


@dataclass
class DlpResult:
    text: str
    blocked: bool = False
    redactions: int = 0


def _label(pattern_name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", pattern_name)[:40] or "secret"


def redact_spans(text: str, spans: list[tuple[int, int, str]]) -> str:
    """Apply (start, end, label) spans, merging overlaps into their union.

    Mirrors the server's ``_apply_redactions``: overlapping spans become one
    span covering every character any of them covered, labelled with the
    longest match."""
    if not spans:
        return text
    spans = sorted(spans, key=lambda s: (s[0], -(s[1] - s[0])))
    merged: list[tuple[int, int, str]] = []
    longest: list[int] = []
    for start, end, label in spans:
        if merged and start < merged[-1][1]:
            m_start, m_end, m_label = merged[-1]
            new_label = label if end - start > longest[-1] else m_label
            merged[-1] = (m_start, max(m_end, end), new_label)
            longest[-1] = max(longest[-1], end - start)
            continue
        merged.append((start, end, label))
        longest.append(end - start)
    parts: list[str] = []
    pos = 0
    for start, end, label in merged:
        parts.append(text[pos:start])
        parts.append(f"[REDACTED:{label}]")
        pos = end
    parts.append(text[pos:])
    return "".join(parts)


def _occurrences(text: str, needle: str) -> list[tuple[int, int]]:
    """Every (possibly overlapping) occurrence of ``needle`` in ``text``."""
    out: list[tuple[int, int]] = []
    start = text.find(needle)
    while start != -1:
        out.append((start, start + len(needle)))
        start = text.find(needle, start + 1)
    return out


def apply_dlp(text: str, policy: dict[str, Any]) -> DlpResult:
    """Scan ``text`` in this process; BLOCK on any match, otherwise redact.

    Secrets are always redacted. In WARN mode only secret-category matches
    are redacted (PHI passes, as the org asked); REDACT redacts everything."""
    findings = scan_dlp(
        text,
        categories=list(policy.get("categories") or ["secrets"]),
        custom_patterns=policy.get("custom_patterns") or None,
        allowlist=policy.get("allowlist") or None,
    )
    findings = [f for f in findings if getattr(f, "match_text", "")]
    if not findings:
        return DlpResult(text)
    if policy.get("mode") == "block":
        return DlpResult("", blocked=True, redactions=len(findings))
    if policy.get("mode") == "warn":
        findings = [f for f in findings if f.category == "secret"]
    spans: list[tuple[int, int, str]] = []
    seen: set[tuple[str, str]] = set()
    for f in findings:
        key = (f.match_text, f.pattern_name)
        if key in seen:
            continue
        seen.add(key)
        label = _label(f.pattern_name)
        spans.extend((s, e, label) for s, e in _occurrences(text, f.match_text))
    if not spans:
        return DlpResult(text)
    return DlpResult(redact_spans(text, spans), redactions=len(spans))


# ── the worker process (custom patterns only) ──────────────────────────────
#
# A plain child interpreter speaking one JSON object per line over
# stdin/stdout. Not ``multiprocessing``: its spawn start method re-imports the
# parent's ``__main__``, which isn't always a file.
#
# The child must not run code planted where the runner was started (often a
# repository clone): it runs isolated (``-I``: no current or script directory
# on sys.path, no PYTHON* variables, no user site-packages), in a fresh empty
# working directory, with only PATH and the locale in its environment (no
# model key, git token or SessionFS key). The child imports the same sessionfs
# package as the parent: the package's parent directory is put on sys.path
# only when it isn't there already (a source checkout run with PYTHONPATH);
# a pip or editable install is found through the interpreter's own
# site-packages and ``.pth`` files, which ``-I`` still reads.

_BOOTSTRAP = (
    "import sys\n"
    "p = {pkg_parent!r}\n"
    "if p not in sys.path:\n"
    "    sys.path.insert(0, p)\n"
    "from sessionfs.runner.dlp import serve\n"
    "serve()\n"
)


def serve() -> None:  # pragma: no cover - runs in the child process
    out = sys.stdout.buffer
    for raw in sys.stdin.buffer:
        try:
            msg = json.loads(raw)
            res = apply_dlp(msg["text"], msg["policy"])
            reply = {"ok": True, "text": res.text, "blocked": res.blocked, "n": res.redactions}
        except Exception as exc:  # noqa: BLE001 - reported by type only
            reply = {"ok": False, "error": type(exc).__name__}
        out.write(json.dumps(reply).encode() + b"\n")
        out.flush()


def _worker_env() -> dict[str, str]:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    for key in ("LANG", "LC_ALL"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    return env


def _worker_argv() -> list[str]:
    import sessionfs

    pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(sessionfs.__file__)))
    return [sys.executable, "-I", "-c", _BOOTSTRAP.format(pkg_parent=pkg_parent)]


class _Worker:
    def __init__(self) -> None:
        self._cwd = tempfile.mkdtemp(prefix="sfs-runner-dlp-")
        try:
            self.proc = subprocess.Popen(
                _worker_argv(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                cwd=self._cwd,
                env=_worker_env(),
                close_fds=True,
            )
        except BaseException:
            shutil.rmtree(self._cwd, ignore_errors=True)
            raise
        self._buf = b""

    def alive(self) -> bool:
        return self.proc.poll() is None

    def call(self, text: str, policy: dict[str, Any], timeout: float) -> DlpResult:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        deadline = time.monotonic() + timeout
        try:
            self.proc.stdin.write(json.dumps({"text": text, "policy": policy}).encode() + b"\n")
            self.proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise DlpTimeout() from exc
        fd = self.proc.stdout.fileno()
        while b"\n" not in self._buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DlpTimeout()
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                raise DlpTimeout()
            chunk = os.read(fd, 1 << 16)
            if not chunk:
                raise DlpTimeout()  # the worker died
            self._buf += chunk
        line, _, self._buf = self._buf.partition(b"\n")
        try:
            reply = json.loads(line)
        except ValueError:
            return DlpResult("", blocked=True)
        if not isinstance(reply, dict) or not reply.get("ok"):
            # A scan that crashed can't vouch for the text: block it.
            return DlpResult("", blocked=True)
        return DlpResult(
            str(reply.get("text", "")), blocked=bool(reply.get("blocked")), redactions=int(reply.get("n") or 0)
        )

    def kill(self) -> None:
        try:
            self.proc.kill()
            self.proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            pass
        for stream in (self.proc.stdin, self.proc.stdout):
            try:
                if stream is not None:
                    stream.close()
            except Exception:  # noqa: BLE001
                pass
        shutil.rmtree(self._cwd, ignore_errors=True)


_lock = threading.Lock()
_worker: _Worker | None = None


def _shutdown() -> None:
    global _worker
    with _lock:
        if _worker is not None:
            _worker.kill()
            _worker = None


atexit.register(_shutdown)


def scan(text: str, policy: dict[str, Any], timeout: float | None = None) -> DlpResult:
    """Scan with a deadline. Raises ``DlpTimeout`` when the scan doesn't
    finish in time (the worker is killed and replaced on the next call)."""
    if not policy.get("custom_patterns"):
        return apply_dlp(text, policy)
    global _worker
    deadline = DLP_TIMEOUT if timeout is None else timeout
    with _lock:
        if _worker is None or not _worker.alive():
            if _worker is not None:
                _worker.kill()
            _worker = _Worker()
        try:
            return _worker.call(text, policy, deadline)
        except DlpTimeout:
            _worker.kill()
            _worker = None
            raise


def shutdown() -> None:
    """Stop the worker process (tests and clean exits)."""
    _shutdown()


if __name__ == "__main__":  # pragma: no cover - the worker process
    serve()
