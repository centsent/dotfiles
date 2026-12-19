"""Regression tests for Hyprland Lua config loading and binds.lua variables."""

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
HYPR_DIR = REPO_ROOT / "nix" / ".config" / "hypr"

LEGACY_VARIABLES_LUA = """\
terminal = "alacritty"
menu = "vicinae toggle"
fileManager = "EDITOR=nvim kitty yazi"
browser = "firefox"
logout = "pkill Hyprland"
scriptsDir = "~/.config/hypr/scripts"
notificationCenter = "swaync-client -t -sw"
"""

LUA_HARNESS_PRELUDE = """\
local binds = {}
local function make_proxy(path)
    return setmetatable({}, {
        __index = function(_, k)
            return make_proxy(path .. "." .. k)
        end,
        __call = function(_, ...)
            if path == "hl.dsp.exec_cmd" then
                local cmd = select(1, ...)
                assert(
                    type(cmd) == "string" and #cmd > 0,
                    "hl.dsp.exec_cmd requires a non-empty string, got " .. type(cmd)
                )
                return { dispatcher = "exec_cmd", cmd = cmd }
            elseif path == "hl.bind" then
                local key, action = ...
                assert(type(key) == "string" and action ~= nil, "hl.bind requires key and action")
                binds[key] = action
            end
            return make_proxy(path .. "()")
        end,
    })
end
_G.hl = make_proxy("hl")
"""

LUA_HARNESS_ASSERTIONS = """\
local function assert_bind(key, expected_cmd)
    local b = binds[key]
    assert(b ~= nil, "missing bind for " .. key)
    assert(
        b.cmd == expected_cmd,
        "unexpected cmd for " .. key .. ": got " .. tostring(b.cmd) .. ", expected " .. expected_cmd
    )
end
assert_bind("SUPER + RETURN", "alacritty")
assert_bind("SUPER + R", "vicinae toggle")
assert_bind("SUPER + SHIFT + R", "~/.config/hypr/scripts/reload.sh")
"""


def _populate_mid_switch_hypr_dir(target_hypr: Path) -> None:
    """Create a hypr config dir with current files except legacy global-only variables.lua."""
    cfg_dir = target_hypr / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (target_hypr / "hyprland.lua").symlink_to(HYPR_DIR / "hyprland.lua")
    for src in (HYPR_DIR / "config").glob("*.lua"):
        if src.name == "variables.lua":
            continue
        (cfg_dir / src.name).symlink_to(src)
    (cfg_dir / "variables.lua").write_text(LEGACY_VARIABLES_LUA, encoding="utf-8")


class HyprlandLuaConfigTest(unittest.TestCase):
    def test_hyprland_lua_avoids_hardcoded_home_dofile(self):
        lua_files = [HYPR_DIR / "hyprland.lua", *sorted((HYPR_DIR / "config").glob("*.lua"))]
        for path in lua_files:
            text = path.read_text(encoding="utf-8")
            with self.subTest(file=path.name):
                self.assertNotIn("dofile(", text)
                self.assertNotIn('os.getenv("HOME")', text)

        hyprland_lua = (HYPR_DIR / "hyprland.lua").read_text(encoding="utf-8")
        self.assertIn('require("config." .. mod)', hyprland_lua)

        binds_lua = (HYPR_DIR / "config" / "binds.lua").read_text(encoding="utf-8")
        self.assertRegex(
            binds_lua,
            re.compile(r'require(?:\s*\(|\s*,)\s*"config\.variables"'),
        )

    def test_lua_execution_clean_home_and_mid_switch_legacy_variables(self):
        lua_bin = shutil.which("lua5.4") or shutil.which("lua")
        if not lua_bin:
            self.skipTest("lua CLI not installed")

        def run_lua_snippet(
            hypr_root: Path,
            home_dir: Path,
            entry_code: str,
            expected_file_manager: str,
        ) -> None:
            script = (
                f'package.path = "{hypr_root}/?.lua;{hypr_root}/?/init.lua;" .. package.path\n'
                + LUA_HARNESS_PRELUDE
                + entry_code
                + "\n"
                + LUA_HARNESS_ASSERTIONS
                + f'\nassert_bind("SUPER + E", "{expected_file_manager}")\n'
            )
            env = {**os.environ, "HOME": str(home_dir)}
            res = subprocess.run(
                [lua_bin, "-e", script],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        with self.subTest(case="repo_config_empty_home"):
            with tempfile.TemporaryDirectory(prefix="hypr-lua-empty-") as empty_home:
                run_lua_snippet(
                    HYPR_DIR,
                    Path(empty_home),
                    f'assert(loadfile("{HYPR_DIR / "hyprland.lua"}"))()',
                    "nautilus --new-window",
                )

        with self.subTest(case="mid_switch_legacy_variables"):
            with tempfile.TemporaryDirectory(prefix="hypr-lua-midswitch-") as tmp_home:
                home_path = Path(tmp_home)
                hypr_root = home_path / ".config" / "hypr"
                _populate_mid_switch_hypr_dir(hypr_root)
                run_lua_snippet(
                    hypr_root,
                    home_path,
                    f'assert(loadfile("{hypr_root / "hyprland.lua"}"))()',
                    "EDITOR=nvim kitty yazi",
                )

        with self.subTest(case="standalone_binds_missing_variables"):
            with (
                tempfile.TemporaryDirectory(prefix="hypr-lua-novars-") as tmp_root,
                tempfile.TemporaryDirectory(prefix="hypr-lua-empty-home-") as empty_home,
            ):
                hypr_root = Path(tmp_root)
                cfg_dir = hypr_root / "config"
                cfg_dir.mkdir(parents=True)
                (cfg_dir / "binds.lua").symlink_to(HYPR_DIR / "config" / "binds.lua")
                run_lua_snippet(
                    hypr_root,
                    Path(empty_home),
                    'require("config.binds")',
                    "nautilus --new-window",
                )

    def test_file_manager_uses_nautilus_in_hyprland_and_waybar(self):
        rules_lua = (HYPR_DIR / "config" / "rules.lua").read_text(encoding="utf-8")
        self.assertIn(r"org\\.gnome\\.Nautilus", rules_lua)
        self.assertNotIn("kitty-yazi", rules_lua)

        waybar_cfg = (REPO_ROOT / "nix" / ".config" / "waybar" / "config.jsonc").read_text(
            encoding="utf-8"
        )
        self.assertIn('"on-click": "nautilus --new-window"', waybar_cfg)
        self.assertNotIn("kitty-yazi", waybar_cfg)

    def test_hyprland_verify_config_clean_home_and_legacy_variables(self):
        hyprland_bin = shutil.which("Hyprland")
        if not hyprland_bin:
            self.skipTest("Hyprland binary not installed")

        def verify(args: list[str], home_dir: Path) -> None:
            env = {
                **os.environ,
                "HOME": str(home_dir),
                "XDG_CONFIG_HOME": str(home_dir / ".config"),
            }
            env.pop("HYPRLAND_CONFIG", None)
            res = subprocess.run(
                [hyprland_bin, "--verify-config", *args],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            combined = res.stdout + res.stderr
            self.assertEqual(res.returncode, 0, combined)
            self.assertIn("config ok", combined)

        with self.subTest(case="explicit_repo_config_empty_home"):
            with tempfile.TemporaryDirectory(prefix="hypr-verify-empty-") as empty_home:
                verify(["-c", str(HYPR_DIR / "hyprland.lua")], Path(empty_home))

        with self.subTest(case="regular_config_mid_switch_legacy_variables"):
            with tempfile.TemporaryDirectory(prefix="hypr-verify-midswitch-") as tmp_home:
                home_path = Path(tmp_home)
                _populate_mid_switch_hypr_dir(home_path / ".config" / "hypr")
                verify([], home_path)


if __name__ == "__main__":
    unittest.main()
