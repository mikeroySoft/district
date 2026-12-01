"""`district status`: one bounded runtime/full observation round for the fleet.

Exit 1 for operational attention, 2 for unknown observation without attention,
0 for normal operation (including an empty fleet). JSON retains project context.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from district import apply, doctor, health, host, metrics, streak
from district.host import run

COLUMNS = ("repo", "host", "operating", "execution", "observation", "assessment", "version", "next", "last", "pass", "esc", "gate1", "bounce", "fails", "upstream", "evidence")


def snapshot(slug: str, table: dict, timeout: float | None = None, *, run_cmd=None) -> dict:
    """Read the existing full snapshot; observation errors never imply stopped machinery."""
    run_cmd = run if run_cmd is None else run_cmd
    try:
        proc = run_cmd(["factory", "dashboard", "--json"], cwd=Path(table["path"]),
                       timeout=timeout, quiet=True)
    except host.RemoteHostError as exc:
        return {"slug": slug, "error": str(exc), "host_error": str(exc)}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"slug": slug, "error": (
            f"factory dashboard timed out after {timeout:g}s"
            if isinstance(exc, subprocess.TimeoutExpired) and timeout is not None else str(exc))}
    error = None
    if proc.returncode != 0:
        error = f"factory dashboard exited {proc.returncode}: {(proc.stderr.strip() or '?').splitlines()[-1]}"
    try:
        snap = json.loads(proc.stdout)
        if not isinstance(snap, dict):
            raise ValueError("snapshot must be an object")
    except ValueError:
        return {"slug": slug, "error": error or "malformed snapshot"}
    errors = snap.get("errors") or []
    if errors:
        detail = "; ".join(str(e) for e in errors)
        error = f"{error}; {detail}" if error else detail
    return {"slug": slug, "snap": snap, "error": error}


def rel(ts: str | None, at: datetime | None = None) -> str:
    if not ts:
        return "-"
    try:
        parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return "?"
        delta = parsed - (at or datetime.now(timezone.utc))
    except (ValueError, TypeError, AttributeError):
        return "?"
    s = int(abs(delta.total_seconds()))
    span = f"{s // 86400}d" if s >= 86400 else f"{s // 3600}h" if s >= 3600 else f"{s // 60}m" if s >= 60 else f"{s}s"
    return f"in {span}" if delta.total_seconds() > 0 else f"{span} ago"


def pct(x: float | None) -> str:
    return "-" if not isinstance(x, (int, float)) or isinstance(x, bool) else f"{round(100 * x)}%"


def entry(result: dict, table: dict) -> dict:
    """Shared classified record for CLI, Atlas and D02's normalized source transport."""
    snap = result.get("snap")
    sources = result.get("sources")
    if sources is None:
        sources = health.snapshot_sources(snap, result.get("error"))
    return {
        "host": host.primary_host(table),
        "host_state": result.get("host_state", "reachable"),
        "host_last_seen": result.get("host_last_seen"),
        "host_error": result.get("host_error"),
        "table": table, "snap": snap, "error": result.get("error"),
        "metrics": metrics.read(result["slug"]),
        **health.classify(result["slug"], sources, table),
    }

RUNTIME_INTERVAL = 5.0
FULL_INTERVAL = 60.0  # floor for the GitHub-bound full snapshot TTL
DASHBOARD_SNAPSHOT_TTL = 300.0  # dashboard default: ~16 gh calls/min across 5 roots (#210)
COLLECTION_TIMEOUT = 4.0
FULL_TIMEOUT = 30.0  # `factory dashboard --json` is GitHub-bound: ~2s typical, spikes past 4s
COLLECTION_CONCURRENCY = 8
EVENT_LIMIT = 512


def snapshot_ttl(data: dict) -> float:
    """`[defaults] dashboard_snapshot_ttl` seconds (default DASHBOARD_SNAPSHOT_TTL, floor FULL_INTERVAL)."""
    value = data.get("defaults", {}).get("dashboard_snapshot_ttl", DASHBOARD_SNAPSHOT_TTL)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise host.DistrictError("[defaults].dashboard_snapshot_ttl must be a number of seconds")
    return max(FULL_INTERVAL, float(value))


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _host_state_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "district" / "host-last-seen.json"


def _load_host_last_seen() -> dict[str, str]:
    try:
        value = json.loads(_host_state_path().read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {name: seen for name, seen in value.items()
            if isinstance(name, str) and isinstance(seen, str)}


def _save_host_last_seen(value: dict[str, str]) -> bool:
    path = _host_state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        value = {**_load_host_last_seen(), **value}
        temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        temporary.write_text(json.dumps(value, sort_keys=True) + "\n")
        os.replace(temporary, path)
    except OSError:
        return False
    return True


class UnsupportedRuntime(ValueError):
    """The installed producer explicitly lacks the supported runtime contract."""

def _runtime_error(data: dict) -> str | None:
    errors = data.get("errors")
    if not isinstance(errors, list):
        return "runtime errors malformed"
    details = []
    # Window bounds and interleaved legacy audit rows (position -1 in the producer) are
    # history disclosures; they never make a retained record uncertain.
    disclosures = ("byte_limit", "event_limit", "unsupported_record")
    record_scopes = {
        scope for scope in ("executions", "resources")
        if isinstance(data.get(scope), list) and data[scope]
        and all(isinstance(record, dict) and record.get("observation") in ("fresh", "partial", "unavailable")
                for record in data[scope])
    }
    # In a record scope the producer stamps the affected record's observation, except
    # `configuration` diagnostics (lock_limit, invalid_scope, ...) which describe a
    # configured resource that never became a record.
    record_gaps = {error["code"] for error in errors if isinstance(error, dict)
                   and isinstance(error.get("scope"), str) and error["scope"] in record_scopes
                   and isinstance(error.get("code"), str) and error.get("source") != "configuration"}
    history = data.get("history")
    for error in errors:
        if isinstance(error, dict) and all(isinstance(error.get(key), str) for key in ("source", "scope", "code")):
            if error["scope"] == "history" and error["code"] in disclosures:
                continue  # Retained-window limits remain explicit in activity.history.
            if error["scope"] in record_scopes and error["code"] in record_gaps:
                continue  # Each affected record carries its own quality; diagnostics remain in activity.errors.
            details.append(f"{error['source']}/{error['scope']}:{error['code']}")
        else:
            details.append("malformed structured error")
    if not isinstance(history, dict):
        details.append("runtime history malformed")
    else:
        gaps = history.get("gaps")
        if isinstance(gaps, list):
            details.extend(f"history:{gap}" for gap in gaps
                           if isinstance(gap, str) and gap not in disclosures and gap not in record_gaps)
        elif gaps is not None:
            details.append("runtime history gaps malformed")
        bounded_window = (history.get("status") == "available" and isinstance(gaps, list)
                          and bool(gaps) and all(isinstance(gap, str) and
                              (gap in disclosures or gap in record_gaps) for gap in gaps))
        if history.get("truncated") is True and not bounded_window:
            details.append("history:truncated")
        if history.get("complete") is not True and not bounded_window:
            details.append("history:incomplete")
    # F03's per-observation quality is authoritative even without an error row
    # (for example, a held lock whose owner cannot be confirmed).
    for scope, records in (
        ("dispatcher", [data.get("dispatcher")]),
        *((scope, data.get(scope, [])) for scope in ("executions", "resources") if scope not in record_scopes),
    ):
        for record in records:
            quality = record.get("observation") if isinstance(record, dict) else None
            if quality != "fresh":
                quality = quality if quality in ("partial", "unavailable") else "unknown"
                details.append(f"{scope}:observation_{quality}")
    if not isinstance(data.get("events"), list):
        details.append("runtime events malformed")
    return "; ".join(dict.fromkeys(details)) or None


def runtime_source(data: dict, slug: str, cadence: float = RUNTIME_INTERVAL) -> tuple[dict, dict]:
    """Adapt the pinned Factory schema-1 wire contract to D01 observations."""
    if type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise UnsupportedRuntime(f"unsupported schema {data.get('schema_version')!r}")
    required = ("generated_at", "repo", "dispatcher", "executions", "resources", "events", "history", "errors")
    if any(key not in data for key in required) or data["repo"] != slug:
        raise ValueError("malformed schema 1 runtime observation")
    dispatcher = data["dispatcher"]
    executions = data["executions"]
    resources = data["resources"]
    if not isinstance(dispatcher, dict) or not isinstance(executions, list) or not isinstance(resources, list):
        raise ValueError("malformed schema 1 runtime observation")

    normalized_executions = []
    for item in executions:
        if not isinstance(item, dict) or not isinstance(item.get("execution_id"), str):
            continue
        state = item.get("state")
        wait = item.get("wait")
        if state == "active":
            state = "blocked" if isinstance(wait, dict) and wait.get("mode") == "blocking" else (
                "known wait" if isinstance(wait, dict) else "stage-active")
        elif state not in ("completed", "failed", "interrupted", "unknown"):
            state = "unknown"
        outcome = item.get("outcome")
        kind = ("mechanism" if outcome == "mechanism_failure" else
                "product" if outcome in ("product_feedback", "project_escalation") or state in ("blocked", "known wait") else
                "unknown" if state == "failed" else None)
        normalized_executions.append({
            "id": item["execution_id"], "state": state, "stage": item.get("stage"),
            "observed_at": item.get("observed_at"), "entered_at": item.get("entered_at"),
            "reason": item.get("reason") or (wait.get("reason") if isinstance(wait, dict) else None),
            "outcome_kind": kind,
            "reference": item.get("latest_event_id"),
            "error": None if item.get("observation") == "fresh" else "execution observation incomplete",
        })

    normalized_resources = []
    for item in resources:
        descriptor = item.get("resource") if isinstance(item, dict) else None
        if not isinstance(descriptor, dict) or not isinstance(descriptor.get("id"), str):
            continue
        owner = item.get("owner")
        confirmed = item.get("ownership") == "confirmed" and isinstance(owner, dict)
        normalized_resources.append({
            "id": descriptor["id"],
            "held": True if item.get("state") == "held" else False if item.get("state") == "free" else None,
            "owner": {"factory": slug, "execution_id": owner.get("execution_id")} if confirmed else None,
            "observed_at": item.get("observed_at"),
            "error": None if item.get("observation") == "fresh" else "resource observation incomplete",
        })
    history = data["history"]
    normalized = {
        "dispatcher": {
            "service_active": dispatcher.get("service_active"),
            "timer_active": dispatcher.get("timer_active"),
            "next_dispatch_at": dispatcher.get("next_at"),
            "expected_enabled": True,
        },
        "executions": normalized_executions,
        "resources": normalized_resources,
    }
    if isinstance(history, dict):
        normalized["history"] = {
            "start": history.get("start_at"), "end": history.get("end_at"),
            "complete": history.get("complete"), "truncated": history.get("truncated"),
        }
    source = {
        "id": "factory.runtime", "observed_at": data.get("generated_at"),
        "cadence_seconds": cadence, "data": normalized, "error": _runtime_error(data),
    }
    seen = set()
    events = []
    for event in data["events"] if isinstance(data["events"], list) else []:
        identity = event.get("event_id") if isinstance(event, dict) else None
        if isinstance(identity, str) and identity not in seen:
            seen.add(identity)
            events.append(event)
    transition = dispatcher.get("latest_transition")
    capacity = dispatcher.get("capacity")
    activity = {
        "events": events[-EVENT_LIMIT:],
        "history": history if isinstance(history, dict) else {},
        "errors": [error for error in data["errors"] if isinstance(error, dict)][:32]
                  if isinstance(data["errors"], list) else [],
        # Already-supported F03 dispatcher facts the Overview shows verbatim; not a second classification.
        "dispatcher": {
            **{key: dispatcher.get(key) for key in ("service_active", "timer_active", "next_at", "observed_at", "observation")},
            "capacity": {key: capacity.get(key) for key in ("configured", "active", "complete")}
                        if isinstance(capacity, dict) else None,
            "latest_transition": {key: transition.get(key) for key in ("event_id", "at", "execution_id", "kind")}
                                 if isinstance(transition, dict) else None,
        },
    }
    return source, activity


class FleetCollector:
    """One server-owned bounded cache; HTTP reads never collect."""

    def __init__(self, data: dict, *, runtime_interval: float = RUNTIME_INTERVAL,
                 full_interval: float = FULL_INTERVAL, timeout: float = COLLECTION_TIMEOUT,
                 full_timeout: float = FULL_TIMEOUT, concurrency: int = COLLECTION_CONCURRENCY):
        self.data = data
        self.repos = host.repos(data)
        for slug in self.repos:
            host.factory_host(data, slug)
        self.runtime_interval = runtime_interval
        self.full_interval = full_interval
        self.timeout = timeout
        self.full_timeout = full_timeout
        self.concurrency = max(1, min(concurrency, COLLECTION_CONCURRENCY))
        self.revision = 0
        self._records = {slug: self._new_record() for slug in self.repos}
        names = {host.primary_host(table) for table in self.repos.values()}
        saved = _load_host_last_seen()
        self._last_seen = {name: saved[name] for name in names if name != "local" and name in saved}
        self._host_saved_at: dict[str, float] = {}
        self._hosts = {name: self._new_host(self._last_seen.get(name)) for name in names}
        self._runners: dict[str, object] = {}
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._pool: ThreadPoolExecutor | None = None
        self._running: dict[str, Future] = {}
        self._full_inflight: dict[str, threading.Event] = {}


    @staticmethod
    def _new_record() -> dict:
        return {"runtime": None, "activity": {"events": [], "history": {}},
                "snap": None, "runtime_error": None, "full_error": None,
                # First collection is due immediately, even just after host boot.
                "runtime_at": float("-inf"), "full_at": float("-inf"),
                "runtime_collected_at": None, "full_collected_at": None}

    @staticmethod
    def _new_host(last_seen: str | None = None) -> dict:
        return {"host_state": "pending", "host_last_seen": last_seen, "host_error": None}

    def _runner(self, name: str):
        if name == "local":
            return run
        with self._lock:
            runner = self._runners.get(name)
            if runner is None:
                runner = host.remote_runner(name, host.hosts(self.data)[name])
                self._runners[name] = runner
            return runner

    def _host_success(self, name: str) -> None:
        seen = _utcnow()
        now = time.monotonic()
        with self._lock:
            state = self._hosts.setdefault(name, self._new_host())
            state.update(host_state="reachable", host_last_seen=seen, host_error=None)
            if name != "local" and now - self._host_saved_at.get(name, float("-inf")) >= self.full_interval:
                self._last_seen[name] = seen
                if _save_host_last_seen(self._last_seen):
                    self._host_saved_at[name] = now

    def mark_unreachable(self, name: str, error: str) -> None:
        attempted_at = _utcnow()
        now = time.monotonic()
        with self._lock:
            state = self._hosts.setdefault(name, self._new_host())
            state.update(host_state="unreachable", host_error=error)
            for slug, table in self.repos.items():
                if host.primary_host(table) != name:
                    continue
                record = self._records[slug]
                source = record["runtime"] or {
                    "id": "factory.runtime", "observed_at": None,
                    "cadence_seconds": self.runtime_interval, "data": None,
                }
                record.update(
                    runtime={**source, "error": error}, runtime_error=error, full_error=error,
                    runtime_at=now, full_at=now,
                    runtime_collected_at=attempted_at, full_collected_at=attempted_at,
                )
            self.revision += 1

    def refresh_registry(self) -> None:
        data = host.load()
        repos = host.repos(data)
        for slug in repos:
            host.factory_host(data, slug)
        with self._lock:
            if repos == self.repos:
                return
            self._records = {
                slug: self._records[slug]
                if (slug in self.repos and table["path"] == self.repos[slug]["path"]
                    and host.primary_host(table) == host.primary_host(self.repos[slug]))
                else self._new_record()
                for slug, table in repos.items()
            }
            names = {host.primary_host(table) for table in repos.values()}
            saved = _load_host_last_seen()
            self._last_seen.update({name: saved[name] for name in names if name in saved})
            self._hosts = {name: self._hosts.get(name, self._new_host(self._last_seen.get(name)))
                           for name in names}
            self._runners = {}
            self.data = data
            self.repos = repos
            self.revision += 1
    def start(self) -> None:
        if self._thread:
            return
        self._pool = ThreadPoolExecutor(max_workers=self.concurrency, thread_name_prefix="district-collector")
        self._thread = threading.Thread(target=self._loop, name="district-collector", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        registry_at = time.monotonic()
        while not self._stop.is_set():
            now = time.monotonic()
            if now - registry_at >= self.runtime_interval:
                try:
                    self.refresh_registry()
                except (OSError, host.DistrictError):
                    # Keep the last valid registry through a failed local read.
                    pass
                registry_at = now
            with self._lock:
                running = set(self._running)
                due = [
                    (slug, "runtime" if now - record["runtime_at"] >= self.runtime_interval else "full")
                    for slug, record in self._records.items()
                    if slug not in running and (
                        now - record["runtime_at"] >= self.runtime_interval or
                        now - record["full_at"] >= self.full_interval)
                ]
                for slug, kind in due:
                    future = self._pool.submit(
                        self.collect_runtime if kind == "runtime" else self.collect_full, slug)
                    self._running[slug] = future
                    future.add_done_callback(lambda _future, slug=slug: self._finished(slug))
            self._stop.wait(0.05)

    def _finished(self, slug: str) -> None:
        with self._lock:
            self._running.pop(slug, None)

    def _runtime_failure(self, slug: str, record: dict, error: str, unsupported: bool = False) -> None:
        with self._lock:
            if self._records.get(slug) is not record:
                return
            source = record["runtime"]
            if source is None or unsupported:
                source = {"id": "factory.runtime", "observed_at": None,
                          "cadence_seconds": self.runtime_interval, "data": None}
            if unsupported:
                record["activity"] = {"events": [], "history": {}}
            record.update(runtime={**source, "error": error}, runtime_error=error,
                          runtime_at=time.monotonic(), runtime_collected_at=_utcnow())
            self.revision += 1

    def collect_runtime(self, slug: str) -> None:
        with self._lock:
            record = self._records.get(slug)
            if record is None:
                return
            table = self.repos[slug]
            name = host.primary_host(table)
        try:
            proc = self._runner(name)(["factory", "dashboard", "--runtime-json"],
                                      cwd=Path(table["path"]), timeout=self.timeout, quiet=True)
            self._host_success(name)
            if proc.returncode:
                if proc.returncode == 2 and "unrecognized arguments: --runtime-json" in proc.stderr:
                    raise UnsupportedRuntime("unsupported runtime command")
                raise ValueError(f"runtime command exited {proc.returncode}")
            data = json.loads(proc.stdout)
            if not isinstance(data, dict):
                raise ValueError("malformed runtime observation")
            self.accept_runtime(slug, data, record=record)
        except host.RemoteHostError as exc:
            self.mark_unreachable(name, str(exc))
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            error = (f"runtime timeout after {self.timeout:g}s"
                     if isinstance(exc, subprocess.TimeoutExpired) else str(exc))
            self._runtime_failure(slug, record, error, isinstance(exc, UnsupportedRuntime))

    def accept_runtime(self, slug: str, data: dict, *, record: dict | None = None) -> None:
        with self._lock:
            if record is None:
                record = self._records.get(slug)
            if record is None or self._records.get(slug) is not record:
                return
        try:
            source, activity = runtime_source(data, slug, self.runtime_interval)
        except ValueError as exc:
            self._runtime_failure(slug, record, str(exc), isinstance(exc, UnsupportedRuntime))
            return
        with self._lock:
            if self._records.get(slug) is not record:
                return
            record.update(runtime=source, activity=activity, runtime_error=source["error"],
                          runtime_at=time.monotonic(), runtime_collected_at=_utcnow())
            self.revision += 1

    def collect_full(self, slug: str) -> None:
        """At most one GitHub-bound `factory dashboard --json` per root per full_interval.

        A fresher cached snapshot is kept; concurrent callers wait on the one in-flight call.
        """
        with self._lock:
            record = self._records.get(slug)
            if record is None:
                return
            inflight = self._full_inflight.get(slug)
            if inflight is None:
                if time.monotonic() - record["full_at"] < self.full_interval:
                    return
                inflight = self._full_inflight[slug] = threading.Event()
                owner = True
            else:
                owner = False
            table = self.repos[slug]
            name = host.primary_host(table)
        if not owner:
            inflight.wait(self.full_timeout + 1)
            return
        try:
            self._collect_full(slug, record, table, name)
        finally:
            with self._lock:
                if self._full_inflight.get(slug) is inflight:
                    del self._full_inflight[slug]
            inflight.set()

    def _collect_full(self, slug: str, record: dict, table: dict, name: str) -> None:
        result = (
            snapshot(slug, table, timeout=self.full_timeout)
            if name == "local"
            else snapshot(slug, table, timeout=self.full_timeout, run_cmd=self._runner(name))
        )
        if result.get("host_error"):
            self.mark_unreachable(name, result["host_error"])
            return
        self._host_success(name)
        with self._lock:
            if self._records.get(slug) is not record:
                return
            if result.get("snap") is not None:
                record["snap"] = result["snap"]
            record.update(full_error=result.get("error"), full_at=time.monotonic(),
                          full_collected_at=_utcnow())
            self.revision += 1

    def fleet(self) -> dict[str, dict]:
        return self.read()[1]

    def read(self) -> tuple[int, dict[str, dict]]:
        with self._lock:
            revision = self.revision
            repos = dict(self.repos)
            host_states = {name: dict(state) for name, state in self._hosts.items()}
            records = {
                slug: {**record, "runtime": dict(record["runtime"]) if record["runtime"] else None,
                       "activity": {"events": list(record["activity"]["events"]),
                                    "errors": list(record["activity"].get("errors", [])),
                                    "history": dict(record["activity"]["history"]),
                                    "dispatcher": record["activity"].get("dispatcher")}}
                for slug, record in self._records.items()
            }
        result = {}
        now = datetime.now(timezone.utc)
        for slug, record in records.items():
            sources = [record["runtime"]] if record["runtime"] else [{
                "id": "factory.runtime", "observed_at": None, "cadence_seconds": self.runtime_interval,
                "data": None, "error": "runtime observation pending",
            }]
            if record["snap"] is not None or record["full_error"]:
                full_sources = health.snapshot_sources(record["snap"], record["full_error"])
                for source in full_sources:
                    source["cadence_seconds"] = self.full_interval
                sources.extend(full_sources)
            name = host.primary_host(repos[slug])
            item = entry({"slug": slug, "snap": record["snap"], "error": record["full_error"],
                          "sources": sources, **host_states.get(name, self._new_host())},
                         repos[slug])
            item["activity"] = record["activity"]
            item["collection"] = {
                "runtime_collected_at": record["runtime_collected_at"],
                "runtime_age_seconds": (
                    (now - datetime.fromisoformat(record["runtime_collected_at"].replace("Z", "+00:00"))).total_seconds()
                    if record["runtime_collected_at"] else None),
                "full_collected_at": record["full_collected_at"],
                "full_age_seconds": (
                    (now - datetime.fromisoformat(record["full_collected_at"].replace("Z", "+00:00"))).total_seconds()
                    if record["full_collected_at"] else None),
            }
            result[slug] = item
        return revision, result

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(max(self.timeout, self.full_timeout) + 1)
        if self._pool:
            self._pool.shutdown(wait=True, cancel_futures=True)
        self._thread = None
        self._pool = None


def fleet(data: dict) -> dict[str, dict]:
    """Collect one bounded runtime/full round, gathering target hosts in parallel."""
    collector = FleetCollector(data)
    if not collector.repos:
        return {}

    def collect(slug: str) -> None:
        collector.collect_runtime(slug)
        collector.collect_full(slug)

    def probe_host(group: tuple[str, list[str]]) -> list[str]:
        name, slugs = group
        if name == "local":
            return slugs
        try:
            collector._runner(name)(["true"], timeout=collector.timeout, quiet=True)
            collector._host_success(name)
        except (host.RemoteHostError, subprocess.TimeoutExpired) as exc:
            collector.mark_unreachable(name, str(exc))
            return []
        return slugs

    groups: dict[str, list[str]] = {}
    for slug, table in collector.repos.items():
        groups.setdefault(host.primary_host(table), []).append(slug)
    with ThreadPoolExecutor(max_workers=collector.concurrency) as pool:
        slugs = [slug for group in pool.map(probe_host, groups.items()) for slug in group]
        for _ in pool.map(collect, slugs):
            pass
    return collector.fleet()


def add_job_health(data: dict, entries: dict[str, dict], timeout: float) -> None:
    """Attach native evidence, including host-only findings, to CLI records."""
    skip = {item["host"] for item in entries.values() if item["host_state"] == "unreachable"}
    alerts, gaps = streak.collect(data, skip=skip, timeout=timeout)
    for item in entries.values():
        item.update(failure_streaks=[], pass_history_errors=[])

    def destinations(record):
        if record["repo"]:
            return [record["repo"]] if record["repo"] in entries else []
        if record["label"] is None and record.get("code") != "host_without_repos":
            assigned = [slug for slug, table in host.repos(data).items()
                        if record["host"] in host.repo_hosts(table, slug) and slug in entries]
            if assigned:
                return assigned
        key = f"host:{record['host']}"
        if key not in entries:
            entries[key] = entry({"slug": key, "snap": None}, {"host": record["host"]})
            entries[key].update(failure_streaks=[], pass_history_errors=[])
        return [key]

    sources_by_slug: dict[str, list[dict]] = {}
    def finding(slug, condition, record, detail, impact):
        sources = sources_by_slug.setdefault(slug, [])
        source = {
            "id": f"district.pass-history/{record['host']}/{record['label'] or 'registry'}/{record.get('rule', condition)}",
            "observed_at": _utcnow(), "cadence_seconds": FULL_INTERVAL, "error": None,
            "data": {"checks": [{
                "condition": condition, "resource": f"{record['host']}/{record['label'] or 'registry'}",
                "status": "failed", "detail": detail, "impact": impact, "reference": "native service job history",
            }]},
        }
        sources.append(source)

    for alert in alerts:
        for slug in destinations(alert):
            entries[slug]["failure_streaks"].append(alert)
            stalled = alert["rule"] == "stalled"
            finding(slug, "scheduling.unexpected_stop" if stalled else "runtime.dispatcher_failed",
                    alert, streak.describe(alert),
                    "Enabled factory job has not run in two hours." if stalled else "Recorded factory job runs failed.")
    for gap in gaps:
        for slug in destinations(gap):
            item = entries[slug]
            item["pass_history_errors"].append(gap)
            if gap["code"] in ("host_without_repos", "unrecognized_factory_job", "journalctl_unavailable"):
                finding(slug, gap["code"], gap, f"{gap['code']}: {gap['error']}",
                        "Fleet job coverage is incomplete or does not match the host registry.")
            elif gap["unreachable"] and item["assessment"] != "attention":
                item["assessment"] = "unknown"
    for slug, sources in sources_by_slug.items():
        item = entries[slug]
        classified = health.classify(slug, sources, {})
        item["findings"].extend(classified["findings"])
        item["sources"].extend(classified["sources"])
        item["assessment"] = "attention"


def row(slug: str, e: dict) -> dict:
    snap = e["snap"] or {}
    d, up, sm, config = [snap.get(k) if isinstance(snap.get(k), dict) else {} for k in ("dispatcher", "upstream", "metrics", "config")]
    timer = d.get("timer") if isinstance(d.get("timer"), dict) else {}
    runs = d.get("runs") if isinstance(d.get("runs"), list) else []
    finished = [r for r in runs if isinstance(r, dict) and r.get("result") != "running"]
    tickets = snap.get("tickets") if isinstance(snap.get("tickets"), list) else None
    if config.get("upstream"):
        blocker = up.get("blocker") if isinstance(up.get("blocker"), dict) else {}
        upstream = f"behind {up.get('behind', '?')}" + (f", parked #{blocker['number']}" if "number" in blocker else "")
    else:
        upstream = "-"
    state = e.get("host_state", "reachable")
    name = e.get("host", "local")
    last_seen = rel(e.get("host_last_seen")) if e.get("host_last_seen") else "never"
    host_label = name if state == "reachable" else (
        f"{name} ({state}; last seen {last_seen})")
    return {
        "repo": slug, "host": host_label,
        "operating": e["operating_state"], "execution": e["execution_state"],
        "observation": e["observation"], "assessment": e["assessment"],
        "version": str(snap.get("version", "?")),
        "next": rel(timer.get("next")), "last": rel(timer.get("last")),
        "pass": str(finished[-1].get("result", "?")) if finished else "-",
        "esc": str(sum(t.get("stage") == "escalated" for t in tickets if isinstance(t, dict))) if tickets is not None and not e["error"] else "?",
        "gate1": pct(sm.get("first_pass")), "bounce": pct(sm.get("bounce_rate")),
        "fails": str(d.get("consecutive_failures", "?")), "upstream": upstream,
        "evidence": "; ".join([*(streak.describe(alert) for alert in e.get("failure_streaks", [])),
                               *(f["condition_code"] for f in e["findings"]),
                               *(gap["error"] for gap in e.get("pass_history_errors", []))])
                    or e.get("host_error") or e["error"] or "-",
    }


def table(rows: list[dict]) -> str:
    widths = {c: max(len(c), *(len(r.get(c, "")) for r in rows)) for c in COLUMNS}
    fmt = lambda r: "  ".join(r.get(c, "").ljust(widths[c]) for c in COLUMNS).rstrip()  # noqa: E731
    return "\n".join([fmt({c: c for c in COLUMNS}), *(fmt(r) for r in rows)])


def _engine_status(data: dict, name: str, run_cmd, latest: dict | None, release_error: str | None) -> dict:
    engine = host.engine(data, name) or {}
    recorded = apply.installed_engine_commit(data, name)
    recorded_ref = engine.get("ref")
    if not isinstance(recorded_ref, str) or not recorded_ref:
        recorded_ref = None
    errors = [release_error] if release_error else []
    try:
        tool, _ = host.factory_tool_paths(run_cmd, timeout=COLLECTION_TIMEOUT)
        receipt = apply._receipt_sha(tool, run_cmd, timeout=COLLECTION_TIMEOUT)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.TimeoutExpired,
            host.RemoteHostError, host.DistrictError) as exc:
        errors.append(f"installed engine observation failed: {exc}")
        receipt = None
    installed_sha = receipt or recorded
    installed_ref = recorded_ref if receipt is None or receipt == recorded else None
    if installed_sha is None and installed_ref is None:
        errors.insert(0, "installed engine unknown: no readable uv receipt or recorded engine")
    if latest is None or (installed_sha is None and installed_ref is None):
        assessment = "unknown"
    elif installed_sha == latest["sha"] or (installed_sha is None and installed_ref == latest["tag"]):
        assessment = "unknown" if errors else "normal"
        installed_ref = installed_ref or latest["tag"]
    else:
        assessment = "attention"
    return {
        "assessment": assessment,
        "installed": {"sha": installed_sha, "ref": installed_ref},
        "latest": latest,
        "error": "; ".join(errors) or None,
    }


def engine_releases(data: dict) -> dict[str, dict]:
    """Observe the installed and latest Factory release on every registered engine host."""
    configured = host.hosts(data)
    local = host.engine(data, "local") is not None or any(
        "local" in host.repo_hosts(table, slug) for slug, table in host.repos(data).items())
    names = [*(["local"] if local else []), *configured]
    latest, release_error = None, None
    if names:
        try:
            tag, sha = apply.latest_factory_release(host.default(data, "factory_repo"), run)
            latest = {"tag": tag, "sha": sha}
        except (OSError, ValueError, TypeError, subprocess.TimeoutExpired, host.DistrictError) as exc:
            release_error = str(exc)

    def observe(name: str) -> dict:
        runner = run if name == "local" else host.remote_runner(name, configured[name])
        return _engine_status(data, name, runner, latest, release_error)

    if not names:
        return {}
    with ThreadPoolExecutor(max_workers=min(COLLECTION_CONCURRENCY, len(names))) as pool:
        return dict(zip(names, pool.map(observe, names)))


def engine_table(engines: dict[str, dict]) -> str:
    rows = []
    for name, entry in engines.items():
        installed = entry["installed"]
        installed_text = installed["sha"][:12] if installed["sha"] else "unknown"
        if installed["ref"]:
            installed_text += f" ({installed['ref']})"
        latest = entry["latest"]
        latest_text = f"{latest['tag']} ({latest['sha'][:12]})" if latest else "unknown"
        rows.append({
            "host": name, "assessment": entry["assessment"], "installed": installed_text,
            "latest": latest_text, "diagnostic": entry["error"] or "-",
        })
    columns = ("host", "assessment", "installed", "latest", "diagnostic")
    widths = {column: max(len(column), *(len(row[column]) for row in rows)) for column in columns}
    render = lambda row: "  ".join(row[column].ljust(widths[column]) for column in columns).rstrip()  # noqa: E731
    return "\n".join([render({column: column for column in columns}), *(render(row) for row in rows)])


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="district status", description=__doc__.split("\n", 1)[0])
    parser.add_argument("--json", action="store_true", help="dump release status plus shared operational classification, evidence, snapshot and project metrics keyed by slug; a failed `gh auth status` adds a top-level `host` row; a repo on several hosts adds `parity` rows to its entry")
    parser.add_argument("--slug", action="append", metavar="OWNER/REPO", help="limit output and collection to this slug (repeatable)")
    parser.add_argument("--unhealthy", action="store_true", help="limit output to slugs whose assessment is not normal")
    args = parser.parse_args(argv)
    registry = host.load()
    host.hosts(registry)
    known = host.repos(registry)
    for slug in known:
        host.factory_host(registry, slug)
    if args.slug:
        unknown = [s for s in args.slug if s not in known]
        if unknown:
            parser.error(f"unknown slug: {', '.join(unknown)}")
        known = {s: known[s] for s in args.slug}
    data = {**registry, "repo": known}
    gh = doctor.gh_auth()
    failed = gh["status"] == "FAIL"
    entries = fleet(data)
    add_job_health(registry, entries, COLLECTION_TIMEOUT)
    parity = doctor.parity_by_slug(data)
    engines = engine_releases(registry)
    if args.unhealthy:
        entries = {slug: e for slug, e in entries.items() if e["assessment"] != "normal"}
    if args.json:
        extra = {**({"host": gh} if failed else {}), **({"engines": engines} if engines else {})}
        for slug, rows in parity.items():
            if slug in entries:
                entries[slug] = {**entries[slug], "parity": rows}
        print(json.dumps({**extra, **entries}, indent=2))
    else:
        if failed:
            print(f"  FAIL  {gh['label']}: {gh['detail']}")
        if engines:
            print(engine_table(engines))
        for item in (item for slug, rows in parity.items() if slug in entries for item in rows):
            if item["status"] != "PASS" or not args.unhealthy:
                print(f"  {item['status']}  {item['label']}: {item['detail']}")
        if entries:
            print(table([row(slug, e) for slug, e in entries.items()]))
        else:
            if args.unhealthy:
                print("no unhealthy repositories")
            else:
                print("no repositories registered (district add)")
    assessments = [e["assessment"] for e in engines.values()]
    assessments += [e["assessment"] for e in entries.values()]
    if failed or "attention" in assessments:
        return 1
    return 2 if "unknown" in assessments else 0
