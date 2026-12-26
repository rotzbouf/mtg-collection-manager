"""Smoke test: every module imports and the desktop app starts.

Run from the repository root:
    QT_QPA_PLATFORM=offscreen python tests/smoke_test.py

The CI syntax check cannot catch a missing dependency, an API change in an
updated package (e.g. after a Dependabot bump) or a crash on startup. This
test does: it imports every module of core, cogs, desktop and server, then
launches the desktop app headless and checks it is still running after a few
seconds without a traceback.
"""
from __future__ import annotations

import importlib
import os
import pkgutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKAGES = ["core", "cogs", "desktop", "server"]
STARTUP_SECONDS = 15


class ImportTest(unittest.TestCase):
    def test_all_modules_import(self):
        # server.bot reads the token at import time; it never connects here
        os.environ.setdefault("DISCORD_TOKEN", "smoke-test-dummy")
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        sys.path.insert(0, ROOT)
        failures = []
        for name in PACKAGES:
            package = importlib.import_module(name)
            for module in pkgutil.walk_packages(package.__path__, name + "."):
                try:
                    importlib.import_module(module.name)
                except Exception as exc:  # report all failures at once
                    failures.append(f"{module.name}: {exc!r}")
        self.assertEqual(failures, [], "\n" + "\n".join(failures))


class AsyncSlotTest(unittest.TestCase):
    """The app awaits its own slots, so calling one must return the task."""

    def test_slot_is_awaitable_and_drops_extra_signal_arguments(self):
        import asyncio

        sys.path.insert(0, ROOT)
        from PyQt6.QtCore import QObject, pyqtSignal
        from desktop.async_slot import asyncSlot

        calls = []

        class Demo(QObject):
            fired = pyqtSignal(bool)

            @asyncSlot()
            async def slot(self):
                calls.append("slot")
                return 42

        async def run():
            demo = Demo()
            self.assertEqual(await demo.slot(), 42)
            demo.fired.connect(demo.slot)
            demo.fired.emit(True)
            await asyncio.sleep(0.01)

        asyncio.run(run())
        self.assertEqual(calls, ["slot", "slot"])


class DesktopStartupTest(unittest.TestCase):
    def test_desktop_app_starts(self):
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
        # A throwaway working directory keeps logs and the database out of the repo
        with tempfile.TemporaryDirectory() as workdir:
            env["PYTHONPATH"] = ROOT
            proc = subprocess.Popen(
                [sys.executable, "-m", "desktop.app"],
                cwd=workdir, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            try:
                output, _ = proc.communicate(timeout=STARTUP_SECONDS)
                exited = True
            except subprocess.TimeoutExpired:
                proc.kill()
                output, _ = proc.communicate()
                exited = False
        self.assertFalse(exited, f"desktop app exited early (code {proc.returncode}):\n{output}")
        self.assertNotIn("Traceback", output, output)


if __name__ == "__main__":
    unittest.main(verbosity=2)
