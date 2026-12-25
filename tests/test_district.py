"""Behavioural checks for District against stubbed `factory`/`gh`/`systemctl`/`uv` on PATH.

Run: uv run python -m unittest discover -s tests

Nothing here touches the real host config, real units, or GitHub:
XDG_CONFIG_HOME and PATH point into a temp dir for every test.
"""

from __future__ import annotations

import argparse
import fcntl
import contextlib
import io
import json
import os
import plistlib
import re
import shlex
import subprocess
import shlex
import sys
from datetime import datetime, timedelta, timezone
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from district import add, apply, atlas, cli, doctor, health, host, install_state, metrics, status  # noqa: E402
from district import dashboard as dash  # noqa: E402  (dashboard() below is the snapshot fixture)
from tests.remote_transport import remote_command, with_remote_python  # noqa: E402

STUB = '''#!/usr/bin/env python3
import fnmatch, json, os, pathlib, sys
here = pathlib.Path(__file__).parent
args = " ".join(sys.argv[1:])
with (here / "NAME.log").open("a") as f:
    f.write(args + "\\n")
# systemctl-shaped state: `disable --now U` makes `is-active U` report inactive until `enable --now U`
argv = sys.argv[1:]
if argv[:1] == ["--user"] and len(argv) >= 3 and argv[1] in ("disable", "enable") and argv[2] == "--now":
    for unit in argv[3:]:
        marker = here / f"{unit}.disabled"
        marker.touch() if argv[1] == "disable" else marker.unlink(missing_ok=True)
if argv[:2] == ["--user", "is-active"] and (here / f"{argv[2]}.disabled").exists():
    sys.stdout.write("inactive\\n")
    sys.exit(3)
for pat, out, rc in json.loads((here / "NAME.json").read_text()):
    if fnmatch.fnmatchcase(args, pat):
        sys.stdout.write(out)
        sys.exit(rc)
if "NAME" == "factory" and args == "install --print":
    python = pathlib.Path(os.environ["UV_TOOL_DIR"]) / "factory/bin/python"
    unit = f"factory-{pathlib.Path.cwd().name}"
    print(f"# {unit}.service\\n[Service]\\nEnvironment=PATH={os.environ['PATH']}\\nExecStart={python} -m factory dispatch\\n")
    print(f"# {unit}.timer\\n[Timer]\\nOnUnitActiveSec=10min\\n")
sys.exit(0)
'''

FAKE_SSH = r'''#!/usr/bin/env python3
import json, os, pathlib, subprocess, sys
config = json.loads(pathlib.Path(os.environ["FAKE_SSH_CONFIG"]).read_text())
args = sys.argv[1:]
with pathlib.Path(config["log"]).open("a") as stream:
    stream.write(json.dumps(args) + "\n")
split = args.index("--")
target = args[split - 1]
if target in config["unreachable"]:
    print(f"ssh: connect to host {target}: Connection refused", file=sys.stderr)
    raise SystemExit(255)
remote = config["targets"][target]
command = " ".join(args[split + 1:])
env = dict(os.environ)
env.update(HOME=remote["home"], XDG_CONFIG_HOME=str(pathlib.Path(remote["home"]) / ".config"),
           XDG_DATA_HOME=str(pathlib.Path(remote["home"]) / ".local/share"),
           UV_TOOL_DIR=str(pathlib.Path(remote["home"]) / ".local/share/uv/tools"),
           UV_TOOL_BIN_DIR=str(pathlib.Path(remote["home"]) / ".local/bin"),
           PATH=remote.get("path", config["path"]))
proc = subprocess.run(args[split + 1], shell=True, executable="/bin/sh", env=env,
                      input=sys.stdin.read(), text=True, start_new_session=True)
raise SystemExit(proc.returncode)
'''

FAKE_LAUNCHCTL = r'''#!/usr/bin/env python3
import os, pathlib, sys
args = sys.argv[1:]
here = pathlib.Path(__file__).parent
with (here / "launchctl.log").open("a") as stream:
    stream.write(" ".join(args) + "\n")
if args[:1] == ["bootout"]:
    label = args[1].split("/", 2)[-1]
    (pathlib.Path.home() / f"{label}.unloaded").touch()
if args[:1] == ["bootstrap"]:
    label = pathlib.Path(args[2]).stem
    (pathlib.Path.home() / f"{label}.unloaded").unlink(missing_ok=True)
if args[:1] == ["print"]:
    label = args[1].split("/", 2)[-1]
    if label.isdigit():
        raise SystemExit(0)
    path = pathlib.Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    if path.exists() and not (pathlib.Path.home() / f"{label}.unloaded").exists():
        print("state = exited")
        raise SystemExit(0)
    raise SystemExit(3)
raise SystemExit(0)
'''

DOCTOR = {"ok": True, "version": "0.2.0", "repo": "acme/widgets", "root": "", "rows": [
    {"status": "PASS", "label": ".factory.toml present", "detail": ""},
    {"status": "WARN", "label": ".github/ISSUE_TEMPLATE/agent_task.md", "detail": "differs from shipped template"},
]}


def dashboard(failures: int = 0, last: str = "done", version: str = "0.2.0", errors: list | None = None) -> dict:
    return {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "version": version, "errors": errors or [], "config": {"upstream": None},
        "dispatcher": {
            "timer": {"next": (datetime.now(timezone.utc) + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ"), "last": "2026-09-03T20:00:00Z", "active": True},
            "service_active": False, "consecutive_failures": failures, "runs": [{"result": last}],
        },
        "upstream": {}, "metrics": {"first_pass": 0.5, "bounce_rate": 0.25}, "tickets": [],
    }


GPUFLO_SHAPE = '''# agent-factory configuration. Docs: https://github.com/mikeroySoft/factory

[repo]
# Not a fork: no upstream sync.

[dispatch]
max_active = 2

[gate]
timeout = 900
lock = "/tmp/gpu.lock"
[[gate.check]]
name = "fmt"
run = ["cargo", "fmt", "--check"]

[[gate.check]]
name = "tests"
run = ["cargo", "test", "--all-targets", "--locked"]
exclusive = true

[leak_scan]
exclude = ["scripts/agent_gate.py"]

[triage]
url = "http://127.0.0.1:11435/v1/chat/completions"
model = "ornith-ai/Ornith-1.5-35B-A3B-GGUF:Q4_K_M"

[dashboard]
port = 8766
theme = ".factory-dashboard.css"
'''


class HostRunTest(unittest.TestCase):
    def test_captured_output_is_not_logged_without_a_checked_failure(self) -> None:
        for check, code in ((False, 0), (True, 0), (False, 7)):
            with self.subTest(check=check, code=code):
                out, err = io.StringIO(), io.StringIO()
                argv = [sys.executable, "-c",
                        f"import sys; print('result'); print('producer diagnostic', file=sys.stderr); sys.exit({code})"]
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    proc = host.run(argv, check=check)
                self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (code, "result\n", "producer diagnostic\n"))
                self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))

    def test_checked_failure_reports_command_and_exit_with_optional_output(self) -> None:
        argv = [sys.executable, "-c",
                "import sys; print('result'); print('producer diagnostic', file=sys.stderr); sys.exit(7)"]
        for quiet in (False, True):
            with self.subTest(quiet=quiet):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    with self.assertRaises(host.DistrictError) as raised:
                        host.run(argv, check=True, quiet=quiet)
                self.assertIn(" ".join(argv), str(raised.exception))
                self.assertIn("exited 7", str(raised.exception))
                self.assertIsInstance(raised.exception.code, str)
                self.assertEqual((out.getvalue(), err.getvalue()),
                                 ("", "") if quiet else ("result\n", "producer diagnostic\n"))

    def test_timeout_still_bounds_the_subprocess(self) -> None:
        with self.assertRaises(subprocess.TimeoutExpired):
            host.run([sys.executable, "-c", "import time; time.sleep(1)"], timeout=0.01)

    def test_timeout_stops_descendants_with_inherited_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            child = (
                "import time; from pathlib import Path; "
                f"root = Path({directory!r}); "
                "(root / 'ready').touch(); "
                "deadline = time.monotonic() + 2\n"
                "while not (root / 'trigger').exists() and time.monotonic() < deadline:\n"
                "    time.sleep(0.01)\n"
                "if (root / 'trigger').exists():\n"
                "    (root / 'survived').touch()\n"
            )
            parent = (
                "import subprocess, sys, time; "
                f"subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(3)"
            )
            with self.assertRaises(subprocess.TimeoutExpired):
                host.run([sys.executable, "-c", parent], timeout=0.5)
            self.assertTrue((root / "ready").exists(), "child never started")
            (root / "trigger").touch()
            time.sleep(0.3)
            self.assertFalse((root / "survived").exists(), "child kept working after timeout")

    def test_remote_runner_uses_noninteractive_bounded_ssh_and_logs_the_command(self) -> None:
        transport = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "ok\n", ""))
        runner = host.RemoteRunner(
            "ultron", "factory@ultron.example", transport=with_remote_python(transport))
        output = io.StringIO()

        with contextlib.redirect_stdout(output):
            proc = runner(["printf", "%s", "a b"], cwd=Path("/remote/path with spaces"))

        self.assertEqual(proc.stdout, "ok\n")
        argv = transport.call_args.args[0]
        self.assertEqual(argv[:7], [
            "ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={host.SSH_CONNECT_TIMEOUT}",
            "factory@ultron.example", "--",
        ])
        self.assertEqual(output.getvalue(), "ultron: $ printf %s 'a b'\n")

    def test_remote_runner_preserves_command_timeout(self) -> None:
        transport = mock.Mock(side_effect=subprocess.TimeoutExpired(["ssh"], 120))
        runner = host.RemoteRunner(
            "ultron", "factory@ultron.example", transport=with_remote_python(transport))

        with self.assertRaises(subprocess.TimeoutExpired):
            runner(["factory", "install"], timeout=120)



class DistrictCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.env = mock.patch.dict(os.environ, {
            "HOME": str(self.tmp / "home"),
            "XDG_CONFIG_HOME": str(self.tmp / "xdg"),
            "XDG_STATE_HOME": str(self.tmp / "state"),
            "XDG_CACHE_HOME": str(self.tmp / "cache"),
            "XDG_DATA_HOME": str(self.tmp / "data"),
            "MISE_DATA_DIR": "",
            "UV_TOOL_DIR": str(self.tmp / "tools"),
            "UV_TOOL_BIN_DIR": str(self.bin),
            "PATH": f"{self.bin}:{os.environ['PATH']}",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        os.environ["PATH"] = host.service_path()
        self.assertTrue(host.path().is_relative_to(self.tmp), host.path())
        release_sha = "0" * 40
        release = [[{
            "tag_name": "v0.2.0",
            "draft": False,
            "prerelease": False,
            "published_at": "2026-01-01T00:00:00Z",
        }]]
        self.stub("factory", ("doctor --json", json.dumps(DOCTOR)), ("dashboard --json", json.dumps(dashboard())))
        self.stub(
            "gh",
            ("api --paginate --slurp repos/mikeroySoft/factory/releases?per_page=100", json.dumps(release)),
            ("repo view *", json.dumps({"isFork": False, "parent": None})),
        )
        real_git = next(
            candidate.resolve()
            for directory in os.environ["PATH"].split(os.pathsep)
            if (candidate := Path(directory) / "git").is_file()
        )
        git = self.bin / "git"
        git.write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            'if sys.argv[1:3] == ["ls-remote", "--exit-code"] '
            'and any(ref.startswith("refs/tags/v0.2.0") for ref in sys.argv[3:]):\n'
            f'    print("{release_sha}\\trefs/tags/v0.2.0")\n'
            "    raise SystemExit(0)\n"
            f"os.execv({str(real_git)!r}, [{str(real_git)!r}, *sys.argv[1:]])\n"
        )
        git.chmod(0o755)
        self.stub("systemctl", ("is-active *.service", "inactive\n"), ("is-active *", "active\n"))
        self.stub("uv")
        self.stub("ps")
        tool, factory = host.factory_tool_paths()
        (tool / "bin").mkdir(parents=True)
        (tool / "bin/factory").write_text(factory.read_text())
        (tool / "bin/factory").chmod(0o755)
        factory.unlink()
        factory.symlink_to(tool / "bin/factory")
        (tool / "uv-receipt.toml").write_text(
            f'[tool]\nrequirements = [{{name="factory", rev="{release_sha}"}}]\n')

    def stub(self, name: str, *cases: tuple[str, str] | tuple[str, str, int]) -> None:
        exe = self.bin / name
        exe.write_text(STUB.replace("NAME", name))
        exe.chmod(0o755)
        prefix = "--user " if name == "systemctl" else ""
        (self.bin / f"{name}.json").write_text(json.dumps([(prefix + c[0], c[1], c[2] if len(c) > 2 else 0) for c in cases]))

    def calls(self, name: str) -> list[str]:
        log = self.bin / f"{name}.log"
        return [c.removeprefix("--user ") for c in log.read_text().splitlines()] if log.exists() else []

    def fake_remote_transport(self, logical_home: str = "/Users/mike"):
        target = "factory@ultron.example"
        actual_home = self.fake_ssh(target)[target]
        self.stub("pytest", ("--version", "pytest 9.0\n"))
        commands: list[str] = []
        gh = self.bin / "gh"
        gh.write_text(gh.read_text().replace(
            "for pat, out, rc in",
            'if sys.argv[1:3] == ["repo", "clone"]:\n'
            '    import subprocess\n'
            '    destination = pathlib.Path(sys.argv[4])\n'
            '    destination.mkdir(parents=True)\n'
            '    subprocess.run(["git", "-C", str(destination), "init", "-q"], check=True)\n'
            '    slug = sys.argv[3].removeprefix("https://github.com/").removesuffix(".git")\n'
            '    subprocess.run(["git", "-C", str(destination), "remote", "add", "origin", '
            '"https://github.com/" + slug + ".git"], check=True)\n'
            '    (destination / "pyproject.toml").write_text('
            '\'[project]\\nname = "remote-fixture"\\ndependencies = ["pytest"]\\n\')\n'
            '    sys.exit(0)\n'
            "for pat, out, rc in",
        ))

        def transport(argv, **kwargs):
            command = remote_command(argv)
            commands.append(command)
            mapped = [*argv[:-1], shlex.join(["sh", "-c", command.replace(logical_home, str(actual_home))])]
            proc = host.run(mapped, quiet=True, **kwargs)
            return subprocess.CompletedProcess(
                argv, proc.returncode, proc.stdout.replace(str(actual_home), logical_home), proc.stderr,
            )

        return with_remote_python(transport), actual_home, commands

    def fake_ssh(self, *targets: str, unreachable: tuple[str, ...] = ()) -> dict[str, Path]:
        homes = {target: self.tmp / f"remote-{index}" for index, target in enumerate(targets)}
        for home in homes.values():
            home.mkdir()
            tool_bin = home / ".local/share/uv/tools/factory/bin"
            tool_bin.mkdir(parents=True)
            wrapper = tool_bin / "factory"
            wrapper.write_text(f'#!/bin/sh\nexec "{self.bin / "factory"}" "$@"\n')
            wrapper.chmod(0o755)
            (tool_bin.parent / "uv-receipt.toml").write_text(
                '[tool]\nrequirements = [{name="factory", rev="' + "0" * 40 + '"}]\n')
            cli_dir = home / ".local/bin"
            cli_dir.mkdir(parents=True)
            (cli_dir / "factory").symlink_to(wrapper)
        config = {
            "log": str(self.tmp / "ssh.log"),
            "path": os.environ["PATH"],
            "targets": {target: {"home": str(home)} for target, home in homes.items()},
            "unreachable": list(unreachable),
        }
        config_path = self.tmp / "ssh.json"
        config_path.write_text(json.dumps(config))
        os.environ["FAKE_SSH_CONFIG"] = str(config_path)
        ssh = self.bin / "ssh"
        ssh.write_text(FAKE_SSH)
        ssh.chmod(0o755)
        launchctl = self.bin / "launchctl"
        launchctl.write_text(FAKE_LAUNCHCTL)
        launchctl.chmod(0o755)

        factory = self.bin / "factory"
        factory.write_text(factory.read_text().replace(
            "for pat, out, rc in",
            'if args in ("install", "install --print"):\n'
            '    import os, plistlib\n'
            '    root = pathlib.Path.cwd()\n'
            '    agents = pathlib.Path.home() / "Library" / "LaunchAgents"\n'
            '    agents.mkdir(parents=True, exist_ok=True)\n'
            '    unit = f"factory-{root.name}"\n'
            '    for label, interval in ((unit, 600), (f"{unit}-dashboard", None)):\n'
            '        python = pathlib.Path(os.environ["UV_TOOL_DIR"]) / "factory/bin/python"\n'
            '        doc = {"Label": label, "ProgramArguments": [str(python), "-m", "factory", "dispatch"], '
            '"WorkingDirectory": str(root), "EnvironmentVariables": {"PATH": os.environ["PATH"]}}\n'
            '        if interval: doc["StartInterval"] = interval\n'
            '        if args == "install --print":\n'
            '            print(f"# {label}.plist\\n{plistlib.dumps(doc).decode()}", end="\\n")\n'
            '        else:\n'
            '            (agents / f"{label}.plist").write_bytes(plistlib.dumps(doc))\n'
            '    sys.exit(0)\n'
            "for pat, out, rc in",
        ))
        cases_path = self.bin / "factory.json"
        cases = json.loads(cases_path.read_text())
        cases.insert(0, ["--version", "factory 0.2.0\n", 0])
        cases_path.write_text(json.dumps(cases))
        return homes

    def ssh_calls(self) -> list[list[str]]:
        path = self.tmp / "ssh.log"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def repo(self, name: str = "widgets", toml: str | None = None, origin: str = "git@github.com:acme/widgets.git") -> Path:
        repo = self.tmp / name
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", origin], check=True)
        if toml is not None:
            (repo / ".factory.toml").write_text(toml)
        return repo

    def district(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                code = cli.main(list(argv))
            except SystemExit as exc:
                out.write(str(exc) + "\n")
                code = 1
        return code, out.getvalue()

    def render_installed_units(self) -> None:
        """Make `factory install --print` render exactly the installed units, so no repo's units change."""
        factory = self.bin / "factory"
        factory.write_text(factory.read_text().replace(
            "for pat, out, rc in",
            'if args == "install --print":\n'
            '    import os\n'
            '    units = pathlib.Path(os.environ["XDG_CONFIG_HOME"]) / "systemd" / "user"\n'
            '    for unit in sorted(units.glob(f"factory-{pathlib.Path.cwd().name}.*")):\n'
            '        sys.stdout.write(f"# {unit.name}\\n{unit.read_text()}\\n")\n'
            '    sys.exit(0)\n'
            "for pat, out, rc in",
        ))

    def units(self, slug: str, host_: str = "0.0.0.0") -> None:
        unit = host.unit_name(slug)
        host.unit_dir().mkdir(parents=True, exist_ok=True)
        (host.unit_dir() / f"{unit}.timer").write_text("[Timer]\nOnBootSec=5min\nOnUnitActiveSec=10min\n")
        environment = f"Environment=PATH={os.environ['PATH']}\n"
        (host.unit_dir() / f"{unit}.service").write_text(f"[Service]\n{environment}ExecStart=x\n")
        (host.unit_dir() / f"{unit}-dashboard.service").write_text(f"[Service]\n{environment}ExecStart=x dashboard --host {host_} --port 1 --no-open\n")


class HostTest(DistrictCase):
    def test_round_trip_regex_strings(self) -> None:
        pattern = r'internal|\.corp|say "hi"|c:\path'
        host.save({"defaults": {"leak": {"p": pattern}}, "repo": {"acme/widgets": {"path": "/x", "dashboard": {"port": 8765}}}})
        data = host.load()
        self.assertEqual(data["defaults"]["leak"]["p"], pattern)
        self.assertEqual(host.repos(data), {"acme/widgets": {"path": "/x", "dashboard": {"port": 8765}}})
        self.assertFalse(host.path().with_suffix(".toml.tmp").exists())

    def test_hosts_default_local_and_named_remote(self) -> None:
        ultron = {"ssh": "factory@ultron.example", "platform": "macos", "root": "~/factories"}
        data = {
            "hosts": {"ultron": ultron},
            "repo": {
                "acme/local": {"path": "/local"},
                "acme/remote": {"path": "/remote", "host": "ultron"},
            },
        }
        host.save(data)
        loaded = host.load()
        self.assertEqual(host.hosts(loaded), {"ultron": ultron})
        self.assertEqual(host.factory_host(loaded, "acme/local"), "local")
        self.assertEqual(host.factory_host(loaded, "acme/remote"), ultron)
        self.assertFalse(host.is_remote(loaded, "acme/local"))
        self.assertTrue(host.is_remote(loaded, "acme/remote"))

    def test_hosts_reject_invalid_entries_and_unknown_repo_host(self) -> None:
        for entry, detail in (
            ({"platform": "macos"}, "[hosts.ultron].ssh"),
            ({"ssh": "factory@ultron.example", "platform": "windows"}, "[hosts.ultron].platform"),
            ({"ssh": "factory@ultron.example", "platform": "macos", "xcode_version": 27.1},
             "[hosts.ultron].xcode_version"),
        ):
            with self.subTest(entry=entry):
                with self.assertRaisesRegex(host.DistrictError, re.escape(detail)):
                    host.hosts({"hosts": {"ultron": entry}})
        data = {"repo": {"acme/widgets": {"path": "/x", "host": "missing"}}}
        with self.assertRaisesRegex(host.DistrictError, "acme/widgets.*missing"):
            host.factory_host(data, "acme/widgets")

    def test_remote_config_applies_host_defaults_overrides(self) -> None:
        defaults = {
            "install": {"dispatch_env": {
                "GH_CONFIG_DIR": "/home/mike/.config/factory-gh",
                "GIT_AUTHOR_NAME": "Factory Agent",
                "GIT_CONFIG_KEY_0": "commit.gpgsign",
                "GIT_CONFIG_VALUE_0": "true",
                "GIT_CONFIG_KEY_2": "user.signingkey",
                "GIT_CONFIG_VALUE_2": "/home/mike/.ssh/factory-agent-signing.pub",
            }},
            "triage": {"url": "http://127.0.0.1:11435/v1/chat/completions"},
        }
        data = {
            "defaults": defaults,
            "hosts": {
                "ultron": {"defaults": {
                    "install": {"dispatch_env": {
                        "GH_CONFIG_DIR": "/Users/mike/.config/factory-gh",
                    }},
                    "triage": {"url": "http://tank:11435/v1/chat/completions"},
                }},
                "benito": {},
            },
        }

        self.assertEqual(host.remote_config(data, "ultron")["defaults"], {
            "install": {"dispatch_env": {
                **defaults["install"]["dispatch_env"],
                "GH_CONFIG_DIR": "/Users/mike/.config/factory-gh",
            }},
            "triage": {"url": "http://tank:11435/v1/chat/completions"},
        })
        self.assertEqual(host.remote_config(data, "benito"), {"defaults": defaults})

    def test_sync_remote_config_backs_up_config_without_factory_source(self) -> None:
        home = self.fake_ssh("factory@ultron.example")["factory@ultron.example"]
        config = home / ".config/factory/config.toml"
        config.parent.mkdir(parents=True)
        original = b'# hand config\r\n[repo."acme/hand"]\r\npath = "/srv/hand"\r\n'
        config.write_bytes(original)
        data = {"hosts": {"ultron": {"ssh": "factory@ultron.example"}},
                "defaults": {"triage": {"model": "managed"}}}

        host.sync_remote_config(data, "ultron", host.remote_runner("ultron", data["hosts"]["ultron"]))

        backups = list(config.parent.glob("config.toml.*.bak"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), original)
        self.assertEqual(config.read_bytes(), host.tomli_w.dumps(host.remote_config(data, "ultron")).encode())

    def test_sync_remote_config_is_idempotent_when_unchanged(self) -> None:
        home = self.fake_ssh("factory@ultron.example")["factory@ultron.example"]
        config = home / ".config/factory/config.toml"
        config.parent.mkdir(parents=True)
        original = b'[defaults]\nfactory_ref = "old"\n'
        config.write_bytes(original)
        data = {"hosts": {"ultron": {"ssh": "factory@ultron.example"}},
                "defaults": {"factory_ref": "main", "factory_track_branch": True}}
        runner = host.remote_runner("ultron", data["hosts"]["ultron"])
        host.sync_remote_config(data, "ultron", runner)
        backups = list(config.parent.glob("config.toml.*.bak"))
        self.assertEqual([p.read_bytes() for p in backups], [original])
        before = {p.name: (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
                  for p in config.parent.iterdir()}

        host.sync_remote_config(data, "ultron", runner)

        after = {p.name: (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
                 for p in config.parent.iterdir()}
        self.assertEqual(after, before)
        self.assertEqual(config.read_bytes(), host.tomli_w.dumps(host.remote_config(data, "ultron")).encode())

    def test_sync_remote_config_backup_failure_leaves_config_untouched(self) -> None:
        home = self.fake_ssh("factory@ultron.example")["factory@ultron.example"]
        config = home / ".config/factory/config.toml"
        config.parent.mkdir(parents=True)
        original = b'# keep bytes\r\n[repo."acme/hand"]\r\npath = "/srv/hand"\r\n'
        config.write_bytes(original)
        backup_name = "config.toml.blocked.bak"
        (config.parent / f".{backup_name}.district.tmp").mkdir()
        data = {"hosts": {"ultron": {"ssh": "factory@ultron.example"}}}
        runner = host.remote_runner("ultron", data["hosts"]["ultron"])
        with mock.patch.object(host, "_backup_name", return_value=backup_name):
            with self.assertRaises(host.DistrictError) as raised:
                host.sync_remote_config(data, "ultron", runner)

        self.assertIn("ultron", str(raised.exception))
        self.assertIn(str(config), str(raised.exception))
        self.assertIn(str(config.with_name(backup_name)), str(raised.exception))
        self.assertEqual(config.read_bytes(), original)
        self.assertEqual(list(config.parent.glob("config.toml.*.bak")), [])

    def test_sync_remote_config_reports_dropped_keys_without_values(self) -> None:
        home = self.fake_ssh("factory@ultron.example")["factory@ultron.example"]
        config = home / ".config/factory/config.toml"
        config.parent.mkdir(parents=True)
        stored = {
            "token": "secret-top-value",
            "manual": {"credential": "secret-table-value"},
            "defaults": {"triage": {"model": "secret-changed-value", "url": "secret-url-value"}},
            "repo": {"acme/hand": {"dashboard": {"port": 9876, "theme": "secret-kept-value"}}},
        }
        config.write_text(host.tomli_w.dumps(stored))
        data = {"hosts": {"ultron": {"ssh": "factory@ultron.example"}},
                "defaults": {"triage": {"model": "managed"}},
                "repo": {"acme/hand": {"path": "/srv/hand", "host": "ultron",
                                      "dashboard": {"theme": "managed"}}}}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            host.sync_remote_config(data, "ultron", host.remote_runner("ultron", data["hosts"]["ultron"]))

        backups = list(config.parent.glob("config.toml.*.bak"))
        self.assertEqual(len(backups), 1)
        self.assertEqual([line for line in out.getvalue().splitlines()
                          if line.startswith("ultron: replacing ")], [
            f"ultron: replacing {config} (backup {backups[0]}); dropping "
            'token, manual, defaults.triage.url, repo."acme/hand".dashboard.port',
        ])
        for value in ("secret-top-value", "secret-table-value", "secret-changed-value",
                      "secret-url-value", "secret-kept-value", "9876"):
            self.assertNotIn(value, out.getvalue())
        self.assertNotIn("defaults.triage.model", out.getvalue())
        self.assertEqual(tomllib.loads(config.read_text()), host.remote_config(data, "ultron"))


    def test_multi_host_repo_requires_one_listed_triage_host(self) -> None:
        ultron = {"ssh": "factory@ultron.example", "platform": "macos"}
        for table, error in (
            ({"hosts": ["local", "ultron"]}, "set triage_host to one of local, ultron"),
            ({"hosts": ["local", "ultron"], "triage_host": "benito"}, "set triage_host to one of local, ultron"),
            ({"hosts": ["local", "ultron"], "host": "ultron", "triage_host": "local"}, "set host or hosts, not both"),
            ({"hosts": []}, "non-empty array of distinct host names"),
            ({"hosts": ["ultron", "ultron"]}, "non-empty array of distinct host names"),
            ({"hosts": 5}, "non-empty array of distinct host names"),
            ({"hosts": "ultron"}, "non-empty array of distinct host names"),
            ({"hosts": ["local", "benito"], "triage_host": "local"}, "host 'benito' is not defined in [hosts]"),
            # factory#526 reads triage_host straight from [repo."SLUG"]: on one host it would stop triage there
            ({"hosts": ["local"], "triage_host": "local"}, "triage_host applies only when hosts lists several hosts"),
            ({"host": "ultron", "triage_host": "ultron"}, "triage_host applies only when hosts lists several hosts"),
        ):
            with self.subTest(table=table):
                data = {"hosts": {"ultron": ultron}, "repo": {"acme/widgets": {"path": "/srv/widgets", **table}}}
                with self.assertRaises(host.DistrictError) as caught:
                    host.factory_host(data, "acme/widgets")
                self.assertIn(error, str(caught.exception))
                self.assertIn("acme/widgets", str(caught.exception))

        data = {"hosts": {"ultron": ultron}, "repo": {"acme/widgets": {
            "path": "/srv/widgets", "hosts": ["local", "ultron"], "triage_host": "ultron",
        }}}
        self.assertEqual(host.factory_host(data, "acme/widgets"), ultron)
        self.assertEqual(host.repo_hosts(data["repo"]["acme/widgets"]), ["local", "ultron"])
        single = {"path": "/srv/widgets", "hosts": ["ultron"]}
        self.assertEqual((host.repo_hosts(single), host.primary_host(single)), (["ultron"], "ultron"))

    def test_remote_config_carries_host_name_and_triage_host(self) -> None:
        data = {
            "hosts": {"ultron": {"ssh": "factory@ultron.example"}, "benito": {"ssh": "factory@benito.example"}},
            "repo": {
                "acme/widgets": {"path": "/srv/widgets", "hosts": ["local", "ultron", "benito"], "triage_host": "local",
                                 "host_name": "local", "claim_ttl": "1h"},
                "acme/solo": {"path": "/srv/solo", "host": "ultron"},
            },
        }
        for name in ("ultron", "benito"):
            with self.subTest(host=name):
                tables = host.remote_config(data, name)["repo"]
                # factory#526 reads these keys directly from each host's [repo."SLUG"] table
                self.assertEqual(tables["acme/widgets"], {
                    "path": "/srv/widgets", "claim_ttl": "1h", "host_name": name, "triage_host": "local",
                    "release_host": "local",
                })
        self.assertEqual(host.remote_config(data, "ultron")["repo"]["acme/solo"], {"path": "/srv/solo"})
        self.assertNotIn("acme/solo", host.remote_config(data, "benito")["repo"])

    def test_local_registry_carries_host_name_for_repo_on_local_and_other_hosts(self) -> None:
        table = {"path": "/srv/widgets", "hosts": ["local", "ultron"], "triage_host": "ultron", "claim_ttl": "1h"}
        data = {"hosts": {"ultron": {"ssh": "factory@ultron.example"}}, "repo": {"acme/widgets": table}}

        self.assertTrue(host.sync_local_claims(data))
        self.assertFalse(host.sync_local_claims(data))
        self.assertEqual(table, {"path": "/srv/widgets", "hosts": ["local", "ultron"], "triage_host": "ultron",
                                 "claim_ttl": "1h", "host_name": "local", "release_host": "ultron"})
        self.assertEqual(host.remote_config(data, "ultron")["repo"]["acme/widgets"],
                         {"path": "/srv/widgets", "claim_ttl": "1h", "host_name": "ultron",
                          "triage_host": "ultron", "release_host": "ultron"})

        table["hosts"] = ["ultron"]
        del table["triage_host"]
        self.assertTrue(host.sync_local_claims(data))
        self.assertNotIn("host_name", table)
        self.assertNotIn("release_host", table)
        self.assertEqual(host.remote_config(data, "ultron")["repo"]["acme/widgets"],
                         {"path": "/srv/widgets", "claim_ttl": "1h"})

    def test_claims_probe_matches_factory_contract(self) -> None:
        """factory#722: `factory claims --supported` prints exactly `host-claims 1`, exit 0, run with
        ~/.local/bin first on PATH and a 10-second timeout; older engines exit 2 (unknown command)."""
        data = {"hosts": {"ultron": {"ssh": "factory@ultron.example", "platform": "linux"}}}
        cases = (("host-claims 1\n", 0, True), ("host-claims\n", 0, False), ("host-claims 10\n", 0, False),
                 ("host-claims 1", 0, True), ("", 2, False), ("host-claims 1\n", 1, False),
                 (" host-claims 1\n", 0, False), ("host-claims 1 \n", 0, False),
                 ("host-claims 1\n\n", 0, False))
        for stdout, rc, expected in cases:
            with self.subTest(stdout=stdout, rc=rc):
                with mock.patch.object(host, "run", return_value=subprocess.CompletedProcess([], rc, stdout, "")) as local:
                    self.assertIs(host.claims_supported(data, "local"), expected)
                argv, kwargs = local.call_args.args[0], local.call_args.kwargs
                self.assertEqual(argv, ["factory", "claims", "--supported"])
                self.assertEqual(kwargs["timeout"], host.CLAIMS_PROBE_TIMEOUT)
                self.assertEqual(host.CLAIMS_PROBE_TIMEOUT, 10)
                self.assertTrue(kwargs["env"]["PATH"].startswith(f"{Path.home() / '.local/bin'}:"))
                remote = mock.Mock(return_value=subprocess.CompletedProcess([], rc, stdout, ""))
                with mock.patch.object(host, "remote_runner", return_value=remote):
                    self.assertIs(host.claims_supported(data, "ultron"), expected)
                self.assertEqual(remote.call_args.args[0],
                                 ["sh", "-c", host.REMOTE_TOOL, "factory", "claims", "--supported"])
                self.assertEqual(remote.call_args.kwargs["timeout"], 10)
        for error in (subprocess.TimeoutExpired(["factory"], 10), OSError("no factory")):
            with self.subTest(error=type(error).__name__), mock.patch.object(host, "run", side_effect=error):
                self.assertFalse(host.claims_supported(data, "local"))
        # an unreachable host is not an engine without claims: say which it is
        for error, detail in ((subprocess.TimeoutExpired(["ssh"], 10), "factory claims --supported timed out after 10s"),
                              (host.RemoteHostError("ultron", "ssh: connect refused"), "ssh: connect refused")):
            with self.subTest(remote=type(error).__name__), \
                    mock.patch.object(host, "remote_runner", return_value=mock.Mock(side_effect=error)):
                with self.assertRaises(host.RemoteHostError) as caught:
                    host.claims_supported(data, "ultron")
                self.assertEqual(str(caught.exception), f"host ultron unreachable: {detail}")

    def test_remote_config_host_override_can_unset_inherited_key(self) -> None:
        data = {
            "defaults": {
                "install": {"dispatch_env": {
                    "GIT_AUTHOR_NAME": "Factory Agent",
                    "GIT_CONFIG_KEY_0": "commit.gpgsign",
                }},
                "triage": {"url": "http://127.0.0.1:11435/v1/chat/completions"},
            },
            "hosts": {"ultron": {"defaults_unset": [
                "install.dispatch_env.GIT_CONFIG_KEY_0",
                "triage.url",
            ]}},
        }

        self.assertEqual(host.remote_config(data, "ultron"), {
            "defaults": {"install": {"dispatch_env": {
                "GIT_AUTHOR_NAME": "Factory Agent",
            }}},
        })

    def test_hosts_defaults_table_is_validated(self) -> None:
        base = {"ssh": "factory@ultron.example", "platform": "macos"}
        self.assertEqual(host.hosts({"hosts": {"ultron": {
            **base,
            "defaults": {"triage": {"url": "http://tank:11435"}},
            "defaults_unset": ["install.dispatch_env.GIT_CONFIG_KEY_0"],
        }}})["ultron"]["defaults"]["triage"]["url"], "http://tank:11435")
        for key, value, detail in (
            ("defaults", [], r"\[hosts\.ultron\.defaults\]"),
            ("defaults_unset", ["triage..url"], r"\[hosts\.ultron\]\.defaults_unset"),
            ("defaults_unset", [1], r"\[hosts\.ultron\]\.defaults_unset"),
        ):
            with self.subTest(key=key):
                with self.assertRaisesRegex(host.DistrictError, detail):
                    host.hosts({"hosts": {"ultron": {**base, key: value}}})


    def test_next_port_after_gap_and_default_port_rejected(self) -> None:
        data = {"repo": {"a/b": {"path": "/a", "dashboard": {"port": 8765}}, "c/d": {"path": "/c", "dashboard": {"port": 8770}}}}
        self.assertEqual(host.next_port(data), 8771)
        self.assertEqual(host.next_port({}), 8765)
        host.save({"defaults": {"dashboard": {"port": 9000}}})
        with self.assertRaises(SystemExit):
            host.load()




class MultiHostClaimsTest(DistrictCase):
    def setUp(self) -> None:
        super().setUp()
        self.remote_home = self.fake_ssh("factory@ultron.example")["factory@ultron.example"]
        self.root = self.repo(toml="")
        self.registry = {
            "hosts": {"ultron": {"ssh": "factory@ultron.example", "platform": "macos"}},
            "repo": {"acme/widgets": {
                "path": str(self.root), "hosts": ["local", "ultron"], "triage_host": "local",
                "claim_ttl": "1h", "dashboard": {"port": 8765},
            }},
        }
        # Both hosts execute this stub; select the probe result by their isolated HOME.
        factory = self.bin / "factory"
        factory.write_text(factory.read_text().replace(
            "for pat, out, rc in",
            'if args == "claims --supported":\n'
            '    name = "ultron" if pathlib.Path.home().name == "remote-0" else "local"\n'
            '    out, rc = json.loads((here / "claims.json").read_text())[name]\n'
            '    sys.stdout.write(out)\n'
            '    sys.exit(rc)\n'
            "for pat, out, rc in",
        ))
        self.results = {name: ["host-claims 1\n", 0] for name in ("local", "ultron")}

    def save_probe_results(self) -> None:
        (self.bin / "claims.json").write_text(json.dumps(self.results))

    def test_add_and_apply_refuse_any_unsupported_host_without_registry_writes(self) -> None:
        for command in ("join", "readd", "bare", "preview", "apply"):
            for name in ("local", "ultron"):
                for stdout, rc in (("", 2), ("host-claims 10\n", 0), ("host-claims 1\n", 1)):
                    with self.subTest(command=command, host=name, stdout=stdout, rc=rc):
                        registry = json.loads(json.dumps(self.registry))
                        if command == "join":
                            table = registry["repo"]["acme/widgets"]
                            table.pop("hosts")
                            table.pop("triage_host")
                        host.save(registry)
                        before = host.path().read_bytes()
                        self.results = {n: ["host-claims 1\n", 0] for n in ("local", "ultron")}
                        self.results[name] = [stdout, rc]
                        self.save_probe_results()
                        argv = ("apply",) if command == "apply" else (
                            "add", str(self.root), "--host", "ultron")
                        if command == "bare":
                            argv = ("add", str(self.root))
                        elif command == "preview":
                            argv = (*argv, "--dry-run")

                        code, out = self.district(*argv)

                        self.assertEqual(code, 1, out)
                        self.assertIn(f"factory on {name}", out)
                        self.assertIn("https://github.com/mikeroySoft/factory/issues/722", out)
                        self.assertEqual(host.path().read_bytes(), before)
                        self.assertFalse((self.remote_home / ".config/factory/config.toml").exists())
                        self.assertEqual(self.calls("launchctl"), [])
                        self.assertFalse(host.unit_dir().exists())

    def assert_claim_config(self) -> None:
        local = host.load()["repo"]["acme/widgets"]
        remote = tomllib.loads(
            (self.remote_home / ".config/factory/config.toml").read_text())["repo"]["acme/widgets"]
        for name, table in (("local", local), ("ultron", remote)):
            with self.subTest(host=name):
                self.assertEqual({key: table[key] for key in (
                    "host_name", "triage_host", "release_host", "claim_ttl",
                )}, {"host_name": name, "triage_host": "local", "release_host": "local", "claim_ttl": "1h"})

    def test_add_writes_claim_config_when_every_host_supports_claims(self) -> None:
        table = self.registry["repo"]["acme/widgets"]
        table.pop("hosts")
        table.pop("triage_host")
        host.save(self.registry)
        self.save_probe_results()

        code, out = self.district("add", str(self.root), "--host", "ultron")

        self.assertEqual(code, 0, out)
        self.assert_claim_config()

    def test_readd_repairs_local_release_host(self) -> None:
        self.registry["repo"]["acme/widgets"]["release_host"] = "ultron"
        host.save(self.registry)
        self.save_probe_results()

        code, out = self.district("add", str(self.root), "--host", "ultron")

        self.assertEqual(code, 0, out)
        self.assert_claim_config()

    def test_apply_writes_claim_config_when_every_host_supports_claims(self) -> None:
        host.save(self.registry)
        self.save_probe_results()
        # Engine reconciliation and unit convergence have their own tests. Keep the real
        # claims probes, host contexts, registry persistence, and remote config sync.
        with mock.patch.object(apply, "reconcile_fleet_engine", return_value="unchanged"), \
                mock.patch.object(apply, "_apply_host", return_value=([], 0, (0, []))):
            code, out = self.district("apply")

        self.assertEqual(code, 0, out)
        self.assert_claim_config()


class AddTest(DistrictCase):
    def test_adopt_writes_path_port_and_lifts_host_keys(self) -> None:
        repo = self.repo(toml=GPUFLO_SHAPE)
        self.units("acme/widgets")
        code, out = self.district("add", str(repo))
        self.assertEqual(code, 0, out)
        data = host.load()
        table = data["repo"]["acme/widgets"]
        self.assertEqual(table["path"], str(repo))
        self.assertEqual(table["dashboard"], {"port": 8766})  # adopted port persisted, not re-allocated
        # a lone repo agrees with itself: host values promote to [defaults], nothing left per-repo
        self.assertEqual(data["defaults"]["triage"]["model"], "ornith-ai/Ornith-1.5-35B-A3B-GGUF:Q4_K_M")
        self.assertEqual(data["defaults"]["gate"], {"lock": "/tmp/gpu.lock"})
        self.assertEqual(data["defaults"]["install"], {"every": "10min", "dashboard": True, "host": "0.0.0.0"})
        for name in ("triage", "gate", "install"):
            self.assertNotIn(name, table)
        self.assertIn("now in [defaults]: triage.model, triage.url, install.dashboard, install.every, install.host, gate.lock", out)
        text = (repo / ".factory.toml").read_text()
        kept = tomllib.loads(text)
        self.assertEqual(kept["dashboard"], {"theme": ".factory-dashboard.css"})
        self.assertEqual(kept["gate"]["timeout"], 900)
        self.assertEqual(len(kept["gate"]["check"]), 2)
        self.assertNotIn("triage", kept)
        self.assertNotIn("lock", kept["gate"])
        self.assertIn("# Not a fork: no upstream sync.", text)  # comments byte-for-byte
        self.assertNotIn("\n\n\n", text)
        self.assertIn("-port = 8766", out)
        self.assertIn("git -C", out)

    def test_adopt_removes_whole_table_when_every_key_moved(self) -> None:
        toml = '[triage]\nurl = "u"\n\n[dashboard]\nport = 8765\n'
        repo = self.repo(toml=toml)
        code, out = self.district("add", str(repo))
        self.assertEqual(code, 0, out)
        self.assertEqual((repo / ".factory.toml").read_text().strip(), "")
        self.assertEqual(host.load()["repo"]["acme/widgets"]["dashboard"]["port"], 8765)

    def test_dedupe_promotes_agreed_values_and_keeps_disagreements(self) -> None:
        data = {"repo": {
            "a/x": {"path": "/x", "dashboard": {"port": 8765}, "triage": {"url": "u", "model": "m"}, "install": {"host": "0.0.0.0"}},
            "b/y": {"path": "/y", "dashboard": {"port": 8766}, "triage": {"url": "u", "model": "other"}},
        }}
        self.assertEqual(host.dedupe(data), ["triage.url"])
        self.assertEqual(data["defaults"], {"triage": {"url": "u"}})
        self.assertEqual(data["repo"]["a/x"]["triage"], {"model": "m"})
        self.assertEqual(data["repo"]["a/x"]["install"], {"host": "0.0.0.0"})  # b/y lacks it: not shared
        self.assertEqual(data["repo"]["b/y"]["triage"], {"model": "other"})
        self.assertEqual(data["repo"]["a/x"]["dashboard"], {"port": 8765})  # ports never move
        # second pass: a value now equal to an existing default is dropped, nothing new promoted
        data["repo"]["b/y"]["triage"]["url"] = "u"
        self.assertEqual(host.dedupe(data), [])
        self.assertNotIn("url", data["repo"]["b/y"]["triage"])

    def test_adopt_refuses_inline_tables_and_writes_nothing(self) -> None:
        toml = 'dashboard = { port = 8765, theme = "t" }\n[triage]\nurl = "u"\n'
        repo = self.repo(toml=toml)
        code, out = self.district("add", str(repo))
        self.assertEqual(code, 1)
        self.assertIn("cannot adopt", out)
        self.assertEqual((repo / ".factory.toml").read_text(), toml)
        self.assertNotIn("triage", host.load()["repo"]["acme/widgets"])

    def test_explicit_slug_keys_registry(self) -> None:
        self.stub("factory", ("doctor --json", json.dumps({**DOCTOR, "repo": "other/name"})))
        repo = self.repo(toml='[repo]\nslug = "other/name"\n[triage]\nmodel = "m"\n')
        code, out = self.district("add", str(repo))
        self.assertEqual(code, 0, out)
        self.assertEqual(list(host.load()["repo"]), ["other/name"])

    def test_add_remote_dry_run_leaves_remote_config_untouched(self) -> None:
        home = self.fake_ssh("factory@ultron.example")["factory@ultron.example"]
        config = home / ".config/factory/config.toml"
        config.parent.mkdir(parents=True)
        config.write_bytes(b'# keep\r\n[repo."acme/hand"]\r\ntoken = "secret-remote-value"\r\n')
        repo = self.repo(toml="")
        registry = {"hosts": {"ultron": {"ssh": "factory@ultron.example", "platform": "macos"}}}
        host.save(registry)
        before = {str(p.relative_to(home)): (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
                  for p in home.rglob("*") if p.is_file()}

        code, out = self.district("add", str(repo), "--dry-run", "--host", "ultron")

        self.assertEqual(code, 0, out)
        self.assertIn(f"ultron: would replace {config}", out)
        self.assertIn("would drop repo", out)
        self.assertNotIn("secret-remote-value", out)
        self.assertEqual(host.load(), registry)
        self.assertEqual({str(p.relative_to(home)): (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
                          for p in home.rglob("*") if p.is_file()}, before)
        self.assertFalse(any("install" in call for call in self.calls("factory")))
        self.assertEqual(self.calls("launchctl"), [])

    def test_add_remote_clone_dry_run_previews_config_without_writes(self) -> None:
        home = self.fake_ssh("factory@ultron.example")["factory@ultron.example"]
        config = home / ".config/factory/config.toml"
        config.parent.mkdir(parents=True)
        config.write_bytes(b'[manual]\ntoken = "secret-remote-value"\n')
        registry = {"hosts": {"ultron": {
            "ssh": "factory@ultron.example", "platform": "macos", "root": "~/factories",
        }}}
        host.save(registry)
        before = {str(p.relative_to(home)): (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
                  for p in home.rglob("*") if p.is_file()}

        code, out = self.district("add", "acme/widgets", "--dry-run", "--host", "ultron")

        self.assertEqual(code, 0, out)
        self.assertIn(f"would clone acme/widgets -> {home}/factories/widgets", out)
        self.assertIn(f"ultron: would replace {config}", out)
        self.assertIn("would drop manual", out)
        self.assertNotIn("secret-remote-value", out)
        self.assertEqual(host.load(), registry)
        self.assertFalse((home / "factories").exists())
        self.assertEqual({str(p.relative_to(home)): (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
                          for p in home.rglob("*") if p.is_file()}, before)

    def test_add_remote_adopt_dry_run_projects_lifted_settings(self) -> None:
        home = self.fake_ssh("factory@ultron.example")["factory@ultron.example"]
        config = home / ".config/factory/config.toml"
        config.parent.mkdir(parents=True)
        config.write_text('[defaults.triage]\nmodel = "old-model"\n')
        repo = self.repo(toml='[triage]\nmodel = "new-model"\n')
        registry = {"hosts": {"ultron": {"ssh": "factory@ultron.example", "platform": "macos"}}}
        host.save(registry)
        config_before = config.read_bytes()
        repo_before = (repo / ".factory.toml").read_bytes()

        code, out = self.district("add", str(repo), "--dry-run", "--host", "ultron")

        self.assertEqual(code, 0, out)
        self.assertIn(f"ultron: would replace {config}", out)
        self.assertNotIn("would drop", out)
        self.assertNotIn("old-model", out)
        self.assertNotIn("new-model", out)
        self.assertEqual(config.read_bytes(), config_before)
        self.assertEqual((repo / ".factory.toml").read_bytes(), repo_before)
        self.assertEqual(host.load(), registry)

    def test_add_records_existing_host(self) -> None:
        host.save({"hosts": {"ultron": {"ssh": "factory@ultron.example", "platform": "macos"}}})
        self.fake_ssh("factory@ultron.example")
        repo = self.repo(toml="")
        code, out = self.district("add", str(repo), "--host", "ultron")
        self.assertEqual(code, 0, out)
        self.assertEqual(host.load()["repo"]["acme/widgets"]["host"], "ultron")
        self.assertIn("acme/widgets: on host ultron", out)
        self.assertNotIn("install", self.calls("factory"))
        self.assertFalse(any("bootstrap" in call for call in self.calls("launchctl")))

    def test_add_remote_existing_path_is_checked_on_remote_host(self) -> None:
        target = "factory@ultron.example"
        host.save({"hosts": {"ultron": {"ssh": target, "platform": "macos"}}})
        transport, remote_home, commands = self.fake_remote_transport()
        repo = remote_home / "projects/widgets"
        repo.mkdir(parents=True)
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run([
            "git", "-C", str(repo), "remote", "add", "origin",
            "https://github.com/acme/widgets.git",
        ], check=True)
        original = '# keep this gate and its comment\n[[gate.check]]\nname = "tests"\nrun = ["python3", "-m", "unittest"]\n'
        (repo / ".factory.toml").write_text(original)
        runner = host.RemoteRunner("ultron", target, transport=transport)

        with mock.patch.object(host, "remote_runner", return_value=runner):
            add.main(["~/projects/widgets", "--host", "ultron", "--no-edit"])

        table = host.load()["repo"]["acme/widgets"]
        self.assertEqual(table["path"], "/Users/mike/projects/widgets")
        self.assertEqual(table["host"], "ultron")
        self.assertTrue(any(
            "os.path.exists" in command and "/Users/mike/projects/widgets/.git" in command
            for command in commands
        ))
        self.assertEqual((repo / ".factory.toml").read_text(), original)
        self.assertIn("init --labels-only", self.calls("factory"))
        self.assertNotIn("install", self.calls("factory"))
        self.assertFalse(any("bootstrap" in call for call in self.calls("launchctl")))
        remote_config = tomllib.loads((remote_home / ".config/factory/config.toml").read_text())
        self.assertEqual(remote_config["repo"]["acme/widgets"]["path"], "/Users/mike/projects/widgets")
        self.assertNotIn("host", remote_config["repo"]["acme/widgets"])

    def test_add_slug_with_remote_host_clones_on_that_host(self) -> None:
        target = "factory@ultron.example"
        host.save({"hosts": {"ultron": {
            "ssh": target,
            "platform": "macos",
            "root": "~/factories",
        }}})
        transport, remote_home, commands = self.fake_remote_transport()
        runner = host.RemoteRunner("ultron", target, transport=transport)

        with mock.patch.object(host, "remote_runner", return_value=runner):
            add.main(["mikeroySoft-org/benito-app", "--host", "ultron", "--no-edit"])

        clone = "gh repo clone mikeroySoft-org/benito-app /Users/mike/factories/benito-app"
        self.assertIn(clone, commands)
        table = host.load()["repo"]["mikeroysoft-org/benito-app"]
        self.assertEqual(table["path"], "/Users/mike/factories/benito-app")
        self.assertEqual(table["host"], "ultron")
        self.assertTrue((remote_home / "factories/benito-app/.factory.toml").exists())
        self.assertFalse((Path(os.environ["HOME"]) / "factories/benito-app").exists())
        self.assertFalse((Path.cwd() / "mikeroySoft-org/benito-app").exists())

    def test_add_remote_proposal_uses_local_editor(self) -> None:
        target = "factory@ultron.example"
        host.save({"hosts": {"ultron": {
            "ssh": target, "platform": "macos", "root": "~/factories",
        }}})
        transport, remote_home, commands = self.fake_remote_transport()
        runner = host.RemoteRunner("ultron", target, transport=transport)
        editor = self.bin / "local-editor"
        marker = self.tmp / "edited-path"
        editor.write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            "from pathlib import Path\n"
            f"assert os.environ['HOME'] == {os.environ['HOME']!r}\n"
            "proposal = Path(sys.argv[1])\n"
            "text = proposal.read_text()\n"
            "assert 'pytest' in text\n"
            "proposal.write_text(text.replace('\"pytest\"', '\"python3\", \"-m\", \"unittest\"'))\n"
            f"Path({str(marker)!r}).write_text(str(proposal))\n"
        )
        editor.chmod(0o755)

        with mock.patch.object(host, "remote_runner", return_value=runner), \
                mock.patch.dict(os.environ, {"EDITOR": str(editor)}), \
                mock.patch("builtins.input", return_value=""):
            code, out = self.district("add", "acme/widgets", "--host", "ultron")

        self.assertEqual(code, 0, out)
        proposal = remote_home / "factories/widgets/.factory.toml"
        self.assertEqual(tomllib.loads(proposal.read_text())["gate"]["check"][0]["run"],
                         ["python3", "-m", "unittest"])
        edited_path = Path(marker.read_text())
        self.assertFalse(edited_path.is_relative_to(remote_home))
        self.assertFalse(edited_path.exists())
        self.assertFalse(any(str(editor) in command for command in commands))
        self.assertEqual(host.load()["repo"]["acme/widgets"]["host"], "ultron")

    def test_add_remote_github_shaped_paths_are_not_clone_targets(self) -> None:
        target = "factory@ultron.example"
        host.save({"hosts": {"ultron": {
            "ssh": target, "platform": "macos", "root": "~/factories",
        }}})
        transport, remote_home, commands = self.fake_remote_transport()
        runner = host.RemoteRunner("ultron", target, transport=transport)
        relative = "go/src/github.com/acme/widgets"
        repo = remote_home / relative
        repo.mkdir(parents=True)
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                        "https://github.com/acme/widgets.git"], check=True)
        original = '[[gate.check]]\nname = "tests"\nrun = ["pytest"]\n'
        (repo / ".factory.toml").write_text(original)
        destination = f"/Users/mike/{relative}"
        for path in (f"~/{relative}", destination, f"./{relative}"):
            with self.subTest(path=path), \
                    mock.patch.object(host, "remote_runner", return_value=runner):
                before = host.path().read_bytes()
                code, out = self.district("add", path, "--host", "ultron", "--dry-run")
                self.assertEqual(code, 0, out)
                self.assertIn(f"path: {destination}", out)
                self.assertNotIn("would clone", out)
                self.assertEqual(host.path().read_bytes(), before)
                code, out = self.district("add", path, "--host", "ultron", "--no-edit")
                self.assertEqual(code, 0, out)
                self.assertEqual(host.load()["repo"]["acme/widgets"]["path"], destination)
        self.assertEqual((repo / ".factory.toml").read_text(), original)
        self.assertFalse((remote_home / "factories").exists())
        self.assertFalse(any(command.startswith("gh repo clone ") for command in commands))

    def test_add_remote_dry_run_prints_remote_destination_and_writes_nothing(self) -> None:
        target = "factory@ultron.example"
        host.save({"hosts": {"ultron": {
            "ssh": target,
            "platform": "macos",
            "root": "~/factories",
        }}})
        transport, remote_home, commands = self.fake_remote_transport()
        runner = host.RemoteRunner("ultron", target, transport=transport)
        registry_before = host.path().read_bytes()
        remote_before = {str(p.relative_to(remote_home)): p.read_bytes()
                         for p in remote_home.rglob("*") if p.is_file()}

        with mock.patch.object(host, "remote_runner", return_value=runner):
            code, out = self.district(
                "add", "mikeroySoft-org/benito-app", "--host", "ultron", "--dry-run",
            )

        self.assertEqual(code, 0, out)
        self.assertIn(
            "would clone mikeroySoft-org/benito-app -> /Users/mike/factories/benito-app",
            out,
        )
        self.assertNotIn("repo", host.load())
        self.assertFalse((remote_home / "factories").exists())
        self.assertFalse((remote_home / ".config").exists())
        self.assertFalse(any(command.startswith("gh repo clone ") for command in commands))
        self.assertEqual(host.path().read_bytes(), registry_before)
        self.assertEqual({str(p.relative_to(remote_home)): p.read_bytes()
                          for p in remote_home.rglob("*") if p.is_file()}, remote_before)
        self.assertFalse((Path(os.environ["HOME"]) / "dev").exists())

    def test_add_remote_url_uses_remote_clone_parent_and_detects_fork(self) -> None:
        target = "factory@ultron.example"
        transport, remote_home, commands = self.fake_remote_transport()
        # Retain the cloning stub while making fork detection return a parent.
        cases = self.bin / "gh.json"
        cases.write_text(json.dumps([["repo view *", json.dumps({
            "isFork": True, "parent": {"nameWithOwner": "upstream/widgets"},
        }), 0]]))
        runner = host.RemoteRunner("ultron", target, transport=transport)
        for index, (root, clone_dir, parent) in enumerate((
            ("~/factories", "~/ignored", "factories"),
            (None, "~/clones", "clones"),
            (None, "relative/clones", "relative/clones"),
        )):
            with self.subTest(root=root, clone_dir=clone_dir):
                table = {"ssh": target, "platform": "macos"}
                if root is not None:
                    table["root"] = root
                host.save({"hosts": {"ultron": table}, "defaults": {"clone_dir": clone_dir}})
                slug = f"acme/widgets{index}"
                url = f"https://github.com/{slug}.git"
                destination = f"/Users/mike/{parent}/widgets{index}"
                with mock.patch.object(host, "remote_runner", return_value=runner):
                    code, out = self.district("add", url, "--host", "ultron", "--no-edit")
                self.assertEqual(code, 0, out)
                self.assertIn(f"gh repo clone {url} {destination}", commands)
                self.assertEqual(host.load()["repo"][slug]["path"], destination)
                checkout = remote_home / parent / f"widgets{index}"
                config = tomllib.loads((checkout / ".factory.toml").read_text())
                self.assertEqual(config["repo"]["upstream"], "upstream")
                self.assertEqual(config["gate"]["check"][0]["run"], ["pytest"])
                upstream = subprocess.run(
                    ["git", "-C", str(checkout), "remote", "get-url", "upstream"],
                    check=True, capture_output=True, text=True,
                )
                self.assertEqual(upstream.stdout.strip(), "https://github.com/upstream/widgets.git")
                self.assertFalse((Path(os.environ["HOME"]) / parent).exists())
        self.assertNotIn("install", self.calls("factory"))

    def test_add_remote_missing_checkout_names_host_and_path(self) -> None:
        target = "factory@ultron.example"
        host.save({"hosts": {"ultron": {"ssh": target, "platform": "macos"}}})
        remote_home = self.fake_ssh(target)[target]
        missing = remote_home / "missing"
        code, out = self.district("add", str(missing), "--host", "ultron", "--no-edit")
        self.assertEqual(code, 1)
        self.assertIn("host ultron", out)
        self.assertIn(str(missing), out)
        self.assertNotIn("repo", host.load())

    def test_add_remote_unreachable_host_registers_nothing(self) -> None:
        target = "factory@ultron.example"
        host.save({"hosts": {"ultron": {"ssh": target, "platform": "macos"}}})

        self.fake_ssh(target, unreachable=(target,))
        code, out = self.district(
            "add", "mikeroySoft-org/benito-app", "--host", "ultron", "--no-edit",
        )

        self.assertEqual(code, 1)
        self.assertIn("host ultron unreachable", out)
        self.assertNotIn("repo", host.load())

    def test_add_rejects_unknown_host_before_touching_repo(self) -> None:
        repo = self.repo(toml="")
        code, out = self.district("add", str(repo), "--host", "ultron")
        self.assertEqual(code, 1)
        self.assertIn("ultron", out)
        self.assertEqual(host.load(), {})
        self.assertEqual(self.calls("factory"), [])

    def test_add_refuses_second_host_until_factory_supports_claims(self) -> None:
        repo = self.repo(toml="")
        registry = {
            "hosts": {"ultron": {"ssh": "factory@ultron.example", "platform": "macos"}},
            "repo": {"acme/widgets": {"path": str(repo), "dashboard": {"port": 8765}}},
        }
        host.save(registry)
        self.fake_ssh("factory@ultron.example")

        code, out = self.district("add", str(repo), "--host", "ultron")

        self.assertEqual(code, 1, out)
        self.assertIn("acme/widgets already runs on local", out)
        self.assertIn("https://github.com/mikeroySoft/factory/issues/722", out)
        self.assertEqual(host.load(), registry)
        self.assertEqual([c for c in self.calls("factory") if c != "claims --supported"], [])

        cases_path = self.bin / "factory.json"
        cases_path.write_text(json.dumps([["claims --supported", "host-claims 1\n", 0], *json.loads(cases_path.read_text())]))
        code, out = self.district("add", str(repo), "--host", "ultron")

        self.assertEqual(code, 0, out)
        table = host.load()["repo"]["acme/widgets"]
        self.assertEqual((table["hosts"], table["triage_host"], "host" in table), (["local", "ultron"], "local", False))
        self.assertEqual(table["host_name"], "local")
        self.assertNotIn("fleet", table)

    def test_bare_add_leaves_repo_on_its_remote_host(self) -> None:
        self.fake_ssh("factory@ultron.example")
        repo = self.repo(toml="")
        host.save({
            "hosts": {"ultron": {"ssh": "factory@ultron.example", "platform": "macos"}},
            "repo": {"acme/widgets": {"path": str(repo), "host": "ultron", "dashboard": {"port": 8765}}},
        })

        code, out = self.district("add", str(repo))

        self.assertNotIn(host.CLAIMS_ISSUE, out)
        table = host.load()["repo"]["acme/widgets"]
        self.assertEqual((table.get("host"), "hosts" in table), ("ultron", False), out)

    def test_basename_collision_refused(self) -> None:
        host.save({"repo": {"someone/widgets": {"path": "/elsewhere", "dashboard": {"port": 8765}}}})
        repo = self.repo(toml="")
        code, out = self.district("add", str(repo))
        self.assertEqual(code, 1)
        self.assertIn("factory-widgets", out)
        self.assertNotIn("acme/widgets", host.load()["repo"])

    def test_port_allocation_persists_above_highest(self) -> None:
        host.save({"repo": {"a/b": {"path": "/a", "dashboard": {"port": 8770}}}})
        repo = self.repo(toml="")
        code, out = self.district("add", str(repo))
        self.assertEqual(code, 0, out)
        self.assertEqual(host.load()["repo"]["acme/widgets"]["dashboard"]["port"], 8771)
        # an adopted port already taken by another repo is re-allocated
        other = self.repo("gadgets", toml="[dashboard]\nport = 8770\n", origin="git@github.com:acme/gadgets.git")
        self.stub("factory", ("doctor --json", json.dumps({**DOCTOR, "repo": "acme/gadgets"})))
        code, out = self.district("add", str(other))
        self.assertEqual(code, 0, out)
        self.assertEqual(host.load()["repo"]["acme/gadgets"]["dashboard"]["port"], 8772)

    def test_fork_parent_remote_under_another_name(self) -> None:
        self.stub("gh", ("repo view *", json.dumps({"isFork": True, "parent": {"nameWithOwner": "ROCm/widgets"}})))
        repo = self.repo(toml='[repo]\nupstream = "rocm"\n')
        subprocess.run(["git", "-C", str(repo), "remote", "add", "rocm", "https://github.com/ROCm/widgets.git"], check=True)
        code, out = self.district("add", str(repo))
        self.assertEqual(code, 0, out)
        self.assertIn("upstream remote `rocm`", out)
        remotes = subprocess.run(["git", "-C", str(repo), "remote"], capture_output=True, text=True).stdout.split()
        self.assertEqual(sorted(remotes), ["origin", "rocm"])

    def test_fork_occupied_upstream_name_aborts(self) -> None:
        self.stub("gh", ("repo view *", json.dumps({"isFork": True, "parent": {"nameWithOwner": "ROCm/widgets"}})))
        repo = self.repo(toml='[triage]\nmodel = "m"\n')
        subprocess.run(["git", "-C", str(repo), "remote", "add", "upstream", "https://github.com/someone/else.git"], check=True)
        code, out = self.district("add", str(repo))
        self.assertEqual(code, 1)
        self.assertIn("remote `upstream` is https://github.com/someone/else.git", out)
        self.assertEqual((repo / ".factory.toml").read_text(), '[triage]\nmodel = "m"\n')
        self.assertEqual(len(self.calls("factory")), 1)  # only the initial doctor

    def test_fork_adds_upstream_remote_when_missing(self) -> None:
        self.stub("gh", ("repo view *", json.dumps({"isFork": True, "parent": {"nameWithOwner": "ROCm/widgets"}})))
        repo = self.repo()
        (repo / "Cargo.toml").write_text("[package]\nname='w'\n")
        code, out = self.district("add", str(repo), "--no-edit", "--exclusive", "tests")
        self.assertEqual(code, 0, out)
        url = subprocess.run(["git", "-C", str(repo), "remote", "get-url", "upstream"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(url, "https://github.com/ROCm/widgets.git")
        doc = tomllib.loads((repo / ".factory.toml").read_text())
        self.assertEqual(doc["repo"], {"upstream": "upstream"})
        self.assertEqual([(c["name"], c["exclusive"]) for c in doc["gate"]["check"]], [("fmt", False), ("clippy", False), ("tests", True)])
        self.assertNotIn("triage", doc)

    def test_net_new_without_marker_writes_nothing(self) -> None:
        repo = self.repo()
        code, out = self.district("add", str(repo), "--no-edit")
        self.assertEqual(code, 1)
        self.assertIn("pass --check", out)
        self.assertFalse((repo / ".factory.toml").exists())
        self.assertEqual(host.load(), {})
        self.assertEqual(len(self.calls("factory")), 1)

    def test_check_flag_and_placeholder_refused(self) -> None:
        repo = self.repo()
        code, out = self.district("add", str(repo), "--no-edit", "--check", "tests=true")
        self.assertEqual(code, 1)
        self.assertIn("no [[gate.check]] with a real command", out)
        self.assertFalse((repo / ".factory.toml").exists())
        code, out = self.district("add", str(repo), "--no-edit", "--check", 'tests=sh -c "make check"')
        self.assertEqual(code, 0, out)
        doc = tomllib.loads((repo / ".factory.toml").read_text())
        self.assertEqual(doc["gate"]["check"][0]["run"], ["sh", "-c", "make check"])

    def test_workflow_checks_precede_and_suppress_marker_checks(self) -> None:
        repo = self.repo()
        workflows = repo / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (repo / "Cargo.toml").write_text("[package]\nname='w'\n")
        (workflows / "ci.yml").write_text(
            "jobs:\n"
            "  check:\n"
            "    steps:\n"
            "      - id: test\n"
            "        name: Tests\n"
            "        run: cargo test\n"
            "      - name: ignored action\n"
            "        uses: actions/checkout@v4\n"
            "      - run: |\n"
            "          cargo build --workspace\n"
            "          python scripts/check.py --self-test\n"
            "          echo nope\n"
            "          cargo test ${{ matrix.os }}\n"
            "          cargo fmt && cargo test\n"
            "          pytest --cov | tee coverage.txt\n"
            "          make test > output.log\n"
            "          python - <<PY\n"
        )
        (workflows / "lint.yaml").write_text(
            "steps:\n"
            "  - name: Lint Check!\n"
            "    run: ruff check .\n"
        )

        self.assertEqual(
            add.propose_checks(repo),
            [
                {"name": "tests", "run": ["cargo", "test"], "source": ".github/workflows/ci.yml:6"},
                {"name": "cargo-build", "run": ["cargo", "build", "--workspace"], "source": ".github/workflows/ci.yml:10"},
                {
                    "name": "python-scripts-check-py",
                    "run": ["python", "scripts/check.py", "--self-test"],
                    "source": ".github/workflows/ci.yml:11",
                },
                {"name": "lint-check", "run": ["ruff", "check", "."], "source": ".github/workflows/lint.yaml:3"},
                {"name": "fmt", "run": ["cargo", "fmt", "--check"], "source": "Cargo.toml"},
                {
                    "name": "clippy",
                    "run": ["cargo", "clippy", "--workspace", "--all-targets", "--", "-D", "warnings"],
                    "source": "Cargo.toml",
                },
            ],
        )

    def test_workflow_names_follow_run_without_leaking_across_steps(self) -> None:
        repo = self.repo()
        workflows = repo / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (repo / "Cargo.toml").write_text("[package]\nname='w'\n")
        (workflows / "ci.yml").write_text(
            "on:\n"
            "  push:\n"
            "    branches:\n"
            "    - main\n"
            "run: cargo outside\n"
            "jobs:\n"
            "  check:\n"
            "    steps:\n"
            "      - run: cargo test\n"
            "        name: Tests\n"
            "      - run: cargo build --workspace\n"
            "      - run: >\n"
            "          ruff check .\n"
            "        name: Lint Check!\n"
            "      - uses: actions/example@v1\n"
            "        with:\n"
            "          run: cargo nested\n"
            "          name: Not a step\n"
            "      - run: cargo test\n"
            "        name: Duplicate\n"
            "  other:\n"
            "    run: cargo outside-job\n"
            "    steps:\n"
            "    - run: python -m compileall .\n"
            "      env:\n"
            "        name: Not the step name\n"
        )
        checks = add.propose_checks(repo)
        self.assertEqual(checks[:4], [
            {"name": "tests", "run": ["cargo", "test"], "source": ".github/workflows/ci.yml:9"},
            {"name": "cargo-build", "run": ["cargo", "build", "--workspace"], "source": ".github/workflows/ci.yml:11"},
            {"name": "lint-check", "run": ["ruff", "check", "."], "source": ".github/workflows/ci.yml:13"},
            {"name": "python-m", "run": ["python", "-m", "compileall", "."], "source": ".github/workflows/ci.yml:24"},
        ])
        self.assertEqual([(check["name"], check["source"]) for check in checks[4:]],
                         [("fmt", "Cargo.toml"), ("clippy", "Cargo.toml")])

    def test_factory_failure_keeps_registry_for_resume(self) -> None:
        self.stub("factory", ("doctor --json", json.dumps(DOCTOR)), ("install", "boom\n", 1))
        repo = self.repo(toml="")
        code, out = self.district("add", str(repo))
        self.assertEqual(code, 1)
        self.assertIn("district apply acme/widgets", out)
        self.assertIn("acme/widgets", host.load()["repo"])

    def test_lift_keeps_other_bytes(self) -> None:
        text = "# head\n[gate]\nlock = '/l'  # host\ntimeout = 3\n[[gate.check]]\nname = 'a'\nrun = ['x']\n[workers]\ndefault = [\n  'omp',\n]\n[dashboard]\ntheme = 't'\n"
        new, lifted = add.lift(text)
        self.assertEqual(lifted, {"workers": {"default": ["omp"]}, "gate": {"lock": "/l"}})
        self.assertEqual(new, "# head\n[gate]\ntimeout = 3\n[[gate.check]]\nname = 'a'\nrun = ['x']\n[dashboard]\ntheme = 't'\n")
        with self.assertRaises(add.Refuse):
            add.lift("dashboard.port = 1\n")
        with self.assertRaises(add.Refuse):
            add.lift('[gate]\nlock = ' + "'''" + '\n/l' + "'''" + '\ntimeout = 1\n')

    def test_lift_moves_worker_wrap_and_manager(self) -> None:
        text = (
            "[worker_wrap]\ncommand = ['sandbox', 'run']\n"
            "[manager]\nmodel = 'qwen3:30b'\nrounds = 2\n"
            "[gate]\ntimeout = 3\n"
        )
        new, lifted = add.lift(text)
        self.assertEqual(lifted, {
            "worker_wrap": {"command": ["sandbox", "run"]},
            "manager": {"model": "qwen3:30b", "rounds": 2},
        })
        self.assertEqual(new, "[gate]\ntimeout = 3\n")

    def test_factory_contract_lists_match_current_factory(self) -> None:
        # Hardcoded against mikeroySoft/factory@bb37c85 until Factory exports a contract flag.
        self.assertEqual(set(add.HOST_TABLES), {
            "triage", "workers", "worker_wrap", "review", "manager", "install",
        })
        self.assertEqual(add.HOST_KEYS, {"dashboard": ("port",), "gate": ("lock",)})
        self.assertEqual(set(host.SHARED_TABLES) - {"gate"}, set(add.HOST_TABLES))
        self.assertEqual(metrics.FACTORY_LABELS, (
            "needs-viability", "needs-review", "needs-triage", "needs-info", "ready-for-agent",
            "ready-for-human", "chore", "wontfix-proposal", "initiative",
        ))
        self.assertNotIn("wontfix", metrics.FACTORY_LABELS)
        self.assertNotIn("factory-approved", metrics.FACTORY_LABELS)
        self.assertNotIn("factory-protected-override", metrics.FACTORY_LABELS)


class ApplyTest(DistrictCase):
    def test_apply_remote_dry_run_leaves_remote_files_untouched(self) -> None:
        homes = self.fake_ssh("factory@ultron.example", "factory@benito.example")
        configured = {}
        for name in ("ultron", "benito"):
            target = f"factory@{name}.example"
            configured[name] = {"ssh": target, "platform": "macos"}
            config = homes[target] / ".config/factory/config.toml"
            config.parent.mkdir(parents=True)
            config.write_bytes(b'# keep\r\n[manual]\r\ntoken = "secret-remote-value"\r\n')
        registry = {"hosts": configured, "repo": {"acme/widgets": {
            "path": "/srv/widgets", "hosts": ["ultron", "benito"], "triage_host": "ultron",
        }}}
        host.save(registry)
        before = {str(p): (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
                  for home in homes.values() for p in home.rglob("*") if p.is_file()}

        code, out = self.district("apply", "--dry-run")

        self.assertEqual(code, 0, out)
        for name in configured:
            config = homes[f"factory@{name}.example"] / ".config/factory/config.toml"
            self.assertIn(f"{name}: would replace {config}", out)
        self.assertEqual(out.count("would drop manual"), 2)
        self.assertNotIn("secret-remote-value", out)
        self.assertEqual(host.load(), registry)
        self.assertEqual({str(p): (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
                          for home in homes.values() for p in home.rglob("*") if p.is_file()}, before)
        self.assertEqual(self.calls("factory"), [])
        self.assertEqual(self.calls("launchctl"), [])

    def test_apply_remote_dry_run_previews_current_policy(self) -> None:
        target = "factory@ultron.example"
        home = self.fake_ssh(target)[target]
        config = home / ".config/factory/config.toml"
        config.parent.mkdir(parents=True)
        for age in (None, "48h", "0"):
            with self.subTest(min_package_age=age):
                registry = {"hosts": {"ultron": {"ssh": target, "platform": "macos"}},
                            "repo": {"acme/widgets": {"path": "/srv/widgets", "host": "ultron"}}}
                if age is not None:
                    registry["defaults"] = {"min_package_age": age, "install": {"env": {
                        "NPM_CONFIG_MIN_RELEASE_AGE": "1", "UV_EXCLUDE_NEWER": "PT24H",
                        "KEEP": "secret-retained-value",
                    }}}
                host.save(registry)
                config.write_text(host.tomli_w.dumps(host.remote_config(registry, "ultron")))
                before = {str(p): (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
                          for p in home.rglob("*") if p.is_file()}
                local_before = host.path().read_bytes()

                code, out = self.district("apply", "--dry-run")

                self.assertEqual(code, 0, out)
                self.assertIn(f"ultron: would replace {config}", out)
                if age == "0":
                    self.assertIn("would drop defaults.install.env.NPM_CONFIG_MIN_RELEASE_AGE, "
                                  "defaults.install.env.UV_EXCLUDE_NEWER", out)
                else:
                    self.assertNotIn("would drop", out)
                self.assertNotIn("secret-retained-value", out)
                self.assertEqual(host.path().read_bytes(), local_before)
                self.assertEqual({str(p): (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
                                  for p in home.rglob("*") if p.is_file()}, before)

    def register(self, failures: int = 0, **extra) -> Path:
        repo = self.repo(toml="")
        host.save({"repo": {"acme/widgets": {"path": str(repo), "dashboard": {"port": 8765}, **extra}}})
        self.stub("factory", ("doctor --json", json.dumps(DOCTOR)), ("dashboard --json", json.dumps(dashboard(failures))))
        return repo
    def test_concurrent_apply_exits_before_running_commands(self) -> None:
        import fcntl

        self.register()
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.tmp / "cache")}):
            lock_path = metrics.cache_dir().parent / "apply.lock"
            lock_path.parent.mkdir(parents=True)
            with lock_path.open("w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    self.assertEqual(apply.main([]), 1)
        self.assertEqual(stderr.getvalue(), f"district apply: another apply is running ({lock_path})\n")
        self.assertEqual(self.calls("factory"), [])
        self.assertFalse(any(call.startswith(("disable ", "enable ", "start ", "stop ", "restart "))
                             for call in self.calls("systemctl")))


    def test_registry_uses_current_factory_configuration(self) -> None:
        base = Path(os.environ["XDG_CONFIG_HOME"])
        for name in ("factory", "agent-factory"):
            registry = base / name / "config.toml"
            registry.parent.mkdir(parents=True, exist_ok=True)
            registry.write_text(f'[repo."acme/{name}"]\npath = "/tmp/{name}"\n')
        self.assertEqual(set(host.repos(host.load())), {"acme/factory"})

    def test_unknown_factory_host_fails_before_commands(self) -> None:
        host.save({"repo": {"acme/widgets": {"path": "/x", "host": "missing"}}})
        code, out = self.district("apply")
        self.assertEqual(code, 1)
        self.assertIn("acme/widgets", out)
        self.assertIn("missing", out)
        self.assertEqual(self.calls("factory"), [])
        self.assertFalse(any(call.startswith(("disable ", "enable ", "start ", "stop ", "restart "))
                             for call in self.calls("systemctl")))

    def test_remote_apply_writes_config_and_runs_factory_through_fake_ssh(self) -> None:
        target = "factory@ultron.example"
        home = self.fake_ssh(target)[target]
        repo = self.repo(toml="")
        host.save({
            "hosts": {"ultron": {"ssh": target, "platform": "macos"}},
            "repo": {"acme/widgets": {"path": str(repo), "host": "ultron", "dashboard": {"port": 8765}}},
        })

        code, out = self.district("apply")

        self.assertEqual(code, 0, out)
        self.assertIn("acme/widgets  0.2.0  doctor WARN(1)", out)
        remote = tomllib.loads((home / ".config/factory/config.toml").read_text())
        self.assertEqual(set(remote["repo"]), {"acme/widgets"})
        self.assertNotIn("host", remote["repo"]["acme/widgets"])
        self.assertTrue((home / "Library/LaunchAgents/factory-widgets.plist").exists())
        self.assertTrue(self.ssh_calls())
        self.assertTrue(all(call[:5] == [
            "-o", "BatchMode=yes", "-o", f"ConnectTimeout={host.SSH_CONNECT_TIMEOUT}", target,
        ] for call in self.ssh_calls()))

    def test_unreachable_host_fails_only_its_factories(self) -> None:
        dead, live = "factory@dead.example", "factory@ultron.example"
        homes = self.fake_ssh(dead, live, unreachable=(dead,))
        repos = {name: self.repo(name, toml="") for name in ("offline", "widgets")}
        host.save({
            "hosts": {
                "dead": {"ssh": dead, "platform": "macos"},
                "ultron": {"ssh": live, "platform": "macos"},
            },
            "repo": {
                "acme/offline": {"path": str(repos["offline"]), "host": "dead"},
                "acme/widgets": {"path": str(repos["widgets"]), "host": "ultron"},
            },
        })

        code, out = self.district("apply")

        self.assertEqual(code, 1, out)
        self.assertIn("acme/offline: host dead unreachable: ssh: connect to host", out)
        self.assertIn("acme/widgets  0.2.0  doctor WARN(1)", out)
        self.assertFalse((homes[dead] / ".config/factory/config.toml").exists())
        self.assertTrue((homes[live] / ".config/factory/config.toml").exists())

    def test_remote_reachable_host_failure_does_not_skip_later_hosts(self) -> None:
        broken, healthy = "factory@broken.example", "factory@healthy.example"
        homes = self.fake_ssh(broken, healthy)
        repos = {name: self.repo(name, toml="") for name in ("broken", "healthy")}
        # The host can be inspected, but its config destination cannot be created.
        (homes[broken] / ".config").write_text("not a directory")
        host.save({
            "hosts": {
                "broken": {"ssh": broken, "platform": "macos"},
                "healthy": {"ssh": healthy, "platform": "macos"},
            },
            "repo": {
                f"acme/{name}": {"path": str(repo), "host": name}
                for name, repo in repos.items()
            },
        })

        code, out = self.district("apply")

        self.assertEqual(code, 1, out)
        self.assertIn("acme/broken: host broken operation failed:", out)
        self.assertNotIn("unreachable", out)
        self.assertIn("acme/healthy  0.2.0  doctor WARN(1)", out)
        self.assertTrue((homes[healthy] / ".config/factory/config.toml").exists())

    def test_remote_unchanged_busy_units_still_run_doctor_and_failure_cap(self) -> None:
        target = "factory@ultron.example"
        self.fake_ssh(target)
        repo = self.repo(toml="")
        host.save({
            "hosts": {"ultron": {"ssh": target, "platform": "macos"}},
            "repo": {"acme/widgets": {"path": str(repo), "host": "ultron"}},
        })
        code, out = self.district("apply")
        self.assertEqual(code, 0, out)
        (self.bin / "launchctl.log").write_text("")
        launchctl = self.bin / "launchctl"
        launchctl.write_text(launchctl.read_text().replace(
            'print("state = exited")',
            'print("state = running" if label == "factory-widgets" else "state = exited")',
        ))

        code, out = self.district("apply")

        self.assertEqual(code, 0, out)
        self.assertNotIn("deferred", out)
        self.assertIn("acme/widgets  0.2.0  doctor WARN(1)", out)
        self.assertFalse(any(call.startswith(("bootout ", "bootstrap "))
                             for call in self.calls("launchctl")))
        cases = self.bin / "factory.json"
        cases.write_text(cases.read_text().replace(
            '\\"consecutive_failures\\": 0', '\\"consecutive_failures\\": 10',
        ))
        # A busy job reaching the failure cap is checked, but never killed.
        with mock.patch.object(apply, "DRAIN_TIMEOUT", 0.3):
            code, out = self.district("apply")
        self.assertEqual(code, 1, out)
        self.assertIn("still running after", out)
        self.assertNotIn("deferred", out)

    def test_remote_systemd_plan_compares_installed_units(self) -> None:
        target = "factory@linux.example"
        home = self.fake_ssh(target)[target]
        repo = self.repo(toml="")
        host.save({
            "hosts": {"linux": {"ssh": target, "platform": "linux"}},
            "repo": {"acme/widgets": {"path": str(repo), "host": "linux"}},
        })
        self.stub("factory", ("--version", "factory 0.2.0\n"),
                  ("doctor --json", json.dumps(DOCTOR)),
                  ("dashboard --json", json.dumps(dashboard())))
        self.render_installed_units()
        directory = home / ".config/systemd/user"
        directory.mkdir(parents=True)
        for suffix, body in (("service", f"[Service]\nEnvironment=PATH={os.environ['PATH']}\nExecStart={home}/.local/share/uv/tools/factory/bin/python -m factory dispatch\n"),
                             ("timer", "[Timer]\nOnUnitActiveSec=10min\n")):
            (directory / f"factory-widgets.{suffix}").write_text(body)
        self.stub("systemctl", ("is-active *.service", "activating\n"),
                  ("is-active *", "active\n"))

        code, out = self.district("apply")

        self.assertEqual(code, 0, out)
        self.assertIn("doctor WARN(1)", out)
        self.assertNotIn("deferred", out)
        self.assertFalse(any(call.startswith(("disable ", "enable "))
                             for call in self.calls("systemctl")))

    def test_remote_install_timeout_restores_timer_and_continues(self) -> None:
        target = "factory@ultron.example"
        home = self.fake_ssh(target)[target]
        repos = {name: self.repo(name, toml="") for name in ("slow", "later")}
        host.save({
            "hosts": {"ultron": {"ssh": target, "platform": "macos"}},
            "repo": {f"acme/{name}": {"path": str(repo), "host": "ultron"}
                     for name, repo in repos.items()},
        })
        code, out = self.district("apply")
        self.assertEqual(code, 0, out)
        factory = self.bin / "factory"
        factory.write_text(factory.read_text().replace(
            'if args in ("install", "install --print"):',
            'if args == "install" and pathlib.Path.cwd().name == "slow":\n'
            '    import time\n'
            '    (here / "slow-started").touch()\n'
            '    time.sleep(2)\n'
            '    (here / "slow-survived").touch()\n'
            'if args in ("install", "install --print"):',
        ))
        plist = home / "Library/LaunchAgents/factory-slow.plist"
        document = plistlib.loads(plist.read_bytes())
        document["StartInterval"] = 999
        plist.write_bytes(plistlib.dumps(document))
        (self.bin / "launchctl.log").write_text("")

        with mock.patch.object(apply, "DRAIN_TIMEOUT", 1.2):
            code, out = self.district("apply")

        self.assertEqual(code, 1, out)
        self.assertIn("acme/slow  0.2.0", out)
        self.assertIn("install: timed out after 1.2s", out)
        self.assertIn("acme/later  0.2.0", out)
        self.assertNotIn("unreachable", out)
        self.assertTrue((self.bin / "slow-started").exists())
        self.assertTrue(any(call.startswith("bootout ") and call.endswith("/factory-slow")
                            for call in self.calls("launchctl")))
        self.assertTrue(any(call.startswith("bootstrap ") and call.endswith("/factory-slow.plist")
                            for call in self.calls("launchctl")))
        time.sleep(2)
        self.assertFalse((self.bin / "slow-survived").exists(),
                         "the remote install kept running after the timer was restored")

    def test_remote_timeout_kills_detached_command_descendants(self) -> None:
        target = "factory@ultron.example"
        self.fake_ssh(target)
        runner = host.RemoteRunner("ultron", target)
        marker = self.tmp / "survived"
        child = f"import time; from pathlib import Path; time.sleep(2); Path({str(marker)!r}).touch()"
        parent = f"import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',{child!r}]); time.sleep(3)"
        started = time.monotonic()

        with self.assertRaises(subprocess.TimeoutExpired):
            runner([sys.executable, "-c", parent], timeout=1.2)

        self.assertLess(time.monotonic() - started, 1.8)
        time.sleep(2)
        self.assertFalse(marker.exists(), "remote descendants survived the SSH deadline")
        result = runner(["sh", "-c", "exit 124"], timeout=1.2)
        self.assertEqual(result.returncode, 124, "a command's own exit 124 is not a timeout")

    def test_remote_timeout_kills_children_after_their_parent_exits(self) -> None:
        target = "factory@ultron.example"
        self.fake_ssh(target)
        runner = host.RemoteRunner("ultron", target)
        marker = self.tmp / "survived"
        child = f"import time; from pathlib import Path; time.sleep(2); Path({str(marker)!r}).touch()"
        parent = f"import subprocess,sys; subprocess.Popen([sys.executable,'-c',{child!r}])"

        with self.assertRaises(subprocess.TimeoutExpired):
            runner([sys.executable, "-c", parent], timeout=1.2)

        time.sleep(2)
        self.assertFalse(marker.exists(), "orphaned remote child survived the deadline")

    def test_remote_timeout_preserves_partial_output_without_a_newline(self) -> None:
        target = "factory@ultron.example"
        self.fake_ssh(target)
        runner = host.RemoteRunner("ultron", target)
        script = (
            "import sys,time; print('output', end='', flush=True); "
            "print('diagnostic', end='', file=sys.stderr, flush=True); time.sleep(2)"
        )

        with self.assertRaises(subprocess.TimeoutExpired) as raised:
            runner([sys.executable, "-c", script], timeout=1.2)

        self.assertEqual(raised.exception.output, "output")
        self.assertIn("diagnostic", raised.exception.stderr)


    def test_remote_smoke_uses_each_units_baked_path(self) -> None:
        target = "factory@ultron.example"
        self.fake_ssh(target)
        repo = self.repo(toml="")
        host.save({
            "hosts": {"ultron": {"ssh": target, "platform": "macos"}},
            "repo": {"acme/widgets": {"path": str(repo), "host": "ultron"}},
        })
        good = self.tmp / "unit-bin"
        good.mkdir()
        (good / "unit-helper").write_text("#!/bin/sh\nexit 0\n")
        for binary in ("gh", "factory", "uv", "python3", "git"):
            (good / binary).write_text("#!/bin/sh\nexec unit-helper\n")
        for exe in good.iterdir():
            exe.chmod(0o755)
        factory = self.bin / "factory"
        factory.write_text(factory.read_text().replace(
            '"EnvironmentVariables": {"PATH": os.environ["PATH"]}',
            f'"EnvironmentVariables": {{"PATH": {str(good)!r}}}',
        ))

        code, out = self.district("apply")

        self.assertEqual(code, 0, out)
        self.assertIn("smoke OK: gh, factory --version under 2 unit(s)", out)

    def test_remote_install_normalizes_the_remote_service_path(self) -> None:
        target = "factory@ultron.example"
        home = self.fake_ssh(target)[target]
        wrapper = home / ".local/bin"
        tools = home / ".local/share/mise/installs/python/3/bin"
        wrapper.mkdir(parents=True, exist_ok=True)
        tools.mkdir(parents=True)
        raw = f"{wrapper}:{tools}:{os.environ['PATH']}"
        config = self.tmp / "ssh.json"
        payload = json.loads(config.read_text())
        payload["targets"][target]["path"] = raw
        config.write_text(json.dumps(payload))
        repo = self.repo(toml="")
        host.save({
            "hosts": {"ultron": {"ssh": target, "platform": "macos"}},
            "repo": {"acme/widgets": {"path": str(repo), "host": "ultron"}},
        })

        code, out = self.district("apply")

        self.assertEqual(code, 0, out)
        document = plistlib.loads((home / "Library/LaunchAgents/factory-widgets.plist").read_bytes())
        self.assertEqual(document["EnvironmentVariables"]["PATH"],
                         host.service_path(raw, home=home))


    def test_npm_day_conversion_and_policy_env(self) -> None:
        self.assertEqual((apply.npm_days("24h"), apply.npm_days("36h"), apply.npm_days("1h"), apply.npm_days("3d")), (1, 2, 1, 3))
        self.assertEqual(apply.hours("90min"), 1.5)
        self.assertEqual([apply.uv_exclude_newer(a) for a in ("24h", "2d", "120min", "90min", "1.5d", "0.4s")],
                         ["PT24H", "PT48H", "PT2H", "PT5400S", "PT36H", "PT1S"])
        envs = []
        for at in (datetime(2026, 10, 7, 12, tzinfo=timezone.utc), datetime(2026, 10, 7, 13, tzinfo=timezone.utc)):
            data = {"defaults": {"min_package_age": "24h"}}
            with mock.patch.object(apply, "now", return_value=at):
                status, _ = apply.policy(data)
            envs.append(data["defaults"]["install"]["env"])
        self.assertEqual(envs[0], envs[1])
        self.assertEqual(status, "policy 24h (npm 1d, uv PT24H)")
        with self.assertRaises(SystemExit):
            apply.hours("soon")
        self.register()
        code, out = self.district("apply")
        self.assertEqual(code, 0, out)
        env = host.load()["defaults"]["install"]["env"]
        self.assertEqual(env["NPM_CONFIG_MIN_RELEASE_AGE"], "1")
        self.assertEqual(env["UV_EXCLUDE_NEWER"], "PT24H")
        self.assertIn("policy 24h", out)
        self.assertIn("drift: .github/ISSUE_TEMPLATE/agent_task.md", out)
        data = host.load()
        data["defaults"]["min_package_age"] = "0"
        host.save(data)
        self.district("apply")
        self.assertNotIn("env", host.load()["defaults"]["install"])

    def test_install_nonzero_is_fail_row(self) -> None:
        self.register()
        self.stub("factory", ("install", "units: nope\n", 1), ("doctor --json", json.dumps(DOCTOR)), ("dashboard --json", json.dumps(dashboard())))
        code, out = self.district("apply")
        self.assertEqual(code, 1)
        self.assertIn("FAIL install: units: nope", out)

    def test_smoke_checks_installed_units_under_their_path(self) -> None:
        self.register()
        good = self.tmp / "good"
        good.mkdir()
        for name in ("gh", "factory"):
            (good / name).write_text("#!/bin/sh\necho ok\n")
            (good / name).chmod(0o755)
        _, baseline = self.district("apply")
        host.unit_dir().mkdir(parents=True, exist_ok=True)
        for unit in ("factory-widgets.service", "factory-widgets-dashboard.service"):
            (host.unit_dir() / unit).write_text(f"[Service]\nEnvironment=PATH={good}\nExecStart=x\n")
        code, out = self.district("apply")
        self.assertEqual(code, 0, out)
        self.assertEqual(out.splitlines()[-1], "smoke OK: gh, factory --version under 2 unit(s)")

        bad = self.tmp / "bad"
        bad.mkdir()
        (bad / "gh").write_text("#!/bin/sh\nwhile :; do :; done\n")  # the recursing mise wrapper never returns
        (bad / "factory").write_text("#!/bin/sh\necho broken >&2\nexit 2\n")
        for exe in bad.iterdir():
            exe.chmod(0o755)
        (host.unit_dir() / "factory-widgets-dashboard.service").write_text(f"[Service]\nEnvironment=PATH={bad}\nExecStart=x\n")
        (good / "factory").write_text("#!/nonexistent/python\n")  # passes shutil.which, Popen raises OSError
        with mock.patch.object(apply, "SMOKE_TIMEOUT", 0.3):
            code, out = self.district("apply")
        self.assertEqual(code, 1, out)
        self.assertIn("smoke FAIL factory-widgets-dashboard.service: gh --version timed out after 0.3s", out)
        self.assertIn("smoke FAIL factory-widgets-dashboard.service: factory --version exited 2: broken", out)
        self.assertIn("smoke FAIL factory-widgets.service: factory --version: [Errno 2]", out)
        self.assertNotIn("smoke FAIL factory-widgets.service: gh", out)
        self.assertNotIn("smoke OK", out)

    def test_remote_smoke_uses_installed_unit_path(self) -> None:
        unit_bin = self.tmp / "unit-bin"
        unit_bin.mkdir()
        for name in ("gh", "factory"):
            executable = unit_bin / name
            executable.write_text(f'#!/bin/sh\n[ "$PATH" = "{unit_bin}" ]\n')
            executable.chmod(0o755)

        def transport(argv, **kwargs):
            return subprocess.run(
                argv[7], shell=True, executable="/bin/sh", text=True, capture_output=True,
                timeout=kwargs.get("timeout"), input=kwargs.get("input"),
            )

        runner = host.RemoteRunner("ultron", "factory@ultron.example", transport=transport)
        loaded = mock.Mock(loaded=True, environment={"PATH": str(unit_bin)})
        backend = mock.Mock()
        backend.status.side_effect = lambda name: mock.Mock(loaded=False) if "-dashboard" in name else loaded

        self.assertEqual(apply.smoke(["acme/widgets"], backend, run_cmd=runner), (1, []))


    def test_failure_cap(self) -> None:
        self.register(failures=9)
        code, out = self.district("apply")
        self.assertEqual(code, 0, out)
        self.assertNotIn("disabled_at", host.load()["repo"]["acme/widgets"])
        self.stub("factory", ("doctor --json", json.dumps(DOCTOR)), ("dashboard --json", json.dumps(dashboard(10))))
        code, out = self.district("apply")
        self.assertEqual(code, 1)
        self.assertIn("disable --now factory-widgets.timer", self.calls("systemctl"))
        table = host.load()["repo"]["acme/widgets"]
        self.assertIn("10 consecutive failed passes", table["disabled_reason"])
        self.assertTrue(table["disabled_at"])
        # second apply: no install (would re-enable), still nonzero
        (self.bin / "factory.log").unlink()
        self.stub("systemctl", ("is-active *.timer", "inactive\n"), ("is-active *", "inactive\n"))
        code, out = self.district("apply")
        self.assertEqual(code, 1)
        self.assertNotIn("install", self.calls("factory"))
        self.assertIn("DISABLED since", out)
        # --reset: failed hand run keeps the cap
        self.stub("systemctl", ("start *", "", 1), ("is-active *", "inactive\n"))
        code, out = self.district("apply", "--reset", "acme/widgets")
        self.assertEqual(code, 1)
        self.assertIn("timer stays disabled", out)
        self.assertIn("disabled_at", host.load()["repo"]["acme/widgets"])
        # --reset: successful hand run clears it and install re-enables the timer
        (self.bin / "factory.log").unlink()
        self.stub("systemctl", ("start *", "", 0), ("is-active *.service", "inactive\n"), ("is-active *", "active\n"))
        self.stub("factory", ("doctor --json", json.dumps(DOCTOR)), ("dashboard --json", json.dumps(dashboard(0))))
        code, out = self.district("apply", "--reset", "widgets")
        self.assertEqual(code, 0, out)
        self.assertNotIn("disabled_at", host.load()["repo"]["acme/widgets"])
        self.assertIn("start factory-widgets.service", self.calls("systemctl"))
        self.assertIn("install", self.calls("factory"))

    def test_reset_reports_a_timer_disabled_by_a_prior_apply(self) -> None:
        self.register(disabled_at="2026-11-01T20:00:00+00:00",
                      disabled_reason="10 consecutive failed passes (cap 10)")
        host.unit_dir().mkdir(parents=True)
        (host.unit_dir() / "factory-widgets.timer").write_text("[Timer]\nOnUnitActiveSec=10min\n")
        tool, _ = host.factory_tool_paths()
        (host.unit_dir() / "factory-widgets.service").write_text(
            f"[Service]\nEnvironment=PATH={os.environ['PATH']}\nExecStart={tool}/bin/python -m factory dispatch\n")
        self.render_installed_units()
        marker = self.bin / "factory-widgets.timer.disabled"
        marker.touch()

        code, output = self.district("apply", "--reset", "widgets")

        self.assertEqual(code, 0, output)
        self.assertFalse(marker.exists())
        self.assertNotIn("disabled_at", host.load()["repo"]["acme/widgets"])
        receipt = install_state.read_record()["last_apply"]
        self.assertEqual(receipt["disabled"], [])
        self.assertEqual(receipt["reenabled"], ["factory-widgets.timer"])
        code, output = self.district("install-state")
        self.assertEqual(code, 0, output)
        self.assertIn("WARNING: last apply re-enabled factory-widgets.timer", output)

    def test_units_unchanged_on_launchd_backend(self) -> None:
        backend = host.service_backend(
            {"platform": "macos"}, run=mock.Mock(), home=self.tmp / "home", uid=501,
            raw_path=os.environ["PATH"],
        )
        name = "factory-widgets.plist"
        body = "<?xml version=\"1.0\"?>\n<plist><dict/></plist>\n"
        backend.agent_dir.mkdir(parents=True)
        (backend.agent_dir / name).write_text(body)

        self.assertFalse(apply._units_changed("widgets", f"# {name}\n{body}\n", backend))

    def test_units_changed_on_launchd_backend(self) -> None:
        backend = host.service_backend(
            {"platform": "macos"}, run=mock.Mock(), home=self.tmp / "home", uid=501,
            raw_path=os.environ["PATH"],
        )
        name = "factory-widgets.plist"
        backend.agent_dir.mkdir(parents=True)
        (backend.agent_dir / name).write_text("<plist><dict/></plist>\n")

        self.assertTrue(apply._units_changed(
            "widgets", f"# {name}\n<plist><dict><key>StartInterval</key><integer>600</integer></dict></plist>\n\n", backend,
        ))

    def test_per_repo_change_drains_only_the_changed_repo(self) -> None:
        roots = {name: self.repo(name) for name in ("alpha", "beta")}
        host.save({"repo": {f"acme/{name}": {"path": str(root)} for name, root in roots.items()}})
        host.unit_dir().mkdir(parents=True)
        service = f"[Service]\nEnvironment=PATH={os.environ['PATH']}\nExecStart={host.factory_tool_paths()[0]}/bin/python -m factory dispatch\n"
        timer = "[Timer]\nOnUnitActiveSec=10min\n"
        for name in roots:
            unit = host.unit_name(name)
            installed = service.replace("dispatch", "dispatch --old") if name == "alpha" else service
            (host.unit_dir() / f"{unit}.service").write_text(installed)
            (host.unit_dir() / f"{unit}.timer").write_text(timer)

        real_run = apply.run

        def render(argv, **kwargs):
            if argv == [str(host.factory_tool_paths()[1]), "install", "--print"]:
                unit = host.unit_name(Path(kwargs["cwd"]).name)
                output = f"# {unit}.service\n{service}\n# {unit}.timer\n{timer}\n"
                return subprocess.CompletedProcess(argv, 0, output, "")
            return real_run(argv, **kwargs)

        self.stub("systemctl",
                  ("is-active factory-beta.service", "activating\n"),
                  ("is-active *.service", "inactive\n"),
                  ("is-active *", "active\n"))
        with mock.patch.object(apply, "run", side_effect=render):
            code, out = self.district("apply")

        self.assertEqual(code, 0, out)
        calls = self.calls("systemctl")
        self.assertIn("disable --now factory-alpha.timer", calls)
        self.assertIn("enable --now factory-alpha.timer", calls)
        self.assertNotIn("disable --now factory-beta.timer", calls)
        self.assertNotIn("enable --now factory-beta.timer", calls)

    def test_unchanged_units_still_converge_an_inactive_timer(self) -> None:
        root = self.register()
        host.unit_dir().mkdir(parents=True)
        service = f"[Service]\nEnvironment=PATH={os.environ['PATH']}\nExecStart={host.factory_tool_paths()[0]}/bin/python -m factory dispatch\n"
        timer = "[Timer]\nOnUnitActiveSec=10min\n"
        (host.unit_dir() / "factory-widgets.service").write_text(service)
        (host.unit_dir() / "factory-widgets.timer").write_text(timer)
        rendered = f"# factory-widgets.service\n{service}\n# factory-widgets.timer\n{timer}\n"
        self.stub(
            "factory",
            ("install --print", rendered),
            ("install", ""),
            ("doctor --json", json.dumps(DOCTOR)),
            ("dashboard --json", json.dumps(dashboard())),
        )
        factory = self.bin / "factory"
        factory.write_text(factory.read_text().replace(
            "for pat, out, rc in",
            'if args == "install": (here / "installed").touch()\nfor pat, out, rc in',
        ))
        systemctl = self.bin / "systemctl"
        systemctl.write_text(systemctl.read_text().replace(
            "for pat, out, rc in",
            'if argv[:2] == ["--user", "is-active"] and argv[2] == "factory-widgets.timer":\n'
            '    active = (here / "installed").exists()\n'
            '    sys.stdout.write("active\\n" if active else "inactive\\n")\n'
            '    sys.exit(0 if active else 3)\n'
            "for pat, out, rc in",
        ))

        code, out = self.district("apply")

        self.assertEqual(code, 0, out)
        self.assertFalse(any(call.startswith("disable ") for call in self.calls("systemctl")))

    def timer_state_apply(self, states: dict[str, str], *, engine: bool = False,
                          install_starts_timer: bool = True, handland: str = "",
                          services: dict[str, str] | None = None):
        """Apply changed units through a stateful backend and verified fake uv tool."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.tmp)))
        repos = {}
        for timer in states:
            name = timer.removeprefix("factory-").removesuffix(".timer")
            path = root / name
            path.mkdir()
            repos[f"acme/{name}"] = {"path": str(path)}
        old, new = "b" * 40, "a" * 40
        data = {"repo": repos}
        if engine:
            data["defaults"] = {
                "factory_ref": "main",
                "factory_track_branch": True,
                "engine_idle_timeout": "1s",
                "engine": {"ref": "main", "sha": old},
            }
        host.save(data)
        tool, factory_cli = host.factory_tool_paths()
        receipt_path = tool / "uv-receipt.toml"
        receipt_path.write_text(f'[tool]\nrequirements = [{{name="factory", rev="{old}"}}]\n')

        backend = mock.Mock()
        backend.configuration.return_value = {"platform": "linux", "executable": "systemctl"}
        services = services or {}
        backend.factory_units.return_value = {
            f"factory-{Path(table['path']).name}{suffix}"
            for table in repos.values() for suffix in (".service", ".timer")
        } | set(services)
        backend.definitions_changed.return_value = True
        backend.is_active.side_effect = lambda name, **_: services.get(name, states.get(name, "inactive"))
        backend.status.return_value = mock.Mock(loaded=False, unit_file_state="enabled")
        backend.enable.side_effect = lambda name, enabled=True, **_: (
            states.update({name: "active" if enabled else "inactive"})
            or subprocess.CompletedProcess([], 0, "", "")
        )
        backend.stop.side_effect = lambda name, **_: (
            states.update({name: "inactive"}) or subprocess.CompletedProcess([], 0, "", "")
        )
        backend.pause_timer.side_effect = lambda name, **_: (
            states.update({name: "inactive"}) or subprocess.CompletedProcess([], 0, "", "")
        )
        backend.resume_timer.side_effect = lambda name, **_: (
            states.update({name: "active"}) or subprocess.CompletedProcess([], 0, "", "")
        )
        commands, during_install = [], []

        def run_cmd(argv, **kwargs):
            commands.append(argv)
            if argv[:2] == ["/usr/bin/env", "-i"]:
                return host.run(argv, **kwargs)
            output = ""
            if argv == [str(factory_cli), "install", "--print"]:
                name = Path(kwargs["cwd"]).name
                unit = f"factory-{name}"
                output = (
                    f"# {unit}.service\n[Service]\n"
                    f"Environment=PATH={os.environ['PATH']}\n"
                    f"ExecStart={tool}/bin/python -m factory dispatch\n"
                    f"# {unit}.timer\n[Timer]\nOnUnitActiveSec=10min\n"
                )
            elif argv == [str(factory_cli), "install"]:
                timer = f"factory-{Path(kwargs['cwd']).name}.timer"
                during_install.append((timer, states[timer]))
                if install_starts_timer:
                    states[timer] = "active"
            elif argv[:4] == ["uv", "tool", "install", "--force"]:
                revision = re.search(r"@([0-9a-f]{40})(?:\[|$)", argv[5])[1]
                receipt_path.write_text(
                    f'[tool]\nrequirements = [{{name="factory", rev="{revision}"}}]\n')
            elif argv == [str(factory_cli), "--version"]:
                output = "factory 0.2.0\n"
            elif argv == ["factory", "doctor", "--json"]:
                output = json.dumps(DOCTOR)
            elif argv == ["factory", "dashboard", "--json"]:
                output = json.dumps(dashboard())
            elif argv[0] == "systemctl" and "list-units" in argv and handland:
                output = f"handland-4242-pr7-20.service loaded {handland} running Hand gate\n"
            return subprocess.CompletedProcess(argv, 0, output, "")

        with mock.patch.object(apply, "_resolve_engine", return_value=(
                 "https://github.com/acme/factory.git", "acme/factory", "main", new)), \
             mock.patch.object(install_state, "timer_states", side_effect=lambda *_: {
                 timer: {"active": state} for timer, state in states.items()}), \
             mock.patch.object(install_state, "load_releases", return_value=install_state.unknown_releases()):
            record = install_state.ApplyRun.start()
            _, code, _ = apply._apply_host(
                data, "local", repos,
                argparse.Namespace(upgrade=None, reset=None, allow_downgrade=True),
                record, "OK", context=(run_cmd, backend),
            )
            record.finish(code)
        return install_state.read_record()["last_apply"], backend, commands, during_install

    def test_changed_units_keep_an_operator_stopped_timer_stopped(self) -> None:
        timer = "factory-widgets.timer"
        states = {timer: "inactive"}

        receipt, backend, commands, _ = self.timer_state_apply(states)

        self.assertEqual(states[timer], "inactive")
        self.assertEqual(commands.count([str(host.factory_tool_paths()[1]), "install"]), 1)
        self.assertNotIn(timer, receipt["reenabled"])
        self.assertIn(timer, receipt["stopped"])
        backend.enable.assert_not_called()  # stopped, not disabled
        backend.start.assert_not_called()

    def test_changed_units_reenable_a_timer_that_was_running(self) -> None:
        timer = "factory-widgets.timer"
        states = {timer: "active"}

        receipt, backend, _, during = self.timer_state_apply(states, install_starts_timer=False)

        self.assertEqual(during, [(timer, "inactive")])
        self.assertEqual(states[timer], "active")
        self.assertIn(timer, receipt["disabled"])
        self.assertIn(timer, receipt["reenabled"])
        backend.start.assert_not_called()

    def test_engine_change_restores_each_timer_to_its_prior_state(self) -> None:
        states = {"factory-alpha.timer": "active", "factory-beta.timer": "inactive"}

        receipt, _, commands, _ = self.timer_state_apply(states, engine=True)

        self.assertEqual(states, {"factory-alpha.timer": "active", "factory-beta.timer": "inactive"})
        self.assertTrue(any(argv[:4] == ["uv", "tool", "install", "--force"] for argv in commands))
        self.assertEqual(host.load()["defaults"]["engine"]["sha"], "a" * 40)
        self.assertEqual(receipt["reenabled"], ["factory-alpha.timer"])

    def test_engine_swap_defers_while_a_factory_service_is_busy(self) -> None:
        for state in ("active", "activating", "deactivating"):
            with self.subTest(state=state):
                states = {"factory-alpha.timer": "active", "factory-beta.timer": "inactive"}
                worker = "factory-unregistered-worker.service"
                receipt, _, commands, _ = self.timer_state_apply(
                    states, engine=True, services={worker: state}, install_starts_timer=False)

                self.assertFalse(any(argv[:3] == ["uv", "tool", "install"] for argv in commands))
                self.assertEqual(host.load()["defaults"]["engine"]["sha"], "b" * 40)
                self.assertEqual(receipt["deferred"][0]["target"], "engine")
                self.assertIn(worker, receipt["deferred"][0]["reason"])
                self.assertEqual(states, {"factory-alpha.timer": "active", "factory-beta.timer": "inactive"})

    def test_active_handland_unit_does_not_block_engine_swap(self) -> None:
        for state in ("active", "activating", "deactivating"):
            with self.subTest(state=state):
                states = {"factory-alpha.timer": "active", "factory-beta.timer": "inactive"}
                receipt, _, commands, _ = self.timer_state_apply(
                    states, engine=True, handland=state, install_starts_timer=False)

                self.assertTrue(any(argv[:3] == ["uv", "tool", "install"] for argv in commands))
                self.assertEqual(host.load()["defaults"]["engine"]["sha"], "a" * 40)
                self.assertEqual(receipt["deferred"], [])
                self.assertEqual(states, {"factory-alpha.timer": "active", "factory-beta.timer": "inactive"})

    def test_apply_refuses_multi_host_repo_until_factory_supports_claims(self) -> None:
        repo = self.repo(toml="")
        host.save({
            "defaults": {"factory_ref": "main", "factory_track_branch": True},
            "hosts": {"ultron": {"ssh": "factory@ultron.example", "platform": "macos"}},
            "repo": {"acme/widgets": {"path": str(repo), "hosts": ["local", "ultron"], "triage_host": "local"}},
        })
        self.fake_ssh("factory@ultron.example")

        code, out = self.district("apply")

        self.assertEqual(code, 1, out)
        self.assertIn("acme/widgets lists several hosts", out)
        self.assertIn("https://github.com/mikeroySoft/factory/issues/722", out)
        self.assertEqual([c for c in self.calls("uv") if "install" in c], [])
        self.assertEqual([c for c in self.calls("factory") if c != "claims --supported"], [])
        self.assertFalse(any("factory install" in " ".join(call) for call in self.ssh_calls()))

    def test_apply_reports_unreachable_fleet_host_as_unreachable(self) -> None:
        repo = self.repo(toml="")
        host.save({
            "defaults": {"factory_ref": "main", "factory_track_branch": True},
            "hosts": {"ultron": {"ssh": "factory@ultron.example", "platform": "macos"}},
            "repo": {"acme/widgets": {"path": str(repo), "hosts": ["local", "ultron"], "triage_host": "local"}},
        })

        def probe(data, name):
            if name == "ultron":
                raise host.RemoteHostError("ultron", "ssh: connect refused")
            return True

        with mock.patch.object(host, "claims_supported", side_effect=probe), \
                mock.patch.object(apply, "_apply_host") as applied:
            code, out = self.district("apply")

        self.assertEqual(code, 1, out)
        self.assertIn("acme/widgets lists several hosts, but host ultron unreachable: ssh: connect refused", out)
        self.assertNotIn("does not coordinate ticket claims", out)
        applied.assert_not_called()

    def test_single_host_repo_apply_never_touches_fleet_hosts(self) -> None:
        """#134 'single-host repos: no behavior change': `district apply SLUG` for a repo off the
        fleet neither probes, syncs, nor reconciles the engine on the fleet hosts, even with --upgrade."""
        host.save({
            "defaults": {"factory_ref": "main", "factory_track_branch": True},
            "hosts": {name: {"ssh": f"factory@{name}.example", "platform": "macos"} for name in ("ultron", "benito")},
            "repo": {
                "acme/widgets": {"path": "/srv/widgets", "hosts": ["ultron", "benito"], "triage_host": "ultron"},
                "acme/solo": {"path": str(self.repo(toml=""))},
            },
        })
        for argv in (("apply", "acme/solo"), ("apply", "acme/solo", "--upgrade")):
            with self.subTest(argv=argv):
                applied = []

                def apply_host(data, name, targets, args, record, status, engine_result=None, context=None):
                    applied.append((name, sorted(targets), engine_result, context))
                    return [], 0, (0, [])

                with mock.patch.object(host, "claims_supported") as probed, \
                        mock.patch.object(apply, "_host_context") as built, \
                        mock.patch.object(apply, "reconcile_fleet_engine") as reconciled, \
                        mock.patch.object(apply, "_apply_host", side_effect=apply_host):
                    code, out = self.district(*argv)

                self.assertEqual(code, 0, out)
                self.assertEqual(applied, [("local", ["acme/solo"], None, None)])
                probed.assert_not_called()
                built.assert_not_called()
                reconciled.assert_not_called()


    def fleet_apply(self, context, reconcile=None):
        """`district apply` on a local+ultron repo with claims supported; `context` replaces _host_context
        and `reconcile`, if given, is reconcile_fleet_engine's side effect."""
        repo = self.repo(toml="")
        host.save({
            "defaults": {"factory_ref": "main", "factory_track_branch": True},
            "hosts": {"ultron": {"ssh": "factory@ultron.example", "platform": "macos"}},
            "repo": {"acme/widgets": {"path": str(repo), "hosts": ["local", "ultron"], "triage_host": "local"}},
        })
        applied = []

        def apply_host(data, name, targets, args, record, status, engine_result=None, context=None):
            applied.append((name, engine_result, context))
            return [], 0, (0, [])

        with mock.patch.object(host, "claims_supported", return_value=True), \
                mock.patch.object(apply, "_host_context", side_effect=context) as built, \
                mock.patch.object(apply, "reconcile_fleet_engine", return_value="unchanged",
                                  side_effect=reconcile) as reconciled, \
                mock.patch.object(apply, "_apply_host", side_effect=apply_host):
            code, out = self.district("apply")
        return code, out, built, reconciled, applied

    def test_apply_reports_fleet_engine_remote_failure_as_a_held_row(self) -> None:
        """#134 round 4: a host dropping inside the fleet engine step is an `engine fleet … held`
        row with exit 1, and every host still gets its repos applied."""
        def drop(*_args):
            raise host.RemoteHostError("ultron", "ssh: connect to host ultron.example port 22: Connection refused")

        code, out, _, reconciled, applied = self.fleet_apply(
            lambda data, name: (f"run-{name}", f"backend-{name}"), reconcile=drop)

        self.assertEqual(code, 1, out)
        reconciled.assert_called_once()
        self.assertIn("engine fleet (local, ultron) held: host ultron unreachable: ssh: connect to host ultron.example", out)
        self.assertNotIn("Traceback", out)
        self.assertEqual(sorted(name for name, _, _ in applied), ["local", "ultron"])


    OLD, NEW = "0" * 40, "a" * 40

    def run_fleet(self, ultron_spec: tuple, benito_spec: tuple):
        """reconcile_fleet_engine over fake ultron/benito; a spec is (resolves, install_rc[, ci_rc[, busy[, drop]]]),
        where ssh to that host exits 255 on any command containing `drop`."""
        old, new = self.OLD, self.NEW

        def runner(name: str, resolves: str, install_rc: int, log: list[str],
                   ci_rc: int = 0, busy: bool = False, drop: str | None = None) -> host.RemoteRunner:
            installed = [old]
            def transport(argv, **_kwargs):
                command = remote_command(argv)
                parts = shlex.split(command)
                if parts[1:3] == ["-c", host.REMOTE_DEADLINE]:
                    command = parts[-1]
                log.append(command)
                if drop and drop in command:
                    return subprocess.CompletedProcess(argv, 255, "", f"ssh: connect to host {name}.example port 22: Connection refused")
                if "Path.home()" in command:
                    home = self.tmp / name
                    out = json.dumps({"home": str(home), "config_home": str(home / ".config"),
                                      "data_home": str(home / ".local/share"),
                                      "tool_dir": str(home / ".local/share/uv/tools"),
                                      "tool_bin": str(home / ".local/bin"), "path": "/usr/bin", "uid": 501})
                    return subprocess.CompletedProcess(argv, 0, out + "\n", "")
                if "json.dumps([" in command and ".resolve()" in command:
                    parts = shlex.split(command)
                    return subprocess.run([sys.executable, *parts[1:]], capture_output=True, text=True,
                                          input=_kwargs.get("input"), timeout=_kwargs["timeout"])
                if "git ls-remote --exit-code" in command:
                    return subprocess.CompletedProcess(argv, 0, f"{resolves}\trefs/heads/main\n", "")
                if "uv-receipt.toml" in command:
                    return subprocess.CompletedProcess(argv, 0,
                        f'[tool]\nrequirements = [{{name="factory",git="https://github.com/mikeroySoft/factory?rev={installed[0]}"}}]\n', "")
                if command.startswith("gh api ") and "/compare/" in command:
                    return subprocess.CompletedProcess(argv, 0, '{"status":"ahead"}', "")
                if command.startswith("gh api ") and "/commits?" in command:
                    return subprocess.CompletedProcess(argv, 0, "[]", "")
                if command.startswith("gh api "):
                    if ci_rc:
                        return subprocess.CompletedProcess(argv, ci_rc, "", "gh: not logged in")
                    out = json.dumps([{"total_count": 1, "check_runs": [{"status": "completed", "conclusion": "success"}]}])
                    return subprocess.CompletedProcess(argv, 0, out, "")
                if command.startswith("uv tool install"):
                    if f"@{new}" in command and install_rc:
                        return subprocess.CompletedProcess(argv, install_rc, "", "install broke")
                    installed[0] = new if f"@{new}" in command else old
                return subprocess.CompletedProcess(argv, 0, "", "")
            return host.RemoteRunner(
                name, f"factory@{name}.example", transport=with_remote_python(transport))

        def run_fleet(ultron: tuple, benito: tuple):
            host.save({
                "defaults": {"factory_ref": "main", "factory_track_branch": True, "engine_idle_timeout": "30min"},
                "hosts": {
                    name: {"ssh": f"factory@{name}.example",
                           "engine": {"ref": "main", "sha": old}}
                    for name in ("ultron", "benito")
                },
                "repo": {"acme/widgets": {"path": "/srv/widgets", "hosts": ["ultron", "benito"], "triage_host": "ultron"}},
            })
            clock = [0.0]
            def backend(busy: bool):
                unit = mock.Mock()
                unit.configuration.return_value = {"platform": "linux"}
                def active(name, **kwargs):
                    if busy and name.endswith(".service"):
                        clock[0] = 1800
                        return "activating"
                    return "inactive"
                unit.is_active.side_effect = active
                unit.status.return_value = mock.Mock(loaded=False)
                unit.factory_units.return_value = set()
                unit.resume_timer.return_value = subprocess.CompletedProcess([], 0, "", "")
                return unit

            logs = {"ultron": [], "benito": []}
            data = host.load()
            contexts = {
                name: (runner(name, spec[0], spec[1], logs[name], *spec[2:]),
                       backend(spec[3] if len(spec) > 3 else False),
                       {"acme/widgets": data["repo"]["acme/widgets"]})
                for name, spec in (("ultron", ultron), ("benito", benito))
            }
            out = io.StringIO()
            with contextlib.redirect_stdout(out), mock.patch.object(apply.time, "monotonic", side_effect=lambda: clock[0]):
                result = apply.reconcile_fleet_engine(data, None, contexts)
            installs = {name: [c.split("@")[-1].split()[0][:1] for c in log if c.startswith("uv tool install")]
                        for name, log in logs.items()}
            engines = {name: host.load()["hosts"][name]["engine"]["sha"] for name in logs}
            return result, installs, engines, out.getvalue()

        return run_fleet(ultron_spec, benito_spec)

    def test_multi_host_repo_pins_same_engine_sha_on_every_host(self) -> None:
        old, new, other = self.OLD, self.NEW, "b" * 40
        run_fleet = self.run_fleet

        with mock.patch.object(host, "sync_remote_config"):
            result, installs, engines, out = run_fleet((new, 0), (new, 0))
            self.assertEqual(result, "applied", out)
            self.assertEqual(installs, {"ultron": ["a"], "benito": ["a"]})
            self.assertEqual(engines, {"ultron": new, "benito": new})

            result, installs, engines, out = run_fleet((new, 0), (other, 0))
            self.assertEqual(result, "failed", out)
            self.assertEqual(installs, {"ultron": [], "benito": []})
            self.assertEqual(engines, {"ultron": old, "benito": old})
            self.assertIn("resolves differently (ultron aaaaaaaaaaaa, benito bbbbbbbbbbbb)", out)

            result, installs, engines, out = run_fleet((new, 0), (new, 1))
            self.assertEqual(result, "failed", out)
            self.assertEqual(installs, {"ultron": ["a", "0"], "benito": ["a", "0"]})
            self.assertEqual(engines, {"ultron": old, "benito": old})
            self.assertIn("held by benito (failed)", out)
            self.assertIn("rolled back ultron", out)

    def test_multi_host_engine_checks_every_host_before_installing_any(self) -> None:
        old, new = self.OLD, self.NEW
        with mock.patch.object(host, "sync_remote_config"):
            result, installs, engines, out = self.run_fleet((new, 0), (new, 0, 0, True))
            self.assertEqual(result, "deferred", out)
            self.assertEqual(installs, {"ultron": [], "benito": []})
            self.assertEqual(engines, {"ultron": old, "benito": old})
            self.assertIn("held by benito", out)

            result, installs, engines, out = self.run_fleet((new, 0), (new, 0, 1))
            self.assertEqual(installs, {"ultron": [], "benito": []})
            self.assertEqual(engines, {"ultron": old, "benito": old})

    def test_fleet_host_dropping_mid_install_rolls_back_moved_hosts(self) -> None:
        """#134 round 4: ssh to benito exits 255 during its install, after ultron moved. The fleet
        names benito as the blocker and puts ultron back instead of escaping with a traceback."""
        old, new = self.OLD, self.NEW
        with mock.patch.object(host, "sync_remote_config"):
            result, installs, engines, out = self.run_fleet((new, 0), (new, 0, 0, False, f"@{new}"))
        self.assertEqual(result, "failed", out)
        self.assertEqual(installs, {"ultron": ["a", "0"], "benito": ["a", "0"]})
        self.assertEqual(engines, {"ultron": old, "benito": old})
        self.assertIn("host benito unreachable", out)
        self.assertIn("rolled back ultron", out)

    def test_fleet_host_dropping_during_rollback_is_reported_stuck(self) -> None:
        old, new = self.OLD, self.NEW
        with mock.patch.object(host, "sync_remote_config"):
            result, installs, engines, out = self.run_fleet((new, 0, 0, False, f"@{old}"), (new, 1))
        self.assertEqual(result, "failed", out)
        self.assertEqual(engines, {"ultron": new, "benito": old})
        self.assertIn("held by benito (failed)", out)
        self.assertIn("FAIL could not roll back ultron", out)
        self.assertIn("host ultron unreachable", out)

    def test_fleet_host_dropping_before_any_install_holds_every_host(self) -> None:
        old, new = self.OLD, self.NEW
        for drop in ("git ls-remote", "gh api "):
            with self.subTest(drop=drop), mock.patch.object(host, "sync_remote_config"):
                result, installs, engines, out = self.run_fleet((new, 0), (new, 0, 0, False, drop))
                self.assertEqual(result, "failed", out)
                self.assertEqual(installs, {"ultron": [], "benito": []})
                self.assertEqual(engines, {"ultron": old, "benito": old})
                self.assertIn("benito", out)
                self.assertIn("host benito unreachable", out)
                self.assertIn("every host keeps its engine", out)



    def test_upgrade_defers_when_factory_service_starts_during_timer_window(self) -> None:
        old, new = "0" * 40, "a" * 40
        self.register()
        self.units("widgets")
        data = host.load()
        data["defaults"] = {
            "factory_ref": "main",
            "engine_idle_timeout": "1s",
            "engine": {"ref": "main", "sha": old},
        }
        host.save(data)
        tool, _ = host.factory_tool_paths()
        (tool / "uv-receipt.toml").write_text(
            f'[tool]\nrequirements = [{{name="factory", rev="{old}"}}]\n')
        record = install_state.ApplyRun.start()
        real_run = apply.run
        backend = host.service_backend()
        real_active = backend.is_active

        def target_revision(argv, **kwargs):
            if argv[:3] == ["git", "ls-remote", "--exit-code"]:
                return subprocess.CompletedProcess(argv, 0, f"{new}\trefs/heads/main\n", "")
            if argv[:4] == ["gh", "api", "--paginate", "--slurp"]:
                checks = [{"total_count": 1, "check_runs": [
                    {"status": "completed", "conclusion": "success"},
                ]}]
                return subprocess.CompletedProcess(argv, 0, json.dumps(checks), "")
            if argv[:2] == ["gh", "api"] and "/compare/" in argv[2]:
                return subprocess.CompletedProcess(argv, 0, '{"status":"ahead"}', "")
            return real_run(argv, **kwargs)

        def service_started_after_pause(name, **kwargs):
            if (name == "factory-widgets.service"
                    and (self.bin / "factory-widgets.timer.disabled").exists()):
                return "active"
            return real_active(name, **kwargs)

        backend.is_active = mock.Mock(side_effect=service_started_after_pause)
        with mock.patch.object(apply, "run", side_effect=target_revision):
            result = apply.upgrade(host.load(), "main", record=record, backend=backend)

        self.assertEqual(result, "deferred")
        self.assertFalse(any(call.startswith("tool install ") for call in self.calls("uv")))
        self.assertEqual(record.disabled, {"factory-widgets.timer"})
        self.assertEqual(record.reenabled, {"factory-widgets.timer"})
        self.assertFalse((self.bin / "factory-widgets.timer.disabled").exists())
        engine = host.load()["defaults"]["engine"]
        self.assertEqual(engine["target"], new)
        self.assertEqual(engine["sha"], old)


    def test_upgrade_rejects_invalid_factory_extras_before_changes(self) -> None:
        self.register()
        data = host.load()
        data["defaults"] = {"factory_repo": "https://github.com/mikeroySoft/factory"}
        host.save(data)
        self.stub("systemctl", ("is-active *.service", "inactive\n"), ("is-active *", "active\n"))
        invalid = ("atlas", [1], [""], ["bad extra"], ["-atlas"], ["atlas-"])
        for extras in invalid:
            with self.subTest(extras=extras):
                data = host.load()
                data.setdefault("defaults", {})["factory_extras"] = extras
                host.save(data)
                code, _ = self.district("apply", "--upgrade")
                self.assertEqual(code, 1)
        calls = self.calls("systemctl")
        self.assertFalse(any(call.startswith(("disable ", "enable ", "restart ")) for call in calls))
        self.assertFalse(any(call.startswith("tool install ") for call in self.calls("uv")))



class StatusTest(DistrictCase):
    def test_parity_rows_ride_on_their_repo_entry(self) -> None:
        repo = self.repo(toml="")
        host.save({"repo": {"acme/widgets": {"path": str(repo), "dashboard": {"port": 8765}}}})
        drift = {"status": "WARN", "label": "parity acme/widgets engine", "detail": "local: aaaaaaa; ultron: bbbbbbb"}
        with mock.patch.object(doctor, "parity_by_slug", return_value={"acme/widgets": [drift]}):
            _code, out = self.district("status", "--json")
            _code, text = self.district("status")
        same = {"status": "PASS", "label": "parity acme/widgets", "detail": "local, ultron: same engine, worker CLIs and models"}
        with mock.patch.object(doctor, "parity_by_slug", return_value={"acme/widgets": [same]}):
            _code, passing = self.district("status")
        self.assertIn("PASS  parity acme/widgets: local, ultron: same engine, worker CLIs and models", passing)

        report = json.loads(out)
        self.assertEqual(report["acme/widgets"]["parity"], [drift])
        self.assertNotIn("parity", report)
        self.assertIn("WARN  parity acme/widgets engine: local: aaaaaaa; ultron: bbbbbbb", text)

    def test_failed_observation_preserves_runtime_and_project_context(self) -> None:
        repo = self.repo(toml="")
        host.save({"repo": {"acme/widgets": {"path": str(repo), "dashboard": {"port": 8765}}}})
        self.stub("factory", ("dashboard --json", "{not json"))
        code, out = self.district("status", "--json")
        e = json.loads(out)["acme/widgets"]
        self.assertEqual((code, e["operating_state"], e["observation"], e["findings"]), (2, "unknown", "unavailable", []))
        partial = dashboard(errors=["github: rate limited"])
        partial["dispatcher"]["service_active"] = True
        self.stub("factory", ("dashboard --json", json.dumps(partial)))
        code, out = self.district("status", "--json")
        e = json.loads(out)["acme/widgets"]
        self.assertEqual((code, e["operating_state"], e["observation"], e["findings"]), (2, "running", "partial", []))
        code, out = self.district("status")
        self.assertEqual(code, 2, out)
        self.assertIn("running", out)
        self.assertIn("rate limited", out)

    def test_rel_time(self) -> None:
        at = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(status.rel("2026-09-03T12:07:00Z", at), "in 7m")
        self.assertEqual(status.rel("2026-09-03T09:00:00Z", at), "3h ago")
        self.assertEqual(status.rel(None, at), "-")

    def test_operational_columns_and_json_cap(self) -> None:
        repo = self.repo(toml="")
        table = {"path": str(repo), "dashboard": {"port": 8765}}
        host.save({"repo": {"acme/widgets": table}})
        code, out = self.district("status")
        self.assertEqual(code, 2, out)  # Legacy snapshots lack execution telemetry.
        repo_header = next(line for line in out.splitlines() if line.startswith("repo"))
        self.assertIn("operating", repo_header)
        self.assertIn("execution", repo_header)
        code, out = self.district("status", "--json")
        e = json.loads(out)["acme/widgets"]
        self.assertEqual((e["assessment"], e["execution_state"], e["metrics"], e["error"]), ("unknown", "unknown", None, None))
        self.assertNotIn("health", e)
        self.assertNotIn("reasons", e)
        table.update(disabled_at="2026-09-03T00:00:00Z", disabled_reason="10 consecutive failed passes (cap 10)")
        host.save({"repo": {"acme/widgets": table}})
        code, out = self.district("status", "--json")
        e = json.loads(out)["acme/widgets"]
        self.assertEqual((code, e["operating_state"], e["assessment"]), (1, "capped", "attention"))

    def test_empty_json_is_machine_readable(self) -> None:
        code, out = self.district("status", "--json")
        self.assertEqual((code, json.loads(out)), (0, {}))

    def test_status_reports_release_drift_for_every_registered_host(self) -> None:
        ultron, benito = "factory@ultron.example", "factory@benito.example"
        homes = self.fake_ssh(ultron, benito)
        (homes[benito] / ".local/share/uv/tools/factory/uv-receipt.toml").write_text(
            '[tool]\nrequirements = [{name="factory", rev="' + "1" * 40 + '"}]\n')
        host.save({"hosts": {
            "ultron": {"ssh": ultron, "platform": "macos"},
            "benito": {"ssh": benito, "platform": "macos"},
        }})

        code, out = self.district("status", "--json")

        engines = json.loads(out)["engines"]
        self.assertEqual(code, 1, out)
        self.assertEqual(set(engines), {"ultron", "benito"})
        self.assertEqual(engines["ultron"], {
            "assessment": "normal",
            "installed": {"sha": "0" * 40, "ref": "v0.2.0"},
            "latest": {"tag": "v0.2.0", "sha": "0" * 40},
            "error": None,
        })
        self.assertEqual(engines["benito"]["assessment"], "attention")
        self.assertEqual(engines["benito"]["installed"], {"sha": "1" * 40, "ref": None})
        self.assertIn(
            "api --paginate --slurp repos/mikeroySoft/factory/releases?per_page=100",
            self.calls("gh"),
        )
        text_code, text = self.district("status")
        self.assertEqual(text_code, 1, text)
        self.assertRegex(text, r"ultron\s+normal\s+000000000000 \(v0\.2\.0\)")
        self.assertRegex(text, r"benito\s+attention\s+111111111111")

    def test_mixed_local_remote_and_unreachable_host(self) -> None:
        live, dead = "factory@ultron.example", "factory@dead.example"
        self.fake_ssh(live, dead)
        repos = {name: self.repo(name, toml="") for name in ("local", "remote", "offline")}
        host.save({
            "hosts": {
                "ultron": {"ssh": live, "platform": "macos"},
                "dead": {"ssh": dead, "platform": "linux"},
            },
            "repo": {
                "acme/local": {"path": str(repos["local"])},
                "acme/remote": {"path": str(repos["remote"]), "host": "ultron"},
                "acme/offline": {"path": str(repos["offline"]), "host": "dead"},
            },
        })
        _, first_out = self.district("status", "--json")
        first_seen = json.loads(first_out)["acme/offline"]["host_last_seen"]
        self.assertIsNotNone(first_seen)
        ssh_config = self.tmp / "ssh.json"
        config = json.loads(ssh_config.read_text())
        config["unreachable"] = [dead]
        ssh_config.write_text(json.dumps(config))

        code, out = self.district("status", "--json")

        entries = json.loads(out)
        self.assertEqual(code, 2, out)
        self.assertEqual(set(entries), {"engines", "acme/local", "acme/remote", "acme/offline"})
        self.assertEqual(set(entries["engines"]), {"local", "ultron", "dead"})
        self.assertEqual(entries["engines"]["local"]["assessment"], "normal")
        self.assertEqual(entries["engines"]["ultron"]["assessment"], "normal")
        self.assertEqual(entries["engines"]["dead"]["assessment"], "unknown")
        self.assertEqual(entries["acme/local"]["host"], "local")
        self.assertEqual(entries["acme/remote"]["host"], "ultron")
        self.assertEqual(entries["acme/remote"]["host_state"], "reachable")
        self.assertEqual(entries["acme/offline"]["host"], "dead")
        self.assertEqual(entries["acme/offline"]["host_state"], "unreachable")
        self.assertIsNotNone(entries["acme/offline"]["host_last_seen"])
        self.assertIn("Connection refused", entries["acme/offline"]["host_error"])

        text_code, text = self.district("status")
        self.assertEqual(text_code, 2, text)
        self.assertIn("host", text.splitlines()[0])
        self.assertRegex(text, r"acme/local\s+local")
        self.assertRegex(text, r"acme/remote\s+ultron")
        self.assertIn("dead (unreachable; last seen ", text)
        self.assertNotIn("last seen never", text)

        report_code, report_text = self.district("report")
        self.assertEqual(report_code, 2, report_text)
        self.assertIn("- Host: dead (unreachable; last seen ", report_text)
        self.assertNotIn("last seen never", report_text)

    def test_remote_probe_timeout_marks_host_unreachable(self) -> None:
        data = {
            "hosts": {"slow": {"ssh": "factory@slow.example", "platform": "linux"}},
            "repo": {"acme/widgets": {"path": "/x", "host": "slow"}},
        }
        timeout = subprocess.TimeoutExpired(["ssh"], status.COLLECTION_TIMEOUT)
        with mock.patch.object(host, "remote_runner",
                               return_value=mock.Mock(side_effect=timeout)):
            entries = status.fleet(data)

        self.assertEqual(entries["acme/widgets"]["host_state"], "unreachable")
        self.assertIn("timed out", entries["acme/widgets"]["host_error"])


    def test_unknown_factory_host_fails_before_collection(self) -> None:
        host.save({"repo": {"acme/widgets": {"path": "/x", "host": "missing"}}})
        code, out = self.district("status")
        self.assertEqual(code, 1)
        self.assertIn("acme/widgets", out)
        self.assertIn("missing", out)
        self.assertEqual(self.calls("factory"), [])

    def test_nonzero_snapshot_with_usable_local_facts(self) -> None:
        repo = self.repo(toml="")
        host.save({"repo": {"acme/widgets": {"path": str(repo)}}})
        snap = dashboard(errors=["github: unavailable"])
        snap["dispatcher"]["service_active"] = True
        self.stub("factory", ("dashboard --json", json.dumps(snap), 1))
        code, out = self.district("status", "--json")
        e = json.loads(out)["acme/widgets"]
        self.assertEqual((code, e["operating_state"], e["findings"]), (2, "running", []))

    def test_partial_snapshot_and_missing_factory_are_observation_gaps(self) -> None:
        repo = self.repo(toml="")
        host.save({"repo": {"acme/widgets": {"path": str(repo)}}})
        for snap in ({}, {"dispatcher": None, "config": [], "metrics": None, "tickets": None}):
            self.stub("factory", ("dashboard --json", json.dumps(snap)))
            code, out = self.district("status")
            self.assertEqual(code, 2, out)
            self.assertIn("unknown", out)
        with mock.patch("district.status.run", side_effect=FileNotFoundError("factory missing")):
            code, out = self.district("status", "--json")
        e = json.loads(out)["acme/widgets"]
        self.assertEqual((code, e["operating_state"], e["observation"], e["findings"]), (2, "unknown", "unavailable", []))

    def three(self) -> None:
        host.save({"repo": {s: {"path": str(self.tmp)} for s in ("acme/a", "acme/b", "acme/c")}})

    def test_slug_collects_only_selected(self) -> None:
        self.three()
        snap = mock.Mock(side_effect=lambda slug, table, timeout=None: {"slug": slug, "error": "down"})
        with mock.patch.object(status, "snapshot", snap):
            code, out = self.district("status", "--json", "--slug", "acme/b")
            report = json.loads(out)
            self.assertEqual([key for key in report if key != "engines"], ["acme/b"], out)
            self.assertEqual(set(report["engines"]), {"local"})
            self.assertEqual([c.args[0] for c in snap.call_args_list], ["acme/b"])
            code, out = self.district("status", "--slug", "acme/c", "--slug", "acme/a")
        self.assertEqual(
            [line.split()[0] for line in out.splitlines() if line.startswith("acme/")],
            ["acme/c", "acme/a"],
        )

    def test_unhealthy_omits_healthy(self) -> None:
        self.three()
        real = health.classify
        fake = lambda slug, sources, table: {**real(slug, sources, table), "assessment": "normal" if slug == "acme/a" else "attention"}  # noqa: E731
        with mock.patch.object(health, "classify", fake):
            code, out = self.district("status", "--json", "--unhealthy")
            report = json.loads(out)
            self.assertEqual((code, sorted(set(report) - {"engines"})), (1, ["acme/b", "acme/c"]))
            code, out = self.district("status", "--unhealthy", "--slug", "acme/a")
        self.assertEqual(code, 0, out)
        self.assertEqual(out.splitlines()[-1], "no unhealthy repositories")

    def test_unknown_slug_is_named(self) -> None:
        self.three()
        with mock.patch.object(status, "snapshot") as snap:
            code, out = self.district("status", "--json", "--slug", "acme/b", "--slug", "acme/nope")
        self.assertNotEqual(code, 0)
        self.assertIn("acme/nope", out)
        snap.assert_not_called()

    def test_gh_auth_failure_is_one_host_level_failure(self) -> None:
        repo = self.repo(toml="")
        host.save({"repo": {"acme/widgets": {"path": str(repo)}, "acme/gadgets": {"path": str(repo)}}})
        code, out = self.district("status")
        self.assertEqual(code, 2, out)
        self.assertNotIn("gh auth", out)
        self.assertNotIn("host", json.loads(self.district("status", "--json")[1]))
        self.stub("gh", ("auth status", "github.com\n  X Failed to log in to github.com account x (default)\n  - The token in default is invalid.\n", 1))
        code, out = self.district("status")
        self.assertEqual(code, 1, out)
        self.assertEqual(out.count("gh auth"), 1, out)
        self.assertIn("FAIL  gh auth: - The token in default is invalid.", out)
        code, out = self.district("status", "--json")
        report = json.loads(out)
        self.assertEqual(code, 1)
        self.assertEqual(report["host"], {"status": "FAIL", "label": "gh auth", "detail": "- The token in default is invalid."})
        self.assertEqual(set(report) - {"host", "engines"}, {"acme/widgets", "acme/gadgets"})
        self.assertEqual(self.calls("gh").count("auth status"), 4)

    def test_gh_auth_failure_survives_empty_and_filtered_fleets(self) -> None:
        self.three()
        detail = "HTTP 401: the token in default is invalid"
        self.stub("gh", ("auth status", f"earlier stderr line\n{detail}\n", 1))
        gh = self.bin / "gh"
        gh.write_text(gh.read_text().replace("sys.stdout.write(out)",
                      'sys.stdout.write("irrelevant stdout\\n"); sys.stderr.write(out)'))
        real = health.classify
        fake = lambda slug, sources, table: {**real(slug, sources, table), "assessment": "normal"}  # noqa: E731
        with mock.patch.object(health, "classify", fake):
            for filters in (["--slug", "acme/b"], ["--unhealthy"], ["--unhealthy", "--slug", "acme/a"], []):
                if not filters:
                    host.save({})
                for mode in ([], ["--json"]):
                    with self.subTest(filters=filters, mode=mode):
                        before = self.calls("gh").count("auth status")
                        code, out = self.district("status", *filters, *mode)
                        self.assertEqual(code, 1, out)
                        self.assertEqual(self.calls("gh").count("auth status"), before + 1)
                        self.assertEqual(out.count(detail), 1, out)
                        if mode:
                            report = json.loads(out)
                            self.assertEqual(report["host"], {"status": "FAIL", "label": "gh auth", "detail": detail})
                            expected = {"acme/b"} if filters == ["--slug", "acme/b"] else set()
                            self.assertEqual(set(report) - {"host", "engines"}, expected)
                        else:
                            self.assertEqual(out.splitlines()[0], f"  FAIL  gh auth: {detail}")
                            if "--unhealthy" in filters:
                                self.assertEqual(out.splitlines()[-1], "no unhealthy repositories")
                            elif not filters:
                                self.assertEqual(out.splitlines()[1], "no repositories registered (district add)")


class RmTest(DistrictCase):
    def test_rm_removes_units_and_entry(self) -> None:
        repo = self.repo(toml="")
        host.save({"repo": {"acme/widgets": {"path": str(repo), "dashboard": {"port": 8765}}}})
        self.units("acme/widgets")
        self.stub("systemctl", ("is-active *", "active\n"))
        code, out = self.district("rm", "widgets")
        self.assertEqual(code, 1)
        self.assertIn("running a pass", out)
        self.stub("systemctl", ("is-active *", "inactive\n"), ("show *", "not-found\n"))
        code, out = self.district("rm", "widgets")
        self.assertEqual(code, 0, out)
        self.assertEqual(list(host.unit_dir().glob("factory-*")), [])
        self.assertEqual(host.load(), {})
        self.assertTrue((repo / ".factory.toml").exists())
        calls = self.calls("systemctl")
        self.assertLess(calls.index("disable --now factory-widgets.timer"), calls.index("daemon-reload"))

    def test_rm_removes_units_on_every_listed_host(self) -> None:
        repo = self.repo(toml="")
        registry = {
            "hosts": {"ultron": {"ssh": "factory@ultron.example", "platform": "macos"}},
            "repo": {"acme/widgets": {"path": str(repo), "hosts": ["local", "ultron"], "triage_host": "local",
                                      "dashboard": {"port": 8765}}},
        }
        host.save(registry)
        self.units("acme/widgets")
        self.stub("systemctl", ("is-active *", "inactive\n"), ("show *", "not-found\n"))
        remote = mock.Mock()
        remote.status.return_value = mock.Mock(loaded=False)
        local_backend = host.service_backend
        synced = []

        def backend(target=None, run=None):
            return local_backend() if target is None else remote

        with mock.patch.object(host, "service_backend", side_effect=backend), \
                mock.patch.object(host, "remote_runner", return_value=mock.Mock()), \
                mock.patch.object(host, "sync_remote_config", side_effect=lambda data, name, runner: synced.append(
                    (name, data.get("repo", {})))):
            remote.is_active.return_value = "active"
            code, out = self.district("rm", "widgets")
            self.assertEqual(code, 1, out)
            self.assertIn("running a pass on ultron", out)
            self.assertTrue((host.unit_dir() / "factory-widgets.timer").exists())
            self.assertEqual(host.load(), registry)

            remote.is_active.return_value = "inactive"
            code, out = self.district("rm", "widgets")

        self.assertEqual(code, 0, out)
        self.assertEqual(list(host.unit_dir().glob("factory-*")), [])
        remote.remove.assert_any_call("factory-widgets")
        remote.remove.assert_any_call("factory-widgets-dashboard")
        self.assertEqual(synced, [("ultron", {})])
        self.assertNotIn("repo", host.load())

    def test_remote_factory_removes_launchd_agents_and_registry_entry(self) -> None:
        target = "factory@ultron.example"
        home = self.fake_ssh(target)[target]
        repo = self.repo(toml="")
        host.save({
            "hosts": {"ultron": {"ssh": target, "platform": "macos"}},
            "repo": {"acme/widgets": {"path": str(repo), "host": "ultron"}},
        })
        code, applied = self.district("apply")
        self.assertEqual(code, 0, applied)

        code, out = self.district("rm", "widgets")

        self.assertEqual(code, 0, out)
        self.assertNotIn("repo", host.load())
        self.assertFalse((home / "Library/LaunchAgents/factory-widgets.plist").exists())
        self.assertFalse((home / "Library/LaunchAgents/factory-widgets-dashboard.plist").exists())
        remote = tomllib.loads((home / ".config/factory/config.toml").read_text())
        self.assertNotIn("repo", remote)
        self.assertIn("removed acme/widgets", out)

    def test_unknown_remote_host_is_a_district_error(self) -> None:
        host.save({"repo": {"acme/widgets": {"path": "/x", "host": "missing"}}})

        code, out = self.district("rm", "widgets")

        self.assertEqual(code, 1)
        self.assertIn("acme/widgets: host 'missing' is not defined in [hosts]", out)



class DoctorTest(DistrictCase):
    def doctor_tools(self, factory=("factory 0.2.0 (abc1234)\n", 0), gh=("", 0), system="running\n", linger="yes\n",
                     ss=""):
        self.stub("factory", ("--version", *factory))
        self.stub("gh", ("auth status", *gh), ("--version", "gh version 2.65.0\n"))
        self.stub("uv", ("--version", "uv 0.5.0\n"))
        self.stub(
            "systemctl",
            ("is-system-running", system),
            ("show -p LoadState --value *", "not-found\n"),
            ("show -p MainPID --value *", "0\n"),
            ("is-active *", "inactive\n", 3),
        )
        self.stub("loginctl", ("show-user * -p Linger --value", linger))
        self.stub("ss", ("-ltnp sport = :*", ss))

    def macos_tools(self) -> None:
        self.stub("xcodebuild", ("-version", "Xcode 27.1\nBuild version 18B77\n"))
        self.stub("brew", ("--prefix --installed xcodegen", "/opt/homebrew/opt/xcodegen\n"))
        self.stub("xcodegen", ("--version", "Version: 2.44.1\n"))
        self.stub("swift", ("--version", "Apple Swift version 6.2\n"))
        self.stub("cargo", ("--version", "cargo 1.91.0\n"))
        self.stub("rustc", ("--version", "rustc 1.91.0\n"))
        self.stub("xcrun", ("simctl list runtimes --json", json.dumps({
            "runtimes": [{"name": "iOS 27.1", "isAvailable": True}],
        })))

    def test_doctor_warns_on_controller_path_in_remote_config(self) -> None:
        controller_path = str(Path.home() / ".config" / "factory-gh")
        host.save({
            "defaults": {
                "install": {"dispatch_env": {"GH_CONFIG_DIR": controller_path}},
                "triage": {"url": "http://127.0.0.1:11435/v1/chat/completions"},
            },
            "hosts": {"ultron": {
                "ssh": "factory@ultron.example",
                "platform": "macos",
            }},
        })
        self.doctor_tools()
        self.fake_ssh("factory@ultron.example")

        with mock.patch(
            "district.doctor.shutil.which",
            side_effect=lambda name: f"/bin/{name}" if name == "factory" else None,
        ):
            code, out = self.district("doctor", "--json")

        rows = json.loads(out)["rows"]
        self.assertEqual(code, 0, rows)
        self.assertIn({
            "status": "WARN",
            "label": "host ultron remote config install.dispatch_env.GH_CONFIG_DIR",
            "detail": f"controller path {controller_path} does not exist on host",
        }, rows)
        self.assertIn({
            "status": "WARN",
            "label": "host ultron remote config triage.url",
            "detail": "loopback URL http://127.0.0.1:11435/v1/chat/completions resolves on the remote host",
        }, rows)



    def test_doctor_checks_local_checkout_of_repo_on_local_and_remote_hosts(self) -> None:
        repo = self.repo(toml="")
        data = {"hosts": {"ultron": {"ssh": "factory@ultron.example", "platform": "macos"}},
                "repo": {"acme/widgets": {"path": str(repo), "hosts": ["local", "ultron"], "triage_host": "ultron"}}}

        self.assertEqual([(r["status"], r["label"]) for r in doctor.repo_rows(data)], [("PASS", "repo acme/widgets")])
        self.assertFalse(host.is_remote(data, "acme/widgets"))

    def test_parity_models_do_not_leak_between_repos(self) -> None:
        defaults = {"workers": {"omp": {"command": ["omp", "--model", "base"]}}}
        data = {"defaults": defaults}
        override = {"path": "/x", "workers": {"omp": {"command": ["omp", "--model", "override"]}}}

        self.assertIn("override", doctor._models(doctor._effective(data, "local", override)))
        self.assertEqual(defaults, {"workers": {"omp": {"command": ["omp", "--model", "base"]}}})

    def test_doctor_checks_declared_macos_toolchain_on_its_host(self) -> None:
        repo = self.repo("benito-app", toml="")
        host.save({
            "hosts": {"ultron": {
                "ssh": "factory@ultron.example",
                "platform": "macos",
                "xcode_version": "27.1",
            }},
            "repo": {"acme/benito-app": {
                "path": str(repo),
                "host": "ultron",
                "toolchain": "macos-xcode",
            }},
        })
        self.doctor_tools()
        self.fake_ssh("factory@ultron.example")
        self.macos_tools()

        with mock.patch("district.doctor.shutil.which", side_effect=lambda name: f"/bin/{name}" if name == "factory" else None):
            code, out = self.district("doctor", "--json")
            data = host.load()
            data["hosts"]["ultron"]["xcode_version"] = "27.2"
            host.save(data)
            drift_code, drift_out = self.district("doctor", "--json")

        rows = json.loads(out)["rows"]
        toolchain = [item for item in rows if item["label"].startswith("host ultron macos-xcode")]
        self.assertEqual(code, 0, rows)
        self.assertTrue(all(item["status"] == "PASS" for item in toolchain), toolchain)
        self.assertIn("Xcode 27.1", next(item["detail"] for item in toolchain if item["label"].endswith("xcodebuild")))
        drift = next(
            item for item in json.loads(drift_out)["rows"]
            if item["label"] == "host ultron macos-xcode xcodebuild"
        )
        self.assertEqual(drift_code, 0)
        self.assertEqual(drift["status"], "WARN")
        self.assertIn("installed 27.1, expected 27.2", drift["detail"])

    def test_macos_toolchain_requires_installed_homebrew_xcodegen(self) -> None:
        self.macos_tools()
        self.stub("brew", ("--prefix --installed xcodegen", "Error: No such keg: xcodegen\n", 1))
        rows = doctor.macos_xcode_rows(
            "ultron", {}, environment={"PATH": os.environ["PATH"], "HOME": str(Path.home())}, run_cmd=doctor.run,
        )

        xcodegen = next(item for item in rows if item["label"].endswith("xcodegen"))
        self.assertEqual(xcodegen, {
            "status": "FAIL",
            "label": "host ultron macos-xcode xcodegen",
            "detail": "Error: No such keg: xcodegen",
        })

    def test_macos_toolchain_timeout_with_partial_output_remains_json(self) -> None:
        timeout = subprocess.TimeoutExpired(
            ["ssh"], doctor.HOST_COMMAND_TIMEOUT,
            output=b"partial stdout\n", stderr=b"ssh warning\n",
        )
        rows = doctor.macos_xcode_rows(
            "ultron", {}, environment={"PATH": "/scheduler", "HOME": "/home/factory"},
            run_cmd=mock.Mock(side_effect=timeout),
        )
        payload = json.loads(json.dumps(rows))
        xcode = next(item for item in payload if item["label"].endswith("xcodebuild"))
        self.assertEqual(xcode["status"], "WARN")
        self.assertIn("ssh warning", xcode["detail"])
        self.assertTrue(any(item["status"] == "FAIL" and item["label"].endswith("iOS Simulator") for item in payload))

    def test_doctor_reports_each_host_toolchain_failure_without_stopping(self) -> None:
        repo = self.repo("benito-app", toml="")
        other = self.repo("other-app", toml="")
        host.save({
            "hosts": {
                "ultron": {"ssh": "factory@ultron.example", "platform": "macos"},
                "mini": {"ssh": "factory@mini.example", "platform": "linux"},
            },
            "repo": {
                "acme/benito-app": {
                    "path": str(repo),
                    "host": "ultron",
                    "toolchain": "macos-xcode",
                },
                "acme/other-app": {
                    "path": str(other),
                    "host": "mini",
                    "toolchain": "macos-xcode",
                },
            },
        })
        self.doctor_tools()
        self.fake_ssh("factory@ultron.example", "factory@mini.example")
        self.macos_tools()
        self.stub("xcodebuild", ("-version", "xcode-select: error\n", 1))

        with mock.patch("district.doctor.shutil.which", side_effect=lambda name: f"/bin/{name}" if name == "factory" else None):
            code, out = self.district("doctor", "--json")

        rendered = "\n".join(
            f"{item['status']} {item['label']}: {item['detail']}"
            for item in json.loads(out)["rows"]
        )
        self.assertEqual(code, 1, rendered)
        self.assertIn("FAIL host mini macos-xcode: requires platform macos, found linux", rendered)
        self.assertIn("WARN host ultron macos-xcode xcodebuild: xcode-select: error", rendered)

    def test_doctor_rejects_invalid_host_before_checks(self) -> None:
        host.save({"hosts": {"ultron": {"platform": "macos"}}})
        code, out = self.district("doctor")
        self.assertEqual(code, 1)
        self.assertIn("[hosts.ultron].ssh", out)
        self.assertEqual(self.calls("factory"), [])
        self.assertEqual(self.calls("systemctl"), [])

    def test_doctor_json_passes_host_prerequisites(self) -> None:
        repo = self.repo()
        clone_dir = self.tmp / "clones"
        clone_dir.mkdir()
        host.save({
            "defaults": {
                "clone_dir": str(clone_dir),
                "engine": {"sha": "abc1234"},
                "install": {"env": {"UV_EXCLUDE_NEWER": "2026-09-03T00:00:00Z", "NPM_CONFIG_MIN_RELEASE_AGE": "1"}},
            },
            "repo": {"acme/widgets": {"path": str(repo), "dashboard": {"port": 8765}}},
        })
        self.doctor_tools()
        with mock.patch("district.doctor.shutil.which", side_effect=lambda name: f"/bin/{name}" if name != "cargo" else None):
            code, out = self.district("doctor", "--json")
        report = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(set(report), {"ok", "rows"})
        self.assertTrue(report["ok"])
        self.assertTrue(all(row["status"] == "PASS" for row in report["rows"]), report["rows"])
        self.assertIn({"status": "PASS", "label": "host file", "detail": str(host.path())}, report["rows"])
        self.assertIn({"status": "PASS", "label": "repo acme/widgets", "detail": f"{repo}: origin resolves to acme/widgets"}, report["rows"])

    def test_doctor_reports_prerequisite_warnings_and_failures(self) -> None:
        missing = self.tmp / "missing"
        host.save({
            "defaults": {"clone_dir": str(missing), "engine": {"sha": "abc1234"}, "install": {"env": {}}},
            "repo": {
                "acme/widgets": {"path": str(missing), "dashboard": {"port": 8765}},
                "acme/gadgets": {"path": str(missing), "dashboard": {"port": 8765}},
            },
        })
        self.doctor_tools(factory=("factory 0.2.0 (abc9999)\n", 0), gh=("not logged in\n", 1), system="offline\n", linger="no\n")
        with mock.patch("district.doctor.shutil.which", return_value="/bin/tool"):
            code, out = self.district("doctor", "--json")
        rows = json.loads(out)["rows"]
        rendered = "\n".join(f"{r['status']} {r['label']}: {r['detail']}" for r in rows)
        self.assertEqual(code, 1)
        self.assertIn("WARN factory: installed abc9999, expected abc1234", rendered)
        self.assertIn("FAIL gh auth: not logged in", rendered)
        self.assertIn("FAIL systemd user manager: offline", rendered)
        self.assertIn("WARN linger: timers stop at logout: loginctl enable-linger", rendered)
        self.assertIn(f"FAIL repo acme/widgets: {missing} does not exist", rendered)
        self.assertIn("FAIL dashboard port 8765: shared by acme/gadgets, acme/widgets", rendered)
        self.assertIn(f"WARN clone_dir: {missing} is not a directory", rendered)
        self.assertIn("WARN policy uv: UV_EXCLUDE_NEWER missing: district apply writes it", rendered)
        self.assertIn("WARN policy npm: NPM_CONFIG_MIN_RELEASE_AGE missing: district apply writes it", rendered)
        self.assertIn("WARN policy cargo: cargo has no minimum-release-age control; crates.io installs are unguarded", rendered)

    def test_doctor_detects_foreign_port_holder_and_inactive_existing_unit(self) -> None:
        repo = self.repo()
        host.save({"repo": {"acme/widgets": {"path": str(repo), "dashboard": {"port": 8765}}}})
        self.doctor_tools(ss='LISTEN 0 4096 127.0.0.1:8765 0.0.0.0:* users:(("python",pid=99,fd=3))\n')
        self.stub(
            "systemctl",
            ("is-system-running", "degraded\n"),
            ("show -p MainPID --value factory-widgets-dashboard.service", "42\n"),
            ("show -p LoadState --value district-apply.timer", "loaded\n"),
            ("show -p LoadState --value *", "not-found\n"),
            ("is-active district-apply.timer", "inactive\n", 3),
        )
        with mock.patch("district.doctor.shutil.which", side_effect=lambda name: f"/bin/{name}" if name in {"factory"} else None):
            code, out = self.district("doctor")
        self.assertEqual(code, 1)
        self.assertIn("FAIL  dashboard port 8765: held by python (pid 99), not factory-widgets-dashboard.service", out)
        self.assertIn("WARN  district-apply.timer: inactive: district dashboard --install", out)

    def test_doctor_rejects_foreign_listener_after_expected_dashboard(self) -> None:
        repo = self.repo()
        host.save({"repo": {"acme/widgets": {"path": str(repo), "dashboard": {"port": 8765}}}})
        self.doctor_tools(ss=(
            'LISTEN 0 4096 127.0.0.1:8765 0.0.0.0:* users:(("factory",pid=42,fd=3))\n'
            'LISTEN 0 4096 0.0.0.0:8765 0.0.0.0:* users:(("python",pid=99,fd=4))\n'
        ))
        self.stub(
            "systemctl",
            ("is-system-running", "running\n"),
            ("show -p MainPID --value factory-widgets-dashboard.service", "42\n"),
            ("show -p LoadState --value *", "not-found\n"),
        )
        with mock.patch("district.doctor.shutil.which", side_effect=lambda name: f"/bin/{name}" if name == "factory" else None):
            code, out = self.district("doctor")
        self.assertEqual(code, 1)
        self.assertIn("FAIL  dashboard port 8765: held by python (pid 99), not factory-widgets-dashboard.service", out)

    def test_doctor_distinguishes_free_owned_and_unidentified_sockets(self) -> None:
        repo = self.repo()
        host.save({"repo": {"acme/widgets": {"path": str(repo), "dashboard": {"port": 8765}}}})
        header = "State Recv-Q Send-Q Local Address:Port Peer Address:Port Process\n"
        owned = 'LISTEN 0 4096 127.0.0.1:8765 0.0.0.0:* users:(("factory",pid=42,fd=3))\n'
        unknown = "LISTEN 0 4096 [::1]:8765 [::]:*\n"
        shared = 'LISTEN 0 4096 127.0.0.1:8765 0.0.0.0:* users:(("factory",pid=42,fd=3),("python",pid=99,fd=4))\n'
        for sockets, expected_status, detail in (
            ("", "PASS", "free"),
            (owned, "PASS", "held by factory-widgets-dashboard.service"),
            (unknown, "FAIL", "unidentified"),
            (owned + unknown, "FAIL", "unidentified"),
            (shared, "FAIL", "python (pid 99)"),
        ):
            with self.subTest(sockets=sockets):
                self.doctor_tools(ss=header + sockets)
                self.stub(
                    "systemctl",
                    ("is-system-running", "degraded\n"),
                    ("show -p MainPID --value factory-widgets-dashboard.service", "42\n"),
                    ("show -p LoadState --value district-dashboard.service", "loaded\n"),
                    ("show -p LoadState --value *", "not-found\n"),
                    ("is-active district-dashboard.service", "active\n"),
                )
                with mock.patch("district.doctor.shutil.which", side_effect=lambda name: f"/bin/{name}" if name == "factory" else None):
                    code, out = self.district("doctor", "--json")
                report = json.loads(out)
                rows = {row["label"]: row for row in report["rows"]}
                self.assertEqual((code, report["ok"]), (0, True) if expected_status == "PASS" else (1, False))
                self.assertEqual(rows["dashboard port 8765"]["status"], expected_status)
                self.assertIn(detail, rows["dashboard port 8765"]["detail"])
                self.assertEqual(rows["systemd user manager"]["status"], "PASS")
                self.assertEqual(rows["district-dashboard.service"]["status"], "PASS")

    def test_doctor_reports_failed_commands_and_wrong_remote(self) -> None:
        repo = self.repo(origin="git@github.com:other/widgets.git")
        nongit = self.tmp / "nongit"
        nongit.mkdir()
        host.save({"repo": {
            "acme/widgets": {"path": str(repo), "dashboard": {"port": 8765}},
            "acme/nongit": {"path": str(nongit)},
        }})
        self.doctor_tools(factory=("", 1))
        self.stub("ss", ("-ltnp sport = :*", "", 1))
        with mock.patch("district.doctor.shutil.which", side_effect=lambda name: f"/bin/{name}" if name == "factory" else None):
            code, out = self.district("doctor", "--json")
        report = json.loads(out)
        rows = {row["label"]: row for row in report["rows"]}
        self.assertEqual((code, report["ok"]), (1, False))
        for label in ("factory", "repo acme/widgets", "repo acme/nongit", "dashboard port 8765"):
            self.assertEqual(rows[label]["status"], "FAIL", label)
        self.assertIn("other/widgets", rows["repo acme/widgets"]["detail"])

    def test_doctor_warns_for_broken_existing_unit(self) -> None:
        host.save({})
        self.doctor_tools()
        self.stub(
            "systemctl",
            ("is-system-running", "running\n"),
            ("show -p LoadState --value district-health.timer", "bad-setting\n"),
            ("show -p LoadState --value *", "not-found\n"),
            ("is-active district-health.timer", "failed\n", 3),
        )
        with mock.patch("district.doctor.shutil.which", side_effect=lambda name: f"/bin/{name}" if name == "factory" else None):
            code, out = self.district("doctor")
        self.assertEqual(code, 0)
        self.assertIn("WARN  district-health.timer: failed: district dashboard --install", out)

    def test_doctor_flags_engine_worker_and_model_drift_across_hosts(self) -> None:
        def save(ultron_sha: str, ultron_omp: str, ultron_model: str) -> None:
            host.save({
                "defaults": {
                    "engine": {"ref": "main", "sha": "a" * 40},
                    "workers": {"default": {"command": ["omp", "-p", "--model", "anthropic/opus", "{prompt}"]}},
                    "review": {"command": ["omp", "-p", "--model", "anthropic/opus"]},
                },
                "hosts": {"ultron": {
                    "ssh": "factory@ultron.example", "platform": "macos",
                    "engine": {"ref": "main", "sha": ultron_sha},
                    "defaults": {"workers": {"default": {
                        "command": ["omp", "-p", "--model", ultron_model, "{prompt}"],
                    }}},
                }},
                "repo": {"mikeroySoft/factory": {
                    "path": str(self.tmp / "factory"), "hosts": ["local", "ultron"], "triage_host": "local",
                }},
            })
            self.versions = {
                ("local", "factory"): f"factory 0.4.6 ({'a' * 7})\n",
                ("ultron", "factory"): f"factory 0.4.6 ({ultron_sha[:7]})\n",
                ("local", "omp"): "omp 15.1.0\n",
                ("ultron", "omp"): ultron_omp,
            }

        def fake_host_run(name, _table, argv, **_kwargs):
            out = self.versions.get((name, argv[-2])) if argv[-1] == "--version" else None
            if out is None:
                return subprocess.CompletedProcess(argv, 127, "", f"{argv[-2]}: not found")
            return subprocess.CompletedProcess(argv, 0, out, "")

        def parity(rows):
            return [item for item in rows if item["label"].startswith("parity mikeroySoft/factory")]

        self.doctor_tools()
        which = lambda name: f"/bin/{name}" if name == "factory" else None  # noqa: E731
        with mock.patch("district.doctor._host_run", side_effect=fake_host_run), \
                mock.patch("district.doctor.shutil.which", side_effect=which):
            save("b" * 40, "omp 15.0.2\n", "anthropic/sonnet")
            _, drift_out = self.district("doctor", "--json")
            save("a" * 40, "omp 15.1.0\n", "anthropic/opus")
            _, match_out = self.district("doctor", "--json")

        drift = {item["label"]: item for item in parity(json.loads(drift_out)["rows"])}
        for label, values in (
            ("parity mikeroySoft/factory engine", ("a" * 7, "b" * 7)),
            ("parity mikeroySoft/factory worker omp", ("omp 15.1.0", "omp 15.0.2")),
            ("parity mikeroySoft/factory models", ("anthropic/opus", "anthropic/sonnet")),
        ):
            with self.subTest(label=label):
                self.assertEqual(drift[label]["status"], "WARN", drift)
                for needle in ("local", "ultron", *values):
                    self.assertIn(needle, drift[label]["detail"])
        self.assertEqual(parity(json.loads(match_out)["rows"]), [{
            "status": "PASS", "label": "parity mikeroySoft/factory",
            "detail": "local, ultron: same engine, worker CLIs and models",
        }])

    def test_doctor_engine_parity_compares_whole_version_without_a_sha(self) -> None:
        """#134 round 4: with no sha anywhere, `factory 0.4.6` and `factory 0.4.7` are different engines."""
        host.save({
            "hosts": {"ultron": {"ssh": "factory@ultron.example", "platform": "macos"}},
            "repo": {"mikeroySoft/factory": {
                "path": str(self.tmp / "factory"), "hosts": ["local", "ultron"], "triage_host": "local",
            }},
        })
        versions = {("local", "factory"): "factory 0.4.6\n", ("ultron", "factory"): "factory 0.4.7\n"}

        def fake_host_run(name, _table, argv, **_kwargs):
            out = versions.get((name, argv[-2])) if argv[-1] == "--version" else None
            if out is None:
                return subprocess.CompletedProcess(argv, 127, "", f"{argv[-2]}: not found")
            return subprocess.CompletedProcess(argv, 0, out, "")

        with mock.patch("district.doctor._host_run", side_effect=fake_host_run):
            rows = doctor.parity_by_slug(host.load())["mikeroySoft/factory"]

        engine = [item for item in rows if item["label"] == "parity mikeroySoft/factory engine"]
        self.assertEqual(len(engine), 1, rows)
        self.assertEqual(engine[0]["status"], "WARN")
        self.assertIn("local: factory 0.4.6", engine[0]["detail"])
        self.assertIn("ultron: factory 0.4.7", engine[0]["detail"])

    def test_doctor_reports_malformed_host_and_missing_factory(self) -> None:
        host.path().parent.mkdir(parents=True)
        host.path().write_text("[broken")
        self.doctor_tools()
        with mock.patch("district.doctor.shutil.which", return_value=None):
            code, out = self.district("doctor", "--json")
        rows = json.loads(out)["rows"]
        self.assertEqual(code, 1)
        self.assertEqual(rows[0]["status"], "FAIL")
        self.assertEqual(rows[0]["label"], "host file")
        self.assertIn(str(host.path()), rows[0]["detail"])
        self.assertIn({"status": "FAIL", "label": "factory", "detail": "not found on PATH"}, rows)


def gql_search(nodes: list[dict]) -> str:
    """One last page of a GraphQL `search` connection, as `gh api graphql` prints it."""
    return json.dumps({"data": {"search": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}})


GH_METRICS = [
    ("repo view *", json.dumps({"stargazerCount": 3, "forkCount": 1, "watchers": {"totalCount": 2}})),
    ("issue list * --state open *", json.dumps([
        {"labels": [{"name": "ready-for-human"}, {"name": "bug"}]},
        {"labels": [{"name": "needs-triage"}]},
        {"labels": [{"name": "needs-viability"}, {"name": "wontfix-proposal"}]},
        {"labels": [{"name": "wontfix"}]},  # obsolete name: ignored
        {"labels": []},
    ])),
    ("api graphql * q=repo:* is:issue is:closed closed:>=*", gql_search([
        {"createdAt": "2026-09-01T00:00:00Z", "closedAt": "2026-09-03T00:00:00Z", "labels": {"nodes": [{"name": "Bug"}]}},
        {"createdAt": "2026-09-02T00:00:00Z", "closedAt": "2026-09-02T12:00:00Z", "labels": {"nodes": []}},
        {"createdAt": "2026-09-02T00:00:00Z", "closedAt": "2026-09-03T00:00:00Z", "labels": {"nodes": []}},
    ])),
    ("pr list * --state open *", json.dumps([{"number": 1}, {"number": 2}])),
    ("api graphql * q=repo:* is:pr is:merged merged:>=*", gql_search([{"headRefName": "agent/7", "mergedAt": "2026-09-01T00:00:00Z"},
                                                                      {"headRefName": "feat/x", "mergedAt": "2026-09-02T00:00:00Z"}])),
    ("api repos/*/traffic/views", '{"message":"Bad credentials","status":"401"}', 1),
    ("api repos/*/traffic/clones", json.dumps({"count": 40, "uniques": 9, "clones": []})),
]


class MetricsTest(DistrictCase):
    def committed_repo(self) -> Path:
        repo = self.repo()
        (repo / "src").mkdir()
        (repo / "src" / "main.rs").write_text("fn main() {}\nfn a() {}\nfn b() {}\n")
        (repo / "tests").mkdir()
        (repo / "tests" / "test_x.py").write_text("def test():\n    pass")  # no trailing newline: still 2 lines
        (repo / "README.md").write_text("# w\n")
        (repo / "logo.bin").write_bytes(b"\x89PNG\x00\x00binary\n\n\n")
        git = ["git", "-C", str(repo), "-c", "user.name=Ada", "-c", "user.email=ada@example.com"]
        subprocess.run([*git, "add", "."], check=True)
        subprocess.run([*git, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "init"], check=True)
        return repo

    def test_collect_parses_git_and_gh(self) -> None:
        repo = self.committed_repo()
        self.stub("gh", *GH_METRICS)
        m = metrics.collect("acme/widgets", {"path": str(repo)})
        self.assertEqual((m["loc"], m["files"]), (6, 4))
        self.assertEqual(m["languages"], {"Rust": 3, "Python": 2, "Markdown": 1, "other": 0})
        self.assertEqual((m["test_loc"], m["test_files"]), (2, 1))
        self.assertEqual((m["contributors"], m["commits"], m["top3_share"], m["commits_30d"], m["commits_7d"]), (1, 1, 1.0, 1, 1))
        self.assertEqual((m["stars"], m["forks"], m["watchers"]), (3, 1, 2))
        self.assertEqual((m["open_issues"], m["open_by_label"], m["open_bugs"]), (5, {"ready-for-human": 1, "needs-triage": 1, "needs-viability": 1, "wontfix-proposal": 1}, 1))
        self.assertEqual((m["open_prs"], m["merged_prs_30d"], m["agent_prs_30d"]), (2, 2, 1))
        self.assertEqual((m["closed_issues_30d"], m["closed_bugs_30d"], m["median_days_to_close"]), (3, 1, 1.0))
        self.assertEqual(m["traffic"], {"views": "unavailable", "clones": {"count": 40, "uniques": 9}})
        self.assertRegex(m["collected_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertRegex(m["head"], r"^[0-9a-f]{7,}$")
        self.assertIn("is:issue is:closed closed:>=", " ".join(self.calls("gh")))

    def test_cache_honours_max_age(self) -> None:
        repo = self.committed_repo()
        self.stub("gh", *GH_METRICS)
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.tmp / "cache")}):
            host.save({"repo": {"acme/widgets": {"path": str(repo), "dashboard": {"port": 8765}}}})
            code, out = self.district("metrics")
            self.assertEqual(code, 0, out)
            self.assertEqual(json.loads(out)["acme/widgets"]["loc"], 6)
            self.assertTrue(metrics.cache_path("acme/widgets").exists())
            n = len(self.calls("gh"))
            self.district("metrics", "widgets")
            self.assertEqual(len(self.calls("gh")), n, "fresh cache must not call gh")
            self.district("metrics", "--max-age", "0")
            self.assertGreater(len(self.calls("gh")), n)
            self.assertEqual(self.district("metrics", "--max-age", "soon")[0], 1)
            self.assertEqual(metrics.read("acme/widgets")["loc"], 6)
            self.assertIsNone(metrics.read("acme/nothing"))

    def test_search_bypasses_gh_cached_search_feature_detection(self) -> None:
        # gh issue/pr list --search first runs a SearchType introspection query that gh caches for
        # 24h, error bodies included: one exhausted GraphQL hour poisons every --search call for a
        # day with "API rate limit already exceeded" while plenty of quota remains (Tank, Nov 2026).
        repo = self.committed_repo()
        poisoned = "GraphQL: API rate limit already exceeded for user ID 1.\n"
        self.stub("gh", ("issue list * --search *", poisoned, 1), ("pr list * --search *", poisoned, 1), *GH_METRICS)
        m = metrics.collect("acme/widgets", {"path": str(repo)})
        self.assertEqual((m["closed_issues_30d"], m["closed_bugs_30d"], m["median_days_to_close"]), (3, 1, 1.0))
        self.assertEqual((m["merged_prs_30d"], m["agent_prs_30d"]), (2, 1))
        calls = self.calls("gh")
        self.assertFalse([c for c in calls if "--search" in c], calls)
        self.assertTrue([c for c in calls if c.startswith("api graphql") and "is:issue is:closed closed:>=" in c], calls)
        self.assertTrue([c for c in calls if c.startswith("api graphql") and "is:pr is:merged merged:>=" in c], calls)

    def test_search_follows_pages_up_to_the_limit(self) -> None:
        def page(nodes: list[dict], cursor: str | None) -> str:
            info = {"hasNextPage": cursor is not None, "endCursor": cursor}
            return json.dumps({"data": {"search": {"pageInfo": info, "nodes": nodes}}})
        pr = {"headRefName": "agent/1", "mergedAt": "2026-09-01T00:00:00Z"}
        self.stub("gh", ("api graphql * endCursor=c1", page([pr], None)), ("api graphql *", page([pr] * 100, "c1")))
        self.assertEqual(len(metrics.search("acme/widgets", "is:pr is:merged")), 101)
        self.stub("gh", ("api graphql *", page([pr] * 100, "more")))
        self.assertEqual(len(metrics.search("acme/widgets", "is:pr is:merged", limit=300)), 300)
        self.assertEqual(len(self.calls("gh")), 2 + 3, "stops paging once the limit is reached")

    def test_remote_factories_are_skipped_not_fatal(self) -> None:
        # Tank's registry lists benito-app on Ultron at a macOS path; collecting it locally raised
        # FileNotFoundError and aborted the run before the local factories' caches were written.
        repo = self.committed_repo()
        self.stub("gh", *GH_METRICS)
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.tmp / "cache")}):
            host.save({
                "hosts": {"ultron": {"ssh": "factory@ultron.example", "platform": "macos"}},
                "repo": {
                    "acme/widgets": {"path": str(repo), "dashboard": {"port": 8765}},
                    "acme/benito-app": {"path": "/Users/mike/factories/benito-app", "hosts": ["ultron"]},
                },
            })
            code, out = self.district("metrics", "--refresh")
            self.assertEqual(code, 0, out)
            self.assertEqual(metrics.read("acme/widgets")["loc"], 6)
            self.assertIsNone(metrics.read("acme/benito-app"))
            self.assertIn("acme/benito-app: skipped (runs on remote host ultron)", out)
            self.assertFalse([c for c in self.calls("gh") if "benito-app" in c], "no GitHub calls for a skipped factory")


def fleet_entry(loc: int | None, assessment: str = "unknown", upstream: str | None = None, **snap_kw) -> dict:
    snap = dashboard(**snap_kw)
    snap["config"] = {"upstream": upstream, "gate_checks": ["conflict-markers", "fmt", "tests", "leak-scan"], "exclusive_checks": ["tests"]}
    snap["metrics"] = {"first_pass": None, "bounce_rate": None, "escalations": 0}
    m = None if loc is None else {
        "collected_at": "2026-09-04T00:00:00Z", "head": "abc1234", "loc": loc, "files": 10, "languages": {"Rust": loc},
        "test_loc": 1, "test_files": 1, "contributors": 2, "commits": 5, "top3_share": 1.0, "commits_30d": 5, "commits_7d": 1,
        "stars": 0, "forks": 0, "watchers": 0, "open_issues": 1, "open_by_label": {"ready-for-human": 1}, "open_bugs": 0,
        "open_prs": 0, "merged_prs_30d": 1, "agent_prs_30d": 1, "closed_issues_30d": 0, "closed_bugs_30d": 0,
        "median_days_to_close": None, "traffic": {"views": "unavailable", "clones": {"count": 4, "uniques": 2}},
    }
    table = {"path": "/x", "dashboard": {"port": 8765}}
    if assessment == "attention":
        table.update(disabled_at="2026-09-03T00:00:00Z", disabled_reason="cap")
    return {"table": table, "snap": snap, "error": None, "metrics": m,
            **health.classify("acme/widgets", health.snapshot_sources(snap), table)}


class AtlasTest(unittest.TestCase):
    FLEET = {"acme/big": fleet_entry(400, "attention", upstream="upstream"), "acme/small": fleet_entry(100), "acme/new": fleet_entry(None)}

    def test_heights_scale_to_max_loc(self) -> None:
        data = atlas.data(self.FLEET)
        blocks = {b["id"]: b for b in (json.loads(l.rstrip(",")) for l in data.splitlines() if l.startswith('  {"id": "f_'))}
        self.assertEqual({b["h"] for b in blocks.values()}, {120.0, 66.0, 12.0})
        self.assertEqual((blocks["f_big"]["h"], blocks["f_big"]["ring"], blocks["f_big"]["assessment"]), (120.0, True, "attention"))
        self.assertEqual((blocks["f_small"]["h"], blocks["f_small"]["ring"]), (66.0, False))
        self.assertEqual(blocks["f_new"]["h"], 12.0)
        self.assertIn("not collected", dict(blocks["f_new"]["kpis"])["metrics"])
        roads = [l for l in data.splitlines() if l.startswith('  {"id": "p')]
        self.assertEqual(len(roads), 4)  # one dispatch road per factory + one upstream road for the fork
        self.assertEqual(atlas.data({}).count('"id": "f_'), 0)

    def test_factory_cards_include_host_badges_and_reachability(self) -> None:
        remote = fleet_entry(100)
        remote.update(host="ultron", host_state="unreachable",
                      host_last_seen="2026-09-05T12:30:00Z")

        block = atlas.factory_block(0, "acme/big", remote, 100)

        self.assertEqual((block["host"], block["host_state"]), ("ultron", "unreachable"))
        self.assertEqual(block["name"], "big [ultron]")
        self.assertEqual(dict(block["kpis"])["host"],
                         "ultron · unreachable · last seen 2026-09-05T12:30:00Z")
        remote["host_last_seen"] = None
        self.assertEqual(dict(atlas.factory_kpis("acme/big", remote))["host"],
                         "ultron · unreachable · last seen never")

    def test_partial_fleet_metrics_keep_known_totals(self) -> None:
        rows = {label: (value, detail) for label, value, detail in atlas.kpis(self.FLEET)}
        self.assertEqual(rows["factories"], ("3", "big · small · new"))
        self.assertEqual(rows["code under management"][0], "500")
        self.assertIn("20 files", rows["code under management"][1])
        self.assertIn("4 contributors", rows["code under management"][1])
        self.assertIn("1 not collected", rows["code under management"][1])
        self.assertEqual(rows["velocity 30d"][0], "10")
        self.assertIn("2 PRs merged", rows["velocity 30d"][1])
        self.assertIn("2 by agents", rows["velocity 30d"][1])
        self.assertEqual(rows["project work"][0], "2 / 0")
        self.assertIn("2 waiting on a human", rows["project work"][1])
        self.assertEqual(rows["defects"][0], "0")
        self.assertIn("0 closed 30d", rows["defects"][1])
        self.assertIn("0 issues closed 30d", rows["defects"][1])
        self.assertEqual(rows["traffic 14d"][0], "8")
        self.assertIn("4 unique", rows["traffic 14d"][1])
        self.assertIn("? views", rows["traffic 14d"][1])
        self.assertIn("2 unavailable", rows["traffic 14d"][1])
        self.assertIn("0 stars", rows["traffic 14d"][1])
        self.assertIn("0 forks", rows["traffic 14d"][1])
        unknown = {label: value for label, value, _ in atlas.kpis({"acme/new": self.FLEET["acme/new"]})}
        self.assertEqual(unknown["code under management"], "?")
        self.assertEqual(unknown["traffic 14d"], "?")

    def test_ground_bounds_follow_factory_plate(self) -> None:
        for count, expected_x1 in ((3, 36.5), (10, None)):
            fleet = {f"acme/factory-{i}": fleet_entry(100) for i in range(count)}
            script = atlas.data(fleet) + "\nconsole.log(JSON.stringify([G.x1, PLATES.find(p => p.name === 'FACTORIES').x1]));"
            proc = subprocess.run(["node", "-e", script], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            ground_x1, plate_x1 = json.loads(proc.stdout)
            self.assertEqual(ground_x1, expected_x1) if expected_x1 is not None else self.assertGreater(ground_x1, plate_x1)


    def test_data_is_valid_javascript(self) -> None:
        node = __import__("shutil").which("node")
        if not node:
            self.skipTest("node not on PATH")
        script = atlas.data(self.FLEET) + "\nconsole.log(JSON.stringify({B, PLATES, P, KPIS}));"
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        generated = json.loads(proc.stdout)
        blocks = generated["B"]
        self.assertEqual([[b["id"], b["h"]] for b in blocks if b["cat"] == "factory"],
                         [["f_big", 120], ["f_small", 66], ["f_new", 12]])
        self.assertEqual({p["cat"] for p in generated["PLATES"]}, {b["cat"] for b in blocks})
        routes = {(p["from"], p["to"]) for p in generated["P"]}
        self.assertTrue({("systemd", "dispatch"), ("dashboard", "district"),
                         ("dispatch", "f_big"), ("dispatch", "f_small"), ("dispatch", "f_new"),
                         ("upstream", "f_big")} <= routes)
        self.assertFalse({("upstream", "f_small"), ("upstream", "f_new")} & routes)
        block_ids = {b["id"] for b in blocks}
        self.assertTrue(all(start in block_ids and end in block_ids for start, end in routes))
        kpis = {label: (value, detail) for label, value, detail in generated["KPIS"]}
        self.assertEqual(set(kpis), {"factories", "assessment", "code under management", "engine",
                                    "velocity 30d", "project work", "defects", "traffic 14d"})
        self.assertEqual(kpis["factories"], ("3", "big · small · new"))
        self.assertEqual(kpis["code under management"][0], "500")

    def test_page_splices_every_marker(self) -> None:
        at = datetime(2026, 9, 5, 12, 34, tzinfo=timezone.utc)
        page = atlas.page(self.FLEET, at)
        for marker in ("@@DATA@@", "@@EYEBROW@@", "@@FOOTER@@"):
            self.assertNotIn(marker, page)
        self.assertIn(atlas.data(self.FLEET), page.split("<script>", 1)[1])
        eyebrow = page.split('<div class="eyebrow">', 1)[1].split("</div>", 1)[0]
        self.assertIn("acme", eyebrow)
        self.assertIn("3 factories", eyebrow)
        self.assertIn("2026-09-05 12:34Z", eyebrow)
        footer = page.split('<footer class="site">', 1)[1].split("</footer>", 1)[0]
        self.assertIn("big @ abc1234", footer)
        self.assertIn("small @ abc1234", footer)
        self.assertIn("2026-09-05 12:34Z", footer)

        entry = fleet_entry(None)
        entry["error"] = r"@@EYEBROW@@ </script> \1"
        page = atlas.page({"acme/new": entry}, at)
        self.assertIn(r"@@EYEBROW@@ &lt;/script&gt; \\1", page)



class DashboardTest(DistrictCase):
    def test_remote_peer_cannot_claim_loopback_authority(self) -> None:
        from email.message import Message

        headers = Message()
        for key, value in (("Host", "127.0.0.1:8760"), ("Origin", "http://127.0.0.1:8760"), ("X-District-Act", "1")):
            headers[key] = value
        self.assertTrue(dash.act_allowed("127.0.0.1", ("127.0.0.1", 8760), headers))
        self.assertFalse(dash.act_allowed("10.0.0.5", ("127.0.0.1", 8760), headers))
        self.assertFalse(dash.act_allowed("127.0.0.1", ("10.0.0.5", 8760), headers))
        headers["X-Forwarded-For"] = "127.0.0.1"
        self.assertFalse(dash.act_allowed("10.0.0.5", ("127.0.0.1", 8760), headers))
        self.assertFalse(dash.act_allowed("127.0.0.1", ("127.0.0.1", 8760), headers))
        del headers["X-Forwarded-For"]
        headers["Host"] = "evil.example:8760"
        self.assertFalse(dash.act_allowed("127.0.0.1", ("127.0.0.1", 8760), headers))

    def test_mutation_boundary(self) -> None:
        import http.client
        import threading
        from http.server import ThreadingHTTPServer
        from unittest.mock import patch

        for bind in ("127.0.0.1", "0.0.0.0"):
            with ThreadingHTTPServer((bind, 0), dash.Handler) as server:
                server.collector = mock.Mock(
                    read=mock.Mock(return_value=(0, {})),
                    runtime_interval=5, full_interval=30, timeout=10, full_timeout=30, concurrency=4,
                )
                threading.Thread(target=server.serve_forever, daemon=True).start()
                port = server.server_port
                good = {"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}", "X-District-Act": "1"}
                cases = [
                    {k: v for k, v in good.items() if k != "X-District-Act"},
                    {**good, "X-District-Act": "0"},
                    {k: v for k, v in good.items() if k != "Origin"},
                    {**good, "Origin": "http://evil.example"},
                    {**good, "Host": f"evil.example:{port}", "Origin": f"http://evil.example:{port}"},
                    {**good, "Host": "127.0.0.1:1"},
                    {**good, "Forwarded": "for=127.0.0.1;host=localhost"},
                    {**good, "X-Forwarded-For": "127.0.0.1"},
                ]
                try:
                    with patch.object(dash.Handler, "_stream", autospec=True,
                                      side_effect=lambda handler, argv: handler._send(200, "text/plain", b"executed")) as command:
                        for headers in cases:
                            for method, route in (("POST", "/api/act"), ("POST", "/api/future"), ("PUT", "/api/future"), ("DELETE", "/api/future")):
                                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                                connection.request(method, route, '{"args":["apply"]}', headers)
                                response = connection.getresponse()
                                self.assertEqual(response.status, 403, (method, route, headers))
                                response.read()
                                connection.close()
                        command.assert_not_called()
                    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    connection.request("POST", "/api/act", '{"args":["rm","not-registered"]}', good)
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertIn(b"[exit 1]", response.read())
                    connection.close()
                finally:
                    server.shutdown()

    def test_detect_and_read_do_not_disclose_configuration(self) -> None:
        import threading
        import urllib.error
        import urllib.parse
        import urllib.request
        from http.server import ThreadingHTTPServer

        secret = "ghp_SUPER_SECRET_CREDENTIAL"
        repo = self.repo(toml=f'[triage]\nurl="https://user:{secret}@example.com"\n')
        host.save({"repo": {"acme/widgets": {"path": str(repo), "triage": {"token": secret}}}})
        self.stub("factory", ("dashboard --json", json.dumps(dashboard(errors=[secret]))),
                  ("doctor --json", secret))
        with ThreadingHTTPServer(("127.0.0.1", 0), dash.Handler) as server:
            server.collector = mock.Mock(
                read=mock.Mock(return_value=(1, status.fleet(host.load()))),
                runtime_interval=5, full_interval=30, timeout=10, full_timeout=30, concurrency=4,
            )
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                for path in ("/", "/api/fleet"):
                    body = urllib.request.urlopen(base + path).read().decode()
                    self.assertNotIn(secret, body)
                    self.assertNotIn(str(repo), body)
                target_url = base + "/api/detect?target=" + urllib.parse.quote(str(repo))
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(target_url)
                self.assertEqual(ctx.exception.code, 403)
                request = urllib.request.Request(target_url, headers={"X-District-Act": "1"})
                body = json.loads(urllib.request.urlopen(request).read())
                self.assertTrue(body["ok"], body)
                self.assertIn("adopt", body["output"])
                self.assertNotIn(secret, body["output"])
                self.assertNotIn(str(repo), body["output"])
                self.assertNotIn("doctor --json", self.calls("factory"))
                for target in ("/etc/passwd", "--help", "https://evil.example/repo", "https://user:password@github.com/a/b"):
                    request = urllib.request.Request(base + "/api/detect?target=" + urllib.parse.quote(target),
                                                     headers={"X-District-Act": "1"})
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(request)
                    self.assertEqual(ctx.exception.code, 400)
                    self.assertLess(len(ctx.exception.read()), 1024)
            finally:
                server.shutdown()

    def test_server_routes(self) -> None:
        import threading
        import urllib.error
        import urllib.request
        from http.server import ThreadingHTTPServer

        repo = self.repo(toml="")
        host.save({"repo": {"acme/widgets": {"path": str(repo), "dashboard": {"port": 8765}}}})
        os.environ["PYTHONPATH"] = str(ROOT)
        self.addCleanup(os.environ.pop, "PYTHONPATH", None)
        server = ThreadingHTTPServer(("127.0.0.1", 0), dash.Handler)
        server.collector = mock.Mock(
            read=mock.Mock(return_value=(1, status.fleet(host.load()))),
            runtime_interval=5, full_interval=30, timeout=10, full_timeout=30, concurrency=4,
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"

        page = urllib.request.urlopen(base + "/").read().decode()
        self.assertIn('"id": "f_widgets"', page)
        fleet = json.loads(urllib.request.urlopen(base + "/api/fleet").read())
        self.assertEqual(fleet["fleet"]["acme/widgets"]["assessment"], "unknown")
        self.assertIn("const KPIS", fleet["data"])
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(urllib.request.Request(base + "/api/act", data=b'{"args":["apply"]}', method="POST"))
        self.assertEqual(ctx.exception.code, 403)
        req = urllib.request.Request(base + "/api/act", data=b'{"args":["status"]}', method="POST", headers={"X-District-Act": "1", "Origin": base})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req)
        self.assertEqual(ctx.exception.code, 400)
        req = urllib.request.Request(base + "/api/act", data=b'{"args":["apply","--reset","nope"]}', method="POST", headers={"X-District-Act": "1", "Origin": base})
        out = urllib.request.urlopen(req).read().decode()
        self.assertIn("$ district apply --reset nope", out)
        self.assertIn("nope is not registered", out)
        self.assertTrue(out.endswith("[exit 1]\n"), out)

    def test_install_writes_units(self) -> None:
        code, out = self.district("dashboard", "--install", "--port", "8761")
        self.assertEqual(code, 0, out)
        names = sorted(p.name for p in host.unit_dir().iterdir())
        self.assertEqual(
            names,
            [
                "district-apply.service",
                "district-apply.timer",
                "district-dashboard.service",
                "district-metrics.service",
                "district-metrics.timer",
            ],
        )
        dashboard_service = (host.unit_dir() / "district-dashboard.service").read_text()
        self.assertIn(f"Environment=PATH={host.service_path()}", dashboard_service)
        self.assertIn(f"ExecStart={sys.executable} -m district dashboard --port 8761 --no-open", dashboard_service)
        apply_service = (host.unit_dir() / "district-apply.service").read_text()
        self.assertIn("Type=oneshot", apply_service)
        self.assertIn(f"Environment=PATH={host.service_path()}", apply_service)
        self.assertIn(f"ExecStart={sys.executable} -m district apply\n", apply_service)
        self.assertNotIn("--upgrade", apply_service)
        apply_timer = (host.unit_dir() / "district-apply.timer").read_text()
        self.assertIn("OnBootSec=10min", apply_timer)
        self.assertIn("OnUnitActiveSec=1h", apply_timer)
        self.assertIn("WantedBy=timers.target", apply_timer)
        self.assertIn("OnUnitActiveSec=1h", (host.unit_dir() / "district-metrics.timer").read_text())
        self.assertIn("metrics --refresh", (host.unit_dir() / "district-metrics.service").read_text())
        calls = self.calls("systemctl")
        self.assertIn("enable --now district-dashboard.service", calls)
        self.assertIn("enable --now district-apply.timer", calls)
        self.assertIn("enable --now district-metrics.timer", calls)
        self.assertLess(calls.index("daemon-reload"), calls.index("enable --now district-apply.timer"))


class ServicePathTest(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(root / "home"),
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_STATE_HOME": str(root / "state"),
            "XDG_CACHE_HOME": str(root / "cache"),
            "XDG_DATA_HOME": str(root / "data"),
            "MISE_DATA_DIR": "",
            "UV_TOOL_DIR": str(root / "tools"),
            "UV_TOOL_BIN_DIR": str(root / "bin"),
        }))
        self.enterContext(mock.patch.object(
            host, "run", side_effect=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", "")))

    def test_demotes_local_bin_after_mise_installs(self) -> None:
        home = Path.home()
        local = str(home / ".local" / "bin")
        alias = str(home / ".local" / "share" / ".." / "bin")
        cargo = str(home / ".cargo" / "bin")
        mise_gh = str(home / ".local" / "share" / "mise" / "installs" / "gh" / "latest" / "bin")
        shims = str(home / ".local" / "share" / "mise" / "shims")
        raw = f"{cargo}:{local}:{mise_gh}:{shims}:/usr/bin:{alias}"
        parts = host.service_path(raw).split(":")
        self.assertEqual(parts[0], cargo)
        self.assertNotIn(mise_gh, parts)
        self.assertLess(parts.index(shims), parts.index(local))
        self.assertEqual(parts.count(local) + parts.count(alias), 1)
        self.assertIn("/usr/bin", parts)

    def test_keeps_local_bin_when_no_tool_roots(self) -> None:
        home = Path.home()
        local = str(home / ".local" / "bin")
        raw = f"/opt/bin:{local}:/usr/bin:{local}"
        parts = host.service_path(raw).split(":")
        self.assertEqual(parts, ["/opt/bin", str(Path(os.environ["XDG_DATA_HOME"]) / "mise/shims"), local, "/usr/bin"])

    def test_apply_exports_service_path_for_factory(self) -> None:
        self.assertTrue(Path.home().is_relative_to(Path(tempfile.gettempdir())))
        home = Path.home()
        local = str(home / ".local" / "bin")
        mise_gh = str(home / ".local" / "share" / "mise" / "installs" / "gh" / "latest" / "bin")
        bad = f"{local}:{mise_gh}:/usr/bin"
        with mock.patch.dict(os.environ, {"PATH": bad}, clear=False):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                xdg = root / "xdg"
                with mock.patch.dict(os.environ, {
                    "XDG_CONFIG_HOME": str(xdg),
                    "XDG_STATE_HOME": str(root / "state"),
                    "XDG_CACHE_HOME": str(root / "cache"),
                }):
                    code = apply.main([])
                    self.assertEqual(code, 0)
                    self.assertEqual(os.environ["PATH"], host.service_path(bad))
                    self.assertNotIn(mise_gh, os.environ["PATH"].split(":"))
                    self.assertLess(os.environ["PATH"].split(":").index(str(home / ".local/share/mise/shims")),
                                    os.environ["PATH"].split(":").index(local))


class DryRunTest(DistrictCase):
    def test_dry_run_writes_nothing(self) -> None:
        repo = self.repo()
        (repo / "Cargo.toml").write_text("[package]\nname='w'\n")
        self.stub("gh", ("repo view *", json.dumps({"isFork": True, "parent": {"name": "widgets", "owner": {"login": "ROCm"}}})))
        code, out = self.district("add", "--dry-run", str(repo))
        self.assertEqual(code, 0, out)
        self.assertIn("repo: acme/widgets (onboard)", out)
        self.assertIn("dashboard port: 8765", out)
        self.assertIn("fork of: ROCm/widgets", out)
        self.assertIn("clippy: cargo clippy", out)
        self.assertEqual(host.load(), {})
        self.assertFalse((repo / ".factory.toml").exists())
        self.assertFalse(host.path().exists())
        self.assertEqual(self.calls("factory"), ["doctor --json"])
        self.assertNotIn("upstream", subprocess.run(["git", "-C", str(repo), "remote"], capture_output=True, text=True).stdout)

    def test_dry_run_adopt_reports_lift(self) -> None:
        repo = self.repo(toml=GPUFLO_SHAPE)
        before = (repo / ".factory.toml").read_text()
        code, out = self.district("add", "--dry-run", str(repo))
        self.assertEqual(code, 0, out)
        self.assertIn("(adopt)", out)
        self.assertIn("host keys to lift: triage, dashboard, gate", out)
        self.assertIn("tests: cargo test --all-targets --locked   # exclusive", out)
        self.assertEqual((repo / ".factory.toml").read_text(), before)
        self.assertEqual(host.load(), {})



class TempdirHygieneTest(unittest.TestCase):
    def test_district_case_leaves_no_tempdir_behind(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tmpdir = Path(directory) / "tmp"
            tmpdir.mkdir()
            proc = subprocess.run(
                [sys.executable, "-m", "unittest",
                 "tests.test_district.HostTest.test_round_trip_regex_strings"],
                cwd=ROOT, env={**os.environ, "TMPDIR": str(tmpdir)},
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(list(tmpdir.iterdir()), [])

if __name__ == "__main__":
    unittest.main()
