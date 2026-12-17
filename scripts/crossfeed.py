#!/usr/bin/env python3
"""Standalone crossfeed dispatcher (Python 3.9+, standard library only)."""

import argparse
from bisect import bisect_left
import contextlib
import datetime
import fcntl
from functools import partial
import hashlib
import json
import math
import mmap
import os
from pathlib import Path
import re
import secrets
import selectors
import shlex
import shutil
import signal
import stat
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


PREAMBLE_RULES = (
    "The given directory is your workspace: make any changes only inside it. You may read "
    "the files and directories the brief names, wherever they are. "
    "Never push, commit or post to any service. Print no secrets."
)
PREAMBLE_JSON = PREAMBLE_RULES + " Answer in the form the brief asks for."
PREAMBLE_FORMAT = (
    " Answer in at most 40 lines with the conclusion, the evidence "
    "(file and line, or command output), and what is not done."
)
READ_ROLE = " Do not change any project file. You may write temporary files."
WRITE_ROLE = " Change files only inside that directory and run the check the brief states."
PREAMBLE_READ = PREAMBLE_RULES + PREAMBLE_FORMAT + READ_ROLE
PREAMBLE_WRITE = PREAMBLE_RULES + PREAMBLE_FORMAT + WRITE_ROLE
VERSION = "0.8.1"


# Returned by _execute_job in place of an exit status when codex was not found.
# A started process that itself exits with 127 is an ordinary failure.
CODEX_NOT_FOUND = -127

CLAUDE_PATHS = ("~/.local/bin/claude", "/opt/homebrew/bin/claude", "/usr/local/bin/claude")
MODEL_FAMILIES = ("fable", "opus", "sonnet", "haiku")
MINUTE_MS = 60000
CODEX_STOP_PERCENT = 85
SHED_PERCENT = 85
ARTIFACT_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
USAGE_LINE = re.compile(
    r"^\s*Current week \((?P<label>[^)]+)\):\s*(?P<pct><1|\d+(?:\.\d+)?)%\s*used\s*"
    r"(?:[·|\-]\s*)?resets\s+(?P<when>.+?)\s*$", re.IGNORECASE)

# Claude Code 2.1 prints "Current week (all models): 7% used · day 1 of 7 · resets ...", so other
# segments may come between the percentage and the reset.
ACCOUNT_USAGE_LINE = re.compile(
    r"^\s*Current (?P<window>session|week \(all models\)):\s*(?P<pct><1|\d+(?:\.\d+)?)%\s*used\b"
    r"(?P<tail>.*)$", re.IGNORECASE)
ACCOUNT_RESET = re.compile(r"\bresets\s+(?P<when>.+?)\s*$", re.IGNORECASE)
SESSION_USED = re.compile(r"^\s*Current session:\s*(?:<1|\d+(?:\.\d+)?)%\s*used\b",
                          re.IGNORECASE | re.MULTILINE)


def _family_of(model):
    name = (model or "").lower()
    return next((family for family in MODEL_FAMILIES if family in name), None)


def resolve_claude() -> str:
    explicit = os.environ.get("CROSSFEED_CLAUDE")
    if explicit:
        path = Path(explicit).expanduser().absolute()
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
        raise FileNotFoundError("CROSSFEED_CLAUDE={!r} is not an executable file".format(explicit))
    found = shutil.which("claude")
    if found:
        return os.path.abspath(found)
    paths = [Path(path).expanduser() for path in CLAUDE_PATHS]
    for path in paths:
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    raise FileNotFoundError("claude was not found; looked in PATH and {}".format(
        ", ".join(str(path) for path in paths)))


def parse_reset(when: str, now: datetime.datetime) -> Optional[int]:
    match = re.fullmatch(
        r"\s*(?:([A-Za-z]{3})\s+(\d{1,2})\s+at\s+)?(\d{1,2})(?::(\d{2}))?\s*"
        r"(am|pm)\s*\(([^)]+)\)\s*", when, re.IGNORECASE)
    if not match:
        return None
    month, day, hour, minute, meridiem, zone = match.groups()
    hour, minute = int(hour), int(minute or 0)
    if not 1 <= hour <= 12 or not 0 <= minute < 60:
        return None
    try:
        timezone = ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        return None
    if now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)
    local = now.astimezone(timezone)
    hour = hour % 12 + (12 if meridiem.lower() == "pm" else 0)
    if month:
        months = "jan feb mar apr may jun jul aug sep oct nov dec".split()
        if month.lower() not in months:
            return None
        for year in (local.year - 1, local.year, local.year + 1):
            try:
                reset = datetime.datetime(year, months.index(month.lower()) + 1, int(day),
                                          hour, minute, tzinfo=timezone)
            except ValueError:
                continue
            if now.timestamp() - 86400 <= reset.timestamp() <= now.timestamp() + 8 * 86400:
                return int(reset.timestamp())
        return None
    reset = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    candidates = []
    for days in (0, 1):
        for fold in (0, 1):
            candidate = (reset + datetime.timedelta(days=days)).replace(fold=fold).timestamp()
            if candidate >= now.timestamp() - 60:
                candidates.append(int(candidate))
    return min(candidates) if candidates else None


def _clean_usage_text(text):
    # CSI (including colour) and OSC terminal escapes, plus the UTF-8 BOM.
    return re.sub(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))", "", text).replace("\ufeff", "")


def parse_usage_text(text: str, now: datetime.datetime) -> list:
    buckets = []
    for line in _clean_usage_text(text).splitlines():
        match = USAGE_LINE.fullmatch(line)
        if not match:
            continue
        label = match["label"].strip()
        if not label or label.lower() == "all models":
            continue
        percent = 0.0 if match["pct"] == "<1" else float(match["pct"])
        if not math.isfinite(percent):
            continue
        buckets.append({"label": label,
                        "family": _family_of(label),
                        "used_percent": percent, "resets_at": parse_reset(match["when"], now)})
    return buckets


def _probe_claude_usage(directory, timeout_s):
    command = [resolve_claude(), "-p", "/usage", "--output-format", "json",
               "--no-session-persistence", "--setting-sources", "project"]
    # Keep the PID: subprocess.run hides it, preventing group cleanup on timeout.
    with subprocess.Popen(command, cwd=directory, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          start_new_session=True) as child:
        try:
            stdout, _ = child.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            _signal_group(child.pid, signal.SIGKILL)
            child.communicate()
            raise TimeoutError("claude usage timed out after {:g} seconds".format(timeout_s))
    if child.returncode:
        raise ValueError("claude usage exited {}".format(child.returncode))
    text = _clean_usage_text(stdout.decode("utf-8"))
    try:
        value = json.loads(text)
    except ValueError:
        pass  # Older CLI versions may print the usage text directly.
    else:
        if not isinstance(value, dict) or not isinstance(value.get("result"), str):
            raise ValueError("claude usage JSON has no result string")
        text = _clean_usage_text(value["result"])
    now = datetime.datetime.fromtimestamp(time.time(), datetime.timezone.utc)
    buckets = parse_usage_text(text, now)
    # 0.6 considers a model bucket or a session prefix a success, even without a reset.
    if buckets or SESSION_USED.search(text):
        result = {"source": "usage", "error": None, "buckets": buckets}
    else:
        result = _usage_failure("claude usage has no matching lines")
    windows = {}
    for line in text.splitlines():
        match = ACCOUNT_USAGE_LINE.fullmatch(line)
        if match:
            percent = 0.0 if match["pct"] == "<1" else float(match["pct"])
            if math.isfinite(percent):
                key = "fiveHour" if match["window"].lower() == "session" else "sevenDay"
                when = ACCOUNT_RESET.search(match["tail"])
                reset = parse_reset(when["when"] if when else "", now)
                windows[key] = {"status": "read", "percentUsed": percent, "resetsAt": _milliseconds(reset)}
    if windows or buckets:
        admission = {"status": "read", "fiveHour": windows.get("fiveHour", {"status": "absent"}),
                     "sevenDay": windows.get("sevenDay", {"status": "absent"})}
    else:
        admission = {"status": "unavailable", "problem": "claude usage has no matching lines"}
    return result, admission


def _usage_failure(problem):
    return {"source": "none", "buckets": [], "error": " ".join(str(problem).splitlines())}


def _valid_usage_window(window):
    return (isinstance(window, dict) and window.get("status") == "read" and _finite_number(window.get("percentUsed"))
            and "resetsAt" in window and (window["resetsAt"] is None or _finite_number(window["resetsAt"])))


def _valid_bucket(bucket):
    return (isinstance(bucket, dict) and _record_text(bucket.get("label")) and bucket["label"].strip()
            and bucket.get("family") in (*MODEL_FAMILIES, None)
            and _finite_number(bucket.get("used_percent")) and bucket["used_percent"] >= 0
            and (bucket.get("resets_at") is None or type(bucket["resets_at"]) is int))


def _valid_admission(admission):
    if not isinstance(admission, dict):
        return False
    if admission.get("status") == "unavailable":
        return isinstance(admission.get("problem"), str) and bool(admission["problem"])
    if admission.get("status") != "read":
        return False
    for key in ("fiveHour", "sevenDay"):
        window = admission.get(key)
        if isinstance(window, dict) and window.get("status") == "absent":
            continue
        if not _valid_usage_window(window):
            return False
    return True


def _usage_cache_file(path):
    try:
        if path.is_file():
            cached = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and _finite_number(cached.get("read_at")):
                return cached
    except (OSError, ValueError, RecursionError):
        pass
    return None


def _cached_claude_usage(path, now, for_admission):
    cached = _usage_cache_file(path)
    if cached is None:
        return None
    result = cached.get("result")
    if not isinstance(result, dict) or result.get("source") not in ("usage", "none"):
        return None
    buckets = result.get("buckets")
    if not isinstance(buckets, list):
        return None
    if result["source"] == "none":
        if buckets or not isinstance(result.get("error"), str) or not result["error"].strip():
            return None
        if len(result["error"].splitlines()) != 1:
            return None
    elif result.get("error") is not None:
        return None
    for bucket in buckets:
        if not _valid_bucket(bucket) or (for_admission and not {"family", "resets_at"}.issubset(bucket)):
            return None
        if bucket.get("resets_at") is not None and bucket["resets_at"] <= now:
            return None
    age = now - cached["read_at"]
    success = result["source"] == "usage"
    if for_admission:
        if not _valid_admission(cached.get("admission")):
            return None
        success = cached["admission"]["status"] == "read"
    return cached if 0 <= age < (300 if success else 60) else None


def _read_usage_envelope(fresh=False, timeout_s=20.0, for_admission=False):
    if not _finite_number(timeout_s) or timeout_s <= 0:
        raise ValueError("timeout must be a positive finite number")
    try:
        directory = home().resolve()
        path = directory / "claude-usage.json"
        with _private_open(directory / "claude-usage.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            # Another session may have refreshed the cache while we waited.
            read_at = time.time()
            cached = None if fresh else _cached_claude_usage(path, read_at, for_admission)
            if cached is not None:
                return cached, int(read_at - cached["read_at"])
            try:
                result, admission = _probe_claude_usage(directory, timeout_s)
            except (OSError, ValueError, UnicodeError) as error:
                result = _usage_failure(error)
                admission = {"status": "unavailable", "problem": result["error"]}
            envelope = {"read_at": read_at, "result": result, "admission": admission}
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                                 delete=False) as stream:
                    temporary = Path(stream.name)
                    os.fchmod(stream.fileno(), 0o600)
                    json.dump(envelope, stream, ensure_ascii=False)
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
            except OSError:
                pass  # Cache storage failure must not discard a usable live reading.
            finally:
                if temporary is not None:
                    try:
                        temporary.unlink(missing_ok=True)
                    except OSError:
                        pass
    except (OSError, ValueError, UnicodeError) as error:
        result = _usage_failure(error)
        envelope = {"read_at": time.time(), "result": result,
                    "admission": {"status": "unavailable", "problem": result["error"]}}
    return envelope, 0


def read_claude_usage(fresh: bool = False, timeout_s: float = 20.0) -> dict:
    cached, age = _read_usage_envelope(fresh, timeout_s)
    return dict(cached["result"], age_s=age)


def _claude_usage(args) -> int:
    print(json.dumps(read_claude_usage(args.fresh, args.timeout), ensure_ascii=False))
    return 0


def resolve_codex(codex_bin: Optional[str] = None) -> str:
    """Find an executable, retaining its install directory through symlinks."""
    configured = os.environ.get("CROSSFEED_CODEX")
    explicit = configured or codex_bin
    if explicit:
        path = Path(os.path.abspath(os.path.expanduser(explicit)))
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
        name = "CROSSFEED_CODEX" if configured else "codex executable"
        raise FileNotFoundError(
            "codex was not found: {}={!r} is not an executable regular file".format(name, explicit)
        )
    found = shutil.which("codex")
    if found:
        return os.path.abspath(found)
    if "CROSSFEED_CODEX_DIRS" in os.environ:
        directories = os.environ["CROSSFEED_CODEX_DIRS"].split(os.pathsep)
    else:
        directories = ["/opt/homebrew/bin", "/usr/local/bin", "/home/linuxbrew/.linuxbrew/bin",
                       "~/.local/bin", "~/.npm-global/bin", "~/.bun/bin", "~/.volta/bin"]
    directories = [os.path.abspath(os.path.expanduser(entry)) for entry in directories if entry]
    for directory in directories:
        path = Path(directory) / "codex"
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    raise FileNotFoundError(
        "codex was not found; set CROSSFEED_CODEX to an executable file; "
        "looked in PATH={!r} and fallback directories {!r}".format(
            os.environ.get("PATH", os.defpath), directories)
    )


def _codex_environment(codex_bin):
    """Let an npm-installed codex find `node` beside it when PATH lacks that directory."""
    environment = os.environ.copy()
    directory = os.path.dirname(codex_bin)
    path = environment.get("PATH", os.defpath)
    # A directory that is already listed keeps its place: reordering PATH would
    # change which tools the job itself resolves.
    if directory not in path.split(os.pathsep):
        environment["PATH"] = directory + (os.pathsep + path if path else "")
    return environment


def home() -> Path:
    configured = os.environ.get("CROSSFEED_HOME")
    if configured:
        directory = Path(configured)
    elif os.environ.get("CLAUDE_CONFIG_DIR"):
        directory = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "crossfeed"
    else:
        directory = Path.home() / ".claude" / "crossfeed"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def new_job_id(now: datetime.datetime) -> str:
    return now.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)


def _create_job_dir(now: datetime.datetime) -> Path:
    jobs = home() / "jobs"
    jobs.mkdir(mode=0o700, exist_ok=True)
    for _ in range(5):
        directory = jobs / new_job_id(now)
        try:
            os.mkdir(directory, mode=0o700)
        except FileExistsError:
            continue
        return directory
    raise FileExistsError("could not allocate a job directory after 5 attempts")


def _write_ledger_rows(ledger, records):
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for record in records:
        record = dict(record)
        record.setdefault("v", 1)
        record.setdefault("ts", stamp)
        ledger.write(json.dumps(record, ensure_ascii=False) + "\n")
    ledger.flush()
    os.fsync(ledger.fileno())


def _write_ledger(ledger, record):
    _write_ledger_rows(ledger, (record,))


def _private_open(path, mode, **kwargs):
    def opener(name, flags):
        fd = os.open(name, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            os.close(fd)
            raise
        return fd

    return open(path, mode, opener=opener, **kwargs)


def append_ledger(record: dict) -> None:
    with _private_open(home() / "ledger.jsonl", "a", encoding="utf-8") as ledger:
        fcntl.flock(ledger, fcntl.LOCK_EX)
        _write_ledger(ledger, record)


def read_ledger() -> list:
    try:
        ledger = (home() / "ledger.jsonl").open(encoding="utf-8")
    except FileNotFoundError:
        return []
    records = []
    with ledger:
        for line in ledger:
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


def _last_job(records, job_id):
    return next((record for record in reversed(records) if isinstance(record, dict)
                 and record.get("type") == "job" and record.get("id") == job_id), None)


def _artifact_jobs(records, artifact):
    return [record for record in records if isinstance(record, dict)
            and record.get("type") == "job" and record.get("artifact") == artifact
            and record.get("status") == "done" and isinstance(record.get("id"), str)
            and isinstance(record.get("kind"), str)]


def write_state(job_dir: Path, state: dict) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=job_dir, delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(state, stream, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, job_dir / "state.json")
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _finite_number(value) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def parse_rate_limits(obj: dict) -> list:
    """Normalize app-server and session-log windows, preserving zero usage."""
    if not isinstance(obj, dict):
        return []
    windows = []
    for name in ("primary", "secondary"):
        window = obj.get(name)
        if not isinstance(window, dict):
            continue
        percent = window.get("usedPercent", window.get("used_percent"))
        minutes = window.get("windowDurationMins", window.get("window_minutes"))
        if not _finite_number(percent) or not _finite_number(minutes) or minutes <= 0:
            continue
        reset = window.get("resetsAt", window.get("resets_at"))
        windows.append({
            "minutes": minutes, "used_percent": percent,
            "resets_at": reset if _finite_number(reset) else None,
        })
    return windows


def _quota_result(source, limits, age_s, ordinary_allowed=None):
    limits = limits if isinstance(limits, dict) else {}
    windows = parse_rate_limits(limits)
    credits = limits.get("credits")
    usable = isinstance(credits, dict) and (credits.get("hasCredits") is True or credits.get("unlimited") is True)
    refused = (limits.get("rateLimitReachedType") is not None or limits.get("spendControlReached") is True
               or (ordinary_allowed is False and not usable))
    if not windows and not (source == "app-server" and refused):
        raise ValueError("no usable rate-limit windows")
    return {
        "source": source, "age_s": round(age_s),
        "limit_reached": refused,
        "error": None, "windows": windows, "app_server_error": None,
    }


def _rpc_messages(stdout, selector, deadline):
    """Read bytes so even a partial JSON line remains subject to the deadline."""
    pending = b""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not selector.select(remaining):
            raise TimeoutError("timed out waiting for a reply")
        chunk = os.read(stdout.fileno(), 65536)
        if not chunk:
            raise ValueError("closed stdout before replying")
        lines = (pending + chunk).split(b"\n")
        pending = lines.pop()
        for line in lines:
            if time.monotonic() >= deadline:
                raise TimeoutError("timed out waiting for a reply")
            try:
                message = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if isinstance(message, dict):
                yield message


def _rpc_result(messages, request_id):
    for message in messages:
        if message.get("id") != request_id:
            continue
        if message.get("error") is not None:
            raise ValueError("RPC error: {}".format(message["error"]))
        result = message.get("result")
        if not isinstance(result, dict):
            raise ValueError("invalid RPC result")
        return result
    raise ValueError("no RPC response")


def _send_rpc(stdin, message):
    stdin.write((json.dumps(message) + "\n").encode("utf-8"))
    stdin.flush()


class _ModelList:
    """Optional second reading from the quota session. Publish only complete lists."""

    def __init__(self):
        self.hidden = None
        self.error = None

    def read(self, child, selector):
        messages = _rpc_messages(child.stdout, selector, time.monotonic() + 5)
        params = {"includeHidden": True}
        hidden = {}
        try:
            for request_id in range(3, 13):
                _send_rpc(child.stdin, {"id": request_id, "method": "model/list", "params": params})
                page = _rpc_result(messages, request_id)
                if not isinstance(page.get("data"), list):
                    raise ValueError("invalid model/list data")
                for entry in page["data"]:
                    if (not isinstance(entry, dict) or not isinstance(entry.get("model"), str)
                            or not isinstance(entry.get("hidden"), bool)):
                        raise ValueError("invalid model/list entry")
                    hidden.setdefault(entry["model"], entry["hidden"])
                cursor = page.get("nextCursor", object())
                if cursor is None:
                    if not hidden:
                        raise ValueError("empty model/list")
                    self.hidden = hidden
                    return
                if not isinstance(cursor, str):
                    raise ValueError("invalid model/list cursor")
                params["cursor"] = cursor
            raise ValueError("model/list exceeded 10 pages")
        except (OSError, ValueError, RecursionError) as error:
            self.error = " ".join(str(error).split())[:300]


def _app_server_quota(codex_bin, timeout_s, models=None, cwd=None):
    deadline = time.monotonic() + timeout_s
    # A file avoids deadlocking on a full stderr pipe while waiting for stdout.
    with tempfile.TemporaryFile() as stderr:
        child = subprocess.Popen(
            [codex_bin, "app-server"], cwd=cwd, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=stderr, env=_codex_environment(codex_bin),
        )
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout, selectors.EVENT_READ)
                messages = _rpc_messages(child.stdout, selector, deadline)
                _send_rpc(child.stdin, {
                    "id": 1, "method": "initialize",
                    "params": {"clientInfo": {"name": "crossfeed", "version": VERSION}},
                })
                _rpc_result(messages, 1)
                _send_rpc(child.stdin, {"method": "initialized", "params": {}})
                _send_rpc(child.stdin, {"id": 2, "method": "account/rateLimits/read"})
                try:
                    result = _rpc_result(messages, 2)
                except ValueError:
                    # A quota RPC error can still leave a working model/list.
                    if models is not None:
                        models.read(child, selector)
                    raise
                if models is not None:
                    models.read(child, selector)
                return _quota_result("app-server", result.get("rateLimits"), 0, result.get("ordinaryUsageAllowed"))
        except (OSError, ValueError) as error:
            stderr.seek(0, os.SEEK_END)
            stderr.seek(max(0, stderr.tell() - 4096))
            detail = stderr.read().decode("utf-8", errors="replace").strip()
            raise ValueError("{}{}".format(error, ": " + detail if detail else "")) from error
        finally:
            try:
                child.terminate()
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
            finally:
                with contextlib.suppress(BrokenPipeError):
                    child.stdin.close()
                child.stdout.close()


def _reverse_lines(stream):
    """Scan a rollout from its tail without loading the entire log."""
    position = stream.seek(0, os.SEEK_END)
    pending = b""
    while position:
        size = min(position, 65536)
        position -= size
        stream.seek(position)
        lines = (stream.read(size) + pending).split(b"\n")
        pending = lines[0]
        yield from reversed(lines[1:])
    if pending:
        yield pending


def _event_time(event, mtime):
    stamp = event.get("timestamp")
    if not isinstance(stamp, str):
        return mtime
    try:
        parsed = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return mtime


def _codex_home():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def _log_quota():
    candidates = []
    for path in (_codex_home() / "sessions").rglob("rollout-*.jsonl"):
        try:
            candidates.append((path.stat().st_mtime, path))
        except OSError:
            continue
    for mtime, path in sorted(candidates, reverse=True)[:8]:
        try:
            with path.open("rb") as stream:
                for line in _reverse_lines(stream):
                    if b'"rate_limits"' not in line:
                        continue
                    try:
                        event = json.loads(line)
                        if not isinstance(event, dict):
                            continue
                        payload = event.get("payload", event)
                        if not isinstance(payload, dict):
                            continue
                        return _quota_result(
                            "log", payload.get("rate_limits"),
                            time.time() - _event_time(event, mtime),
                        )
                    except (ValueError, UnicodeError):
                        continue
        except OSError:
            continue
    raise ValueError("no usable rate_limits in the newest 8 session logs")


def read_quota(codex_bin: Optional[str] = None, timeout_s: float = 10.0, *, models=None, cwd=None) -> dict:
    try:
        if not _finite_number(timeout_s) or timeout_s <= 0:
            raise ValueError("timeout must be a positive finite number")
        return _app_server_quota(resolve_codex(codex_bin), timeout_s, models, cwd=cwd)
    except (OSError, ValueError) as error:
        app_error = " ".join("codex app-server: {}".format(error).split())[:300]
        if models is not None and models.hidden is None and models.error is None:
            models.error = app_error
    try:
        reading = _log_quota()
        reading["app_server_error"] = app_error
        return reading
    except (OSError, ValueError) as error:
        return {
            "source": "none", "age_s": 0, "limit_reached": False,
            "error": "{}; {}".format(app_error, error), "windows": [],
            "app_server_error": app_error,
        }


def cap_text(text: str, max_lines: int = 60, max_bytes: int = 8192) -> tuple:
    kept = []
    size = 0
    for line in text.splitlines(keepends=True):
        length = len(line.encode("utf-8"))
        if len(kept) >= max_lines or size + length > max_bytes:
            break
        kept.append(line)
        size += length
    capped = "".join(kept)
    return capped, len(capped) != len(text)


def _event(line):
    try:
        event = json.loads(line)
    except (ValueError, UnicodeError):
        return {}
    return event if isinstance(event, dict) else {}


def _account_event(event, record, errors, edited):
    kind = event.get("type")
    if kind == "thread.started" and _record_text(event.get("thread_id")):
        record["codex_thread"] = event["thread_id"]
    elif kind == "item.completed":
        edited.update(_file_change_paths(event.get("item")))
    elif kind == "turn.completed" and isinstance(event.get("usage"), dict):
        for name, field in (("input", "input_tokens"), ("cached", "cached_input_tokens"),
                            ("output", "output_tokens"), ("reasoning", "reasoning_output_tokens")):
            value = event["usage"].get(field)
            if type(value) is int and value >= 0:
                record["tokens"][name] += value
    elif kind in ("error", "turn.failed"):
        error = event if kind == "error" else event.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            errors.append(error["message"])


def is_usage_limit(errors: list) -> bool:
    phrases = ("hit your usage limit", "your workspace is out of credits", "you hit your spend cap set ",
               "quota exceeded. check your plan and billing details", "your api key has reached its spend limit",
               "your api project has reached its spend limit", "your api organization has reached its spend limit")
    return any(phrase in line for line in map(str.lower, errors) for phrase in phrases)


def _signal_group(pid, signum):
    try:
        os.killpg(pid, signum)
    except ProcessLookupError:
        pass


def _stop_process_group(child, grace=5):
    _signal_group(child.pid, signal.SIGTERM)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        child.poll()  # Reap the direct child while waiting for its descendants.
        try:
            os.killpg(child.pid, 0)
        except ProcessLookupError:
            break
        except PermissionError:
            # A signal-zero probe can be denied while the group leader is exiting on macOS.
            pass
        time.sleep(min(0.05, max(0, deadline - time.monotonic())))
    _signal_group(child.pid, signal.SIGKILL)
    child.wait()


class _JobInterrupted(BaseException):
    pass


class _JobSignals:
    requested = False
    interruptible = False

    def request(self, signum, frame):
        self.requested = True
        if self.interruptible:
            raise _JobInterrupted

    @contextlib.contextmanager
    def check(self, enabled):
        # Only unwind where the caller already owns any running children.
        try:
            self.interruptible = enabled
            if enabled and self.requested:
                raise _JobInterrupted
            yield
        finally:
            self.interruptible = False


@contextlib.contextmanager
def _job_interrupts():
    interrupted = _JobSignals()
    previous = {}
    try:
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            previous[signum] = signal.signal(signum, interrupted.request)
        yield interrupted
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _file_change_paths(item):
    if not isinstance(item, dict) or item.get("type") != "file_change" or item.get("status") != "completed":
        return []
    entries = item.get("changes")
    if not isinstance(entries, list):
        return []
    paths = []
    for entry in entries:
        path = entry.get("path") if isinstance(entry, dict) else None
        if not _record_text(path) or not path.strip() or "\0" in path:
            return []
        paths.append(path)
    return paths


def _edited_paths(directory, edited):
    """Codex's own edit paths, relative to the job directory when inside it, like the observed changes."""
    base = os.path.realpath(directory)
    shown = set()
    for path in edited:
        parent, name = os.path.split(path)
        full = os.path.join(os.path.realpath(parent), name) if os.path.isabs(path) else None
        if full is not None and os.path.commonpath((full, base)) == base:
            shown.add(os.path.relpath(full, base))
        else:
            shown.add(path)
    return sorted(shown)


def _follow_events(events, edited, errors, record, final=False):
    end = os.fstat(events.fileno()).st_size
    while events.tell() < end and (line := events.readline(end - events.tell())):
        if not final and not line.endswith(b"\n"):
            events.seek(-len(line), os.SEEK_CUR)
            return
        _account_event(_event(line), record, errors, edited)


def _thread_from_events(path, limit=65536):
    """The thread id Codex reported first, read back from the job's event log."""
    try:
        with path.open("rb") as stream:
            head = stream.read(limit)
    except OSError:
        return None
    for line in head.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(event, dict) and event.get("type") == "thread.started" and _record_text(event.get("thread_id")):
            return event["thread_id"]
    return None


def _execute_job(args, job_dir, brief, resume_thread, interrupted, finish_interrupted, edited, messages, record, launch):
    events_path = job_dir / "events.jsonl"
    with contextlib.ExitStack() as files:
        events = files.enter_context(_private_open(events_path, "wb"))
        errors = files.enter_context(_private_open(job_dir / "stderr.log", "wb"))
        reader = files.enter_context(events_path.open("rb"))
        with _private_open(job_dir / "result.md", "wb"):
            pass
        # Resolved apart from the launch: Popen also raises FileNotFoundError for
        # other reasons, and only a missing codex is exit code 127.
        try:
            codex_bin = resolve_codex()
        except FileNotFoundError as error:
            errors.write((" ".join(str(error).splitlines()) + "\n").encode("utf-8"))
            return CODEX_NOT_FOUND, False
        env = _codex_environment(codex_bin)
        if interrupted.requested:
            return 130, False
        command = _codex_command(args, job_dir, resume_thread, codex_bin)
        try:
            child = subprocess.Popen(command, cwd=args.dir, stdin=subprocess.PIPE,
                                     stdout=events, stderr=errors, start_new_session=True, umask=0o077,
                                     env=env)
        except OSError as error:
            errors.write(("could not start codex: {}\n".format(error)).encode("utf-8"))
            return 1, False
        launch["started"] = True
        try:
            try:
                deadline = time.monotonic() + args.timeout * 60
                pending = brief
                while not interrupted.requested:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        with interrupted.check(args.json):
                            _stop_process_group(child)
                            _follow_events(reader, edited, messages, record, final=True)
                        return 124, True
                    try:
                        child.communicate(input=pending, timeout=min(0.1, remaining))
                        if not interrupted.requested:
                            with interrupted.check(args.json):
                                _follow_events(reader, edited, messages, record, final=True)
                            return child.returncode, False
                    except subprocess.TimeoutExpired:
                        # communicate retains any unwritten input across retries.
                        pending = None
                        with interrupted.check(args.json):
                            _follow_events(reader, edited, messages, record)
            except _JobInterrupted:
                pass
            try:
                # The host can kill a JSON dispatcher within seconds of its signal.
                if finish_interrupted is not None:
                    _follow_events(reader, edited, messages, record)
                    finish_interrupted()
            finally:
                _stop_process_group(child, grace=0.25 if args.json else 5)
            if not args.json:
                _follow_events(reader, edited, messages, record, final=True)
            return 130, False
        finally:
            child.stdin.close()


def _codex_command(args, job_dir, resume_thread, codex_bin):
    if resume_thread:
        command = [codex_bin, "exec", "resume", resume_thread, "--skip-git-repo-check", "--json"]
    else:
        command = [codex_bin, "exec", "--skip-git-repo-check", "--json", "-C", args.dir]
        if args.worktree:
            command.append("--worktree")
    if args.model:
        command.extend(["-m", args.model])
    command.extend(["-c", 'model_reasoning_effort="{}"'.format(args.effort),
                    "-c", 'project_doc_fallback_filenames=["CLAUDE.md"]', "-o", str(job_dir / "result.md")])
    if args.output_schema is not None:
        command.extend(["--output-schema", args.output_schema])
    return command + ["-"]


def _job_writes(record):
    return record.get("write", record.get("sandbox") == "workspace-write") is True


def _shown_paths(paths):
    extra = " (+{} more)".format(len(paths) - 10) if len(paths) > 10 else ""
    return (", ".join(paths[:10]) or "none") + extra


def _print_changes(changes, unavailable_reason, show, write):
    edited = changes["codex_edited"]
    show("[crossfeed] codex edits: " + _shown_paths(edited))
    if edited and not write:
        show("[crossfeed] warning: this read job edited {} file(s): {}".format(len(edited), _shown_paths(edited)))
    if not write:
        return
    observed = changes["observed"]
    if observed == "unavailable":
        show("[crossfeed] workspace changes: unavailable ({})".format(unavailable_reason))
    else:
        show("[crossfeed] workspace changes during the run: " + _shown_paths(observed))
    if changes["head_moved"]:
        show("[crossfeed] warning: HEAD moved during the run")


def _deferred_review(until):
    when = "after the Codex reset"
    if until is not None:
        try:
            utc = datetime.datetime.fromtimestamp(until / 1000, datetime.timezone.utc)
            when = "after {} ({} local)".format(utc.strftime("%Y-%m-%d %H:%M UTC"),
                                                utc.astimezone().strftime("%Y-%m-%d %H:%M %Z"))
        except (ValueError, OSError, OverflowError):
            pass
    return ("This review did not run. Do not review the work yourself or count another read as this review. "
            "Report it as not reviewed and rerun the same command {}. Do not wait or poll for that time.".format(when))


def _token_growth(record, thread_totals):
    """Count only the increase over the thread's highest total in earlier ledger rows."""
    tokens = record.get("tokens")
    if not isinstance(tokens, dict):
        return 0
    total = sum(value for value in (tokens.get("input"), tokens.get("output"))
                if type(value) is int and value >= 0)
    thread = record.get("codex_thread")
    if not _record_text(thread):
        return total
    previous = thread_totals.get(thread, 0)
    if total <= previous:
        return 0
    thread_totals[thread] = total
    return total - previous


def _print_job(record, tokens, job_dir, capped, errors, timeout_minutes, change_list, unavailable_reason, error_events,
               output, review_guidance=None):
    show = partial(print, file=output)
    if record["status"] == "done":
        text, truncated = capped
        if text:
            show(text, end="" if text.endswith("\n") else "\n")
        if truncated:
            show("[crossfeed] result truncated: full text in {}".format(job_dir / "result.md"))
    minutes, seconds = divmod(int(record["wall_s"]), 60)
    write = _job_writes(record)
    show("[crossfeed] job {} {} in {}m{:02d}s; kind {}; {}; codex tokens {}".format(
        record["id"], record["status"], minutes, seconds, record["kind"],
        "write" if write else "read", tokens))
    if record["artifact"] is not None:
        show("[crossfeed] artifact {} round {}".format(record["artifact"], record["round"]))
    if record["status"] == "done" and error_events:
        show("[crossfeed] codex reported {} recoverable error event(s); see {}".format(
            error_events, job_dir / "events.jsonl"))
    if record["worktree"]:
        show("[crossfeed] worktree job: changes are in Codex's managed worktree, not in {}".format(record["dir"]))
    _print_changes(change_list, unavailable_reason, show, write)
    if record["status"] == "done":
        show("[crossfeed] full result: {}".format(job_dir / "result.md"))
        script = shlex.quote(str(Path(__file__).resolve()))
        if not write:
            show("[crossfeed] once you have checked its claims, record whether you used this result: "
                  "python3 -I {} used {} <yes|partly|no>".format(script, record["id"]))
        else:
            show("[crossfeed] record the outcome: python3 -I {} check {} -- <your check command>".format(
                script, record["id"]))
    elif record["status"] == "failed":
        show("[crossfeed] last log lines:")
        for line in errors[-20:]:
            show(line)
    elif record["status"] == "limit":
        advice = review_guidance or "Do not retry on Codex; do this work on Claude."
        show("[crossfeed] Codex reported its usage limit. " + advice)
    elif record["status"] == "interrupted":
        show("[crossfeed] interrupted; Codex was stopped.")
    else:
        show("[crossfeed] stopped after {:g} minutes.".format(timeout_minutes))


def _git(directory, *args):
    return subprocess.run(["git", "-c", "core.quotepath=off", "-C", str(directory), *args],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _file_digest(path):
    digest = hashlib.sha1()
    try:
        mode = os.lstat(path).st_mode
        if stat.S_ISLNK(mode):
            return "link:" + os.readlink(path)
        if stat.S_ISDIR(mode):
            return _directory_digest(path)
        if not stat.S_ISREG(mode):
            return "special"
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(65536), b""):
                digest.update(chunk)
    except FileNotFoundError:
        return "deleted"
    return ("executable:" if mode & stat.S_IXUSR else "") + digest.hexdigest()


def _directory_digest(path):
    root = _git(path, "rev-parse", "--show-toplevel")
    if root.returncode or Path(os.fsdecode(root.stdout.rstrip(b"\n"))).resolve() != path.resolve():
        return "dir"
    head = _git(path, "rev-parse", "--verify", "HEAD")
    status = _git(path, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if status.returncode:
        raise OSError("git status failed: {}".format(os.fsdecode(status.stderr).strip()))
    digest = "submodule:{}:{}".format(
        head.stdout.decode().strip() if head.returncode == 0 else "unborn",
        hashlib.sha1(status.stdout).hexdigest())
    # Porcelain does not change when an already-dirty file is edited again.
    # Include its contents, recursively including nested submodules.
    files = _status_files(path, status.stdout)
    if files:
        digest += ":" + hashlib.sha1(json.dumps(files, sort_keys=True).encode("utf-8")).hexdigest()
    return digest


def _status_files(root_path, status):
    files = {}
    entries = iter(status.split(b"\0"))
    for entry in entries:
        if not entry:
            continue
        names = [entry[3:]]
        if b"R" in entry[:2] or b"C" in entry[:2]:
            names.append(next(entries))
        for name in names:
            path = os.fsdecode(name)
            files[path] = _file_digest(root_path / path)
    return files


def snapshot(directory: str) -> Optional[dict]:
    directory = Path(directory).resolve()
    try:
        root = _git(directory, "rev-parse", "--show-toplevel")
    except FileNotFoundError:
        return None
    if root.returncode:
        return None
    root_path = Path(os.fsdecode(root.stdout.rstrip(b"\n")))
    head = _git(directory, "rev-parse", "--verify", "HEAD")
    status = _git(directory, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", str(directory))
    if status.returncode:
        raise OSError("git status failed: {}".format(os.fsdecode(status.stderr).strip()))
    return {"head": head.stdout.decode().strip() if head.returncode == 0 else None,
            "files": _status_files(root_path, status.stdout)}


def changes(before: dict, after: dict) -> dict:
    paths = before["files"].keys() | after["files"].keys()
    return {
        "changed": sorted(path for path in paths if before["files"].get(path) != after["files"].get(path)),
        "head_moved": before["head"] != after["head"],
    }


def _prepare_model(args):
    judge = args.kind in ("review", "research", "subagent")
    args.family = "astra" if judge or args.stakes == "important" else "sol"
    args.slot = "judgment" if args.family == "astra" else "execution"
    args.model_variable = "CROSSFEED_{}_MODEL".format(args.slot.upper())
    if args.model is None:
        args.model = os.environ.get(args.model_variable)
        args.model_source = "env"
    else:
        args.model_source = "flag"
    if args.model is not None and not args.model.strip():
        raise ValueError("empty model: set {} or pass --model with a slug".format(args.model_variable))
    if args.effort is None:
        args.effort = "xhigh" if judge and args.stakes == "important" else "high"


def _model_version(model, family):
    if isinstance(model, str):
        match = re.fullmatch(r"gpt-(\d+(?:\.\d+)*)-(astra|sol)", model, re.ASCII)
        if match and match[2] == family:
            return tuple((len(p.lstrip("0")), p.lstrip("0")) for p in match[1].split("."))
    return ()


def _last_model(family):
    try:
        records = read_ledger()
    except (OSError, ValueError, RecursionError):
        return None
    for row in reversed(records):
        if (isinstance(row, dict) and row.get("type") == "job" and row.get("resume_of") is None
                and row.get("model_source") in ("auto", "last", "table", "table-unverified")
                and _model_version(row.get("model"), family)):
            return row["model"]
    return None


def _resolve_model(args, models, *, notice=False):
    if args.model is not None:
        if models.hidden is not None and args.model not in models.hidden:
            raise ValueError("model {} is not listed by the Codex CLI: set {} to a listed slug".format(
                args.model, args.model_variable))
        return

    if models.hidden is None:
        previous = _last_model(args.family)
        args.model = previous or "gpt-6.2-" + args.family
        args.model_source = "last" if previous else "table-unverified"
        if notice:
            print("crossfeed: the Codex CLI model list is unavailable ({}); using {}.".format(
                models.error, args.model), file=sys.stderr)
        return

    visible = [model for model, hidden in models.hidden.items() if not hidden]
    versions = {model: _model_version(model, args.family) for model in visible}
    newest = max(versions, key=versions.get, default=None)
    if newest is None or not versions[newest]:
        raise ValueError("the Codex CLI lists no {} model (listed: {}); set {} to one of them".format(
            args.family.title(), ", ".join(visible), args.model_variable))
    args.model = newest
    args.model_source = "auto"
    if notice:
        previous = _last_model(args.family)
        if previous and previous != newest:
            print("crossfeed: {} model is now {} (was {}), the newest {} the Codex CLI lists".format(
                args.slot, newest, previous, args.family.title()), file=sys.stderr)


def _validate_artifact(artifact):
    if ARTIFACT_ID.fullmatch(artifact) is None:
        raise ValueError("artifact ID must be 1 to 64 ASCII letters, digits, dots, underscores or hyphens")


def _input_file(value, flag):
    try:
        path = Path(value).expanduser().resolve()
        if path.is_file():
            return path
    except (OSError, RuntimeError, ValueError) as error:
        raise ValueError("{} could not resolve file: {}".format(flag, value)) from error
    raise ValueError("{} requires an existing file: {}".format(flag, value))


def _read_role(path):
    try:
        with path.open("rb") as stream:
            payload = stream.read(65537)
    except OSError as error:
        raise ValueError("--role-file could not be read: {}".format(path)) from error
    if len(payload) > 65536:
        raise ValueError("--role-file exceeds 64 KiB")
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ValueError("--role-file must be UTF-8") from error
    opening = re.match(r"---(?:\r?\n|\Z)", text)
    if opening:
        closing = re.search(r"^---(?:\r?\n|\Z)", text[opening.end():], re.MULTILINE)
        if closing is None:
            raise ValueError("--role-file has unterminated frontmatter")
        text = text[opening.end() + closing.end():]
    if not text.strip():
        raise ValueError("--role-file must contain a role")
    return text.encode("utf-8")


def _output_schema_path(value):
    path = _input_file(value, "--output-schema")
    try:
        with path.open(encoding="utf-8") as stream:
            schema = json.load(stream, parse_constant=_reject_json_constant)
    except (OSError, ValueError, RecursionError) as error:
        raise ValueError("--output-schema must contain a JSON object: {}".format(path)) from error
    if not isinstance(schema, dict):
        raise ValueError("--output-schema must contain a JSON object: {}".format(path))
    return str(path)


def _review_root(records, parent, artifact):
    # A resume references a completed job, so its parent precedes it in the ledger.
    for row in reversed(records):
        if not isinstance(row, dict) or row.get("type") != "job" or row.get("id") != parent:
            continue
        if row.get("artifact") != artifact:
            break
        parent = row.get("resume_of")
        if parent is None:
            if artifact is None:
                return None
            if row.get("kind") == "review":
                return row["id"]
            break
    raise ValueError("start a fresh tagged review instead")


def _prepare_run(args):
    thread = None
    args.thread_totals = {}
    args.review_root = None
    args.effort_source = "flag" if args.effort is not None else "table"
    if args.owner_ok is not None:
        args.owner_ok = args.owner_ok.strip()
        if not 1 <= len(args.owner_ok) <= 500:
            raise ValueError("--owner-ok requires 1 to 500 characters after trimming")
    if not _finite_number(args.codex_stop) or not 0 < args.codex_stop <= 100:
        raise ValueError("--codex-stop must be a finite percent greater than 0 and at most 100")
    if args.cause is not None and re.fullmatch(r"[A-Za-z0-9-]{1,32}", args.cause) is None:
        raise ValueError("--cause must be 1 to 32 letters, digits or hyphens")
    if args.artifact is not None:
        _validate_artifact(args.artifact)
    if args.resume is not None:
        if args.worktree:
            raise ValueError("--resume cannot be combined with --worktree")
        if args.stakes is not None:
            raise ValueError("--stakes cannot be overridden with --resume")
        if args.model is not None:
            raise ValueError("--model cannot be overridden with --resume")
        if args.cause is not None:
            raise ValueError("--cause cannot be overridden with --resume")
        if args.role_file is not None:
            raise ValueError("--role-file cannot be combined with --resume")
        records = read_ledger()
        prior = _last_job(records, args.resume)
        if prior is None:
            raise ValueError("unknown job: {}".format(args.resume))
        thread = prior.get("codex_thread")
        # An interrupt records the end before stopping Codex and folding its log.
        if not thread and prior.get("status") == "interrupted" and re.fullmatch(r"\d{8}-\d{6}-[a-f0-9]{4}", args.resume):
            try:
                with (home() / "jobs" / args.resume / "events.jsonl").open("rb") as events:
                    for line in events:
                        event = _event(line)
                        if event.get("type") == "thread.started" and _record_text(event.get("thread_id")):
                            thread = event["thread_id"]
            except OSError:
                pass
        if not isinstance(thread, str) or not thread:
            raise ValueError("job has no Codex thread: {}".format(args.resume))
        if not isinstance(prior.get("dir"), str) or not prior["dir"]:
            raise ValueError("job has no valid directory: {}".format(args.resume))
        for row in records:
            if isinstance(row, dict) and row.get("type") == "job" and row.get("codex_thread") == thread:
                _token_growth(row, args.thread_totals)
        args.dir = prior["dir"]
        args.write = _job_writes(prior)
        args.model = prior.get("model")
        args.model_source = "resume" if args.model else "legacy-unknown"
        args.stakes = prior.get("stakes") or "routine"
        if args.effort is None:
            args.effort = prior.get("effort") or "high"
            args.effort_source = "resume"
        args.cause = prior.get("cause")
        prior_artifact = prior.get("artifact")
        if prior_artifact is not None:
            if args.artifact is not None and args.artifact != prior_artifact:
                raise ValueError("--artifact cannot be overridden with --resume")
            args.artifact = prior_artifact
        if args.kind == "review":
            args.review_root = _review_root(records, args.resume, args.artifact)
    else:
        args.stakes = args.stakes or "routine"
        _prepare_model(args)
    args.dir = str(Path(args.dir).resolve())
    if not Path(args.dir).is_dir():
        raise ValueError("directory does not exist: {}".format(args.dir))
    if not _finite_number(args.timeout) or args.timeout <= 0:
        raise ValueError("timeout must be a positive finite number")
    return thread


def _job_status(code, timed_out, result, errors):
    if timed_out:
        return "timeout", 124
    if code == CODEX_NOT_FOUND:
        return "failed", 127
    if code and is_usage_limit(errors):
        return "limit", 75
    if code:
        if not errors:
            errors.append("codex exited {} without error details".format(code))
        return "failed", 1
    if not result:
        errors.append("[crossfeed] Codex exited 0 without a result.")
        return "failed", 1
    return "done", 0


def _finish_job(job_dir, record):
    if record["artifact"] is None:
        write_state(job_dir, record)
        append_ledger(record)
        return
    # Count and append under the same lock so rounds follow ledger order.
    with _private_open(home() / "ledger.jsonl", "a", encoding="utf-8") as ledger:
        fcntl.flock(ledger, fcntl.LOCK_EX)
        completed = _artifact_jobs(read_ledger(), record["artifact"])
        record["round"] = 1 + sum(job["kind"] == record["kind"] for job in completed)
        write_state(job_dir, record)
        _write_ledger(ledger, record)


def _codex_api_key_set():
    return bool(os.environ.get("CODEX_API_KEY", "").strip())


def _print_run_json(status, exit_code, job_dir=None, result="", change_list=None, error=None, until=None, truncated=False):
    response = {
        "id": job_dir.name if job_dir is not None else None,
        "status": status, "exit": exit_code,
        "result_path": os.path.abspath(job_dir / "result.md") if job_dir is not None else None,
        "result": result, "truncated": truncated, "codex_edited": [], "codex_api_key_set": _codex_api_key_set(),
    }
    if change_list is not None:
        response.update(change_list)
    if exit_code == 75 and error is not None:
        response["until"] = until
    if error is not None:
        response["error"] = error
    print(json.dumps(response))
    return exit_code


def _snapshot_or_unavailable(directory):
    try:
        return snapshot(directory), None
    except Exception as error:
        return None, str(error)


def _run_allocated_job(args, job_dir, now, brief, role, resume_thread, interrupted, launch):
    start = time.monotonic()
    record = {
        "type": "job", "id": job_dir.name, "session": args.session or None, "kind": args.kind,
        "brief_file": args.brief_file, "artifact": args.artifact, "round": None,
        "role_file": args.role_file, "output_schema": args.output_schema,
        "dir": args.dir, "write": args.write,
        "sandbox": "workspace-write" if args.write else "read-only",
        "worktree": args.worktree, "effort": args.effort, "model": args.model,
        "stakes": args.stakes, "effort_source": args.effort_source, "owner_ok": args.owner_ok,
        "model_source": args.model_source, "cause": args.cause, "readings": args.readings,
        "started": now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "wall_s": 0,
        "status": "running", "exit": None,
        "tokens": {"input": 0, "cached": 0, "output": 0, "reasoning": 0},
        "codex_thread": resume_thread, "resume_of": args.resume,
    }
    errors = []
    messages = []
    error_events = 0
    result = ""
    change_list = {"codex_edited": []}
    if args.write:
        change_list.update(observed="unavailable", head_moved=False)
    record.update(change_list)
    unavailable_reason = "managed worktree" if args.worktree else "not a git repository"
    edited = set()
    code, timed_out = 1, False
    finalized = False

    def finish(status, exit_code):
        nonlocal finalized
        record["status"], record["exit"] = status, exit_code
        record["wall_s"] = time.monotonic() - start
        record.update(change_list, codex_edited=_edited_paths(args.dir, edited))
        if not record.get("codex_thread"):
            # A signal can land between reading thread.started and saving it.
            record["codex_thread"] = _thread_from_events(job_dir / "events.jsonl")
        _finish_job(job_dir, record)
        finalized = True

    def finish_interrupted():
        finish("interrupted", 130)

    try:
        before = None
        with interrupted.check(args.json):
            with _private_open(job_dir / "brief.md", "wb") as stream:
                stream.write(brief)
            write_state(job_dir, record)
            if args.write and not args.worktree:
                before, snapshot_error = _snapshot_or_unavailable(args.dir)
                unavailable_reason = snapshot_error or unavailable_reason
        preamble = PREAMBLE_JSON if args.json else PREAMBLE_WRITE if args.write else PREAMBLE_READ
        if args.json:
            preamble += WRITE_ROLE if args.write else READ_ROLE
        prompt = b"\n\n".join((preamble.encode("utf-8"), brief) if role is None
                             else (preamble.encode("utf-8"), role, brief))
        code, timed_out = _execute_job(args, job_dir, prompt, resume_thread,
                                         interrupted, finish_interrupted if args.json else None, edited, messages, record, launch)
        with interrupted.check(args.json):
            error_events = len(messages)
            stderr = (job_dir / "stderr.log").read_text(encoding="utf-8", errors="replace")
            errors = [line for message in messages for line in message.splitlines()] + stderr.splitlines()
            result_path = job_dir / "result.md"
            result = result_path.read_text(encoding="utf-8", errors="replace") if result_path.exists() else ""
            if before is not None and launch["started"]:
                after, snapshot_error = _snapshot_or_unavailable(args.dir)
                if after is not None:
                    observed = changes(before, after)
                    change_list.update(observed=observed["changed"], head_moved=observed["head_moved"])
                else:
                    unavailable_reason = snapshot_error or unavailable_reason
    except _JobInterrupted:
        pass
    except OSError as error:
        code = 1
        errors.append("crossfeed: {}".format(error))
    if not finalized:
        if interrupted.requested:
            finish_interrupted()
        else:
            finish(*_job_status(code, timed_out, result, errors))
    capped = cap_text(result) if record["status"] == "done" else ("", False)
    text, _ = capped
    if text and not text.endswith("\n") and len(text.encode("utf-8")) == 8192:
        capped = cap_text(result, max_bytes=8191)
    change_list["codex_edited"] = record["codex_edited"]
    until = None
    review_guidance = None
    if record["status"] == "limit" and args.kind == "review":
        until = _review_limit_retry(args.codex_stop)
        review_guidance = _deferred_review(until)
    if args.json:
        refused = not launch["started"] and record["status"] != "interrupted"
        status = "not-started" if refused else record["status"]
        return _print_run_json(status, record["exit"], job_dir, capped[0], change_list, truncated=capped[1],
                               error="\n".join(errors) if refused and errors else review_guidance, until=until)
    tokens = _token_growth(record, args.thread_totals)
    _print_job(record, tokens, job_dir, capped, errors, args.timeout, change_list, unavailable_reason, error_events,
               sys.stdout, review_guidance)
    return record["exit"]


def _fine(x):
    """Round a quota stop to a millionth of a percentage point, with the same operations as `fine` in
    hooks/policy.ts, so the hook and the dispatcher draw the same line."""
    return x if math.isinf(x) else math.floor(x * 1e6 + 0.5) / 1e6


def _fit(description, prompt):
    # These ASCII regexes only distinguish non-ASCII units by their width and line
    # terminators. Represent each astral character by two non-word UTF-16 units.
    def units(text):
        return re.sub(r"[\U00010000-\U0010ffff]", "\ud800\udc00", text)

    prompt = units(prompt)
    head = units(description or "") + " " + prompt[:300]
    flags = re.ASCII | re.IGNORECASE
    if re.search(r"\b(design|architect\w*|ux|ui|front[- ]?end|css|styling|layout|look and feel|"
                 r"naming|brainstorm\w*)\b", head, flags):
        return {"tier": "C", "reason": "design or front-end judgment"}
    return {"tier": "B", "reason": "not design or front-end work"}


def _stop_line(minutes, left_ms, stop):
    if minutes <= 360:
        return 90
    length = minutes * MINUTE_MS
    if not _finite_number(length):
        return _fine(stop)
    left = length if left_ms is None else math.floor(min(length, max(0, left_ms)) + 0.5)
    return _fine(stop + (100 - stop) * (length - left) / length)


def _window_stop(window, stop, now):
    # Keep the 0.6 order of operations: subtract seconds before converting the difference.
    reset = window.get("resets_at")
    return _stop_line(window["minutes"], None if reset is None else (reset - now) * 1000, stop)


def _codex_stop(window, stop, now):
    reset = window.get("resetsAt")
    return _stop_line(float(window["minutes"]), None if reset is None else reset - now, stop)


def _known_headroom(codex, stop, now):
    if codex is None or abs(now - codex["readAt"]) > 15 * MINUTE_MS:
        return None
    if codex["limitReached"]:
        return 0
    margins = []
    for window in codex["windows"]:
        reset = window.get("resetsAt")
        if reset is not None and reset <= now:
            continue
        threshold = _codex_stop(window, stop, now)
        margin = threshold - window["usedPercent"]
        if window["minutes"] <= 360:
            margins.append(int(margin > 0))
        else:
            days = 7 if reset is None else (reset - now) / (1440 * MINUTE_MS)
            scale = 10 + 10 * min(1, max(0, days / 7))
            margins.append(_fine(min(1, max(0, margin / scale))))
    return min(margins, default=None)


def _hand_off(tier, g, mode):
    return mode != "off" and g is not None and g > 0 and tier != "C"


def _short_window(observed, now, shed):
    if observed is None:
        return None
    reset = observed.get("resetsAt")
    if now >= (observed["at"] + 10 * MINUTE_MS if reset is None else reset):
        return None
    return observed["percentUsed"] >= shed


def _bucket_state(used, read_at, now, reset, seven_day_reset):
    if reset is None:
        reset = seven_day_reset
    if now - read_at > 20 * MINUTE_MS or read_at - now > 5 * MINUTE_MS or (reset is not None and now >= reset):
        return "unknown"
    if used >= 100:
        return "full"
    line = None if reset is None else 100 * min(1, max(0, 1 - (reset - now) / (10080 * MINUTE_MS)))
    return "ahead" if used >= 80 or (line is not None and used >= line + 5) else "ok"


def _weekly_window(windows):
    return max((w for w in windows if w["minutes"] > 360), key=lambda w: w["minutes"], default=None)


def _weekly_percent(windows):
    weekly = _weekly_window(windows)
    return weekly["used_percent"] if weekly else None


def _launch_readings(quota, now):
    readings = []
    weekly = _weekly_window(quota["windows"])
    if weekly and quota["source"] != "none" and quota["age_s"] >= -300:
        readings.append({"limit": "Codex", "used_percent": weekly["used_percent"], "resets_at": weekly["resets_at"],
                         "read_at": now - quota["age_s"], "source": quota["source"]})

    # Historical observations need neither the freshness check nor the probe lock.
    cached = _usage_cache_file(home() / "claude-usage.json")
    if cached is None or cached["read_at"] > now + 300:
        return readings
    admission = cached.get("admission")
    if isinstance(admission, dict) and admission.get("status") == "read":
        week = admission.get("sevenDay")
        if _valid_usage_window(week) and week["percentUsed"] >= 0:
            reset = week["resetsAt"]
            readings.append({"limit": "Claude 7-day", "used_percent": week["percentUsed"],
                             "resets_at": reset / 1000 if reset is not None else None,
                             "read_at": cached["read_at"], "source": "usage"})
    result = cached.get("result")
    if (isinstance(result, dict) and result.get("source") == "usage" and result.get("error") is None
            and isinstance(result.get("buckets"), list)):
        for bucket in result["buckets"]:
            if _valid_bucket(bucket):
                readings.append({"limit": "Claude " + bucket["label"], "used_percent": bucket["used_percent"],
                                 "resets_at": bucket.get("resets_at"), "read_at": cached["read_at"], "source": "usage"})
    return readings


def _retry_time(lifts):
    """A provider is free again when its last block lifts; one block with no known lift leaves it unknown."""
    if not lifts or None in lifts:
        return None
    return max(lifts)


def _first_pass(passes, now, end):
    """The first whole minute after `now` and before `end` at which `passes` holds, else `end`. Milliseconds.
    `passes` fails at `now` and, once it holds, holds until `end`: on a fixed Codex reading each gate only
    relaxes with time, since stop lines rise and windows drop out at their reset."""
    if end is None:
        return None
    last = int(-((now - end) // MINUTE_MS)) - 1
    if last < 1 or not passes(now + last * MINUTE_MS):
        return end
    low, high = 0, last  # fails at low minutes, holds at high minutes
    while high - low > 1:
        middle = (low + high) // 2
        if passes(now + middle * MINUTE_MS):
            high = middle
        else:
            low = middle
    return now + high * MINUTE_MS


def _stopping_windows(windows, limit_reached, stop, now):
    if limit_reached:
        return "Codex reported its limit", None
    reason = None
    lifts = []
    for window in windows:
        threshold = _window_stop(window, stop, now)
        if window["used_percent"] < threshold:
            continue
        lifts.append(window.get("resets_at"))
        if reason is not None:
            continue
        short = window["minutes"] <= 360
        label = "{:g}-hour".format(window["minutes"] / 60) if short else "weekly"
        reason = "Codex {} {}% used, at or above the {}% stop".format(
            label, str(window["used_percent"]).removesuffix(".0"),
            "{:.6f}".format(threshold).rstrip("0").rstrip("."))
        if window.get("resets_at") is not None:
            try:
                reset = datetime.datetime.fromtimestamp(window["resets_at"], datetime.timezone.utc)
                reason += reset.strftime(" (resets %Y-%m-%d %H:%M UTC)")
            except (OSError, OverflowError, ValueError):
                pass  # Unprintable timestamps don't invalidate the quota percentage.
    return reason, _retry_time(lifts)


def _quota_stop(quota, stop, now):
    """The run guard, including its clock-skew tolerance. All timestamps here are seconds."""
    unknown = quota["source"] == "none" or quota["age_s"] < -300
    if unknown:
        return {"unknown": True, "reason": None, "retry": None, "weekly": None}
    fresh = quota["age_s"] <= 900
    windows = []
    for window in quota["windows"]:
        reset = window.get("resets_at")
        if (reset is None and fresh) or (reset is not None and reset > now):
            windows.append(window)
    # The app server's refusal is current whatever its windows say. One in an old log ends with its windows.
    refused = fresh and quota["limit_reached"] and (quota["source"] == "app-server" or bool(windows))
    reason, retry = _stopping_windows(windows, refused, stop, now)
    return {"unknown": False, "reason": reason, "retry": retry, "weekly": _weekly_percent(windows)}


def _launch_guard(quota, stop, now):
    guard = _quota_stop(quota, stop, now)
    # Hold the reading's age fixed. Rising stops and window resets can both reopen the guard.
    until = _first_pass(lambda t: _quota_stop(quota, stop, t / 1000)["reason"] is None,
                        int(now * 1000), _milliseconds(guard["retry"]))
    return guard, until


def _review_limit_retry(stop):
    try:
        quota = read_quota()
    except Exception:
        # A failed follow-up read must preserve the job's limit outcome and exit 75.
        return None
    guard, until = _launch_guard(quota, stop, time.time())
    return until if guard["reason"] is not None else None


def _launch_stopped(args, quota, now):
    guard, until = _launch_guard(quota, args.codex_stop, now)
    if guard["unknown"] and not args.json:
        print("crossfeed: Codex quota is unknown; proceeding.", file=sys.stderr)
    reason = guard["reason"]
    if reason is None:
        return None
    append_ledger({"type": "stop", "session": args.session or None, "kind": args.kind,
                   "artifact": args.artifact, "brief_file": args.brief_file, "dir": args.dir, "until": until,
                   "resume_of": args.resume, "reason": reason,
                   "codex_weekly": guard["weekly"], "readings": args.readings})
    advice = _deferred_review(until) if args.kind == "review" else "Do this work yourself."
    return "not started: {}. {}".format(reason, advice), until


def _review_at_limit(records, artifact, root, now):
    # End rows replace reservations in launch order, so parents precede their descendants.
    jobs = {}
    for row in records:
        if (isinstance(row, dict) and row.get("artifact") == artifact
                and row.get("type") in ("review-start", "job") and isinstance(row.get("id"), str)):
            jobs[row["id"]] = row

    def counts(row):
        if row.get("kind") != "review":
            return False
        if row["type"] == "job":
            return row.get("status") == "done"
        start, timeout = row.get("start_time"), row.get("timeout")
        return _finite_number(start) and _finite_number(timeout) and now <= start + timeout * 60 + 600

    if root is None:
        return any(row.get("resume_of") is None and counts(row) for row in jobs.values())

    # Every follow-up links its children to the root, even when the turn itself is free.
    chain = {root}
    checks = 0
    for job, row in jobs.items():
        parent = row.get("resume_of")
        if isinstance(parent, str) and parent in chain:
            chain.add(job)
            checks += counts(row)
    return checks >= 2


def _allocate_run(args, now):
    if args.kind != "review" or args.artifact is None:
        return _create_job_dir(now)
    with _private_open(home() / "ledger.jsonl", "a", encoding="utf-8") as ledger:
        fcntl.flock(ledger, fcntl.LOCK_EX)
        start = time.time()
        if not args.owner_ok and _review_at_limit(read_ledger(), args.artifact, args.review_root, start):
            raise ValueError("artifact {} has used its allowance of one acceptance review and two checks; "
                             "another needs the owner's words via --owner-ok".format(args.artifact))
        job_dir = _create_job_dir(now)
        _write_ledger(ledger, {"type": "review-start", "id": job_dir.name, "kind": "review",
                               "artifact": args.artifact, "resume_of": args.resume, "start_time": start,
                               "timeout": args.timeout, "owner_ok": args.owner_ok})
        return job_dir


def _run(args) -> int:
    def not_started(code, reason, until=None):
        if args.json:
            return _print_run_json("not-started", code, error=reason, until=until)
        print("crossfeed: {}".format(reason), file=sys.stderr)
        return code

    try:
        brief = Path(args.brief_file).read_bytes() if args.brief_file is not None else sys.stdin.buffer.read()
    except OSError as error:
        return not_started(2, "could not read brief: {}".format(error))
    if not brief.strip():
        return not_started(2, "brief must not be empty")
    try:
        resume_thread = _prepare_run(args)
        role = None
        if args.role_file is not None:
            path = _input_file(args.role_file, "--role-file")
            role = _read_role(path)
            args.role_file = str(path)
        if args.output_schema is not None:
            args.output_schema = _output_schema_path(args.output_schema)
    except ValueError as error:
        return not_started(2, str(error))
    job_dir = None
    # Set at the process-creation boundary: any failure before it, here or in
    # the job's own setup and bookkeeping, is a non-start.
    launch = {"started": False}
    try:
        models = _ModelList() if args.resume is None else None
        quota = read_quota(models=models, cwd=args.dir)
        now = datetime.datetime.now(datetime.timezone.utc)
        args.readings = _launch_readings(quota, now.timestamp())
        refusal = _launch_stopped(args, quota, now.timestamp())
        if refusal is not None:
            return not_started(75, *refusal)
        if models is not None:
            _resolve_model(args, models, notice=not args.json)
        with _job_interrupts() as interrupted:
            job_dir = _allocate_run(args, now)
            if not args.json and _codex_api_key_set():
                print("crossfeed: CODEX_API_KEY is set, so Codex may bill this job to that API key "
                      "instead of your ChatGPT plan. The quota crossfeed checks is the plan's.", file=sys.stderr)
            return _run_allocated_job(args, job_dir, now, brief, role, resume_thread, interrupted, launch)
    except ValueError as error:
        return not_started(2, str(error))
    except OSError as error:
        if args.json and job_dir is not None and launch["started"]:
            return _print_run_json("failed", 1, job_dir, error=str(error))
        return not_started(1, str(error))


def _stash(args) -> int:
    brief = sys.stdin.buffer.read()
    if not brief.strip():
        raise ValueError("brief must not be empty")
    directory = home().resolve() / "briefs"
    directory.mkdir(mode=0o700, exist_ok=True)
    now = datetime.datetime.now(datetime.timezone.utc)
    for _ in range(5):
        path = directory / (new_job_id(now) + ".md")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(brief)
        except OSError:
            path.unlink()
            raise
        print(path)
        return 0
    raise FileExistsError("could not allocate a brief after 5 attempts")


def _reject_json_constant(constant):
    raise ValueError("invalid JSON constant: {}".format(constant))


def _admission_request(data):
    if not isinstance(data, dict) or type(data.get("contract")) is not int or data["contract"] != 1:
        raise ValueError("expected an object with contract 1")
    if not isinstance(data.get("host"), str) or not 1 <= len(data["host"]) <= 64:
        raise ValueError("host must be a string of 1 to 64 characters")
    if not isinstance(data.get("brief"), str) or not data["brief"]:
        raise ValueError("brief must be a non-empty string")
    request = {"host": data["host"], "brief": data["brief"]}
    for field, default, choices in (("provider", None, ("claude", "codex")),
                                    ("kind", None, (None, "task", "review", "research")),
                                    ("stakes", "routine", ("routine", "important"))):
        value = data.get(field, default)
        if value not in choices:
            raise ValueError("invalid " + field)
        request[field] = value
    for field in ("session", "model", "effort", "claudeFallbackModel"):
        value = data.get(field)
        if value is not None and not isinstance(value, str):
            raise ValueError(field + " must be a string or null")
        request[field] = value
    request["description"] = data.get("description", "")
    if not isinstance(request["description"], str):
        raise ValueError("description must be a string")
    for field, default in (("background", True), ("movable", False)):
        request[field] = data.get(field, default)
        if not isinstance(request[field], bool):
            raise ValueError(field + " must be a boolean")
    for field, default in (("codexStopPercent", CODEX_STOP_PERCENT), ("shedPercent", SHED_PERCENT)):
        value = data.get(field, default)
        if not _finite_number(value) or not 0 < value <= 100:
            raise ValueError(field + " must be a number in (0, 100]")
        request[field] = value
    return request


def _milliseconds(seconds):
    if seconds is None:
        return None
    # Large finite floats are already integers. Keep their product JSON-serializable.
    if abs(seconds) >= 2 ** 53:
        return int(seconds) * 1000
    return seconds * 1000


def _codex_admission(quota, stop, probe_time):
    now = int(probe_time * 1000)
    guard, retry = _launch_guard(quota, stop, probe_time)
    reading = None
    problem = quota["error"] or quota["app_server_error"]
    # As the plugin's adapter: the guard's unknown reading is no reading, and one dated ahead counts as now.
    if not guard["unknown"]:
        windows = [{"minutes": w["minutes"], "usedPercent": w["used_percent"],
                    "resetsAt": _milliseconds(w["resets_at"])} for w in quota["windows"]]
        reading = {"windows": windows, "limitReached": quota["limit_reached"],
                   "readAt": now - 1000 * max(0, quota["age_s"])}
    elif quota["source"] != "none":
        problem = "Codex reading is dated more than 5 minutes ahead"
    g = _known_headroom(reading, stop, now)
    stopped = guard["reason"] is not None

    return {"status": "read" if reading else "unavailable", "g": g,
            "stopped": stopped, "stopReason": guard["reason"],
            "weeklyPercent": _weekly_percent(quota["windows"]) if reading else None,
            "readAt": reading["readAt"] if reading else None,
            "problem": problem}, retry


def _claude_admission(envelope, model, background, shed, now):
    admission = envelope["admission"]
    if admission["status"] == "unavailable":
        return {"fiveHour": admission, "sevenDay": admission, "modelBucket": None}, {}
    five, seven = admission["fiveHour"], admission["sevenDay"]
    read_at = int(envelope["read_at"] * 1000)
    blocks = {}
    if background and five["status"] == "read" and _short_window(dict(five, at=read_at), now, shed):
        blocks["Claude five-hour use is at or above the shed threshold"] = five["resetsAt"]
    # As a full family: a start on any model fails at once until the account's week resets.
    if seven["status"] == "read" and seven["percentUsed"] >= 100 and (seven["resetsAt"] is None or now < seven["resetsAt"]):
        blocks["Claude weekly use (all models) is at 100%"] = seven["resetsAt"]
    family = _family_of(model)
    view = None
    for bucket in reversed(envelope["result"]["buckets"]):  # the plugin keeps a family's last line
        if family is None or bucket["family"] != family:
            continue
        reset = _milliseconds(bucket["resets_at"])
        week_reset = seven.get("resetsAt")
        used = bucket["used_percent"]
        state = _bucket_state(used, read_at, now, reset, week_reset)
        view = {"family": family, "state": state, "percentUsed": used,
                "resetsAt": week_reset if reset is None else reset}
        if state == "full":
            blocks["Claude {} bucket is full".format(family)] = view["resetsAt"]
        break
    return {"fiveHour": five, "sevenDay": seven, "modelBucket": view}, blocks


def _admission_model(request, models, model=None, effort=None):
    args = argparse.Namespace(kind=request["kind"] or "subagent", stakes=request["stakes"],
                              model=model, effort=effort)
    _prepare_model(args)
    _resolve_model(args, models)
    return args.model, args.effort, args.model_source


def _admit(request):
    # Read Codex last so its age and guard use the same clock, even after a cold Claude probe.
    envelope, _ = _read_usage_envelope(for_admission=True)
    models = _ModelList()
    quota = read_quota(models=models)
    probe_time = time.time()
    codex, codex_retry = _codex_admission(quota, request["codexStopPercent"], probe_time)
    planned = request["provider"]
    model, effort = request["model"], request["effort"]
    fallback = request["claudeFallbackModel"]
    claude, blocks = _claude_admission(envelope, model if planned == "claude" else fallback,
                                       request["background"], request["shedPercent"], int(probe_time * 1000))
    fit = _fit(request["description"], request["brief"])
    tier = fit["tier"]
    answer = {"contract": 1, "action": "run", "provider": planned, "model": model, "effort": effort,
              "until": None, "tier": tier, "fitReason": fit["reason"], "reason": "run as planned",
              "codex": codex, "claude": claude}
    movable = request["movable"]
    if planned == "claude":
        reason = ", ".join(blocks)
        # A start moves to Codex when Codex has headroom, or, like a stopped Codex start moving to Claude,
        # when Claude blocks it and Codex is not stopped.
        eager = movable and _hand_off(tier, codex["g"], "auto")
        if eager or (movable and tier != "C" and blocks and not codex["stopped"]):
            try:
                model, effort, source = _admission_model(request, models)
            except ValueError as error:
                reason = ". ".join(part for part in (reason, str(error)) if part)
            else:
                answer.update(action="route", provider="codex", model=model, effort=effort,
                              reason="Codex has headroom" if eager else reason + "; Codex is not stopped")
                return answer, source
        if not blocks:
            if reason:
                answer["reason"] = reason
            return answer, None
    elif codex["stopped"]:
        reason = codex["stopReason"]
        if movable and not blocks:
            answer.update(action="route", provider="claude", model=fallback, effort=None, reason=reason)
            return answer, None
    else:
        try:
            answer["model"], answer["effort"], source = _admission_model(request, models, model, effort)
            return answer, source
        except ValueError as error:
            answer["reason"] = str(error)
        return answer, None

    retries = []
    if planned == "claude" or movable:
        retries.append(_retry_time(list(blocks.values())))
    if planned == "codex" or (movable and tier == "B"):
        retries.append(codex_retry)
    answer.update(action="defer", reason=reason, until=min((t for t in retries if t is not None), default=None))
    return answer, None


def _admission_decision(data):
    try:
        request = _admission_request(data)
    except (ValueError, RecursionError) as error:
        return {"contract": 1, "error": str(error)}
    answer, source = _admit(request)
    claude, codex = answer["claude"], answer["codex"]
    try:
        append_ledger({"type": "admission", "host": request["host"], "session": request["session"],
                       "planned": request["provider"], "movable": request["movable"], "background": request["background"],
                       "action": answer["action"], "provider": answer["provider"], "until": answer["until"],
                       "model": answer["model"], "model_source": source,
                       "tier": answer["tier"], "reason": answer["reason"],
                       "codex_g": codex["g"], "codex_weekly": codex["weeklyPercent"],
                       "five_hour": claude["fiveHour"].get("percentUsed"), "seven_day": claude["sevenDay"].get("percentUsed"),
                       "bucket_state": (claude["modelBucket"] or {}).get("state")})
    except (OSError, UnicodeError):
        pass  # A host can still use its answer when recording fails.
    return answer


def _decide(args):
    try:
        raw = sys.stdin.buffer.read()
    except (AttributeError, OSError, ValueError):
        print(json.dumps({"contract": 1, "error": "could not read stdin"}))
        return 2
    try:
        data = json.loads(raw.decode("utf-8-sig"), parse_constant=_reject_json_constant)
    except (ValueError, RecursionError) as error:
        answer = {"contract": 1, "error": str(error)}
    else:
        answer = _admission_decision(data)
    print(json.dumps(answer))
    return 0


# Orca ddffbfd: args.ts and orchestration-worker-specs.ts. Keep only flags
# eligible for a decision here; a forbidden or unfamiliar flag passes through.
ORCA_SWITCHES = {"full", "json", "keep-open"}
ORCA_VALUES = {
    "environment", "task", "spec", "spec-file", "task-title", "deps", "parent", "worktree",
    "name", "base-branch", "display-name", "comment", "setup", "agent", "model", "effort",
    "timeout-ms", "from", "item", "for",
}


def _orca_start(args):
    """Recognize the supported command and remember exactly which tokens set its agent."""
    path, flags, agent_indices = [], {}, set()
    i = 0
    while i < len(args):
        start = i
        token = args[i]
        i += 1
        if not token.startswith("--"):
            path.append(token)
            continue
        name, equals, value = token[2:].partition("=")
        if name in ORCA_SWITCHES and not equals:
            continue
        if name not in ORCA_VALUES:
            return None
        if not equals:
            if i == len(args) or args[i].startswith("--"):
                return None
            value = args[i]
            i += 1
        if not value:
            return None
        flags[name] = value
        if name == "agent":
            agent_indices.update(range(start, i))
    if (path != ["orchestration", "worker-start"] or flags.get("environment") != "local"
            or flags.get("agent") not in ("claude", "codex")
            or flags.get("worktree") not in (None, "current", "new-child")
            or len(flags.keys() & {"spec", "spec-file", "task"}) != 1
            or ("effort" in flags and "model" not in flags)):
        return None
    return flags, agent_indices


def _orca_lookup(executable, *args):
    result = subprocess.run([executable, *args], stdin=subprocess.DEVNULL, capture_output=True,
                            timeout=60, check=True)
    return json.loads(result.stdout.decode("utf-8"), parse_constant=_reject_json_constant)["result"]


def _orca_brief(executable, flags):
    if "spec" in flags:
        return flags["spec"], None
    if "spec-file" in flags:
        if flags["spec-file"] == "-":
            return None, None
        path = flags["spec-file"] if os.path.isabs(flags["spec-file"]) else os.path.abspath(os.path.join(os.environ.get("ORCA_CLI_CWD") or ".", flags["spec-file"]))
        # Check the opened file. A FIFO at this path must not wait for a writer.
        with open(path, "rb", opener=lambda p, f: os.open(p, f | os.O_NONBLOCK | os.O_NOCTTY)) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None, None
            raw = stream.read()
        if raw.startswith((b"\xff\xfe\0\0", b"\0\0\xfe\xff")):
            return None, None
        encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        return raw.decode(encoding), None
    caller = ["--from", flags["from"]] if "from" in flags else []
    result = _orca_lookup(executable, "orchestration", "task-list", "--environment", "local",
                          "--full", "--json", *caller)
    run = result["runId"]
    if not isinstance(run, str) or not run.strip() or not isinstance(result["tasks"], list):
        return None, None
    matches = [task for task in result["tasks"] if task["id"] == flags["task"]]
    if len(matches) != 1 or matches[0].get("spec_truncated"):
        return None, None
    return matches[0]["spec"], run


def _orca_output(stream, line=None):
    """Report whether the requested write and flush succeeded."""
    if stream is None:  # Python started with this descriptor closed.
        return line is None
    try:
        if line is not None:
            stream.write(line + "\n")
        stream.flush()
    except Exception:
        return False
    return True


def _orca_finish(status):
    flushed = [_orca_output(stream) for stream in (sys.stdout, sys.stderr)]
    if not all(flushed):
        # Python retries buffered writes at shutdown and can replace the status with 120.
        os._exit(status)
    return status


def _orca_plan(argv, movable):
    executable, *args = argv
    start = _orca_start(args)
    if start is None or (sys.platform == "linux" and os.path.exists("/proc/sys/fs/binfmt_misc/WSLInterop")) or any(os.environ.get(key, "").strip() for key in
                            ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "WSL_DISTRO_NAME", "WSL_INTEROP",
                             "CODEX_HOME", "CLAUDE_CONFIG_DIR")):
        return argv
    accounts = _orca_lookup(executable, "account", "list", "--json")
    if any(accounts[p]["accounts"] != [] for p in ("claude", "codex")):
        return argv
    flags, agent_indices = start
    brief, run = _orca_brief(executable, flags)
    if not isinstance(brief, str) or not brief.strip():
        return argv
    agent = flags["agent"]
    answer = _admission_decision({
        "contract": 1, "host": "orca", "session": os.environ.get("ORCA_TERMINAL_HANDLE") or None,
        "provider": agent, "model": flags.get("model"), "effort": flags.get("effort"),
        "movable": movable and "model" not in flags and "effort" not in flags,
        "background": True, "description": flags.get("task-title", ""), "brief": brief,
        "kind": None, "stakes": "routine", "claudeFallbackModel": None,
    })
    if "error" in answer:
        _orca_output(sys.stderr, "crossfeed: no decision ({}); starting as written".format(answer["error"]))
    elif answer["action"] == "route":
        provider = answer["provider"]
        message = "crossfeed: selected {} instead of {}: {}".format(provider, agent, answer["reason"])
        if not _orca_output(sys.stderr, message):
            return argv
        return [executable, *(arg for i, arg in enumerate(args) if i not in agent_indices), "--agent=" + provider]
    elif answer["action"] == "defer":
        until = answer["until"]
        local = None
        if until is not None:
            with contextlib.suppress(Exception):
                local = datetime.datetime.fromtimestamp(until / 1000, datetime.timezone.utc).astimezone().isoformat()
        _orca_output(sys.stdout, json.dumps({"crossfeed": "not_started", "provider": answer["provider"], "until": until,
                                             "untilLocal": local, "reason": answer["reason"], "task": flags.get("task"), "run": run}))
        retry = "retry after " + local if local else "no retry time known"
        _orca_output(sys.stderr, "crossfeed: worker deferred: {} ({})".format(answer["reason"], retry))
        return None
    return argv


def _orca(args):
    if args.orca_command[:1] != ["--"] or len(args.orca_command) < 2:
        _orca_output(sys.stderr, "crossfeed: orca requires -- <ORCA> [args ...]")
        return _orca_finish(2)
    argv = args.orca_command[1:]
    try:
        selected = _orca_plan(argv, args.movable)
    except Exception:
        selected = argv  # Fail open only before exec. Never retry a start.
    if selected is None:
        return _orca_finish(75)
    for stream in (sys.stdout, sys.stderr):
        _orca_output(stream)
    previous = signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    try:
        return os.execvp(selected[0], selected)
    except (OSError, ValueError) as error:
        status = 127 if isinstance(error, FileNotFoundError) else 126
        message = "crossfeed: could not execute Orca: {}".format(error)
    finally:
        # On exec failure Python still owns the diagnostic, even on a broken pipe.
        signal.signal(signal.SIGPIPE, previous)
    _orca_output(sys.stderr, message)
    return _orca_finish(status)


def _orca_skill(args):
    dispatcher = shlex.quote(os.path.realpath(__file__))
    print(f"""---
name: crossfeed-orca
description: Load whenever you start an Orca worker, including single starts, parallel groups, task DAGs and retries.
---

# Start Orca workers through crossfeed

Put this prefix in front of every `worker-start`. Keep grouped starts in one
shell command and prefix each start individually.

    python3 -I {dispatcher} orca [--movable] -- ORCA orchestration worker-start <the same arguments>

Use the ORCA executable and arguments from the orchestration guide. Crossfeed
passes through starts it cannot decide.

- If the user named neither an agent nor a model for this work, add `--movable`. Otherwise omit it.
  If crossfeed selects the other agent, the worker uses that
  agent's default model.
- If stderr says `crossfeed: selected <agent> instead of <agent>`, report
  the change to the user.
- A defer requires both exit 75 and a stdout line with
  `{{"crossfeed": "not_started", ...}}`. For every other outcome follow Orca's
  guide. For a defer, never run the plain command. Read every other group
  receipt and check `worker-list` for missing receipts. Tell the user which
  tasks did not start, why, and the retry time if known.
- Do not restart before `untilLocal`, and do not sleep, wait or poll inside your turn: report and end it. For a start with a task ID and a known `untilLocal`, if your host keeps timers running after your turn ends and no wake is already scheduled for that time, set one background timer to wake you at `untilLocal`. On a later wake after `untilLocal`, repeat that one prefixed command only if the task still shows in `task-list --environment local --ready` without `--run`. For a start without a task ID, or if no retry time is known, report the hold and wait for the user.
- Only if the prefix never ran (python3 was missing or Python could not open
  the dispatcher file), run the plain command. Tell the user the dispatcher
  is missing and the skill should be regenerated with `orca-skill`.""")
    return 0


def _decision_record(data):
    for field in ("eligible", "handed_off"):
        if not isinstance(data.get(field), bool):
            raise ValueError("decision field {} must be a boolean".format(field))
    if data["handed_off"] and not data["eligible"]:
        raise ValueError("a decision cannot hand off a call that is not eligible")
    record = {"type": "decision"}
    record.update((key, value) for key, value in data.items() if key not in ("type", "v", "ts"))
    return record


COUNTED_NUDGES = ("stretch", "context")


def _nudge_int(data, field, minimum):
    value = data.get(field)
    if type(value) is not int or value < minimum:
        raise ValueError("invalid nudge {}".format(field))
    return value


def _nudge_record(data):
    kind = data.get("kind")
    row = {"type": "nudge", "session": data.get("session"), "kind": kind}
    if kind in ("context", "stretch-end"):
        if "session" not in data or (data["session"] is not None and not _record_text(data["session"])):
            raise ValueError("nudge session must be a non-empty string or null")
        if kind == "stretch-end":
            return dict(row, calls=_nudge_int(data, "calls", 0), reminders=_nudge_int(data, "reminders", 1))
        tier = _nudge_int(data, "tier", 0)
        if tier != 200000:
            raise ValueError("invalid context tier")
        return dict(row, tier=tier, context=_nudge_int(data, "context", 0))
    if kind != "stretch":
        raise ValueError("unknown nudge kind")
    reasons = data.get("reasons")
    if not isinstance(reasons, list) or not all(isinstance(reason, str) for reason in reasons):
        raise ValueError("nudge reasons must be a list of strings")
    if "calls" not in data or (data["calls"] is not None and type(data["calls"]) is not int):
        raise ValueError("nudge calls must be an integer or null")
    if "context" in data:
        row["context"] = None if data["context"] is None else _nudge_int(data, "context", 0)
    if "seq" in data:
        row["seq"] = _nudge_int(data, "seq", 1)
    return dict(row, reasons=reasons, calls=data["calls"])


SPAWN_ORIGINS = ("workflow", "fork", "teammate", "resume", "agent-tool", "other")
SPAWN_OUTCOMES = ("started", "refused", "unconfirmed")
BREAKER_OUTCOMES = ("stopped", "denied", "error")


def _record_text(value, allow_empty=False):
    if not isinstance(value, str) or (not value and not allow_empty):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _valid_spawn_fields(data):
    run_id, index, model = data.get("run_id"), data.get("agent_index"), data.get("model")
    return (data.get("origin") in SPAWN_ORIGINS
            and (run_id is None or _record_text(run_id, allow_empty=True))
            and (index is None or (type(index) is int and index >= 1))
            and (model is None or _record_text(model, allow_empty=True)))


def _background_record(data):
    """Validate and project rows onto the fields written by the plugin."""
    if not isinstance(data, dict):
        return None
    kind, session = data.get("type"), data.get("session")
    if session is not None and not _record_text(session):
        return None
    row = {"type": kind, "session": session}
    if kind == "spawn":
        if data.get("outcome") not in SPAWN_OUTCOMES or not _valid_spawn_fields(data):
            return None
        return dict(row, origin=data["origin"], outcome=data["outcome"], run_id=data.get("run_id"),
                    agent_index=data.get("agent_index"), model=data.get("model"))
    if kind == "breaker":
        task_id, run_id = data.get("task_id"), data.get("run_id")
        outcome, reason = data.get("outcome"), data.get("reason")
        if (not _record_text(task_id) or outcome not in BREAKER_OUTCOMES
                or (run_id is not None and not _record_text(run_id))
                or (reason is not None and not _record_text(reason))):
            return None
        return dict(row, task_id=task_id, run_id=run_id, outcome=outcome, reason=reason)
    return None


# The hook adds this compact member to the previously untyped 16 KiB payload.
TYPED_RECORD_BYTE_LIMITS = {kind: 16384 + len('"type":"{}",'.format(kind)) for kind in ("decision", "nudge")}


# Large background rows may put the type after a long string. Walk the JSON
# delimiters without materializing strings or nested values from an oversized row.
_JSON_DELIMITER = re.compile(rb'[][{}",:]')
_STRING_DELIMITER = re.compile(rb'["\\]')


def _large_row_type(data):
    depth = pos = 0
    key = True
    type_value = False
    kind = None
    while True:
        token = _JSON_DELIMITER.search(data, pos)
        if token is None:
            return kind
        char, pos = token.group(), token.end()
        if char == b'"':
            start = pos
            while True:
                end = _STRING_DELIMITER.search(data, pos)
                if end is None:
                    return None
                pos = end.end()
                if end.group() == b'"':
                    break
                pos += 1
            if depth == 1 and (key or type_value):
                # Even entirely Unicode-escaped, these names fit in 48 bytes.
                value = None
                if pos - start <= 49:
                    try:
                        value = json.decoder.scanstring(data[start - 1:pos].decode(), 1)[0]
                    except (UnicodeError, ValueError):
                        return None
                if key:
                    type_value = value == "type"
                    if type_value:
                        kind = None
                else:
                    kind = value
        elif char in (b'{', b'['):
            depth += 1
        elif char in (b'}', b']'):
            depth -= 1
        elif depth == 1:
            key = char == b','
            if key:
                type_value = False


def _record_lines(stream):
    limit = min(TYPED_RECORD_BYTE_LIMITS.values())
    chunk_size = max(TYPED_RECORD_BYTE_LIMITS.values()) + 3
    while True:
        first = stream.readline(chunk_size)
        if not first:
            return
        size = len(first.removesuffix(b'\r\n').removesuffix(b'\n'))
        if size <= limit:
            yield first
            continue
        if first.endswith(b'\n') or len(first) < chunk_size:
            kind = _large_row_type(first)
            yield first if size <= TYPED_RECORD_BYTE_LIMITS.get(kind, size) else None
            continue
        # The hook places type first. Drain oversized typed lines in fixed-size
        # chunks. For other member orders, spool until we can inspect the type.
        typed = re.match(rb'^(?:\xef\xbb\xbf)?\s*\{\s*"type"\s*:\s*"(?:decision|nudge)"\s*[,}]', first)
        with contextlib.ExitStack() as stack:
            spool = None if typed else stack.enter_context(tempfile.TemporaryFile())
            chunk = first
            while chunk:
                if spool is not None:
                    spool.write(chunk)
                if chunk.endswith(b'\n'):
                    break
                chunk = stream.readline(chunk_size)
            if spool is not None:
                spool.flush()
                with mmap.mmap(spool.fileno(), 0, access=mmap.ACCESS_READ) as data:
                    if _large_row_type(data) in ("spawn", "breaker"):
                        yield data[:]
                        continue
            yield None


def _record(args) -> int:
    rows = []
    skipped = 0
    for number, line in enumerate(_record_lines(sys.stdin.buffer)):
        if line is None:
            skipped += 1
            continue
        encoding = "utf-8-sig" if number == 0 else "utf-8"
        try:
            data = json.loads(line.decode(encoding), parse_constant=_reject_json_constant)
            kind = data.get("type") if isinstance(data, dict) else None
            if kind in ("decision", "nudge"):
                json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
                row = _decision_record(data) if kind == "decision" else _nudge_record(data)
            else:
                row = _background_record(data)
        except (ValueError, RecursionError):
            row = None
        if row is None:
            skipped += 1
        else:
            rows.append(row)
    if rows:
        with _private_open(home() / "ledger.jsonl", "a", encoding="utf-8") as ledger:
            fcntl.flock(ledger, fcntl.LOCK_EX)
            _write_ledger_rows(ledger, rows)
    print(json.dumps({"written": len(rows), "skipped": skipped}))
    return 0


def _check(args) -> int:
    known = any(isinstance(record, dict) and record.get("type") == "job"
                and record.get("id") == args.job for record in read_ledger())
    if not known:
        raise ValueError("unknown job: {}".format(args.job))
    command = args.check_command
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        raise ValueError("check requires a command")
    try:
        code = subprocess.run(command).returncode
        if code < 0:
            code = 128 - code
    except (OSError, ValueError) as error:
        print("crossfeed: could not start check command: {}".format(error), file=sys.stderr)
        code = 127
    append_ledger({"type": "check", "id": args.job, "verdict": "pass" if code == 0 else "fail",
                   "exit": code, "cmd": Path(command[0]).name})
    return code


USE_VERDICTS = ("yes", "partly", "no")


def _used(args) -> int:
    job = _last_job(read_ledger(), args.job)
    if job is None:
        raise ValueError("unknown job: {}".format(args.job))
    status = job.get("status")
    if status != "done":
        raise ValueError("job {} did not finish (status {})".format(args.job, status))
    append_ledger({"type": "use", "id": args.job, "verdict": args.verdict})
    return 0


def _parse_timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=datetime.timezone.utc)


def _result_verdict(path):
    try:
        # Strict UTF-8: json.loads on bytes would accept encoded surrogates.
        value = json.loads(path.read_bytes().decode("utf-8-sig"), parse_constant=_reject_json_constant)
    except (OSError, ValueError, RecursionError):
        return None
    verdict = value.get("verdict") if isinstance(value, dict) else None
    if not isinstance(verdict, str):
        return None
    try:
        verdict.encode("utf-8")  # an escaped lone surrogate cannot be printed
    except UnicodeEncodeError:
        return None
    return verdict


def _receipt(args) -> int:
    _validate_artifact(args.artifact)
    path_mtimes_ns = []
    for path in args.path:
        if not path:
            raise ValueError("--path must not be empty")
        try:
            mtime_ns = Path(path).stat().st_mtime_ns
        except (OSError, ValueError) as error:
            raise ValueError("could not stat path {}: {}".format(path, error)) from error
        path_mtimes_ns.append((path, mtime_ns))
    records = read_ledger()
    matches = [job for job in _artifact_jobs(records, args.artifact)
               if args.kind == "any" or job["kind"] == args.kind]
    if not matches:
        print("crossfeed: no {} job for artifact {}".format(args.kind, args.artifact), file=sys.stderr)
        return 1
    job = matches[-1]
    stale_paths = []
    if path_mtimes_ns:
        started = _parse_timestamp(job.get("started"))
        if started is None:
            raise ValueError("job {} has no valid started time".format(job["id"]))
        elapsed = started - datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
        started_ns = (elapsed.days * 86400 + elapsed.seconds) * 1_000_000_000 + elapsed.microseconds * 1000
        stale_paths = [path for path, mtime_ns in path_mtimes_ns if mtime_ns > started_ns]
    directory = home().absolute() / "jobs" / job["id"]
    brief_path, result_path = directory / "brief.md", directory / "result.md"
    uses = _latest_uses(records)
    receipt = {
        "id": job["id"], "artifact": args.artifact, "kind": job["kind"], "round": job.get("round"),
        "started": job.get("started"), "ts": job.get("ts"), "model": job.get("model"),
        "verdict": _result_verdict(result_path), "used": uses.get(job["id"]),
        "done_rounds": sum(match["kind"] == job["kind"] for match in matches),
        "brief_path": str(brief_path), "result_path": str(result_path),
        "paths": args.path, "stale": bool(stale_paths), "stale_paths": stale_paths,
    }
    if args.json:
        print(json.dumps(receipt))
    else:
        for field in ("id", "artifact", "kind", "round", "started", "ts", "model", "verdict", "used",
                      "done_rounds", "brief_path", "result_path"):
            value = receipt[field]
            print("{}: {}".format(field, value if value is not None else "none"))
        stale = set(stale_paths)
        for path in args.path:
            print("stale: {} modified after job start".format(path) if path in stale else "fresh: {}".format(path))
    return 3 if stale_paths else 0


def _lockout(args) -> int:
    if args.last:
        reset_at = next((record["reset_at"] for record in reversed(read_ledger())
                         if isinstance(record, dict) and record.get("type") == "lockout"
                         and "bucket" not in record
                         and _parse_timestamp(record.get("reset_at")) is not None), None)
        print(json.dumps({"reset_at": reset_at}))
        return 0
    if args.reset_at != "unknown" and _parse_timestamp(args.reset_at) is None:
        raise ValueError("--reset-at must be an ISO-8601 timestamp or unknown")
    # The read and append share one lock, so concurrent sessions cannot duplicate a lockout.
    with _private_open(home() / "ledger.jsonl", "a", encoding="utf-8") as ledger:
        fcntl.flock(ledger, fcntl.LOCK_EX)
        if args.reset_at != "unknown" and any(
            isinstance(record, dict) and record.get("type") == "lockout"
            and "bucket" not in record
            and record.get("reset_at") == args.reset_at for record in read_ledger()
        ):
            return 0
        record = {"type": "lockout", "reset_at": args.reset_at, "session": args.session}
        _write_ledger(ledger, record)
    return 0


def _first_checks(records):
    checks = {}
    for record in records:
        if (isinstance(record, dict) and record.get("type") == "check"
                and isinstance(record.get("id"), str) and record.get("verdict") in ("pass", "fail")
                and record.get("exit") not in (126, 127)):
            checks.setdefault(record["id"], record["verdict"])
    return checks


def _latest_uses(records):
    uses = {}
    for record in records:
        if (isinstance(record, dict) and record.get("type") == "use"
                and isinstance(record.get("id"), str) and record.get("verdict") in USE_VERDICTS):
            uses[record["id"]] = record["verdict"]
    return uses


def _fold_decision(counts, record):
    """Count a valid decision and return whether it was a hand-off."""
    eligible, handed_off = record.get("eligible"), record.get("handed_off")
    if not (isinstance(eligible, bool) and isinstance(handed_off, bool)) or (handed_off and not eligible):
        return False
    counts["total"] += 1
    if not eligible:
        counts["ineligible"] += 1
    elif handed_off:
        counts["handed_off"] += 1
    else:
        counts["stayed"] += 1
    return handed_off


def _count_runs(handoffs, starts):
    """Count the hand-offs matched when each start takes the newest one still open.

    Older hand-offs, including any before the window, never displace a newer one, and any
    order matches equally many, so a single forward pass gives the count.
    """
    handoffs = sorted(handoffs)
    matched = 0
    for start in sorted(starts):
        if matched == len(handoffs):
            break
        if handoffs[matched] <= start:
            matched += 1
    return matched


JOB_KINDS = ("task", "subagent", "research", "review")


def _job_kind(record):
    kind = record.get("kind")
    return kind if isinstance(kind, str) and kind else "unknown"


def _fold_job(summary, record, checks, walls):
    summary["jobs"] += 1
    model = record.get("model")
    if not isinstance(model, str) or not model:
        model = "Codex default"
    by_model = summary["by_model"]
    by_model[model] = by_model.get(model, 0) + 1
    summary["by_status"][record["status"]] += 1
    verdict = checks.get(record["id"])
    kind = _job_kind(record)
    counts = summary["by_kind"].setdefault(kind, {"jobs": 0, "checked": 0, "passed": 0})
    counts["jobs"] += 1
    if record["status"] != "done":
        counts = summary["unfinished_checks"]
    elif _job_writes(record):
        writes = summary["writes"].setdefault(kind, {"done": 0, "checked": 0})
        writes["done"] += 1
        writes["checked"] += int(verdict is not None)
    counts["checked"] += int(verdict is not None)
    counts["passed"] += int(verdict == "pass")
    wall = record.get("wall_s")
    if _finite_number(wall) and wall >= 0:
        walls.append(wall)


def _legacy_background_evidence(record):
    """A valid historical row establishes coverage, even before the report cutoff."""
    session = record.get("session")
    if session is not None and not _record_text(session):
        return False
    if record["type"] == "wake":
        return record.get("trigger") in ("pace", "breaker") and record.get("outcome") in ("prompt", "notice")
    if record["type"] == "spawn" and record.get("outcome") in ("stage-codex", "stage-fallback", "stage-failed"):
        edits = record.get("codex_edited", 0)
        return _valid_spawn_fields(record) and type(edits) is int and edits >= 0
    return False


def _weekly_limits(records, since):
    samples = {}
    for row in records:
        if not isinstance(row, dict) or row.get("type") not in ("job", "stop"):
            continue
        readings = row.get("readings")
        if not isinstance(readings, list):
            continue
        for reading in readings:
            if not isinstance(reading, dict):
                continue
            limit = reading.get("limit")
            if (not _record_text(limit) or not limit.strip() or len(limit.splitlines()) != 1
                    or not _record_text(reading.get("source"))
                    or not _finite_number(reading.get("used_percent")) or reading["used_percent"] < 0
                    or not _finite_number(reading.get("read_at")) or not _finite_number(reading.get("resets_at"))):
                continue
            # A value read after its own reset says nothing about the window that ended.
            if reading["read_at"] > reading["resets_at"]:
                continue
            try:
                datetime.datetime.fromtimestamp(reading["read_at"], datetime.timezone.utc)
                datetime.datetime.fromtimestamp(reading["resets_at"], datetime.timezone.utc)
            except (ValueError, OverflowError, OSError):
                continue
            samples.setdefault(limit, []).append({k: reading[k] for k in ("used_percent", "resets_at", "read_at")})

    result = {"Codex": [], "Claude 7-day": []}
    for limit, readings in samples.items():
        windows = []
        for reading in sorted(readings, key=lambda r: r["read_at"]):
            if windows and abs(reading["resets_at"] - windows[-1]["resets_at"]) <= 3600:
                windows[-1] = reading
            else:
                windows.append(reading)
        recent = [window for window in windows if window["read_at"] >= since]
        if recent:
            result[limit] = recent
    return result


def fold(records: list, since: datetime.datetime) -> dict:
    """Summarize activity since the cutoff using first checks and latest use verdicts."""
    if since.tzinfo is None:
        since = since.replace(tzinfo=datetime.timezone.utc)
    summary = {
        "lockouts": 0, "locked_s": 0, "unknown_resets": 0, "jobs": 0,
        "by_status": {"done": 0, "failed": 0, "limit": 0, "timeout": 0, "interrupted": 0},
        "by_kind": {kind: {"jobs": 0, "checked": 0, "passed": 0} for kind in JOB_KINDS},
        "tokens": 0, "median_wall_s": None,
        "weekly_limits": _weekly_limits(records, since.timestamp()),
        "writes": {kind: {"done": 0, "checked": 0} for kind in JOB_KINDS},
        "unfinished_checks": {"checked": 0, "passed": 0},
        "by_model": {}, "stops": dict.fromkeys(JOB_KINDS, 0), "stretch_followed": 0, "nudges": dict.fromkeys(COUNTED_NUDGES, 0),
        "spawns": None, "breaker": None, "admissions": {},
        "decisions": {"total": 0, "ineligible": 0, "handed_off": 0, "run": 0, "stayed": 0},
        "used": {kind: dict.fromkeys((*USE_VERDICTS, "unrated"), 0) for kind in JOB_KINDS},
    }
    checks = _first_checks(records)
    uses = _latest_uses(records)
    thread_totals = {}
    handoffs = {}
    subagent_starts = {}
    auto_since = {}
    walls = []
    reminders = []
    starts = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        kind = record.get("type")
        if kind == "job":
            # Earlier rows establish the running total even before the report window.
            tokens = _token_growth(record, thread_totals)
        if kind == "job" and record.get("resume_of") is None and record.get("model_source") == "auto":
            model = record.get("model")
            started = _parse_timestamp(record.get("started"))
            if isinstance(model, str) and started is not None:
                date = started.astimezone(datetime.timezone.utc).date().isoformat()
                auto_since[model] = min(date, auto_since.get(model, date))
        timestamp = _parse_timestamp(record.get("ts"))
        if timestamp is None:
            continue
        if kind in ("spawn", "breaker", "wake"):
            row = _background_record(record)
            if row is None and not _legacy_background_evidence(record):
                continue
            if summary["spawns"] is None:
                summary["spawns"] = {}
                summary["breaker"] = dict.fromkeys(BREAKER_OUTCOMES, 0)
            if row is not None and timestamp >= since:
                if kind == "spawn":
                    counts = summary["spawns"].setdefault(row["origin"], dict.fromkeys(SPAWN_OUTCOMES, 0))
                    counts[row["outcome"]] += 1
                else:
                    summary["breaker"][row["outcome"]] += 1
            continue
        if timestamp < since:
            continue
        if kind == "lockout" and "bucket" not in record:
            summary["lockouts"] += 1
            reset = _parse_timestamp(record.get("reset_at"))
            if reset is None:
                summary["unknown_resets"] += 1
            else:
                summary["locked_s"] += max(0, int((reset - timestamp).total_seconds()))
        elif kind == "decision":
            if _fold_decision(summary["decisions"], record) and _record_text(record.get("session")):
                handoffs.setdefault(record["session"], []).append(timestamp)
        elif kind == "admission" and isinstance(record.get("host"), str) and record.get("action") in ("run", "route", "defer"):
            counts = summary["admissions"].setdefault(record["host"], {})
            action = record["action"]
            counts[action] = counts.get(action, 0) + 1
        elif record.get("type") == "stop":
            job_kind = _job_kind(record)
            summary["stops"][job_kind] = summary["stops"].get(job_kind, 0) + 1
        elif record.get("type") == "nudge" and record.get("kind") in COUNTED_NUDGES:
            summary["nudges"][record["kind"]] += 1
            if record["kind"] == "stretch" and _record_text(record.get("session")):
                reminders.append((record["session"], timestamp))
        elif (kind == "job" and isinstance(record.get("id"), str)
              and record.get("status") in ("done", "failed", "limit", "timeout", "interrupted")):
            _fold_job(summary, record, checks, walls)
            summary["tokens"] += tokens
            if record.get("resume_of") is None and _record_text(record.get("session")):
                started = _parse_timestamp(record.get("started"))
                if started is not None:
                    starts.setdefault(record["session"], []).append(started)
                    if record.get("kind") == "subagent":
                        subagent_starts.setdefault(record["session"], []).append(started)
            if record["status"] == "done" and not _job_writes(record):
                ratings = summary["used"].setdefault(_job_kind(record), dict.fromkeys((*USE_VERDICTS, "unrated"), 0))
                ratings[uses.get(record["id"], "unrated")] += 1
    summary["model_auto_since"] = {m: auto_since[m] for m in summary["by_model"] if m in auto_since}
    for session, times in handoffs.items():
        summary["decisions"]["run"] += _count_runs(times, subagent_starts.get(session, ()))
    for times in starts.values():
        times.sort()
    for session, reminder in reminders:
        times = starts.get(session, ())
        index = bisect_left(times, reminder)
        if index < len(times) and (times[index] - reminder).total_seconds() <= 600:
            summary["stretch_followed"] += 1
    if walls:
        summary["median_wall_s"] = float(statistics.median(walls))
    return summary


def _weekly_text(limits, now):
    for limit, windows in limits.items():
        entries = []
        for window in windows:
            reset, read = window["resets_at"], window["read_at"]
            due = datetime.datetime.fromtimestamp(reset, datetime.timezone.utc).strftime("%m-%d %H:%M UTC")
            used = str(window["used_percent"]).removesuffix(".0")
            if reset <= now:
                timing = "last read {:.1f} h before the reset due {}".format((reset - read) / 3600, due)
            else:
                age = max(0, now - read)
                elapsed = "{} min".format(int(age // 60)) if age < 3600 else "{:.1f} h".format(age / 3600)
                timing = "read {} ago, reset due {}".format(elapsed, due)
            entries.append("{}% used, {}".format(used, timing))
        label = "Codex weekly" if limit == "Codex" else limit
        yield "{}: {}".format(label, "; ".join(entries) or "no reading")


def _report_text(summary, days):
    hours, minutes = divmod(summary["locked_s"] // 60, 60)
    median = summary["median_wall_s"]
    if median is None:
        median_text = "n/a"
    else:
        wall_minutes, seconds = divmod(int(median), 60)
        median_text = "{}m{:02d}s".format(wall_minutes, seconds)
    statuses = summary["by_status"]
    dates = summary["model_auto_since"]
    models = ", ".join("{} {}".format(model, count) + (" (auto since {})".format(dates[model]) if model in dates else "")
                       for model, count in sorted(summary["by_model"].items()))
    checks = ", ".join("{} {}/{}".format(kind, counts["passed"], counts["checked"])
                       for kind, counts in summary["by_kind"].items())
    writes = ", ".join("{} {}/{}".format(kind, counts["checked"], counts["done"])
                       for kind, counts in summary["writes"].items())
    ratings = "; ".join("{} (yes {yes}, partly {partly}, no {no}, not rated {unrated})".format(kind, **counts)
                        for kind, counts in summary["used"].items())
    stops = ", ".join("{} {}".format(kind, count) for kind, count in summary["stops"].items())
    spawns, breaker = summary["spawns"], summary["breaker"]
    if spawns is None:
        background = ["agent starts: unavailable", "breaker stops: unavailable"]
    else:
        origins = ["{} ({})".format(origin, ", ".join(
            "{} {}".format(outcome, counts[outcome]) for outcome in SPAWN_OUTCOMES))
                   for origin, counts in sorted(spawns.items())]
        background = [
            "agent starts: " + (", ".join(origins) or "none"),
            "breaker stops: {stopped} stopped, {denied} denied, {error} errors".format(**breaker),
        ]
    if summary["admissions"]:
        hosts = []
        for host, counts in sorted(summary["admissions"].items()):
            actions = ", ".join("{} {}".format(action, counts[action]) for action in sorted(counts))
            hosts.append("{} ({})".format(json.dumps(host), actions))
        background.append("admissions: " + ", ".join(hosts))
    return "\n".join([
        "crossfeed report, last {} days".format(days),
        *_weekly_text(summary["weekly_limits"], time.time()),
        "lockouts: {}; locked: {}h{:02d}m; unknown resets: {}".format(
            summary["lockouts"], hours, minutes, summary["unknown_resets"]),
        "subagent calls: {total}; not eligible: {ineligible}; handed to Codex: {handed_off} (run: {run}); "
        "stayed on Claude: {stayed}".format(**summary["decisions"]),
        *background,
        "jobs: {} (done {}, failed {}, limit {}, timeout {}, interrupted {}); codex tokens: {}; median: {}".format(
            summary["jobs"], statuses["done"], statuses["failed"], statuses["limit"], statuses["timeout"],
            statuses["interrupted"], summary["tokens"], median_text),
        "jobs by model: " + (models or "none"),
        "launches stopped at the Codex stop: " + stops,
        "nudges: stretch {stretch}, context {context}".format(**summary["nudges"]),
        "stretch reminders followed by a fresh Codex job from the same session within 10 minutes: {} of {}".format(
            summary["stretch_followed"], summary["nudges"]["stretch"]),
        "completed write jobs with a check: " + writes,
        "first-delivery checks: {}; checks after unfinished jobs: {passed}/{checked}".format(
            checks, **summary["unfinished_checks"]),
        "read job results used: " + ratings,
    ])


def _report(args) -> int:
    if args.days <= 0:
        raise ValueError("--days must be a positive integer")
    try:
        since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=args.days)
    except OverflowError as error:
        raise ValueError("--days is too large") from error
    summary = fold(read_ledger(), since)
    print(json.dumps(summary) if args.json else _report_text(summary, args.days))
    return 0


def main(argv) -> int:
    parser = argparse.ArgumentParser(prog="crossfeed")
    parser.add_argument("--version", action="version", version="crossfeed " + VERSION)
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("decide").set_defaults(handler=_decide)
    orca = subcommands.add_parser("orca", allow_abbrev=False, add_help=False)
    orca.add_argument("--movable", action="store_true")
    orca.add_argument("orca_command", nargs=argparse.REMAINDER)
    orca.set_defaults(handler=_orca)
    subcommands.add_parser("orca-skill").set_defaults(handler=_orca_skill)
    usage = subcommands.add_parser("claude-usage")
    usage.add_argument("--fresh", action="store_true")
    usage.add_argument("--timeout", type=float, default=20.0, metavar="SECONDS")
    usage.set_defaults(handler=_claude_usage)
    stash = subcommands.add_parser("stash")
    stash.set_defaults(handler=_stash)
    record = subcommands.add_parser("record")
    record.set_defaults(handler=_record)
    check = subcommands.add_parser("check")
    check.add_argument("job")
    check.add_argument("check_command", nargs=argparse.REMAINDER)
    check.set_defaults(handler=_check)
    used = subcommands.add_parser("used")
    used.add_argument("job")
    used.add_argument("verdict", choices=USE_VERDICTS)
    used.set_defaults(handler=_used)
    receipt = subcommands.add_parser("receipt")
    receipt.add_argument("artifact", metavar="ID")
    receipt.add_argument("--kind", default="review")
    receipt.add_argument("--path", action="append", default=[])
    receipt.add_argument("--json", action="store_true")
    receipt.set_defaults(handler=_receipt)
    lockout = subcommands.add_parser("lockout")
    lockout_action = lockout.add_mutually_exclusive_group(required=True)
    lockout_action.add_argument("--reset-at")
    lockout_action.add_argument("--last", action="store_true")
    lockout.add_argument("--session")
    lockout.set_defaults(handler=_lockout)
    report = subcommands.add_parser("report")
    report.add_argument("--days", type=int, default=7)
    report.add_argument("--json", action="store_true")
    report.set_defaults(handler=_report)
    run = subcommands.add_parser("run")
    run.add_argument("--kind", default="task")
    run.add_argument("--dir", default=os.getcwd())
    run.add_argument("--write", action="store_true")
    run.add_argument("--worktree", action="store_true")
    run.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "max"))
    run.add_argument("--stakes", choices=("routine", "important"))
    run.add_argument("--owner-ok")
    run.add_argument("--model", default=None)
    run.add_argument("--codex-stop", type=float, default=CODEX_STOP_PERCENT, metavar="PERCENT")
    run.add_argument("--cause")
    run.add_argument("--timeout", type=float, default=30)
    run.add_argument("--resume")
    run.add_argument("--session", default=os.environ.get("CLAUDE_CODE_SESSION_ID"))
    run.add_argument("--brief-file")
    run.add_argument("--artifact", metavar="ID")
    run.add_argument("--role-file", metavar="PATH")
    run.add_argument("--output-schema", metavar="PATH")
    run.add_argument("--json", action="store_true")
    quota = subcommands.add_parser("quota")
    quota.add_argument("--timeout", type=float, default=10.0, metavar="SECONDS")
    args = parser.parse_args(argv)
    if args.command == "run":
        return _run(args)
    if args.command == "quota":
        quota = read_quota(timeout_s=args.timeout)
        quota["codex_api_key_set"] = _codex_api_key_set()
        print(json.dumps(quota, ensure_ascii=False))
        return 0
    try:
        return args.handler(args)
    except ValueError as error:
        print("crossfeed: {}".format(error), file=sys.stderr)
        return 2
    except OSError as error:
        print("crossfeed: {}".format(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
