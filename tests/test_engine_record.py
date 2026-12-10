"""Receipt-verified, controller-only engine record command."""
import contextlib
import copy
import fcntl
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tomli_w
from district import cli, host


SHA = "a" * 40


class EngineRecordTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(self.root / "home"),
            "XDG_DATA_HOME": str(self.root / "data"),
            "XDG_STATE_HOME": str(self.root / "state"),
            "XDG_BIN_HOME": str(self.root / "bin"),
            "XDG_RUNTIME_DIR": str(self.root / "run"),
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=" + str(self.root / "bus"),
            "UV_TOOL_BIN_DIR": str(self.root / "bin"),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "UV_TOOL_DIR": str(self.root / "tools"),
        }))
        self.old = {"sha": "b" * 40, "ref": "v1", "target": "c" * 40,
                    "target_ref": "main", "installed_at": "old-time",
                    "paused_timers": ["factory-one.timer"], "restart_pending": True}
        self.data = {"defaults": {"factory_ref": "latest-release", "engine": self.old},
                     "hosts": {"remote": {"ssh": "user@example", "platform": "macos",
                                           "engine": copy.deepcopy(self.old)}},
                     "repo": {"org/one": {"path": "/repo"}}}
        host.save(self.data)
        self.before = host.path().read_bytes()
        self.tool = self.root / "tools/factory"
        self.tool.mkdir(parents=True)
        self.receipt = self.tool / "uv-receipt.toml"
        self.body = f'[[tool.requirements]]\nname = "factory"\nrev = "{SHA}"\n'
        self.receipt.write_text(self.body)
        self.enterContext(mock.patch.object(host, "service_backend", side_effect=AssertionError("service access")))
        self.enterContext(mock.patch.object(host, "sync_remote_config", side_effect=AssertionError("remote write")))
        self.enterContext(mock.patch.object(host, "run", side_effect=AssertionError("command execution")))

    def invoke(self, *args):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                return cli.main(["engine", "record", *args])
            except SystemExit as exc:
                return exc.code

    def assert_recorded(self, name):
        expected = copy.deepcopy(self.data)
        record = host.engine(expected, name)
        record.update(sha=SHA, ref=SHA, target=SHA, target_ref=SHA)
        self.assertEqual(host.load(), expected)

    def test_local_records_only_identity_and_target_preserving_recovery(self):
        self.assertEqual(self.invoke("--host", "local", "--sha", SHA), 0)
        self.assert_recorded("local")

    def test_record_preserves_unrelated_legacy_config_on_every_host(self):
        self.data["defaults"]["factory_source"] = "/legacy/local"
        self.data["hosts"]["remote"]["factory_source"] = "/legacy/remote"
        self.data["hosts"]["remote"]["defaults"] = {"factory_source": "/legacy/override"}
        for name in ("local", "remote"):
            with self.subTest(host=name):
                host.path().write_text(tomli_w.dumps(self.data))
                with (
                    mock.patch.object(host.RemoteRunner, "facts",
                                      return_value={"tool_dir": "/remote/tools", "tool_bin": "/remote/bin"}),
                    mock.patch.object(host.RemotePath, "read_text", return_value=self.body),
                ):
                    self.assertEqual(self.invoke("--host", name, "--sha", SHA), 0)
                self.assert_recorded(name)

    def test_remote_reads_only_facts_and_canonical_receipt(self):
        with mock.patch.object(host.RemoteRunner, "facts", return_value={"tool_dir": "/remote/tools", "tool_bin": "/remote/bin"}) as facts, mock.patch.object(host.RemotePath, "read_text", autospec=True, return_value=self.body) as read:
            self.assertEqual(self.invoke("--host", "remote", "--sha", SHA), 0)
        facts.assert_called_once()
        self.assertEqual(str(read.call_args.args[0]), "/remote/tools/factory/uv-receipt.toml")
        self.assert_recorded("remote")

    def test_bad_receipts_never_save(self):
        for body in (None, "not toml!", '[[tool.requirements]]\nname="factory"\nrev="' + "b" * 40 + '"', '[tool]\nrequirements=[]', '[[tool.requirements]]\nname="factory"\nrev="short"'):
            with self.subTest(body=body):
                if body is None:
                    self.receipt.unlink(missing_ok=True)
                else:
                    self.receipt.write_text(body)
                self.assertNotEqual(self.invoke("--host", "local", "--sha", SHA), 0)
                self.assertEqual(host.path().read_bytes(), self.before)

    def test_invalid_arguments_never_save(self):
        for args in (("--host", "unknown", "--sha", SHA), ("--host", "local", "--sha", "A" * 40), ("--host", "local", "--sha", "a" * 39), ("--host", "local", "--sha", "g" * 40), ("--sha", SHA), ("--host", "local")):
            with self.subTest(args=args):
                self.assertNotEqual(self.invoke(*args), 0)
                self.assertEqual(host.path().read_bytes(), self.before)

    def test_unreachable_remote_never_saves(self):
        with mock.patch.object(host.RemoteRunner, "facts", side_effect=host.RemoteHostError("remote", "offline")):
            self.assertNotEqual(self.invoke("--host", "remote", "--sha", SHA), 0)
        self.assertEqual(host.path().read_bytes(), self.before)

    def test_remote_bad_receipts_never_save(self):
        for body in ("not toml!", self.body.replace(SHA, "b" * 40), "[tool]\nrequirements=[]"):
            with self.subTest(body=body), mock.patch.object(host.RemoteRunner, "facts", return_value={"tool_dir": "/remote/tools", "tool_bin": "/remote/bin"}), mock.patch.object(host.RemotePath, "read_text", return_value=body):
                self.assertNotEqual(self.invoke("--host", "remote", "--sha", SHA), 0)
                self.assertEqual(host.path().read_bytes(), self.before)
        with mock.patch.object(host.RemoteRunner, "facts", return_value={"tool_dir": "/remote/tools", "tool_bin": "/remote/bin"}), mock.patch.object(host.RemotePath, "read_text", side_effect=FileNotFoundError):
            self.assertNotEqual(self.invoke("--host", "remote", "--sha", SHA), 0)
        self.assertEqual(host.path().read_bytes(), self.before)

    def test_first_record_does_not_invent_installation_timestamp(self):
        del self.data["defaults"]["engine"]
        host.save(self.data)
        self.assertEqual(self.invoke("--host", "local", "--sha", SHA), 0)
        self.assertEqual(host.engine(host.load(), "local"), {
            "sha": SHA, "ref": SHA, "target": SHA, "target_ref": SHA,
        })

    def test_held_operation_lock_prevents_even_loading_registry(self):
        path = host.operation_lock_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as lock, mock.patch.object(host, "load", side_effect=AssertionError("loaded before lock")):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertNotEqual(self.invoke("--host", "local", "--sha", SHA), 0)
        self.assertEqual(host.path().read_bytes(), self.before)
