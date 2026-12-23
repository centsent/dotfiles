"""Verify Alacritty, Ghostty, and Kitty default terminal configs launch zellij cleanly."""

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest

NIX_CONFIG_DIR = Path(__file__).resolve().parents[1] / ".config"
ALACRITTY_DIR = NIX_CONFIG_DIR / "alacritty"
GHOSTTY_DIR = NIX_CONFIG_DIR / "ghostty"
KITTY_DIR = NIX_CONFIG_DIR / "kitty"
ZELLIJ_CONFIG = NIX_CONFIG_DIR / "zellij/config.kdl"


def _find_ghostty_bin() -> str | None:
    return shutil.which("ghostty") or next(
        (
            path
            for path in ("/Applications/Ghostty.app/Contents/MacOS/ghostty",)
            if os.access(path, os.X_OK)
        ),
        None,
    )


def _find_kitty_bin() -> str | None:
    return shutil.which("kitty") or next(
        (
            path
            for path in ("/Applications/kitty.app/Contents/MacOS/kitty",)
            if os.access(path, os.X_OK)
        ),
        None,
    )


def _find_zellij_bin() -> str | None:
    return shutil.which("zellij") or shutil.which(
        "zellij",
        path=os.pathsep.join(
            [
                str(Path.home() / ".local/share/mise/shims"),
                str(Path.home() / ".nix-profile/bin"),
            ]
        ),
    )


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


def _parse_kitty_option(config_text: str, key: str) -> str:
    prefix = f"{key} "
    for raw_line in config_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    raise AssertionError(f"No `{key} ...` entry found in kitty/kitty.conf")


def _parse_kitty_shell_argv(config_text: str) -> list[str]:
    raw_cmd = _parse_kitty_option(config_text, "shell")
    # Kitty's expandvars turns `$$` into a literal `$` after shlex splitting.
    return [part.replace("$$", "$") for part in shlex.split(raw_cmd)]


class TerminalZellijConfigTest(unittest.TestCase):
    def _assert_launcher_behavior(
        self,
        argv: list[str],
        expected_zellij_args: list[str] | None = None,
    ):
        expected_args = expected_zellij_args or []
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
            self.assertEqual(data_gentoo["args"], expected_args)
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
            self.assertEqual(data_macos["args"], expected_args)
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

    def test_alacritty_launches_zellij_main_session(self):
        parsed = tomllib.loads((ALACRITTY_DIR / "alacritty.toml").read_text())
        shell = parsed["terminal"]["shell"]
        argv = [shell["program"], *shell.get("args", [])]
        self.assertEqual(argv[:2], ["/bin/sh", "-c"])
        self._assert_launcher_behavior(argv, expected_zellij_args=["attach", "-c", "main"])

    def test_ghostty_launches_zellij_and_validates(self):
        config_text = (GHOSTTY_DIR / "config").read_text()
        self.assertIn("shell-integration = detect", config_text)
        shell_cmd = _parse_ghostty_command(config_text)
        # Linux Ghostty executes `.shell` via `/bin/sh -c <cmd>`.
        self._assert_launcher_behavior(["/bin/sh", "-c", shell_cmd])
        # macOS Ghostty's `/usr/bin/login` wrapper invokes `/bin/bash --noprofile --norc -c "exec -l <cmd>"`,
        # so `<cmd>` must start with an executable rather than a shell builtin (`export`).
        self._assert_launcher_behavior(
            ["/bin/bash", "--noprofile", "--norc", "-c", f"exec -l {shell_cmd}"]
        )

        ghostty_bin = _find_ghostty_bin()
        if ghostty_bin:
            with tempfile.TemporaryDirectory(prefix="ghostty-validate-") as td:
                cfg_root = Path(td) / "xdg"
                shutil.copytree(GHOSTTY_DIR, cfg_root / "ghostty")
                env = {**os.environ, "HOME": td, "XDG_CONFIG_HOME": str(cfg_root)}
                validate = subprocess.run(
                    [ghostty_bin, "+validate-config"],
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
                    [ghostty_bin, "+show-config", "--changes-only"],
                    env=env,
                    text=True,
                )
                self.assertIn(f"command = {shell_cmd}", shown)

    def test_kitty_launches_zellij_and_parses_cleanly(self):
        config_text = (KITTY_DIR / "kitty.conf").read_text()
        self.assertIn("exe_search_path +~/.nix-profile/bin", config_text)
        self.assertIn("exe_search_path +~/.local/share/mise/shims", config_text)
        # Linux abstract sockets (`unix:@...`) fail to bind on macOS at startup.
        listen_on = _parse_kitty_option(config_text, "listen_on")
        self.assertTrue(listen_on.startswith("unix:"), listen_on)
        self.assertFalse(listen_on.startswith("unix:@"), listen_on)
        argv = _parse_kitty_shell_argv(config_text)
        self.assertEqual(argv[:2], ["/bin/sh", "-c"])
        self._assert_launcher_behavior(argv)

        kitty_bin = _find_kitty_bin()
        if kitty_bin:
            with tempfile.TemporaryDirectory(prefix="kitty-validate-") as td:
                kitty_dir = Path(td) / "kitty"
                shutil.copytree(KITTY_DIR, kitty_dir)
                kitty_env = {
                    "HOME": os.environ["HOME"],
                    "PATH": "/usr/bin:/bin",
                    "KITTY_CONFIG_DIRECTORY": str(kitty_dir),
                }
                if "TMPDIR" in os.environ:
                    kitty_env["TMPDIR"] = os.environ["TMPDIR"]
                script = "\n".join(
                    [
                        "import inspect, json, os",
                        "from kitty.boss import listen_on as bind_listen_on",
                        "from kitty.config import load_config",
                        "from kitty.main import expand_listen_on",
                        "from kitty.utils import resolved_shell",
                        "bad_lines = []",
                        f"opts = load_config({str(kitty_dir / 'kitty.conf')!r}, accumulate_bad_lines=bad_lines)",
                        "sig = inspect.signature(expand_listen_on)",
                        "expanded = (",
                        "    expand_listen_on(opts.listen_on, True, os.environ)",
                        "    if len(sig.parameters) >= 3",
                        "    else expand_listen_on(opts.listen_on, True)",
                        ")",
                        "class _AtExit:",
                        "    def __init__(self):",
                        "        self.paths = []",
                        "    def unlink(self, path):",
                        "        self.paths.append(path)",
                        "atexit_mock = _AtExit()",
                        "fd, listening = bind_listen_on(expanded, atexit_mock)",
                        "try:",
                        "    print(json.dumps({",
                        "        'shell': resolved_shell(opts),",
                        "        'exe_search_path': list(opts.exe_search_path),",
                        "        'bad_lines': [str(b) for b in bad_lines],",
                        "        'listen_on': opts.listen_on,",
                        "        'listening': listening,",
                        "        'unlinked': atexit_mock.paths,",
                        "    }))",
                        "finally:",
                        "    for p in atexit_mock.paths:",
                        "        if os.path.exists(p):",
                        "            os.unlink(p)",
                    ]
                )
                resolved_json = subprocess.check_output(
                    [kitty_bin, "+runpy", script],
                    env=kitty_env,
                    text=True,
                )
                parsed = json.loads(resolved_json)
                self.assertEqual(parsed["bad_lines"], [])
                self.assertEqual(parsed["shell"], argv)
                self.assertIn("+~/.nix-profile/bin", parsed["exe_search_path"])
                self.assertIn("+~/.local/share/mise/shims", parsed["exe_search_path"])
                self.assertEqual(parsed["listen_on"], listen_on)
                self.assertTrue(parsed["listening"].startswith("unix:/"))
                self.assertEqual(len(parsed["unlinked"]), 1)
                self.assertFalse(Path(parsed["unlinked"][0]).exists())

    def test_zellij_uses_tmux_keymap_and_validates(self):
        config_text = ZELLIJ_CONFIG.read_text()
        self.assertIn('default_mode "normal"', config_text)
        self.assertIn('default_layout "compact"', config_text)
        self.assertIn("pane_frames false", config_text)
        self.assertIn("simplified_ui true", config_text)
        self.assertIn('theme "oh-my-tmux"', config_text)
        self.assertIn("session_serialization true", config_text)
        self.assertIn("serialize_pane_viewport true", config_text)
        self.assertIn("keybinds clear-defaults=true {", config_text)
        for expected in (
            'bind "Ctrl a" { SwitchToMode "tmux"; }',
            'bind "Ctrl a" { Write 1; SwitchToMode "normal"; }',
            'bind "-" "\\"" { NewPane "down"; SwitchToMode "normal"; }',
            'bind "_" "%" "|" { NewPane "right"; SwitchToMode "normal"; }',
            'bind "h" "Left" { MoveFocus "left"; SwitchToMode "normal"; }',
            'bind "z" "+" { ToggleFocusFullscreen; SwitchToMode "normal"; }',
            'bind "c" { NewTab; SwitchToMode "normal"; }',
            'bind "Ctrl h" "p" { GoToPreviousTab; SwitchToMode "normal"; }',
            'bind "Ctrl l" "n" { GoToNextTab; SwitchToMode "normal"; }',
            'bind "Tab" { ToggleTab; SwitchToMode "normal"; }',
            'bind "[" "Enter" { SwitchToMode "scroll"; }',
            'bind "d" { Detach; }',
            'bind "m" { ToggleMouseMode; SwitchToMode "normal"; }',
        ):
            self.assertIn(expected, config_text)

        # Normal mode must only intercept Ctrl-a (`unbind C-b` / `prefix C-a`
        # parity) so shells and editors stay collision-free.
        normal_start = config_text.index("normal {") + len("normal {")
        depth = 1
        pos = normal_start
        while depth > 0 and pos < len(config_text):
            if config_text[pos] == "{":
                depth += 1
            elif config_text[pos] == "}":
                depth -= 1
            pos += 1
        normal_block = config_text[normal_start : pos - 1]
        normal_binds = [
            line.strip()
            for line in normal_block.splitlines()
            if line.strip().startswith("bind ")
        ]
        self.assertEqual(normal_binds, ['bind "Ctrl a" { SwitchToMode "tmux"; }'])

        zellij_bin = _find_zellij_bin()
        if zellij_bin:
            check = subprocess.run(
                [zellij_bin, "--config", str(ZELLIJ_CONFIG), "setup", "--check"],
                text=True,
                capture_output=True,
            )
            self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
            self.assertIn("[CONFIG FILE]: Well defined.", check.stdout)


if __name__ == "__main__":
    unittest.main()
