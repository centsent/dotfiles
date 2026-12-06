# Nix / home-manager

User-level configuration for the Gentoo (`x86_64-linux`) workstation: packages,
dotfiles and application settings. System provisioning (bootloader, portage,
services) lives in `../ansible`.

Intel macOS (`x86_64-darwin`) is managed directly by Ansible (`ansible/roles/macos_home`,
`macports`, `homebrew` casks) + Mise instead of Nix, because upstream Nix 2.36+
and Nixpkgs 26.11 dropped `x86_64-darwin`. Verbatim application configs in
`.config/` remain here so Gentoo's pure Nix flake evaluation and macOS Ansible
symlinks share a single source of truth.

## Usage

```bash
# From this directory on Gentoo (x86_64-linux):
home-manager switch --flake .#gentoo    # initial bootstrap: make home in ../

nix fmt .                               # format
nix fmt -- --check .                    # what CI checks
nix flake check                         # verify pinned source hashes
nix flake update                        # refresh flake.lock
```

To check the Gentoo configuration evaluates without activating it:

```bash
nix eval --raw .#homeConfigurations.gentoo.activationPackage.drvPath
```

`nix flake check` verifies the external source hashes. The regression suite
explicitly evaluates `homeConfigurations.gentoo`, which is not a standard flake
check output. Neither operation activates a home generation.

## Layout

```
nix/
├── flake.nix          # Entrypoint: inputs, formatter, homeConfigurations.gentoo.
├── flake.lock         # Pins every input. Committed on purpose.
├── sources.nix        # Commit revisions and hashes for external dotfile sources.
│
├── hosts/             # Host entrypoint and shared module list.
│   ├── common.nix     # Shared modules and Home Manager CLI.
│   └── gentoo.nix     # user gentty, x86_64-linux
│
├── modules/
│   ├── core/          # Packages, shell, git, fonts, environment, zsh aliases.
│   ├── dev/           # Language toolchains and mise.
│   ├── apps/          # Application configuration.
│   │   ├── default.nix      # Cross-platform apps (terminals, tmux, yazi…).
│   │   └── linux-apps.nix   # Hyprland, waybar, swaync, wlogout, flameshot.
│   └── rime/          # Fcitx5 Rime input method configuration.
│
└── .config/           # Verbatim dotfiles shared by Gentoo Nix and macOS Ansible
    ├── hypr/          # Hyprland, configured in Lua.
    ├── nvim/          # LazyVim setup.
    ├── waybar/, swaync/, wlogout/, rime/, doom/, mise/
    └── alacritty/, kitty/, ghostty/, aerospace/
```

Modules that need to reference `.config/` receive the flake root as a `flake`
special argument (see `extraSpecialArgs` in `flake.nix`), e.g.
`source = "${flake}/.config/hypr"`.
Application configuration normally uses `xdg.configFile`; `home.file` is reserved
for non-XDG destinations such as Rime and `.ideavimrc`.

## Ownership and updates

| Resource | Owner | Update command |
|---|---|---|
| Gentoo user packages and most dotfiles | Home Manager | `make home` from the repository root |
| Neovim configuration and writable LazyVim lockfile | Ansible repository symlink | `make neovim` |
| Doom checkout and writable configuration link | Ansible | `make doom-emacs` |
| Mise executable and shell integration (Gentoo) | Home Manager | Update `flake.lock`, then `make home` |
| Global language toolchain versions (shared) | `.config/mise/config.toml` | Edit exact versions, then `dotfiles-tools-sync` |
| Tmux theme and local configuration | Home Manager | Update `sources.nix`, then `make home` |
| Tmux plugins | TPM | Use the explicit install/update bindings in `.config/.tmux.conf.local` |

Home activation does not run Mise installation or Doom synchronization. Use
`dotfiles-tools-sync` after applying toolchain changes, `dotfiles-doom-sync --install`
on first use, and `dotfiles-doom-sync` for later Doom changes. Shell integration
uses the Nix-installed Mise on Gentoo, so an old `~/.local/bin/mise` does not
override it.

TPM is the sole Tmux plugin manager. Automatic plugin updates on launch and reload
are disabled. Editor and TPM plugin state remains outside the Nix package lock.
The editor links depend on this checkout remaining in place.

To update an external source in `sources.nix`, choose a commit revision, calculate
its unpacked SHA-256, update both fields, then run `nix flake check`. Avoid branch
names: an unchanged configuration should fetch the same source on a new machine.

## Shell helpers

`aic` invokes `dotfiles-git-commit --mode all` backed by the local Ollama model
(`dotfiles-git-commit:latest`, fine-tuned from `Qwen3-4B-Instruct-2507` and
quantized to `Q4_K_M`) to stage all staged, unstaged, and untracked changes in
one Conventional Commit. `aim` invokes `dotfiles-git-commit --mode grouped` to
partition uncommitted changes into separate atomic Conventional Commits; it
requires an empty index, so commit or unstage existing staged changes first.
Both helpers resolve the Git worktree root, preserve your current directory,
forward additional arguments (`--model`, `--dry-run`, `--hint`, etc.) to
`dotfiles-git-commit`, and never push to a remote. On Linux, Home Manager also
provides a user `ollama.service` on `127.0.0.1:11434` (`OLLAMA_KEEP_ALIVE=3m`).

Use `rip`, `xcp`, `bat`, and `procs` by name. The standard `rm`, `cp`, `cat`, and
`ps` names retain their normal behavior, and `gh` uses the Nix-installed GitHub CLI.
The on-demand npm commands in `modules/core/zsh-aliases.nix` pin their top-level
package versions; their transitive npm dependencies are not locked by `flake.lock`.
Update those pins explicitly when upgrading the tools.

Run the Git helper regression tests without launching an agent:

```bash
nix shell --inputs-from . nixpkgs#python3 nixpkgs#zsh nixpkgs#git \
  --command python3 -m unittest discover -s tests -v
```

## Adding a module

1. Create `modules/<area>/<name>.nix`.
2. Import it from that area's `default.nix`, or from `linux-apps.nix`.
3. Run `nix fmt .` and evaluate `gentoo`.
