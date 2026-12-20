"""Exercise entry points and role behavior in temporary directories only."""

import getpass
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
ANSIBLE = (
    str(ROOT / ".venv/bin/ansible-playbook")
    if (ROOT / ".venv/bin/ansible-playbook").exists()
    else shutil.which("ansible-playbook")
)
ROLES = ROOT / "ansible/roles"


class AnsibleFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="dotfiles-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.env = {
            **os.environ,
            "ANSIBLE_CONFIG": str(ROOT / "ansible/ansible.cfg"),
            "ANSIBLE_ROLES_PATH": str(self.base / "roles") + os.pathsep + str(ROLES),
            "ANSIBLE_NOCOLOR": "1",
        }

    def play(self, tasks, variables=None, success=True, extra_args=()):
        path = self.base / "play.yml"
        path.write_text(
            yaml.safe_dump(
                [
                    {
                        "name": "Temporary role regression test",
                        "hosts": "localhost",
                        "gather_facts": False,
                        "vars": {
                            "ansible_become": False,
                            "ansible_python_interpreter": sys.executable,
                            **(variables or {}),
                        },
                        "tasks": tasks,
                    }
                ]
            )
        )
        result = subprocess.run(
            [ANSIBLE, "-i", "localhost,", "-c", "local", str(path), *extra_args],
            cwd=ROOT,
            env=self.env,
            text=True,
            capture_output=True,
        )
        if success:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout + result.stderr


class ProvisioningTest(AnsibleFixture):
    def test_bootstrap_runs_system_then_pinned_home_manager(self):
        calls = self.base / "calls.jsonl"
        executable = self.base / "command"
        executable.write_text(
            f"#!{sys.executable}\nimport json,os,sys\n"
            "with open(os.environ['TEST_CALLS'], 'a') as f:\n"
            " f.write(json.dumps({'args':sys.argv[1:], 'config':os.environ['ANSIBLE_CONFIG']})+'\\n')\n"
            "sys.exit(int(os.environ.get('TEST_EXIT','0')))\n"
        )
        executable.chmod(0o755)
        args = [
            "make",
            "INVENTORY_FILE=hosts_gentoo",
            "ANSIBLE_ARGS=",
            "HOME_MANAGER_BACKUP_EXT=backup-test",
            f"ANSIBLE_PLAYBOOK={executable}",
            f"NIX={executable}",
        ]
        result = subprocess.run(
            args,
            cwd=ROOT,
            env={**self.env, "TEST_CALLS": str(calls)},
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        events = [json.loads(line) for line in calls.read_text().splitlines()]
        self.assertEqual(len(events), 2)
        self.assertIn("ansible/gentoo.yml", events[0]["args"])
        self.assertEqual(events[0]["config"], str(ROOT / "ansible/ansible.cfg"))
        self.assertEqual(
            events[1]["args"],
            [
                "run",
                str(ROOT / "nix") + "#home-manager",
                "--",
                "switch",
                "-b",
                "backup-test",
                "--flake",
                str(ROOT / "nix") + "#gentoo",
            ],
        )
        calls.unlink()
        failed = subprocess.run(
            args,
            cwd=ROOT,
            env={**self.env, "TEST_CALLS": str(calls), "TEST_EXIT": "37"},
            text=True,
            capture_output=True,
        )
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(len(calls.read_text().splitlines()), 1)

    def test_macos_bootstrap_and_home_run_ansible_without_nix(self):
        calls = self.base / "calls.jsonl"
        ansible_exec = self.base / "ansible-mock"
        nix_exec = self.base / "nix-mock"
        ansible_exec.write_text(
            f"#!{sys.executable}\nimport json,os,sys\n"
            "with open(os.environ['TEST_CALLS'], 'a') as f:\n"
            " f.write(json.dumps({'tool':'ansible', 'args':sys.argv[1:]})+'\\n')\n"
        )
        nix_exec.write_text(
            f"#!{sys.executable}\nimport sys\nsys.exit(99)\n"
        )
        ansible_exec.chmod(0o755)
        nix_exec.chmod(0o755)

        bootstrap = subprocess.run(
            [
                "make",
                "bootstrap",
                "INVENTORY_FILE=hosts_macos",
                "ANSIBLE_ARGS=",
                f"ANSIBLE_PLAYBOOK={ansible_exec}",
                f"NIX={nix_exec}",
            ],
            cwd=ROOT,
            env={**self.env, "TEST_CALLS": str(calls)},
            text=True,
            capture_output=True,
        )
        self.assertEqual(bootstrap.returncode, 0, bootstrap.stdout + bootstrap.stderr)
        events = [json.loads(line) for line in calls.read_text().splitlines()]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["tool"], "ansible")
        self.assertIn("ansible/macos.yml", events[0]["args"])

        calls.unlink()
        home = subprocess.run(
            [
                "make",
                "home",
                "INVENTORY_FILE=hosts_macos",
                f"ANSIBLE_PLAYBOOK={ansible_exec}",
                f"NIX={nix_exec}",
            ],
            cwd=ROOT,
            env={**self.env, "TEST_CALLS": str(calls)},
            text=True,
            capture_output=True,
        )
        self.assertEqual(home.returncode, 0, home.stdout + home.stderr)
        events = [json.loads(line) for line in calls.read_text().splitlines()]
        self.assertEqual(len(events), 1)
        self.assertEqual(
            events[0]["args"],
            ["-i", "ansible/hosts_macos", "ansible/macos.yml", "--tags", "home"],
        )
        self.assertNotIn("--ask-become-pass", events[0]["args"])

    def test_make_selects_matching_playbook_without_host_pattern_warnings(self):
        for inventory, play in (
            ("hosts_macos", "Set up macOS workstation"),
            ("hosts_gentoo", "Set up Gentoo workstation"),
        ):
            for target in ("install", "run"):
                with self.subTest(inventory=inventory, target=target):
                    result = subprocess.run(
                        [
                            "make",
                            target,
                            f"INVENTORY_FILE={inventory}",
                            "ANSIBLE_ARGS=--list-tasks",
                        ],
                        cwd=ROOT,
                        env=self.env,
                        text=True,
                        capture_output=True,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn(play, result.stdout)
                    self.assertNotIn("Could not match supplied host pattern", result.stderr)

    def test_nix_flakes_tag_reaches_tasks_and_their_prerequisites(self):
        result = subprocess.run(
            [
                ANSIBLE,
                "-i",
                "ansible/hosts_gentoo",
                "ansible/gentoo.yml",
                "--list-tasks",
                "--tags",
                "nix_flakes",
            ],
            cwd=ROOT,
            env=self.env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Ensure Nix Flakes features are enabled", result.stdout)
        self.assertIn("Set fact for Nix config directory path", result.stdout)
        self.assertNotIn("Run installer script", result.stdout)

        macos_tasks = subprocess.run(
            [
                ANSIBLE,
                "-i",
                "ansible/hosts_macos",
                "ansible/macos.yml",
                "--list-tasks",
            ],
            cwd=ROOT,
            env=self.env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(macos_tasks.returncode, 0, macos_tasks.stdout + macos_tasks.stderr)
        self.assertNotIn("nix_installer", macos_tasks.stdout)
        self.assertIn("macports", macos_tasks.stdout)
        self.assertIn("macos_home", macos_tasks.stdout)

    def test_macports_skips_installer_when_port_exists_and_handles_check_mode(self):
        prefix = self.base / "opt_local"
        tasks = [
            {"ansible.builtin.include_role": {"name": "macports"}},
        ]
        variables = {
            "macports_prefix": str(prefix),
            "macports_script_dir": str(self.base),
            "macports_packages": [],
            "macports_download_url": "file:///nonexistent-dotfiles-macports.pkg",
            "ansible_facts": {"env": {"PATH": os.environ["PATH"]}},
        }
        check_output = self.play(tasks, variables, extra_args=("--check",))
        self.assertIn("Would install MacPorts", check_output)
        self.assertNotIn("Run the MacPorts package installer", check_output)

        (prefix / "bin").mkdir(parents=True)
        (prefix / "bin/port").write_text("#!/bin/sh\nexit 0\n")
        (prefix / "bin/port").chmod(0o755)
        for flags in ((), ("--check",)):
            with self.subTest(flags=flags):
                output = self.play(tasks, variables, extra_args=flags)
                self.assertRegex(output, r"changed=0\b")
                self.assertNotIn("Run the MacPorts package installer", output)

    def test_macos_home_replaces_legacy_nix_links_preserves_rime_state_and_converges(self):
        fake_home = self.base / "home"
        fake_home.mkdir()
        (fake_home / ".config/direnv").mkdir(parents=True)
        (fake_home / ".config/yazi/plugins").mkdir(parents=True)
        (fake_home / ".config/yazi/flavors").mkdir(parents=True)
        (fake_home / ".ssh").mkdir(mode=0o700)
        (fake_home / "Library/Rime/jyut6ping3.userdb").mkdir(parents=True)
        (fake_home / "Library/Fonts/HomeManager").mkdir(parents=True)

        # Pre-seed legacy Home Manager /nix/store and sops-nix symlinks, plus
        # mutable Rime userdb state and an unmanaged conflicting leaf file.
        (fake_home / ".zshrc").symlink_to("/nix/store/fake-hm/.zshrc")
        (fake_home / ".zprofile").symlink_to("/nix/store/fake-hm/.zprofile")
        (fake_home / ".config/direnv/direnvrc").symlink_to("/nix/store/fake-hm/direnvrc")
        (fake_home / ".config/mise").symlink_to("/nix/store/fake-hm/.config/mise")
        (fake_home / ".config/yazi/plugins/office.yazi").symlink_to(
            "/nix/store/fake-hm/office.yazi"
        )
        (fake_home / ".ssh/config").symlink_to(
            str(fake_home / ".config/sops-nix/secrets/tailscale_ssh_config")
        )
        (fake_home / "Library/Fonts/.home-manager-fonts-version").symlink_to(
            "/nix/store/fake-hm/fonts-version"
        )
        rime_userdb = fake_home / "Library/Rime/jyut6ping3.userdb/data.mdb"
        rime_userdb.write_bytes(b"cantonese-user-dictionary")
        rime_conflict = fake_home / "Library/Rime/default.custom.yaml"
        rime_conflict.write_text("user unmanaged override\n")

        mock_bin = self.base / "bin"
        mock_bin.mkdir()
        mock_sops = mock_bin / "sops"
        mock_sops.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "if '--version' in sys.argv:\n"
            "    print('sops 3.13.3')\n"
            "elif 'decrypt' in sys.argv or '--decrypt' in sys.argv:\n"
            "    print('tailscale_ssh_config: |\\n  Host tailnet-box\\n    User testuser\\n')\n"
            "else:\n"
            "    sys.exit(1)\n"
        )
        mock_sops.chmod(0o755)
        fake_sops_file = self.base / "secrets.sops.yaml"
        fake_sops_file.write_text("tailscale_ssh_config: ENC[AES256_GCM,data:fake]\n")

        tasks = [{"ansible.builtin.include_role": {"name": "macos_home"}}]
        variables = {
            "macos_home_dir": str(fake_home),
            "macos_home_repo_root": str(ROOT),
            "macos_home_backup_ext": "backup-test",
            "macos_home_git_sources": [],
            "macos_home_manage_ssh_config": True,
            "macos_home_sops_file": str(fake_sops_file),
            "macos_home_sops_binary": str(mock_sops),
            "ansible_facts": {"env": {"HOME": str(fake_home), "PATH": os.environ["PATH"]}},
        }

        self.play(tasks, variables)
        second = self.play(tasks, variables)
        self.assertRegex(second, r"changed=0\b")

        self.assertFalse((fake_home / ".config/mise").is_symlink())
        self.assertTrue((fake_home / ".config/mise/config.toml").is_symlink())
        self.assertEqual(
            (fake_home / ".config/mise/config.toml").resolve(),
            (ROOT / "nix/.config/mise/config.toml").resolve(),
        )
        self.assertTrue((fake_home / ".config/mise/conf.d/macos-cli.toml").is_file())
        self.assertFalse((fake_home / ".config/direnv/direnvrc").is_symlink())
        self.assertFalse((fake_home / ".config/direnv/direnvrc").exists())
        zprofile = fake_home / ".zprofile"
        self.assertFalse(zprofile.is_symlink())
        self.assertTrue(zprofile.is_file())
        self.assertNotIn("/nix/store", zprofile.read_text())
        self.assertFalse((fake_home / "Library/Fonts/HomeManager").exists())
        self.assertFalse((fake_home / "Library/Fonts/.home-manager-fonts-version").exists())
        self.assertEqual(rime_userdb.read_bytes(), b"cantonese-user-dictionary")
        self.assertTrue(rime_conflict.is_symlink())
        self.assertEqual(
            (fake_home / "Library/Rime/default.custom.yaml.backup-test").read_text(),
            "user unmanaged override\n",
        )
        ssh_config = fake_home / ".ssh/config"
        self.assertFalse(ssh_config.is_symlink())
        self.assertEqual(ssh_config.stat().st_mode & 0o777, 0o600)
        ssh_config_text = ssh_config.read_text()
        self.assertIn("Include config.d/*.conf", ssh_config_text)
        self.assertIn("ControlMaster auto", ssh_config_text)

        ssh_sops = fake_home / ".ssh/config.d/10-tailscale-sops.conf"
        self.assertFalse(ssh_sops.is_symlink())
        self.assertEqual(ssh_sops.stat().st_mode & 0o777, 0o600)
        self.assertIn("Host tailnet-box", ssh_sops.read_text())

        self.assertTrue((fake_home / "bin/ai-sandbox.sh").is_symlink())
        self.assertTrue((fake_home / ".config/herdr-core/config.toml").is_file())
        self.assertTrue((fake_home / ".config/herdr-core/templates/pi-agent.md").is_file())
        self.assertTrue((fake_home / ".config/pi-hub-pack/package.json").is_symlink())
        self.assertTrue((fake_home / ".config/zellij/config.kdl").is_symlink())
        self.assertEqual(
            (fake_home / ".config/zellij/config.kdl").resolve(),
            (ROOT / "nix/.config/zellij/config.kdl").resolve(),
        )
        self.assertFalse((fake_home / ".config/tmux").exists())
        self.assertTrue((fake_home / ".pi/agent/AGENTS.md").is_symlink())
        pi_settings = fake_home / ".pi/agent/settings.json"
        self.assertTrue(pi_settings.is_file())
        self.assertFalse(pi_settings.is_symlink())
        pi_settings_data = json.loads(pi_settings.read_text())
        self.assertIn("~/.config/pi-hub-pack", pi_settings_data.get("packages", []))
        self.assertEqual(pi_settings_data.get("theme"), "obsidian-oled")
        self.assertEqual(pi_settings_data.get("defaultProvider"), "google-ai-ultra")
        self.assertEqual(pi_settings_data.get("defaultModel"), "gemini-4-neon")
        self.assertEqual(pi_settings_data.get("defaultThinkingLevel"), "xhigh")

        # Exercise rendered aic/aim helpers from .zshrc in an isolated Git repo.
        repo = self.base / "repo with spaces"
        nested = repo / "nested"
        nested.mkdir(parents=True)
        commit_calls = self.base / "commit-calls.jsonl"
        mock_commit = mock_bin / "dotfiles-git-commit"
        mock_commit.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "with open(os.environ['COMMIT_TEST_CALLS'], 'a') as f:\n"
            "    f.write(json.dumps({'cwd': os.getcwd(), 'args': sys.argv[1:]}) + '\\n')\n"
        )
        mock_commit.chmod(0o755)
        zsh_env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("GIT_", "MISE_", "__MISE_"))
        }
        zsh_env.update(
            HOME=str(fake_home),
            PATH=str(mock_bin) + os.pathsep + os.environ["PATH"],
            COMMIT_TEST_CALLS=str(commit_calls),
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            MISE_AUTO_INSTALL="0",
            MISE_NOT_FOUND_AUTO_INSTALL="0",
            TERM="dumb",
        )
        subprocess.check_call(["git", "-C", str(repo), "init", "-q"], env=zsh_env)
        (repo / "staged.txt").write_text("staged\n")
        subprocess.check_call(["git", "-C", str(repo), "add", "staged.txt"], env=zsh_env)

        zshrc = (fake_home / ".zshrc").read_text()
        self.assertNotIn("/nix/store", zshrc)
        self.assertIn('pi() { _hc_interactive_agent pi pi -- "$@"; }', zshrc)
        self.assertIn(
            'pif() { _hc_interactive_agent pi pi --approve --dangerously-skip-permissions -- "$@"; }',
            zshrc,
        )
        run_aim = subprocess.run(
            ["zsh", "-f", "-c", f'source "{fake_home}/.zshrc"\nPATH="{mock_bin}:$PATH"\naim'],
            cwd=nested,
            env=zsh_env,
            text=True,
            capture_output=True,
        )
        self.assertNotEqual(run_aim.returncode, 0)
        self.assertIn("staged changes", run_aim.stderr)
        self.assertFalse(commit_calls.exists())

        run_aic = subprocess.run(
            [
                "zsh",
                "-f",
                "-c",
                f'source "{fake_home}/.zshrc"\nPATH="{mock_bin}:$PATH"\naic --model test\nprintf "%s" "$PWD"',
            ],
            cwd=nested,
            env=zsh_env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(run_aic.returncode, 0, run_aic.stderr)
        self.assertEqual(run_aic.stdout, str(nested))
        recorded = [json.loads(line) for line in commit_calls.read_text().splitlines()]
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["cwd"], str(repo))
        self.assertEqual(
            recorded[0]["args"],
            ["--mode", "all", "--repo", str(repo), "--model", "test"],
        )

        # Verify Mise shims on PATH initialize zoxide/starship and eza aliases
        # accept positional path arguments even after macOS path_helper reorders PATH.
        mise_shims = fake_home / ".local/share/mise/shims"
        mise_shims.mkdir(parents=True, exist_ok=True)
        eza_calls = self.base / "eza-calls.jsonl"
        mock_zoxide = mise_shims / "zoxide"
        mock_zoxide.unlink(missing_ok=True)
        mock_zoxide.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "if sys.argv[1:] == ['init', 'zsh']:\n"
            "    print('z() { print -r -- \"z:$*\"; }; zi() { print -r -- \"zi:$*\"; }')\n"
        )
        mock_zoxide.chmod(0o755)
        mock_starship = mise_shims / "starship"
        mock_starship.unlink(missing_ok=True)
        mock_starship.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "if sys.argv[1:] == ['init', 'zsh']:\n"
            "    print('PROMPT=\"STARSHIP_READY \"')\n"
        )
        mock_starship.chmod(0o755)
        mock_eza = mise_shims / "eza"
        mock_eza.unlink(missing_ok=True)
        mock_eza.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "with open(os.environ['EZA_TEST_CALLS'], 'a') as f:\n"
            "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        )
        mock_eza.chmod(0o755)

        zsh_bin = shutil.which("zsh") or "zsh"
        clean_zsh_env = {
            "HOME": str(fake_home),
            "PATH": "/usr/bin:/bin",
            "TERM": "xterm-256color",
            "EZA_TEST_CALLS": str(eza_calls),
        }
        zsh_script = (
            f'source "{fake_home}/.zshenv"\n'
            'PATH="/usr/local/bin:/usr/bin:/bin:$PATH"\n'
            f'source "{fake_home}/.zprofile"\n'
            'print -r -- "PROFILE_PATH=$PATH"\n'
            f'source "{fake_home}/.zshrc"\n'
            'setopt aliases\n'
            'print -r -- "Z_OUT=$(z foo)"\n'
            'print -r -- "ZI_OUT=$(zi bar)"\n'
            'print -r -- "PROMPT_OUT=$PROMPT"\n'
            'l target-dir\n'
            'ls target-dir\n'
        )
        shell_script = self.base / "verify-shell.zsh"
        shell_script.write_text(zsh_script)
        run_shell = subprocess.run(
            [zsh_bin, "-f", str(shell_script)],
            cwd=fake_home,
            env=clean_zsh_env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(run_shell.returncode, 0, run_shell.stdout + run_shell.stderr)
        profile_path_line = next(
            line for line in run_shell.stdout.splitlines() if line.startswith("PROFILE_PATH=")
        )
        profile_entries = profile_path_line.split("=", 1)[1].split(":")
        self.assertLess(
            profile_entries.index(str(mise_shims)),
            profile_entries.index("/usr/local/bin"),
        )
        self.assertLess(
            profile_entries.index("/opt/local/bin"),
            profile_entries.index("/usr/local/bin"),
        )
        self.assertIn("Z_OUT=z:foo", run_shell.stdout, run_shell.stderr)
        self.assertIn("ZI_OUT=zi:bar", run_shell.stdout, run_shell.stderr)
        self.assertIn("PROMPT_OUT=STARSHIP_READY ", run_shell.stdout, run_shell.stderr)
        recorded_eza = [json.loads(line) for line in eza_calls.read_text().splitlines()]
        self.assertEqual(
            recorded_eza,
            [
                ["-al", "--icons=auto", "target-dir"],
                ["--grid", "--color=auto", "--icons=auto", "--all", "target-dir"],
            ],
        )

    def test_flakes_configuration_is_idempotent(self):
        variables = {
            "nix_installer_config_dir_path": str(self.base),
            "nix_installer_user": getpass.getuser(),
        }
        tasks = [
            {
                "ansible.builtin.import_tasks": str(
                    ROLES / "nix_installer/tasks/setup-flakes.yml"
                )
            }
        ]
        self.play(tasks, variables)
        config = (self.base / "nix.conf").read_text()
        self.assertIn("experimental-features = nix-command flakes", config)
        output = self.play(tasks, variables)
        self.assertRegex(output, r"changed=0\b")
        self.assertEqual((self.base / "nix.conf").read_text(), config)

    def test_existing_nix_profile_prevents_reinstall_before_path_is_loaded(self):
        profile_bin = self.base / ".nix-profile/bin"
        profile_bin.mkdir(parents=True)
        (profile_bin / "nix").write_text("existing nix")
        mock_bin = self.base / "bin"
        mock_bin.mkdir()
        which = mock_bin / "which"
        which.write_text("#!/bin/sh\nexit 1\n")
        which.chmod(0o755)
        self.env["PATH"] = str(mock_bin) + os.pathsep + os.environ["PATH"]
        tasks = [
            {
                "ansible.builtin.include_role": {
                    "name": "nix_installer",
                    "tasks_from": "install-nix.yml",
                }
            },
            {"ansible.builtin.assert": {"that": "not nix_installer_should_install"}},
        ]
        variables = {
            "nix_installer_user_details": {"home": str(self.base)},
            "nix_installer_script_dir": str(self.base),
            "nix_installer_download_url": "file:///nonexistent-dotfiles-test-installer",
        }
        for flags in ((), ("--check",)):
            with self.subTest(flags=flags):
                output = self.play(tasks, variables, extra_args=flags)
                self.assertRegex(output, r"changed=0\b")
                self.assertNotIn(
                    "TASK [nix_installer : Run the multi-user installer]", output
                )

    def test_normal_provisioning_does_not_include_storage_migration(self):
        result = subprocess.run(
            [
                ANSIBLE,
                "-i",
                "ansible/hosts_gentoo",
                "ansible/gentoo.yml",
                "--list-tasks",
            ],
            cwd=ROOT,
            env=self.env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("migrate_storage", result.stdout)

    def test_portage_prepares_manifest_before_installing_and_converges(self):
        # Execute the production orchestration with filesystem substitutes for
        # repository setup and emerge. The install substitute requires a manifest.
        role = self.base / "roles/portage_order"
        (role / "tasks").mkdir(parents=True)
        (role / "handlers").mkdir()
        tasks = yaml.safe_load((ROLES / "portage/tasks/main.yml").read_text())
        tasks = [t for t in tasks if "community.general.portage" not in t]
        (role / "tasks/main.yml").write_text(yaml.safe_dump(tasks))
        (role / "tasks/configure_files.yml").write_text(
            yaml.safe_dump(
                [
                    {
                        "ansible.builtin.template": {
                            "src": str(ROLES / "portage/templates/make.conf.j2"),
                            "dest": str(self.base / "make.conf"),
                            "mode": "0644",
                        },
                    }
                ]
            )
        )
        (role / "tasks/manage_overlays.yml").write_text(
            yaml.safe_dump(
                [
                    {
                        "ansible.builtin.copy": {
                            "content": "ebuild",
                            "dest": str(self.base / "ebuild"),
                            "mode": "0644",
                        },
                        "notify": "Generate manifest",
                    }
                ]
            )
        )
        (role / "tasks/install_packages.yml").write_text(
            yaml.safe_dump(
                [
                    {
                        "ansible.builtin.stat": {"path": str(self.base / "Manifest")},
                        "register": "test_manifest",
                    },
                    {"ansible.builtin.assert": {"that": "test_manifest.stat.exists"}},
                ]
            )
        )
        (role / "handlers/main.yml").write_text(
            yaml.safe_dump(
                [
                    {
                        "name": "Generate manifest",
                        "ansible.builtin.copy": {
                            "content": "manifest",
                            "dest": str(self.base / "Manifest"),
                            "mode": "0644",
                        },
                    }
                ]
            )
        )
        entry = [{"ansible.builtin.include_role": {"name": "portage_order"}}]
        variables = {
            "portage_distdir": str(self.base / "distfiles"),
            "ansible_facts": {"processor_vcpus": 2},
        }
        self.play(entry, variables)
        output = self.play(entry, variables)
        self.assertRegex(output, r"changed=0\b")
        self.assertIn(
            f'DISTDIR="{self.base}/distfiles"', (self.base / "make.conf").read_text()
        )

    def test_grub_template_preserves_gpu_unlock_parameter(self):
        grub_dest = self.base / "grub"
        tasks = [
            {
                "ansible.builtin.template": {
                    "src": str(ROLES / "grub/templates/grub.j2"),
                    "dest": str(grub_dest),
                    "mode": "0644",
                }
            }
        ]
        self.play(tasks)
        rendered = grub_dest.read_text()
        self.assertIn("gpu_unlock.targets=0000:2d:00.0", rendered)
        self.assertIn("amd_iommu=on", rendered)
        self.assertIn("iommu=pt", rendered)
        self.assertIn("nvidia_drm.modeset=1", rendered)
        self.assertIn("nvidia_drm.fbdev=1", rendered)

    def test_portage_configure_files_cleans_stale_backups_and_converges(self):
        role = self.base / "roles/portage_cfg"
        (role / "tasks").mkdir(parents=True)
        (role / "defaults").mkdir()
        (role / "handlers").mkdir()
        shutil.copy(
            ROLES / "portage/defaults/main.yml", role / "defaults/main.yml"
        )
        shutil.copy(
            ROLES / "portage/tasks/configure_files.yml", role / "tasks/main.yml"
        )
        shutil.copytree(ROLES / "portage/templates", role / "templates")
        sync_marker = self.base / "sync-notified"
        (role / "handlers/main.yml").write_text(
            yaml.safe_dump(
                [
                    {
                        "name": "Sync portage tree marker",
                        "ansible.builtin.copy": {
                            "content": "synced\n",
                            "dest": str(sync_marker),
                            "mode": "0644",
                        },
                        "listen": "sync portage tree",
                    }
                ]
            )
        )

        etc_portage = self.base / "etc/portage"
        (etc_portage / "package.use").mkdir(parents=True)
        (etc_portage / "package.accept_keywords").mkdir()
        (etc_portage / "package.mask").mkdir()
        (etc_portage / "repos.conf").mkdir()
        stale_files = [
            etc_portage / "package.use/sys.dist_0000",
            etc_portage / "package.use/sys.dist_0000.dist_0000",
            etc_portage / "package.use/00cpu-flags",
            etc_portage / "package.use/installkernel",
            etc_portage / "package.accept_keywords/v2ray",
            etc_portage / "package.mask/ell",
            etc_portage / "repos.conf/eselect-repo.conf~",
        ]
        for path in stale_files:
            path.write_text("stale\n")
        preserved = etc_portage / "package.use/samba"
        preserved.write_text("net-fs/samba -python_single_target_python3_14\n")

        origin_repo = self.base / "gentoo-origin"
        origin_repo.mkdir()
        for git_args in (
            ("init", "-q"),
            ("config", "user.email", "test@example.com"),
            ("config", "user.name", "Test"),
        ):
            subprocess.check_call(["git", "-C", str(origin_repo), *git_args])
        (origin_repo / "metadata").mkdir()
        (origin_repo / "metadata/layout.conf").write_text("masters =\n")
        subprocess.check_call(["git", "-C", str(origin_repo), "add", "."])
        subprocess.check_call(
            ["git", "-C", str(origin_repo), "commit", "-q", "-m", "init"]
        )

        repo_dir = self.base / "gentoo-repo"
        repo_dir.mkdir()
        (repo_dir / "README.rsync").write_text("old rsync tree\n")

        entry = [{"ansible.builtin.include_role": {"name": "portage_cfg"}}]
        variables = {
            "portage_etc_dir": str(etc_portage),
            "portage_distdir": str(self.base / "distfiles"),
            "portage_manage_tmpdir_tmpfs": False,
            "portage_main_repo_location": str(repo_dir),
            "portage_main_repo_sync_uri": f"file://{origin_repo}",
            "ansible_facts": {"processor_vcpus": 32},
        }

        self.play(entry, variables)
        for path in stale_files:
            self.assertFalse(path.exists(), f"stale file left behind: {path}")
        self.assertTrue(preserved.exists())
        self.assertIn("net-fs/samba", preserved.read_text())

        make_conf = (etc_portage / "make.conf").read_text()
        self.assertIn('MAKEOPTS="-j16 -l24"', make_conf)
        self.assertIn(
            'EMERGE_DEFAULT_OPTS="--jobs=4 --load-average=28 --keep-going --getbinpkg --binpkg-respect-use=y"',
            make_conf,
        )
        self.assertIn('FEATURES="binpkg-request-signature"', make_conf)
        self.assertIn('PORTAGE_NICENESS="15"', make_conf)
        self.assertIn('PORTAGE_IONICE_COMMAND="ionice -c 3 -p \\${PID}"', make_conf)
        self.assertIn('PORTAGE_COMPRESS="zstd"', make_conf)
        self.assertIn('USE="pipewire pulseaudio"', make_conf)

        pkg_use_sys = (etc_portage / "package.use/sys").read_text()
        self.assertIn("bmi1 bmi2", pkg_use_sys)
        self.assertIn(">=sys-kernel/installkernel-28 grub dracut", pkg_use_sys)
        self.assertIn("media-video/pipewire sound-server", pkg_use_sys)
        self.assertIn("media-libs/gst-plugins-base X wayland", pkg_use_sys)
        self.assertIn("net-libs/ngtcp2 gnutls", pkg_use_sys)
        self.assertIn("sci-libs/fftw threads", pkg_use_sys)

        pkg_use_cli = (etc_portage / "package.use/cli").read_text()
        self.assertRegex(pkg_use_cli, r"media-video/ffmpeg .*\blame\b.*\bxvid\b")
        self.assertIn("net-firewall/nftables json", pkg_use_cli)

        pkg_use_gui = (etc_portage / "package.use/gui").read_text()
        self.assertNotIn("eglfs", pkg_use_gui)
        self.assertIn("media-libs/libshumate vala", pkg_use_gui)

        self.assertIn(
            "x86-64-v3",
            (etc_portage / "binrepos.conf/gentoobinhost.conf").read_text(),
        )
        self.assertIn(
            "sync-type = git",
            (etc_portage / "repos.conf/gentoo.conf").read_text(),
        )
        self.assertIn(
            'PORTAGE_TMPDIR="/var/tmp/notmpfs"',
            (etc_portage / "env/notmpfs.conf").read_text(),
        )
        self.assertIn(
            "www-client/chromium notmpfs.conf",
            (etc_portage / "package.env/notmpfs").read_text(),
        )
        self.assertTrue((repo_dir / ".git").is_dir())
        self.assertTrue(sync_marker.exists())

        output = self.play(entry, variables)
        self.assertRegex(output, r"changed=0\b")

    def test_system_tuning_files_fstab_and_kvm_pinning_converge(self):
        etc_dir = self.base / "etc"
        etc_dir.mkdir()
        fstab = etc_dir / "fstab"
        fstab.write_text(
            "UUID=1a7a76e6-144d-4062-872f-68ec10d5e240 /tmp ext4 noatime,nosuid,nodev 0 2\n"
        )
        tuning_tasks = [{"ansible.builtin.include_role": {"name": "system_tuning"}}]
        tuning_vars = {
            "system_tuning_etc_dir": str(etc_dir),
            "system_tuning_apply_live": False,
            "system_tuning_automount_resilient_mounts": [r"mnt-fluxo\x2dnas.mount"],
        }
        self.play(tuning_tasks, tuning_vars)

        zram_conf = (etc_dir / "systemd/zram-generator.conf").read_text()
        self.assertIn("zram-size = min(ram / 2, 65536)", zram_conf)
        self.assertIn("compression-algorithm = zstd", zram_conf)

        journald_conf = (
            etc_dir / "systemd/journald.conf.d/99-workstation.conf"
        ).read_text()
        self.assertIn("SystemMaxUse=1G", journald_conf)

        dracut_conf = (etc_dir / "dracut.conf.d/50-workstation.conf").read_text()
        self.assertIn('hostonly="yes"', dracut_conf)
        self.assertIn('compress="zstd"', dracut_conf)

        wait_online = (
            etc_dir / "systemd/system/dhcpcd-wait-online.service"
        ).read_text()
        for expected in (
            "After=dhcpcd.service network.target",
            "Before=network-online.target shutdown.target",
            "TimeoutStartSec=25s",
            "limit=40",
            "/usr/bin/ip -4 route show default",
            "WantedBy=network-online.target",
        ):
            self.assertIn(expected, wait_online)

        resilience_conf = (
            etc_dir
            / r"systemd/system/mnt-fluxo\x2dnas.mount.d/10-automount-resilience.conf"
        ).read_text()
        self.assertIn("StartLimitIntervalSec=0", resilience_conf)

        gentoo_tuning = yaml.safe_load(
            (ROOT / "ansible/group_vars/gentoo/system_tuning.yml").read_text()
        )
        self.assertIn(
            r"mnt-fluxo\x2dnas.mount",
            gentoo_tuning["system_tuning_automount_resilient_mounts"],
        )

        sysctl_conf = (etc_dir / "sysctl.d/99-workstation-tuning.conf").read_text()
        for expected in (
            "vm.swappiness = 100",
            "vm.page-cluster = 0",
            "vm.dirty_bytes = 268435456",
            "vm.max_map_count = 1048576",
        ):
            self.assertIn(expected, sysctl_conf)

        fstab_text = fstab.read_text()
        self.assertNotIn("1a7a76e6-144d-4062-872f-68ec10d5e240", fstab_text)
        self.assertIn(
            "tmpfs /tmp tmpfs size=16G,mode=1777,nosuid,nodev,noatime 0 0", fstab_text
        )
        self.assertRegex(self.play(tuning_tasks, tuning_vars), r"changed=0\b")

        state_path = self.base / "virsh_state.json"
        initial_state = {
            "rancher-manager": {
                "state": "running",
                "config": {"0": "0-31", "1": "0-31"},
                "live": {"0": "0-31", "1": "0-31"},
                "emulator_config": "0-31",
                "emulator_live": "0-31",
            },
            "win11-looking-glass": {
                "state": "shut off",
                "config": {"0": "0-31", "1": "0-31"},
                "emulator_config": "0-31",
            },
        }
        state_path.write_text(json.dumps(initial_state))
        mock_bin = self.base / "bin"
        mock_bin.mkdir(exist_ok=True)
        virsh = mock_bin / "virsh"
        virsh.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "state_file = os.environ['TEST_VIRSH_STATE']\n"
            "with open(state_file) as f:\n"
            "    data = json.load(f)\n"
            "args = sys.argv[1:]\n"
            "if args[:2] == ['--connect', 'qemu:///system']:\n"
            "    args = args[2:]\n"
            "cmd, domain = args[0], args[1]\n"
            "if domain not in data:\n"
            "    sys.exit(1)\n"
            "dom = data[domain]\n"
            "if cmd == 'domstate':\n"
            "    print(dom['state'])\n"
            "    sys.exit(0)\n"
            "if cmd == 'vcpupin':\n"
            "    rest = args[2:]\n"
            "    flags = [a for a in rest if a.startswith('--')]\n"
            "    pos = [a for a in rest if not a.startswith('--')]\n"
            "    if not pos:\n"
            "        scope = 'live' if '--live' in flags else 'config'\n"
            "        for vcpu, cpuset in dom[scope].items():\n"
            "            print(f' {vcpu}    {cpuset}')\n"
            "        sys.exit(0)\n"
            "    vcpu, cpuset = pos[0], pos[1]\n"
            "    if '--config' in flags:\n"
            "        dom['config'][vcpu] = cpuset\n"
            "    if '--live' in flags:\n"
            "        dom['live'][vcpu] = cpuset\n"
            "    with open(state_file, 'w') as f:\n"
            "        json.dump(data, f)\n"
            "    sys.exit(0)\n"
            "if cmd == 'emulatorpin':\n"
            "    rest = args[2:]\n"
            "    flags = [a for a in rest if a.startswith('--')]\n"
            "    pos = [a for a in rest if not a.startswith('--')]\n"
            "    if not pos:\n"
            "        key = 'emulator_live' if '--live' in flags else 'emulator_config'\n"
            "        print('emulator: CPU Affinity')\n"
            "        print('----------------------------------')\n"
            "        print(f'       *: {dom[key]}')\n"
            "        sys.exit(0)\n"
            "    cpuset = pos[0]\n"
            "    if '--config' in flags:\n"
            "        dom['emulator_config'] = cpuset\n"
            "    if '--live' in flags:\n"
            "        dom['emulator_live'] = cpuset\n"
            "    with open(state_file, 'w') as f:\n"
            "        json.dump(data, f)\n"
            "    sys.exit(0)\n"
            "sys.exit(1)\n"
        )
        virsh.chmod(0o755)
        self.env["PATH"] = str(mock_bin) + os.pathsep + self.env["PATH"]
        self.env["TEST_VIRSH_STATE"] = str(state_path)

        pin_tasks = [
            {"ansible.builtin.include_tasks": str(ROLES / "system_tuning/tasks/kvm_pinning.yml")}
        ]
        pin_vars = {
            "system_tuning_libvirt_uri": "qemu:///system",
            "system_tuning_kvm_vcpu_pins": [
                {"domain": "rancher-manager", "cpuset": "8-15,24-31"},
                {"domain": "win11-looking-glass", "cpuset": "8-15,24-31"},
                {"domain": "missing-vm", "cpuset": "8-15,24-31"},
            ],
        }
        check_output = self.play(pin_tasks, pin_vars, extra_args=("--check",))
        self.assertRegex(check_output, r"changed=1\b")
        self.assertIn(
            "changed: [localhost] => (item=rancher-manager -> 8-15,24-31)", check_output
        )
        self.assertIn(
            "changed: [localhost] => (item=win11-looking-glass -> 8-15,24-31)",
            check_output,
        )
        self.assertIn(
            "ok: [localhost] => (item=missing-vm -> 8-15,24-31)", check_output
        )
        self.assertEqual(json.loads(state_path.read_text()), initial_state)

        apply_output = self.play(pin_tasks, pin_vars)
        self.assertRegex(apply_output, r"changed=1\b")
        self.assertIn(
            "changed: [localhost] => (item=rancher-manager -> 8-15,24-31)", apply_output
        )
        self.assertIn(
            "changed: [localhost] => (item=win11-looking-glass -> 8-15,24-31)",
            apply_output,
        )
        self.assertIn(
            "ok: [localhost] => (item=missing-vm -> 8-15,24-31)", apply_output
        )
        updated_state = json.loads(state_path.read_text())
        self.assertEqual(
            updated_state["rancher-manager"]["config"],
            {"0": "8-15,24-31", "1": "8-15,24-31"},
        )
        self.assertEqual(
            updated_state["rancher-manager"]["live"],
            {"0": "8-15,24-31", "1": "8-15,24-31"},
        )
        self.assertEqual(
            updated_state["win11-looking-glass"]["config"],
            {"0": "8-15,24-31", "1": "8-15,24-31"},
        )
        self.assertEqual(
            updated_state["rancher-manager"]["emulator_config"], "8-15,24-31"
        )
        self.assertEqual(
            updated_state["rancher-manager"]["emulator_live"], "8-15,24-31"
        )
        self.assertEqual(
            updated_state["win11-looking-glass"]["emulator_config"], "8-15,24-31"
        )

        repeat_output = self.play(pin_tasks, pin_vars)
        self.assertRegex(repeat_output, r"changed=0\b")

    def test_portage_depclean_defers_unresolved_dependencies_but_surfaces_real_errors(
        self,
    ):
        main_tasks = yaml.safe_load((ROLES / "portage/tasks/main.yml").read_text())
        depclean_tasks = [
            t
            for t in main_tasks
            if t.get("name")
            in (
                "Remove unneeded packages",
                "Warn when depclean is deferred pending a @world update",
            )
        ]
        self.assertEqual(len(depclean_tasks), 2)

        pylib = self.base / "pylib"
        (pylib / "portage").mkdir(parents=True)
        (pylib / "portage/__init__.py").write_text("")
        (pylib / "portage/dbapi.py").write_text("class vartree:\n    vardbapi = None\n")
        (pylib / "portage/exception.py").write_text(
            "class InvalidAtom(Exception):\n    pass\n"
        )

        mock_bin = self.base / "bin"
        mock_bin.mkdir(exist_ok=True)
        emerge = mock_bin / "emerge"
        emerge.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "mode = os.environ['TEST_EMERGE_MODE']\n"
            "if mode == 'unresolved':\n"
            "    sys.stderr.write(' * Dependencies could not be completely resolved due to\\n')\n"
            "    sys.exit(1)\n"
            "if mode == 'error':\n"
            "    sys.stderr.write(' * Permission denied\\n')\n"
            "    sys.exit(1)\n"
            "if mode == 'cleaned':\n"
            "    sys.stdout.write('Number removed: 2\\n')\n"
            "    sys.exit(0)\n"
            "sys.exit(2)\n"
        )
        emerge.chmod(0o755)
        self.env["PATH"] = str(mock_bin) + os.pathsep + self.env["PATH"]
        existing_py = self.env.get("PYTHONPATH", "")
        self.env["PYTHONPATH"] = (
            f"{pylib}{os.pathsep}{existing_py}" if existing_py else str(pylib)
        )

        self.env["TEST_EMERGE_MODE"] = "unresolved"
        deferred = self.play(depclean_tasks, {"portage_depclean": True}, success=True)
        self.assertRegex(deferred, r"changed=0\b")
        self.assertIn("Portage deferred depclean", deferred)

        self.env["TEST_EMERGE_MODE"] = "error"
        self.play(depclean_tasks, {"portage_depclean": True}, success=False)

        self.env["TEST_EMERGE_MODE"] = "cleaned"
        cleaned = self.play(depclean_tasks, {"portage_depclean": True}, success=True)
        self.assertRegex(cleaned, r"changed=1\b")
        self.assertNotIn("Portage deferred depclean", cleaned)

        upgrade_list = subprocess.run(
            [
                "make",
                "portage_upgrade",
                "INVENTORY_FILE=hosts_gentoo",
                "ANSIBLE_ARGS=--list-tasks",
            ],
            cwd=ROOT,
            env=self.env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(
            upgrade_list.returncode, 0, upgrade_list.stdout + upgrade_list.stderr
        )
        self.assertIn(
            "Upgrade @world packages and reconcile changed dependencies",
            upgrade_list.stdout,
        )
        self.assertIn("Remove unneeded packages", upgrade_list.stdout)

        default_list = subprocess.run(
            [
                "make",
                "gentoo",
                "INVENTORY_FILE=hosts_gentoo",
                "ANSIBLE_ARGS=--list-tasks",
            ],
            cwd=ROOT,
            env=self.env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(
            default_list.returncode, 0, default_list.stdout + default_list.stderr
        )
        self.assertNotIn(
            "Upgrade @world packages and reconcile changed dependencies",
            default_list.stdout,
        )

    def _dae_verify_and_template_tasks(self, config_dest):
        """Return the dae URI assertion task followed by rendering config.dae.j2."""
        block_tasks = yaml.safe_load((ROLES / "dae/tasks/main.yml").read_text())[0][
            "block"
        ]
        verify_task = next(
            t
            for t in block_tasks
            if t.get("name") == "Verify dae_nodes are decrypted before rendering config"
        )
        return [
            verify_task,
            {
                "ansible.builtin.template": {
                    "src": str(ROLES / "dae/templates/config.dae.j2"),
                    "dest": str(config_dest),
                    "mode": "0644",
                }
            },
        ]

    def test_dae_role_rejects_encrypted_nodes_before_rendering(self):
        config_dest = self.base / "config.dae"
        tasks = self._dae_verify_and_template_tasks(config_dest)

        output = self.play(
            tasks,
            {"dae_nodes": ["ENC[AES256_GCM,data:fake,type:str]"]},
            success=False,
        )
        self.assertIn("non-URI/encrypted SOPS values", output)
        self.assertFalse(config_dest.exists())

        sample_uri = "vless://test-uuid@192.0.2.1:443?security=reality#test"
        self.play(tasks, {"dae_nodes": [sample_uri]}, success=True)
        rendered = config_dest.read_text()
        self.assertIn(f"'{sample_uri}'", rendered)
        self.assertNotIn("ENC[", rendered)
        for expected in (
            "tailscaled, tailscale) -> must_direct",
            "125.31.2.85/32",
            "fd7a:115c:a1e0::/48",
            "iwanmen.com",
            "fluxo.local",
            "dport(123, 3478, 41641) -> direct",
        ):
            self.assertIn(expected, rendered)

    def test_tailscale_role_renders_configs_and_converges(self):
        etc_dir = self.base / "etc"
        usr_local_dir = self.base / "usr/local"
        (etc_dir / "iwd").mkdir(parents=True)
        (etc_dir / "dhcpcd.conf").write_text("duid\npersistent\n")

        tasks = [{"ansible.builtin.include_role": {"name": "tailscale"}}]
        variables = {
            "tailscale_etc_dir": str(etc_dir),
            "tailscale_usr_local_dir": str(usr_local_dir),
            "tailscale_apply_live": False,
        }
        self.play(tasks, variables)

        modules_conf = (etc_dir / "modules-load.d/90-tailscale-network.conf").read_text()
        self.assertIn("tcp_bbr", modules_conf)
        self.assertIn("sch_fq", modules_conf)

        sysctl_conf = (etc_dir / "sysctl.d/90-tailscale-network.conf").read_text()
        for expected in (
            "net.ipv4.tcp_congestion_control = bbr",
            "net.core.default_qdisc = fq",
            "net.core.rmem_max = 16777216",
            "net.ipv4.tcp_mtu_probing = 1",
            "net.ipv4.tcp_slow_start_after_idle = 0",
        ):
            self.assertIn(expected, sysctl_conf)

        self.assertIn('PORT="0"', (etc_dir / "default/tailscaled").read_text())

        override_conf = (
            etc_dir / "systemd/system/tailscaled.service.d/10-network-tuning.conf"
        ).read_text()
        self.assertIn("iwd.service", override_conf)
        self.assertIn("systemd-sysctl.service", override_conf)

        dhcpcd_conf = (etc_dir / "dhcpcd.conf").read_text()
        self.assertIn("denyinterfaces", dhcpcd_conf)
        self.assertIn("noipv4ll", dhcpcd_conf)

        iwd_conf = (etc_dir / "iwd/main.conf").read_text()
        self.assertIn("BandModifier5GHz=2.0", iwd_conf)
        self.assertIn("PowerSaveDisable=*", iwd_conf)

        mt7921_conf = (etc_dir / "modprobe.d/mt7921e.conf").read_text()
        self.assertIn("disable_aspm=1", mt7921_conf)
        self.assertIn("disable_clc=1", mt7921_conf)

        udev_rule = (etc_dir / "udev/rules.d/90-tailscale-nic-tuning.rules").read_text()
        self.assertIn(f"{usr_local_dir}/libexec/tailscale-nic-tuning", udev_rule)

        helper = usr_local_dir / "libexec/tailscale-nic-tuning"
        self.assertTrue(helper.is_file())
        self.assertTrue(os.access(helper, os.X_OK))

        repeat_output = self.play(tasks, variables)
        self.assertRegex(repeat_output, r"changed=0\b")

    def test_gentoo_secret_loading_overrides_group_vars_without_fact_injection(self):
        gentoo_play = yaml.safe_load((ROOT / "ansible/gentoo.yml").read_text())[0]
        pre_tasks = gentoo_play.get("pre_tasks", [])
        self.assertEqual(len(pre_tasks), 1)
        load_task = pre_tasks[0]
        self.assertIn("ansible.builtin.set_fact", load_task)
        self.assertIn("dae_nodes", load_task["ansible.builtin.set_fact"])
        self.assertTrue(load_task.get("no_log"))
        self.assertIn("always", load_task.get("tags", []))
        self.assertIn(
            "lookup('community.sops.sops'",
            str(load_task["ansible.builtin.set_fact"]["dae_nodes"]),
        )

        mock_bin = self.base / "bin"
        mock_bin.mkdir(exist_ok=True)
        sample_uri = "vless://test-uuid@192.0.2.1:443?security=reality#test"
        mock_sops = mock_bin / "sops"
        mock_sops.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "if '--version' in sys.argv:\n"
            "    print('sops 3.10.0')\n"
            "elif 'decrypt' in sys.argv or '--decrypt' in sys.argv:\n"
            f"    print('dae_nodes:\\n  - \"{sample_uri}\"')\n"
            "else:\n"
            "    sys.exit(1)\n"
        )
        mock_sops.chmod(0o755)
        self.env["PATH"] = str(mock_bin) + os.pathsep + self.env["PATH"]

        inv_dir = self.base / "inv"
        (inv_dir / "group_vars/all").mkdir(parents=True)
        (inv_dir / "hosts").write_text(
            f"[gentoo]\nlocalhost ansible_connection=local ansible_python_interpreter={sys.executable}\n"
        )
        (inv_dir / "group_vars/all/secrets.sops.yaml").write_text(
            yaml.safe_dump({"dae_nodes": ["ENC[AES256_GCM,data:fake,type:str]"]})
        )

        config_dest = self.base / "gentoo-config.dae"
        play_path = inv_dir / "play.yml"
        play_path.write_text(
            yaml.safe_dump(
                [
                    {
                        "name": "Test Gentoo secret loading precedence",
                        "hosts": "gentoo",
                        "gather_facts": False,
                        "vars": {"ansible_become": False},
                        "pre_tasks": pre_tasks,
                        "tasks": self._dae_verify_and_template_tasks(config_dest),
                    }
                ]
            )
        )

        result = subprocess.run(
            [ANSIBLE, "-i", str(inv_dir / "hosts"), str(play_path)],
            cwd=ROOT,
            env=self.env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rendered = config_dest.read_text()
        self.assertIn(f"'{sample_uri}'", rendered)
        self.assertNotIn("ENC[", rendered)

    def test_greetd_template_launches_start_hyprland(self):
        dest = self.base / "greetd-config.toml"
        self.play(
            [
                {
                    "ansible.builtin.template": {
                        "src": str(ROLES / "greetd/templates/greetd-config.toml.j2"),
                        "dest": str(dest),
                        "mode": "0644",
                    }
                }
            ],
            {"ansible_facts": {"env": {"USER": "gentty"}}},
        )
        rendered = dest.read_text()
        self.assertIn(
            'command = "tuigreet --time --asterisks --remember --cmd start-hyprland"',
            rendered,
        )
        self.assertIn('user = "gentty"', rendered)


class StorageTest(AnsibleFixture):
    def setUp(self):
        super().setUp()
        self.source = self.base / "original images"
        self.target = self.base / "new images"
        self.source.mkdir()
        (self.source / "disk.img").write_bytes(b"original image contents")

    def migrate(self, success=True, fail_link=False):
        task_path = ROLES / "migrate_storage/tasks/kvm-data.yml"
        if fail_link:
            tasks = yaml.safe_load(task_path.read_text())
            switch = next(
                t
                for t in tasks
                if t["name"] == "Switch to the new storage with rollback"
            )
            # Inject a failure after link creation, as could happen if subsequent
            # metadata work fails. All copy/rename/link/rollback actions remain real.
            switch["block"][-1]["failed_when"] = True
            task_path = self.base / "fault.yml"
            task_path.write_text(yaml.safe_dump(tasks))
        return self.play(
            [
                {
                    "ansible.builtin.stat": {"path": str(self.source), "follow": False},
                    "register": "test_source",
                },
                {
                    "ansible.builtin.include_tasks": str(task_path),
                    "when": "test_source.stat.isdir | default(false)",
                },
            ],
            {
                "migrate_storage_kvm_source_dir": str(self.source),
                "migrate_storage_kvm_target_dir": str(self.target),
            },
            success=success,
        )

    def test_copy_retains_backup_and_repeat_run_changes_nothing(self):
        self.migrate()
        self.assertTrue(self.source.is_symlink())
        self.assertEqual(self.source.resolve(), self.target)
        backup = Path(str(self.source) + ".pre-migration")
        self.assertEqual(
            (backup / "disk.img").read_bytes(), (self.target / "disk.img").read_bytes()
        )
        self.assertRegex(self.migrate(), r"changed=0\b")

    def test_checksum_detects_corruption_with_matching_size_and_timestamp(self):
        self.target.mkdir()
        original = self.source / "disk.img"
        corrupt = self.target / "disk.img"
        corrupt.write_bytes(b"x" * original.stat().st_size)
        shutil.copystat(original, corrupt)
        self.migrate(success=False)
        self.assertFalse(self.source.is_symlink())
        self.assertEqual(original.read_bytes(), b"original image contents")
        self.assertFalse(Path(str(self.source) + ".pre-migration").exists())

    def test_copy_failure_restores_the_previous_service_state(self):
        self.target.mkdir()
        (self.target / "disk.img").write_bytes(b"conflicting destination")
        state_file = self.base / "service-state"
        role = self.base / "roles/service_recovery"
        (role / "tasks").mkdir(parents=True)
        shutil.copy(
            ROLES / "migrate_storage/tasks/kvm-data.yml", role / "tasks/kvm-data.yml"
        )

        # Replace only libvirt I/O. Ansible executes the production block/always
        # structure and the actual failing filesystem transaction.
        def mock_services(tasks, initial_state):
            for task in tasks:
                if "ansible.builtin.service_facts" in task:
                    del task["ansible.builtin.service_facts"]
                    task["ansible.builtin.set_fact"] = {
                        "ansible_facts": {
                            "services": {"libvirtd.service": {"state": initial_state}}
                        }
                    }
                if "ansible.builtin.service" in task:
                    service = task.pop("ansible.builtin.service")
                    task["ansible.builtin.copy"] = {
                        "content": service["state"],
                        "dest": str(state_file),
                        "mode": "0644",
                    }
                if str(task.get("ansible.builtin.command", "")).startswith("virsh "):
                    task["ansible.builtin.command"] = {
                        "argv": [sys.executable, "-c", "pass"]
                    }
                for section in ("block", "rescue", "always"):
                    mock_services(task.get(section, []), initial_state)

        for initial_state in ("running", "stopped"):
            with self.subTest(initial_state=initial_state):
                tasks = yaml.safe_load(
                    (ROLES / "migrate_storage/tasks/kvm.yml").read_text()
                )
                mock_services(tasks, initial_state)
                (role / "tasks/main.yml").write_text(yaml.safe_dump(tasks))
                self.play(
                    [{"ansible.builtin.include_role": {"name": "service_recovery"}}],
                    {
                        "migrate_storage_libvirt_service": "libvirtd",
                        "migrate_storage_kvm_source_dir": str(self.source),
                        "migrate_storage_kvm_target_dir": str(self.target),
                    },
                    success=False,
                )
                self.assertEqual(
                    state_file.read_text(),
                    "started" if initial_state == "running" else "stopped",
                )
                self.assertFalse(self.source.is_symlink())
                self.assertEqual(
                    (self.source / "disk.img").read_bytes(), b"original image contents"
                )

    def test_failed_switch_restores_original_directory(self):
        self.migrate(success=False, fail_link=True)
        self.assertFalse(self.source.is_symlink())
        self.assertEqual(
            (self.source / "disk.img").read_bytes(), b"original image contents"
        )
        self.assertFalse(Path(str(self.source) + ".pre-migration").exists())


if __name__ == "__main__":
    unittest.main()
