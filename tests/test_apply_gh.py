"""Apply's own gh lookup fails before engine resolution or host mutation."""

from __future__ import annotations

import argparse
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from district import apply, host


class ApplyGhPreflightTest(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = root / "home"
        self.bin = root / "bin"
        self.bin.mkdir()
        self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_STATE_HOME": str(root / "state"),
            "XDG_CACHE_HOME": str(root / "cache"),
            "XDG_DATA_HOME": str(root / "data"),
            "MISE_DATA_DIR": str(root / "data/mise"),
            "UV_TOOL_DIR": str(root / "tools"),
            "UV_TOOL_BIN_DIR": str(self.bin),
            "XDG_RUNTIME_DIR": str(root / "run"),
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=" + str(root / "bus"),
            "PATH": str(self.bin),
        }))

    def args(self, *, upgrade=None, drain=False):
        return argparse.Namespace(slug=None, reset=None, upgrade=upgrade, drain=drain,
                                  drain_timeout=60, allow_downgrade=False)

    def test_missing_apply_gh_fails_before_resolution_or_mutation_on_every_path(self) -> None:
        for upgrade, drain, fleet in ((None, False, False), ("a" * 40, False, False),
                                      ("a" * 40, True, False), (None, False, True)):
            with self.subTest(upgrade=upgrade, drain=drain, fleet=fleet):
                table = {"path": "/repo"}
                data = {"defaults": {"factory_ref": "a" * 40}, "repo": {"acme/widgets": table}}
                if fleet:
                    table["hosts"] = ["local", "ultron"]
                    table["triage_host"] = "local"
                    data["hosts"] = {"ultron": {"ssh": "factory@ultron", "platform": "macos"}}
                with (
                    mock.patch.object(host, "load", return_value=data),
                    mock.patch.object(host, "save") as save,
                    mock.patch.object(host, "claims_blockers", return_value=None),
                    mock.patch.object(host, "sync_local_claims") as claims,
                    mock.patch.object(apply, "policy", side_effect=AssertionError("policy before gh preflight")) as policy,
                    mock.patch.object(apply, "_resolve_engine", side_effect=AssertionError("resolution before gh preflight")) as resolve,
                    mock.patch.object(apply, "_start_drain") as start_drain,
                    mock.patch.object(apply, "_apply_host") as apply_host,
                    self.assertRaisesRegex(host.DistrictError, r"apply.*gh.*PATH="),
                ):
                    apply._run(self.args(upgrade=upgrade, drain=drain), mock.Mock())
                for untouched in (save, claims, policy, resolve, start_drain, apply_host):
                    untouched.assert_not_called()

    def test_apply_finds_gh_in_stable_shims_with_minimal_installer_path(self) -> None:
        shims = Path(os.environ["MISE_DATA_DIR"]) / "shims"
        shims.mkdir(parents=True)
        gh = shims / "gh"
        gh.write_text("#!/bin/sh\nexit 0\n")
        gh.chmod(0o755)
        data = {"repo": {"acme/widgets": {"path": "/repo"}}}
        with (
            mock.patch.object(host, "load", return_value=data),
            mock.patch.object(host, "save"),
            mock.patch.object(host, "sync_local_claims"),
            mock.patch.object(apply, "policy", return_value=("unchanged", [])),
            mock.patch.object(apply, "_apply_host", return_value=([], 0, (0, []))) as apply_host,
        ):
            self.assertEqual(apply._run(self.args(), mock.Mock()), 0)
        apply_host.assert_called_once()
        self.assertEqual(apply.shutil.which("gh"), str(gh))


if __name__ == "__main__":
    unittest.main()
