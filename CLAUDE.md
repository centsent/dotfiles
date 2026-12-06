# Dotfiles Project Guidelines (`CLAUDE.md`)

## Repository Architecture

This repository manages personal workstations on **Gentoo Linux** (`gentoo`, `x86_64-linux`, user `gentty`) and **Intel macOS** (`x86_64`, user `theodo`):

- **`ansible/`**: System provisioning and macOS user environment — Gentoo bootloader, Portage packages & overlays, system tuning, `tailscale`, `dae`, `greetd`, `nix_installer`; Intel macOS `macports` (prebuilt CLI binaries), `homebrew` (GUI casks & fonts), `macos_home` (dotfiles, Mise CLI pins, SOPS SSH config, AI workflow wrappers); and repository-linked Neovim / Doom Emacs directories.
- **`nix/`**: [Home Manager](https://github.com/nix-community/home-manager) flake for Gentoo (`x86_64-linux`) — user packages, shell configuration (Zsh, Starship, Zoxide, Mise), terminal emulators, Hyprland, user systemd services, and AI workflow tooling (`nix/modules/core/ai-workflow.nix`). Verbatim application configs in `nix/.config/` are shared between Gentoo Nix and macOS Ansible.
- **Secrets**: Encrypted with SOPS + age/SSH keys in `ansible/group_vars/all/secrets.sops.yaml` (see `.sops.yaml`).

## CodeGraph First

This repository is indexed by CodeGraph (`.codegraph/` exists at the repo root). Before running broad grep/find searches or reading many files, query CodeGraph first:

- MCP tools: `codegraph_explore`, `codegraph_node`
- Shell CLI: `codegraph explore "<symbol names or question>"` / `codegraph node <symbol-or-file>`

## Required Quality Gates & Invariants

Before finishing any change to this repository:

1. **Format Nix files (on Linux/Gentoo)**: `cd nix && bash ../scripts/nix.sh fmt .`
2. **Run full checks**: `make check` (runs `tests/` unit tests, Ansible syntax checks for Gentoo/macOS/migration playbooks, `yamllint ansible/`, `ansible-lint ansible/`, plus `nix/tests/`, `nix fmt -- --check .`, and `nix flake check nix` on Linux).
3. **Gentoo Nix & macOS Ansible parity**: `nix/tests/test_home_configurations.py` evaluates `homeConfigurations.gentoo` (`x86_64-linux`), while `tests/test_provisioning.py` tests macOS `macports` and `macos_home` roles in isolated temporary directories. Keep shared AI workflow scripts (`ai-sandbox.sh`, `ai-task.py`, `git-commit.py`) and Zsh helpers aligned across both platforms.
4. **No network side effects in `home.activation`**: Never add `mise install`, `doom sync`, `ollama pull`, `uv pip install`, or other download/install commands to Home Manager activation hooks; expose explicit `*-sync` helpers instead (`dotfiles-tools-sync`, `dotfiles-doom-sync`, `ai-assistant-sync`).
5. **Security & Git red lines**:
   - Never commit decrypted SOPS secrets, `.env` files, API keys, or OAuth credentials.
   - Never run `git push` unless explicitly instructed by the user.
   - Use local `aic` / `aim` or standard local `git commit` when commits are requested.

## Local & Federated AI Workflow Commands (Gentoo Hub + Laptop + iMac Pro)

- **Cross-Platform Git Worktree Sandbox**: `~/bin/ai-sandbox.sh <MAIN_REPO> <WORKTREE_DIR> <CMD...>` (also on PATH as `ai-sandbox`). Uses `bwrap` on Linux and `/usr/bin/sandbox-exec` (Seatbelt) on macOS. Never exposes `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.config/sops`, `~/.config/magpie`, or host `.env`; routes model traffic through local redacting Magpie (`127.0.0.1:3425`) via a scoped gateway key and auto-detects Hub (`group/*`) vs remote node (`hub/group/*`) routing groups.
- **Task Orchestrator (Worktree + Herdr + Dual-Track Sandbox & Failover)**:
  - `ai-task start <repo> <task-id> [--on <machine>] [--agent claude|claude-fable|agy|gemini|codex] [--prompt "..."]` (`claude-fabel` / `fable` accepted as aliases for `claude-fable`).
  - `claude`/`claude-fable`/`gemini`/`codex` run inside `ai-sandbox` + local Magpie (`127.0.0.1:3425`); `agy` runs the official Antigravity CLI directly inside the isolated Git Worktree with `--sandbox` (never proxy Antigravity OAuth through Magpie).
  - Pre-flight quota failover reads `~/.config/magpie/quotas.json`: default `claude` follows `claude-opus-5-5 -> agy -> codex/gpt-6.2-sol`; explicit `claude-fable` follows `claude-fable-5-2 -> claude-opus-5-5 -> agy -> codex/gpt-6.2-sol`.
  - `ai-task ls [--on <machine>]` / `ai-task diff <repo> <task-id> [--on <machine>]` / `ai-task clean <repo> <task-id> [--on <machine>]`
- **Herdr Federated Terminals**: `hc machine ls` (`laptop`, `imac`), `hc ls`, `hc attach [machine/]term`, `hc templates` (`claude-coder`, `claude-fable`, `agy-ultra`, `gemini-auditor`, `codex-advisor`), `hc server status` (managed by `herdr-core.service` with `AGY_CLI_OSC7501=on`). Interactive Zsh commands `agy`, `agyf`, `claudef`, `claudefable` (`claude-fable` / `claude-fabel`), `codexf` automatically run inside `hc` and attach in place (bypass with `HC_BYPASS=1`) so live OSC 7501 progress is always visible in Herdr App and Telegram `/tasks`.
- **Magpie Model Gateway (`127.0.0.1:3425`, Hub LAN-shared over Tailscale)**: `magpie status`, `magpie quota`, `magpie groups`, `magpie ls`. Hub holds Claude Max ↔ ChatGPT Plus ↔ Copilot OAuth sessions with `magpie lan on`; remote nodes (`laptop`, `imac`) run local redacting Magpie pointing `remote-magpie` (`id=hub`) to the Hub over Tailscale with per-node gateway keys. Routing groups (Option 1 — Codex quota protected): `group/coding-main` (`claude/claude-opus-5-5` only), `group/deep-context` & `group/claude-fable` (`claude/claude-fable-5-2 -> claude/claude-opus-5-5`), `group/second-opinion` (`codex/gpt-6.2-sol -> claude/claude-opus-5-5 -> copilot/gpt-6-luna`). Never import Antigravity OAuth into Magpie.
- **Daily Assistant & Multi-Machine Remote Dispatcher (Telegram + RTX 3070 `faster-whisper`)**: `ai-assistant-sync`, `ai-assistant-run`, `systemctl --user status ai-telegram-assistant.service`. Registers 19 native Telegram commands (`BOT_COMMANDS`) + interactive `/menu`, `/machines`, `/quota` (Magpie + official `agy usage`), `/usage`, `/claude`, `/fable`, `/agy`, `/gemini`, `/codex`, `/agent` Q&A switching (with automatic `claude -> agy -> codex` and `claude-fable -> claude -> agy -> codex` failover) and `/task [@machine] <repo> [agent] <prompt>`, `/tasks`, `/peek`, `/send`, `/diff`, `/clean` for Hub and remote machine sandbox dispatch with completion notifications.
