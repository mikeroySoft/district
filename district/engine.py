"""Record an independently installed Factory engine without reconciling its host."""
from __future__ import annotations

import argparse
import fcntl
import re
import subprocess
import sys

from district import apply, host


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="district engine")
    commands = parser.add_subparsers(dest="command", required=True)
    record = commands.add_parser("record", help="record a receipt-verified installed engine")
    record.add_argument("--host", required=True)
    record.add_argument("--sha", required=True)
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[0-9a-f]{40}", args.sha):
        parser.error("--sha must be a full 40-character lowercase hexadecimal SHA")

    try:
        lock_path = host.operation_lock_path()
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise host.DistrictError(f"another host operation is running ({lock_path})") from None
            data = host.load()
            configured = host.hosts(data)
            if args.host != "local" and args.host not in configured:
                raise host.DistrictError(f"unknown host {args.host!r}")
            runner = None if args.host == "local" else host.remote_runner(args.host, configured[args.host])
            tool, _ = host.factory_tool_paths(runner)
            actual = apply._receipt_sha(tool, runner)
            if actual != args.sha:
                raise host.DistrictError(
                    f"{args.host}: canonical Factory receipt SHA {actual or 'unknown'} != {args.sha}"
                )
            engine = dict(host.engine(data, args.host) or {})
            engine.update(sha=args.sha, ref=args.sha, target=args.sha, target_ref=args.sha)
            host.set_engine(data, args.host, engine)
            host.save(data)
    except (host.DistrictError, host.RemoteHostError, OSError, subprocess.TimeoutExpired) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"{args.host}: recorded Factory engine {args.sha}")
    return 0
