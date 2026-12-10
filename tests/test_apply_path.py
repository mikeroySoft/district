"""Stale gh PATHs heal through the existing apply pause protocol only."""
import os
from unittest import mock

from district import apply, host, preflight
from tests.test_district import DistrictCase


class ApplyPathHealingTest(DistrictCase):
    def test_busy_defers_then_idle_rerenders_while_paused_and_converges(self):
        root = self.repo(toml="[repo]\n")
        host.save({"repo": {"acme/widgets": {"path": str(root)}}})
        pinned = str(self.tmp / "data/mise/installs/gh/latest/gh_2.103.0_linux_amd64/bin")
        os.environ["PATH"] = f"{self.bin}:{pinned}:/usr/bin:/bin"
        unit_dir = host.unit_dir()
        unit_dir.mkdir(parents=True)
        tool, cli = host.factory_tool_paths()
        service = unit_dir / "factory-widgets.service"
        stale = f"[Service]\nEnvironment=PATH={os.environ['PATH']}\nExecStart={tool}/bin/python -m factory dispatch\n"
        service.write_text(stale)
        (unit_dir / "factory-widgets.timer").write_text("[Timer]\nOnUnitActiveSec=10min\n")
        paused = self.bin / "factory-widgets.timer.disabled"
        real_run = apply.run
        installs = []

        def run(argv, **kwargs):
            if argv == [str(cli), "install"]:
                self.assertTrue(paused.exists(), "unit rewrite must happen with timer paused")
                self.assertEqual(service.read_text(), stale, "no unit edit before the paused install")
                rendered = real_run([str(cli), "install", "--print"], cwd=root)
                self.assertEqual(rendered.returncode, 0, rendered.stderr)
                for name, body in preflight.rendered_units(rendered.stdout).items():
                    (unit_dir / name).write_text(body)
                installs.append(argv)
            return real_run(argv, **kwargs)

        with mock.patch.object(apply, "run", side_effect=run):
            with self.subTest(state="busy"):
                self.stub("systemctl", ("is-active *.service", "active\n"), ("is-active *", "active\n"))
                code, output = self.district("apply")
                self.assertEqual(code, 0, output)
                self.assertIn("busy: factory-widgets.service", output)
                self.assertEqual(service.read_text(), stale)
                self.assertEqual(installs, [])
                self.assertFalse(any(call.startswith("disable ") for call in self.calls("systemctl")))

            with self.subTest(state="idle"):
                self.stub("systemctl", ("is-active *.service", "inactive\n"), ("is-active *", "active\n"))
                code, output = self.district("apply")
                self.assertEqual(code, 0, output)
                self.assertEqual(len(installs), 1)
                path = preflight.scheduler_environment(f"# {service.name}\n{service.read_text()}\n")["PATH"]
                self.assertNotIn(pinned, path)
                self.assertIn(str(self.tmp / "data/mise/shims"), path.split(":"))
                self.assertFalse(paused.exists())
                self.assertIn("disable --now factory-widgets.timer", self.calls("systemctl"))
                self.assertIn("enable --now factory-widgets.timer", self.calls("systemctl"))

            with self.subTest(state="converged"):
                (self.bin / "systemctl.log").write_text("")
                code, output = self.district("apply")
                self.assertEqual(code, 0, output)
                self.assertEqual(len(installs), 1)
                self.assertFalse(any(call.startswith("disable ") for call in self.calls("systemctl")))
