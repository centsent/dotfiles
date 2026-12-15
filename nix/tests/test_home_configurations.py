"""Check effective host behavior without building or activating a generation."""

import json
from pathlib import Path
import subprocess
import unittest


class HomeConfigurationsTest(unittest.TestCase):
    def test_hosts_provide_bootstrap_tools_without_network_activation_hooks(self):
        for host in ("gentoo",):
            with self.subTest(host=host):
                config = json.loads(
                    subprocess.check_output(
                        [
                            "bash",
                            str(Path(__file__).resolve().parents[2] / "scripts/nix.sh"),
                            "eval",
                            "--no-write-lock-file",
                            "--json",
                            f".#homeConfigurations.{host}.config",
                            "--apply",
                            """c: {
                      homeManager = c.programs.home-manager.enable;
                      mise = c.programs.mise.enable;
                      miseTarget = c.xdg.configFile."mise".target;
                      miseSource = c.xdg.configFile."mise".source;
                      piPackTarget = c.xdg.configFile."pi-hub-pack".target;
                      piPackSource = c.xdg.configFile."pi-hub-pack".source;
                      piAgentsMd = c.home.file.".pi/agent/AGENTS.md".source;
                      shell = c.programs.zsh.initContent;
                      activation = builtins.mapAttrs (_: action: action.data) c.home.activation;
                      packages = map (p: p.pname or p.name) c.home.packages;
                      tmuxPlugins = builtins.length c.programs.tmux.plugins;
                      tmuxConfig = c.xdg.configFile."tmux/tmux.conf".enable;
                      zellijTarget = c.xdg.configFile."zellij".target;
                      zellijSource = c.xdg.configFile."zellij".source;
                      sshEnable = c.programs.ssh.enable;
                      sshSopsPath = c.sops.secrets.tailscale_ssh_config.path;
                      sshConfigText = c.home.file.".ssh/config".text;
                      stateVersion = c.home.stateVersion;
                      derivation = c.home.activationPackage.drvPath;
                    }""",
                        ],
                        cwd=Path(__file__).resolve().parents[1],
                        text=True,
                    )
                )
                self.assertTrue(config["homeManager"])
                self.assertTrue(config["mise"])
                self.assertEqual(config["miseTarget"], ".config/mise")
                self.assertTrue(config["miseSource"].endswith("/.config/mise"))
                self.assertEqual(config["piPackTarget"], ".config/pi-hub-pack")
                self.assertTrue(config["piPackSource"].endswith("/.config/pi-hub-pack"))
                self.assertTrue(config["piAgentsMd"].endswith("/.config/pi-hub-pack/AGENTS.md"))
                self.assertIn("piAgentSettings", config["activation"])
                self.assertIn("/bin/mise activate zsh", config["shell"])
                self.assertNotIn("$HOME/.local/bin/mise", config["shell"])
                self.assertIn("dotfiles-tools-sync", config["packages"])
                self.assertIn("dotfiles-doom-sync", config["packages"])
                self.assertIn("dotfiles-git-commit", config["packages"])
                self.assertIn("local-llm-sync", config["packages"])
                self.assertIn("llama-qwen4-server", config["packages"])
                self.assertIn("qwen4", config["packages"])
                self.assertIn("qwen4-web-mcp", config["packages"])
                self.assertIn("qwen4-obsidian-mcp", config["packages"])
                self.assertIn("qwen4-lora-to-gguf", config["packages"])
                self.assertIn("qwen4-obsidian-sft", config["packages"])
                self.assertIn("ai-sandbox", config["packages"])
                self.assertIn("ai-task", config["packages"])
                self.assertIn("ai-assistant-sync", config["packages"])
                self.assertIn("ai-assistant-run", config["packages"])
                self.assertIn("ai-web", config["packages"])
                self.assertIn("ai-hub-app", config["packages"])
                self.assertIn("ai-hub-toggle", config["packages"])
                self.assertIn("ai-hub-waybar", config["packages"])
                for script in config["activation"].values():
                    for command in (
                        "mise install",
                        "mise.run",
                        "DOOM_EXEC",
                        "doom sync",
                        "ollama pull",
                        "ollama create",
                        "uv pip install",
                        "local-llm-sync",
                    ):
                        self.assertNotIn(command, script)
                self.assertEqual(config["tmuxPlugins"], 0)
                self.assertTrue(config["tmuxConfig"])
                self.assertIn("zellij", config["packages"])
                self.assertEqual(config["zellijTarget"], ".config/zellij")
                self.assertTrue(config["zellijSource"].endswith("/.config/zellij"))
                self.assertTrue(config["sshEnable"])
                self.assertTrue(
                    config["sshSopsPath"].endswith(
                        "/.ssh/config.d/10-tailscale-sops.conf"
                    )
                )
                for expected in (
                    "Include config.d/*.conf",
                    "ControlMaster auto",
                    "ControlPath ~/.ssh/cm-%C",
                    "ControlPersist 15m",
                    "ServerAliveInterval 25",
                ):
                    self.assertIn(expected, config["sshConfigText"])
                self.assertEqual(config["stateVersion"], "25.05")
                self.assertTrue(config["derivation"].endswith(".drv"))


if __name__ == "__main__":
    unittest.main()
