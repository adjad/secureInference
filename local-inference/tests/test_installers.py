from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "scripts" / "install-24x7.sh"


class InstallerRegressionTests(unittest.TestCase):
    def run_installer(self, home: Path, wrapper: str):
        hub = home / ".local" / "bin" / "llm-hub"
        hub.parent.mkdir(parents=True)
        hub.write_text(wrapper)
        fake_bin = home / "fake-bin"
        fake_bin.mkdir()
        systemctl = fake_bin / "systemctl"
        systemctl.write_text("#!/bin/sh\nexit 0\n")
        systemctl.chmod(0o755)
        environment = os.environ.copy()
        environment["HOME"] = str(home)
        environment["PATH"] = str(fake_bin) + os.pathsep + environment["PATH"]
        return subprocess.run(
            ["bash", str(INSTALLER)],
            env=environment,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def make_credential(self, home: Path) -> Path:
        credential = home / ".config" / "llm-hub" / "key"
        credential.parent.mkdir(parents=True)
        credential.write_text("dummy-upstream-token")
        credential.chmod(0o600)
        return credential

    def test_valid_cat_path_generates_fixed_atomic_wrapper(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            self.make_credential(home)
            result = self.run_installer(
                home,
                'export LLM_API_KEY="$(cat "$HOME/.config/llm-hub/key")"\n',
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            wrapper = home / ".local" / "share" / "local-inference" / "run.sh"
            content = wrapper.read_text()
            self.assertIn("$(cat -- ", content)
            self.assertNotIn("dummy-upstream-token", content)
            self.assertEqual(stat.S_IMODE(wrapper.stat().st_mode), 0o700)
            self.assertEqual(list(wrapper.parent.glob(".run-*")), [])
            installed = home / ".local" / "share" / "local-inference"
            self.assertTrue((installed / "server.py").is_file())
            self.assertTrue((installed / "downloader.py").is_file())
            import_check = subprocess.run(
                [
                    "python3",
                    "-c",
                    "import sys; sys.path.insert(0, sys.argv[1]); import server, downloader",
                    str(installed),
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(import_check.returncode, 0, import_check.stderr)

    def test_shell_injection_and_literal_tokens_are_rejected(self):
        wrappers = [
            'export LLM_API_KEY="$(cat "$HOME/.config/llm-hub/key")"; touch injected\n',
            'export LLM_API_KEY="dummy-literal-token"\n',
            'export LLM_API_KEY="$(cat /etc/passwd)"\n',
        ]
        for wrapper in wrappers:
            with self.subTest(wrapper=wrapper), tempfile.TemporaryDirectory() as temporary:
                home = Path(temporary)
                self.make_credential(home)
                result = self.run_installer(home, wrapper)
                self.assertNotEqual(result.returncode, 0)
                generated = home / ".local" / "share" / "local-inference" / "run.sh"
                self.assertFalse(generated.exists())
                self.assertFalse((home / "injected").exists())

    def test_unquoted_tilde_cat_path_is_accepted(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            self.make_credential(home)
            result = self.run_installer(
                home,
                'export LLM_API_KEY=$(cat ~/.config/llm-hub/key)\n',
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            wrapper = home / ".local" / "share" / "local-inference" / "run.sh"
            self.assertIn("$(cat -- ", wrapper.read_text())

    def test_world_readable_credential_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            credential = self.make_credential(home)
            credential.chmod(0o644)
            result = self.run_installer(
                home,
                'export LLM_API_KEY="$(cat "$HOME/.config/llm-hub/key")"\n',
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(
                (home / ".local" / "share" / "local-inference" / "run.sh").exists()
            )


if __name__ == "__main__":
    unittest.main()
