"""Verify Ghostty and Kitty default terminal configs launch zellij cleanly."""

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

NIX_CONFIG_DIR = Path(__file__).resolve().parents[1] / ".config"
GHOSTTY_DIR = NIX_CONFIG_DIR / "ghostty"
KITTY_DIR = NIX_CONFIG_DIR / "kitty"


def _parse_ghostty_command(config_text: str) -> str:
    for raw_line in config_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if sep and key.strip() == "command":
            val = value.strip()
            if val.startswith("shell:"):
                return val[len("shell:") :]
            return val
    raise AssertionError("No `command = ...` entry found in ghostty/config")


def _parse_kitty_shell_argv(config_text: str) -> list[str]:
    for raw_line in config_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("shell "):
            raw_cmd = line[len("shell ") :].strip()
            # Kitty's expandvars turns `$$` into a literal `$` after shlex splitting.
            return [part.replace("$$", "$") for part in shlex.split(raw_cmd)]
    raise AssertionError("No `shell ...` entry found in kitty/kitty.conf")


class TerminalZellijConfigTest(unittest.TestCase):
    def _assert_launcher_behavior(self, argv: list[str]):
        with tempfile.TemporaryDirectory(prefix="terminal-zellij-") as td:
            base = Path(td)
            fake_shell = base / "fake-zsh"
            fake_shell.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "print(json.dumps({'bin': 'fallback-shell', 'args': sys.argv[1:], 'path': os.environ.get('PATH', '')}))\n"
            )
            fake_shell.chmod(0o755)

            # 1. Gentoo-style ~/.nix-profile/bin/zellij under bare PATH.
            gentoo_home = base / "gentoo-home"
            gentoo_bin = gentoo_home / ".nix-profile/bin"
            gentoo_bin.mkdir(parents=True)
            (gentoo_bin / "zellij").write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "print(json.dumps({'bin': 'gentoo-zellij', 'args': sys.argv[1:], 'path': os.environ.get('PATH', '')}))\n"
            )
            (gentoo_bin / "zellij").chmod(0o755)

            res_gentoo = subprocess.run(
                argv,
                env={"HOME": str(gentoo_home), "PATH": "/usr/bin:/bin", "SHELL": str(fake_shell)},
                text=True,
                capture_output=True,
                check=True,
            )
            data_gentoo = json.loads(res_gentoo.stdout)
            self.assertEqual(data_gentoo["bin"], "gentoo-zellij")
            self.assertIn(str(gentoo_bin), data_gentoo["path"].split(":"))
            self.assertNotIn("", data_gentoo["path"].split(":"))

            # 2. macOS-style ~/.local/share/mise/shims/zellij under empty PATH.
            macos_home = base / "macos-home"
            macos_shims = macos_home / ".local/share/mise/shims"
            macos_shims.mkdir(parents=True)
            (macos_shims / "zellij").write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "print(json.dumps({'bin': 'macos-zellij', 'args': sys.argv[1:], 'path': os.environ.get('PATH', '')}))\n"
            )
            (macos_shims / "zellij").chmod(0o755)

            res_macos = subprocess.run(
                argv,
                env={"HOME": str(macos_home), "PATH": "", "SHELL": str(fake_shell)},
                text=True,
                capture_output=True,
                check=True,
            )
            data_macos = json.loads(res_macos.stdout)
            self.assertEqual(data_macos["bin"], "macos-zellij")
            self.assertIn(str(macos_shims), data_macos["path"].split(":"))
            self.assertFalse(data_macos["path"].startswith(":"))

            # 3. Missing zellij falls back to login shell instead of closing immediately.
            empty_home = base / "empty-home"
            empty_home.mkdir()
            res_fallback = subprocess.run(
                argv,
                env={"HOME": str(empty_home), "PATH": "/usr/bin:/bin", "SHELL": str(fake_shell)},
                text=True,
                capture_output=True,
                check=True,
            )
            data_fallback = json.loads(res_fallback.stdout)
            self.assertEqual(data_fallback["bin"], "fallback-shell")
            self.assertEqual(data_fallback["args"], ["-l"])

    def test_ghostty_launches_zellij_and_validates(self):
        config_text = (GHOSTTY_DIR / "config").read_text()
        self.assertIn("shell-integration = detect", config_text)
        shell_cmd = _parse_ghostty_command(config_text)
        self._assert_launcher_behavior(["/bin/sh", "-c", shell_cmd])

        if shutil.which("ghostty"):
            with tempfile.TemporaryDirectory(prefix="ghostty-validate-") as td:
                cfg_root = Path(td)
                shutil.copytree(GHOSTTY_DIR, cfg_root / "ghostty")
                env = {**os.environ, "XDG_CONFIG_HOME": str(cfg_root)}
                validate = subprocess.run(
                    ["ghostty", "+validate-config"],
                    env=env,
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(
                    validate.returncode,
                    0,
                    validate.stdout + validate.stderr,
                )
                shown = subprocess.check_output(
                    ["ghostty", "+show-config", "--no-pager", "--changes-only"],
                    env=env,
                    text=True,
                )
                self.assertIn(f"command = {shell_cmd}", shown)

    def test_kitty_launches_zellij_and_parses_cleanly(self):
        config_text = (KITTY_DIR / "kitty.conf").read_text()
        self.assertIn("exe_search_path +~/.nix-profile/bin", config_text)
        self.assertIn("exe_search_path +~/.local/share/mise/shims", config_text)
        argv = _parse_kitty_shell_argv(config_text)
        self.assertEqual(argv[:2], ["/bin/sh", "-c"])
        self._assert_launcher_behavior(argv)

        if shutil.which("kitty"):
            with tempfile.TemporaryDirectory(prefix="kitty-validate-") as td:
                kitty_dir = Path(td) / "kitty"
                shutil.copytree(KITTY_DIR, kitty_dir)
                resolved_json = subprocess.check_output(
                    [
                        "kitty",
                        "+runpy",
                        (
                            "import json; "
                            "from kitty.config import load_config; "
                            "from kitty.utils import resolved_shell; "
                            f"opts = load_config({str(kitty_dir / 'kitty.conf')!r}); "
                            "print(json.dumps({"
                            "'shell': resolved_shell(opts), "
                            "'exe_search_path': list(opts.exe_search_path)"
                            "}))"
                        ),
                    ],
                    env={
                        "HOME": os.environ["HOME"],
                        "PATH": "/usr/bin:/bin",
                        "KITTY_CONFIG_DIRECTORY": str(kitty_dir),
                    },
                    text=True,
                )
                parsed = json.loads(resolved_json)
                self.assertEqual(parsed["shell"], argv)
                self.assertIn("+~/.nix-profile/bin", parsed["exe_search_path"])
                self.assertIn("+~/.local/share/mise/shims", parsed["exe_search_path"])


if __name__ == "__main__":
    unittest.main()
