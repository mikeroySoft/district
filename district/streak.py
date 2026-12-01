"""Retained service pass completions, independent of Factory's Python imports."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from district import host

# systemd's UNIT_STARTED (oneshot completion) and UNIT_FAILED message IDs.
UNIT_STARTED = "39f53479d3a045ac8e11786248231fbf"
UNIT_FAILED = "be02cf6855d2428ba40df7e9d022f03d"
STAMP = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})")
END = re.compile(r"===\s*end\s+rc=(-?\d+)\b")

# A real error worth surfacing over benign "0 failed"/"triage OK" pass summaries.
HARD_ERROR = re.compile(
    r"\w*(?:error|exception)\b|traceback|\bfatal\b|\bpanic\b|\bfailed:|\bdenied\b|\brefused\b", re.I)
BENIGN = re.compile(r"\b(?:0|no)\s+(?:failed|failures?|errors?)\b|\btriage ok\b", re.I)
# Factory logs `command failed (exit N); stderr tail:` and puts the stderr on the NEXT line. When that
# line says a branch has no pull request, it is a standing lookup, not a failure (recurs on rc=0 passes).
COMMAND_FAILED = re.compile(r"\bcommand failed \(exit \d+\); stderr tail:?\s*$", re.IGNORECASE)
NO_PULL_REQUEST = re.compile(r"no pull requests found for branch", re.IGNORECASE)
# Lines that end a pass or wrap it (systemd, launchd shim); never the cause.
PASS_BOUNDARY = re.compile(
    r"Main process exited|Failed with result|Failed to start|\bConsumed\b.*\bCPU time|^pass-rc=", re.IGNORECASE)
# A Python exception summary: unindented `[pkg.]SomeError: ...` or `SomeError(...)`.
EXCEPTION_LINE = re.compile(r"[A-Za-z_][\w.]*(?:Error|Exception)\b[:(]")
# `CalledProcessError(1, [argv], '', 'stderr text')` as printed by the dispatcher for a failed command.
STDERR_REPR = re.compile(r"CalledProcessError\(.*, '((?:[^'\\]|\\.)+)'\)\s*$")

# Read paths and native status on the owning host, never on the controller.
# ponytail: inspect the last 4 MiB per log; rotated/older history is not evidence.
LAUNCHD_LOGS = """\
import json, os, pathlib, plistlib, re, subprocess, sys
expected = json.loads(sys.argv[1])
home = pathlib.Path.home()
domain = 'gui/' + str(os.getuid())
def command(*args):
    try:
        p = subprocess.run(['launchctl', *args], capture_output=True, text=True)
        return p.returncode, p.stdout, p.stderr
    except OSError as exc:
        return 127, '', str(exc)
jobs = {}
errors = []
disabled_rc, disabled, error = command('print-disabled', domain)
if disabled_rc:
    errors.append(error or disabled or 'launchctl print-disabled unavailable')
for plist in (home / 'Library/LaunchAgents').glob('*.plist'):
    try:
        doc = plistlib.loads(plist.read_bytes())
        label = doc.get('Label', plist.stem)
        if 'factory' in label or 'factory' in str(doc.get('ProgramArguments', [])):
            jobs[label] = (doc, plist.stat().st_mtime)
    except (OSError, ValueError) as exc:
        errors.append(str(plist) + ': ' + str(exc))
rc, listing, error = command('list')
if rc:
    errors.append(error or listing or 'launchctl list unavailable')
else:
    for line in listing.splitlines():
        fields = line.split()
        if len(fields) == 3 and 'factory' in fields[-1]:
            jobs.setdefault(fields[-1], ({}, None))
for label in expected:
    if not any(label == actual or actual.endswith('.' + label) for actual in jobs):
        jobs[label] = ({}, None)
result = []
for label, (doc, installed) in jobs.items():
    root = doc.get('WorkingDirectory') or next(
        (root for stem, root in expected.items() if label == stem or label.endswith('.' + stem)), '')
    paths = [doc[key] for key in ('StandardOutPath', 'StandardErrorPath') if isinstance(doc.get(key), str)]
    error_path = doc.get('StandardErrorPath')
    if not paths:
        logdir = pathlib.Path(root).expanduser() / '.factory/logs'
        stem = next((stem for stem in expected if label == stem or label.endswith('.' + stem)), label)
        paths = [str(logdir / (stem + '.stdout.log')), str(logdir / (stem + '.stderr.log')),
                 str(home / 'Library/Logs' / (stem + '.log'))]
        error_path = paths[1]
    logs, mtimes, gaps = {}, {}, []
    for name in dict.fromkeys(paths):
        try:
            with pathlib.Path(name).expanduser().open('rb') as stream:
                size = stream.seek(0, 2)
                stream.seek(max(0, size - 4 * 1024 * 1024))
                if size > 4 * 1024 * 1024:
                    stream.readline()
                logs[name] = stream.read().decode(errors='replace')
                mtimes[name] = os.fstat(stream.fileno()).st_mtime
        except FileNotFoundError:
            continue
        except OSError as exc:
            gaps.append(str(exc))
    rc, status, error = command('print', domain + '/' + label)
    if rc:
        gaps.append(error or status or 'launchctl print unavailable: ' + label)
    override = re.search(r'^\\s*["\\x27]?' + re.escape(label) + r'["\\x27]?\\s*=>\\s*(true|false|enabled|disabled)\\b', disabled, re.M)
    held = override[1] in ('true', 'disabled') if override else doc.get('Disabled', False)
    result.append({'label': label, 'root': root, 'logs': logs, 'mtimes': mtimes,
                   'stderr': logs.get(error_path, ''), 'status': status, 'installed_at': installed,
                   'enabled': not disabled_rc and not held and any(
                       key in doc for key in ('StartInterval', 'StartCalendarInterval', 'KeepAlive')),
                   'errors': gaps})
print(json.dumps({'jobs': result, 'errors': errors}))
"""


@dataclass(frozen=True)
class PassResult:
    failed: bool
    at: str | None
    error: str | None = None


def _stamp(line: str) -> str | None:
    match = STAMP.search(line)
    if match:
        try:
            return datetime.fromisoformat(match[0].replace("Z", "+00:00")).isoformat()
        except ValueError:
            pass
    # systemctl --timestamp=unix avoids parsing the host's locale or timezone.
    if epoch := re.fullmatch(r"@(\d+(?:\.\d+)?)", line.strip()):
        return datetime.fromtimestamp(float(epoch[1]), timezone.utc).isoformat()
    # Ultron's shell uses plain `date`. Do not guess globally ambiguous abbreviations.
    plain = re.search(
        r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+\w{3}\s+\d+\s+\d{2}:\d{2}:\d{2}\s+"
        r"(?:PST|PDT|UTC|GMT|[+-]\d{4})\s+\d{4}", line)
    if plain:
        try:
            parsed = parsedate_to_datetime(plain[0])
            return parsed.isoformat() if parsed.tzinfo else None
        except (ValueError, TypeError):
            pass
    return None


def _stderr_detail(rows: list[str], index: int) -> str | None:
    """The inner stderr of the command that failed, if the pass printed it before row `index`."""
    for at in range(index - 1, -1, -1):
        row = rows[at].strip()
        if match := STDERR_REPR.search(row):
            return match[1].replace("\\n", " ").strip()
        if at and COMMAND_FAILED.search(rows[at - 1].strip()) and not NO_PULL_REQUEST.search(row):
            return row
    return None


def first_error(lines: list[str]) -> str | None:
    """Pick the line that explains a failed pass (district#200).

    1. A `command failed ... stderr tail:` whose next line says there is no pull request for the branch is
       a standing lookup and is skipped, as are benign summaries and systemd/launchd boundary lines.
    2. Prefer the last exception in the pass. A CalledProcessError also carries the inner stderr (for
       example GraphQL `already exceeded`) printed just before its traceback.
    3. Otherwise use the last error-looking line, then the last neutral line, before the pass ended.
    """
    rows = [line.rstrip() for line in lines if line.strip()]
    skip = set()
    for index, row in enumerate(rows):
        text = row.strip()
        if COMMAND_FAILED.search(text) and index + 1 < len(rows) and NO_PULL_REQUEST.search(rows[index + 1]):
            skip.update((index, index + 1))
        elif NO_PULL_REQUEST.search(text) or BENIGN.search(text) or PASS_BOUNDARY.search(text):
            skip.add(index)
    best, best_rank = None, -1
    for index, row in enumerate(rows):
        if index in skip or row[0].isspace():  # indented rows are traceback frames
            continue
        text = row.strip()
        if EXCEPTION_LINE.match(text):
            rank = 3
            start = next((i for i in range(index, -1, -1) if rows[i].startswith("Traceback")), index)
            detail = _stderr_detail(rows, start) if "CalledProcessError" in text else None
            text = f"{text} (stderr: {detail})" if detail else text
        elif COMMAND_FAILED.search(text):
            rank = 2
            following = rows[index + 1].strip() if index + 1 < len(rows) and index + 1 not in skip else ""
            text = f"{text} {following}".strip()
        elif HARD_ERROR.search(text) and not text.startswith("Traceback"):
            rank = 2
        else:
            rank = 1
        if rank >= best_rank:
            best, best_rank = text, rank
    return best


def journal_passes(text: str, unit: str) -> tuple[list[PassResult], str | None]:
    passes = []
    lines: list[str] = []
    for line in text.splitlines():
        item = json.loads(line)
        if not isinstance(item, dict):
            raise ValueError("journal record must be an object")
        message = item.get("MESSAGE")
        if item.get("UNIT", item.get("USER_UNIT")) == unit and item.get("MESSAGE_ID") in (UNIT_STARTED, UNIT_FAILED):
            timestamp = datetime.fromtimestamp(int(item["__REALTIME_TIMESTAMP"]) / 1_000_000, timezone.utc).isoformat()
            failed = (item["MESSAGE_ID"] == UNIT_FAILED or item.get("RESULT", "success") != "success"
                      or str(item.get("ExecMainStatus", item.get("EXIT_STATUS", "0"))) != "0")
            passes.append(PassResult(failed, timestamp, first_error(lines)))
            lines = []
        elif isinstance(message, str) and message.strip() and item.get("MESSAGE_ID") is None:
            lines.extend(message.rstrip().splitlines())  # keep indentation: it marks traceback frames
    return passes, first_error(lines)


def launchd_passes(text: str) -> list[PassResult]:
    passes = []
    started = None
    lines: list[str] = []
    for line in text.splitlines():
        match = END.search(line)
        if match:
            passes.append(PassResult(int(match[1]) != 0, started or _stamp(line), first_error(lines)))
            started, lines = None, []
        elif "===" in line:
            started, lines = _stamp(line), []
        elif line.strip():
            lines.append(line)
    return passes


def threshold(data: dict, name: str) -> int:
    defaults = data.get("defaults", {}) if name == "local" else host.remote_config(data, name).get("defaults", {})
    value = defaults.get("failed_pass_streak", host.DEFAULTS["failed_pass_streak"])
    if type(value) is not int or value < 1:
        raise host.DistrictError("[defaults].failed_pass_streak must be a positive integer")
    return value


def describe(alert: dict) -> str:
    prefix = f"{alert['host']} {alert['repo'] or 'unregistered'} {alert['label']}: "
    if alert["rule"] == "stalled":
        detail = f"0 runs in last 2 h (0 failures); last run {alert['last_run_at'] or 'never recorded'}"
    elif alert["rule"] == "failure_rate":
        detail = f"{alert['count']}/{alert['total']} runs failed in last 6 h"
        if alert["undated_count"]:
            detail += f" (includes {alert['undated_count']} undated retained runs; window uncertain)"
    else:
        detail = f"last {alert['count']} factory passes failed; first failure {alert['first_failed_at'] or 'undated'}"
    error = alert["first_error"] or alert["last_error"]
    return prefix + detail + (f"; {error}" if error else "")


def _output(runner, argv: list[str], timeout: float) -> str:
    proc = runner(argv, timeout=timeout, quiet=True)
    if proc.returncode:
        raise OSError(proc.stderr.strip() or proc.stdout.strip() or "pass history unavailable")
    return proc.stdout


def _latest_pass_at(items: list[PassResult]) -> float:
    if not items:
        return float("-inf")
    # An undated completion cannot safely lose to an older, dated failure log.
    return datetime.fromisoformat(items[-1].at).timestamp() if items[-1].at else float("inf")


def _launchd_history(payload: dict) -> list[PassResult]:
    logs, stderr = payload["logs"], payload["stderr"]
    if not isinstance(logs, dict) or not all(isinstance(value, str) for value in logs.values()):
        raise ValueError("launchd logs must be an object of strings")
    if not isinstance(stderr, str):
        raise ValueError("launchd stderr must be a string")
    # stdout/stderr may be the same file; never count a pass twice.
    passes = max((launchd_passes(value) for value in logs.values()), key=_latest_pass_at, default=[])
    if passes and stderr.strip() and not END.search(stderr):
        # Separate stderr is later evidence than the pass log: rank it after the error already found.
        prior = [passes[-1].error] if passes[-1].error else []
        passes[-1] = replace(passes[-1], error=first_error([*prior, *stderr.splitlines()]))
    return passes


def _properties(runner, label: str, properties: str, timeout: float, gaps: list[dict]) -> dict[str, str]:
    try:
        text = _output(runner, ["systemctl", "--user", "show", label,
                               f"--property={properties}", "--timestamp=unix"], timeout)
        return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    except (OSError, subprocess.TimeoutExpired) as exc:
        gaps.append({"code": "native_status_unavailable", "error": str(exc)})
        return {}


def _systemd_job(runner, label: str, root: str, timeout: float) -> dict:
    gaps = []
    service = _properties(runner, f"{label}.service",
                          "ExecMainStatus,Result,ExecMainStartTimestamp,ExecMainExitTimestamp,ActiveState",
                          timeout, gaps)
    timer = _properties(runner, f"{label}.timer",
                        "UnitFileState,LastTriggerUSec,ActiveEnterTimestamp", timeout, gaps)
    try:
        text = _output(runner, ["journalctl", "--user", "-u", f"{label}.service", "--output=json",
                               "--no-pager", "-n", "10000"], timeout)
        passes, pending_error = journal_passes(text, f"{label}.service")
    except OSError as exc:
        code = "journalctl_unavailable" if isinstance(exc, FileNotFoundError) or "not found" in str(exc) else "pass_history_unavailable"
        gaps.append({"code": code, "error": str(exc)})
        passes, pending_error = [], None
    running = service.get("ActiveState") in ("active", "activating", "reloading")
    started = _stamp(service.get("ExecMainStartTimestamp", ""))
    completed = _stamp(service.get("ExecMainExitTimestamp", ""))
    status = service.get("ExecMainStatus")
    result = service.get("Result", "success")
    if status is not None and not running and (
            (completed and (not passes or not passes[-1].at or
                           datetime.fromisoformat(completed) > datetime.fromisoformat(passes[-1].at)))
            or (not passes and (status != "0" or result != "success"))):
        passes.append(PassResult(status != "0" or result != "success", completed,
                                 pending_error or f"ExecMainStatus={status} Result={result}"))
    times = [stamp for stamp in (started, _stamp(timer.get("LastTriggerUSec", "")),
                                 passes[-1].at if passes else None) if stamp]
    return {"label": label, "root": root, "passes": passes, "errors": gaps,
            "enabled": timer.get("UnitFileState") in ("enabled", "enabled-runtime"),
            "running": running, "last_run_at": max(times, key=lambda s: datetime.fromisoformat(s)) if times else None,
            "installed_at": _stamp(timer.get("ActiveEnterTimestamp", ""))}


def _jobs(runner, platform: str, expected: dict[str, str], timeout: float) -> tuple[list[dict], list[dict]]:
    if platform == "macos":
        payload = json.loads(_output(runner, ["python3", "-c", LAUNCHD_LOGS, json.dumps(expected)], timeout))
        jobs = payload["jobs"]
        for job in jobs:
            job["passes"] = _launchd_history(job)
            status = job["status"]
            runs = re.search(r"^\s*runs\s*=\s*(\d+)", status, re.M)
            exit_code = re.search(r"^\s*last exit code\s*=\s*(-?\d+)", status, re.M)
            job["runs"] = int(runs[1]) if runs else None
            job["running"] = bool(re.search(r"^\s*state\s*=\s*running\s*$", status, re.M))
            passes = job["passes"]
            # A counter is not exit history. Only one latest exit is known; never invent N runs.
            if exit_code and not job["running"] and job["runs"] != 0:
                failed = int(exit_code[1]) != 0
                if not passes or passes[-1].failed != failed:
                    passes.append(PassResult(failed, None, first_error(job["stderr"].splitlines())
                                             or f"launchctl last exit code={exit_code[1]}"))
            last = passes[-1].at if passes else None
            if not last and passes and job["mtimes"]:
                last = datetime.fromtimestamp(max(job["mtimes"].values()), timezone.utc).isoformat()
            job["last_run_at"] = last
            installed = job["installed_at"]
            job["installed_at"] = datetime.fromtimestamp(installed, timezone.utc).isoformat() if installed else None
            job["errors"] = [{"code": "pass_history_unavailable", "error": error} for error in job["errors"]]
        return jobs, [{"code": "pass_history_unavailable", "error": error} for error in payload["errors"]]
    labels = set(expected)
    for command in ("list-units", "list-unit-files"):
        # A discovery failure (e.g. no D-Bus session) must not suppress journal reads for known labels.
        try:
            text = _output(runner, ["systemctl", "--user", command, "factory-*.service",
                                    "--no-legend", "--no-pager"], timeout)
        except OSError:
            continue
        labels.update(line.split()[0].removesuffix(".service") for line in text.splitlines()
                      if line.split() and line.split()[0].endswith(".service"))
    jobs = []
    for label in sorted(labels):
        if label not in expected and label.endswith(("-dashboard", "-triage-probe", "-eval")):
            continue
        try:
            jobs.append(_systemd_job(runner, label, expected.get(label, ""), timeout))
        except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
            jobs.append({"label": label, "root": expected.get(label, ""), "passes": [],
                         "errors": [{"code": "pass_history_unavailable", "error": str(exc)}]})
    return jobs, []


def _alerts(job: dict, count: int, name: str, slug: str | None, at: datetime) -> list[dict]:
    passes = job["passes"]
    base = {"host": name, "repo": slug, "label": job["label"], "last_run_at": job.get("last_run_at")}

    def alert(rule, items, total, hours):
        failed = [item for item in items if item.failed]
        return {**base, "rule": rule, "count": len(failed), "total": total, "window_hours": hours,
                "first_failed_at": failed[0].at if failed else None,
                "last_failed_at": failed[-1].at if failed else None,
                "first_error": next((p.error for p in failed if p.error), None),
                "last_error": next((p.error for p in reversed(failed) if p.error), None)}

    alerts = []
    recent = passes[-count:]
    if len(recent) == count and all(item.failed for item in recent):
        alerts.append(alert("failure_streak", recent, count, None))
    start = at - timedelta(hours=6)
    last = job.get("last_run_at") or (passes[-1].at if passes else None)
    # ponytail: unknown-age retained runs count conservatively; rotation bounds the uncertain window.
    undated_in_window = not last or datetime.fromisoformat(last) >= start
    window = [p for p in passes if (p.at is None and undated_in_window) or
              (p.at is not None and start <= datetime.fromisoformat(p.at) <= at)]
    if window and sum(p.failed for p in window) > len(window) / 2:
        rate = alert("failure_rate", window, len(window), 6)
        rate["undated_count"] = sum(p.at is None for p in window)
        alerts.append(rate)
    baseline = last or job.get("installed_at")
    if (job.get("enabled") and not job.get("running") and baseline
            and at - datetime.fromisoformat(baseline) >= timedelta(hours=2)):
        alerts.append(alert("stalled", [], 0, 2))
    return alerts


def collect(data: dict, *, skip: set[str] | None = None, timeout: float = 10) -> tuple[list[dict], list[dict]]:
    """Read each registered host once, including hosts without assigned repositories."""
    tables = host.repos(data)
    assignments = {name: {} for name in host.hosts(data)}
    for slug, table in tables.items():
        for name in host.repo_hosts(table, slug):
            assignments.setdefault(name, {})[host.unit_name(slug)] = slug
    counts = {name: threshold(data, name) for name in assignments}

    def collect_host(pair):
        name, slugs = pair
        alerts, gaps = [], []
        def gap(code, error, slug=None, label=None, unreachable=False):
            gaps.append({"host": name, "repo": slug, "label": label, "code": code,
                         "error": error, "unreachable": unreachable})
        if not slugs:
            gap("host_without_repos", f"{name}: configured host has no assigned repositories")
        if name in (skip or ()):
            return alerts, gaps
        target = host.hosts(data).get(name, {})
        runner = host.run if name == "local" else host.remote_runner(name, target)
        platform = ("macos" if sys.platform == "darwin" else "linux") if name == "local" else target["platform"]
        expected = {label: tables[slug]["path"] for label, slug in slugs.items()}
        try:
            jobs, errors = _jobs(runner, platform, expected, timeout)
            for error in errors:
                gap(error["code"], error["error"])
            for job in jobs:
                label = job["label"]
                # Exclude known auxiliary services, not hand-made dispatcher labels.
                if label not in expected and label.endswith(("-dashboard", "-triage-probe", "-eval")):
                    continue
                matches = [slug for stem, slug in slugs.items() if label == stem or label.endswith("." + stem)]
                if not matches:
                    matches = [slug for slug in slugs.values() if job["root"] == tables[slug]["path"]]
                slug = matches[0] if len(matches) == 1 else None
                if slug is None:
                    gap("unrecognized_factory_job", f"{name} {label}: factory job is not assigned to a registered repository", label=label)
                for error in job["errors"]:
                    gap(error["code"], error["error"], slug, label)
                undated = sum(p.at is None for p in job["passes"])
                if undated:
                    gap("undated_history", f"{name} {label}: {undated} undated runs retained; six-hour timing uncertain",
                        slug, label)
                alerts.extend(_alerts(job, counts[name], name, slug, datetime.now(timezone.utc)))
        except (OSError, subprocess.TimeoutExpired, host.RemoteHostError, ValueError, TypeError, KeyError, OverflowError) as exc:
            gap("pass_history_unavailable", str(exc), unreachable=isinstance(exc, host.RemoteHostError))
        return alerts, gaps

    alerts, gaps = [], []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for found, errors in pool.map(collect_host, assignments.items()):
            alerts.extend(found)
            gaps.extend(errors)
    return alerts, gaps
