# My Personal Dotfiles

My personal `dotfiles` and workstation setup, covering Intel macOS and Gentoo.
The goal is a fully automated, idempotent, version-controlled environment.

The two platforms use complementary stacks that share verbatim application
configurations in [`nix/.config/`](nix/.config):

| Platform | System & Packages | User Environment & Dotfiles |
|---|---|---|
| **macOS (Intel `x86_64`)** | [`ansible/`](ansible) (`macports` prebuilt CLI binaries + `homebrew` GUI casks & fonts) + Mise (`conf.d/macos-cli.toml` prebuilt GitHub Release binaries) | [`ansible/roles/macos_home/`](ansible/roles/macos_home) + [`ansible/roles/common/`](ansible/roles/common) (Nix-free) |
| **Gentoo (`x86_64-linux`)** | [`ansible/`](ansible) (bootloader, portage, flatpak, services, `nix_installer`) | [`nix/`](nix) ([home-manager](https://github.com/nix-community/home-manager)) + Mise (`nix/.config/mise/config.toml`) |

On both platforms, Ansible keeps the Neovim and Doom Emacs configuration linked
directly to this checkout so editor updates can write their state and lockfiles.
On macOS, Homebrew is limited to GUI casks and fonts (Homebrew dropped Intel
`x86_64` formula bottles), while MacPorts and Mise provide pre-compiled CLI
binaries. See [`nix/README.md`](nix/README.md) for Gentoo Home Manager details.

## Features

- **Platforms**: Intel macOS (Sequoia, Nix-free via Ansible + MacPorts + Mise +
  Homebrew Casks) and Gentoo Linux (Ansible + Nix Home Manager + Mise).
- **Shell**: Zsh, Oh My Zsh, fzf-tab, Starship, Zoxide.
- **Terminals**: Alacritty, Kitty, Ghostty.
- **Window Managers**: Hyprland (Linux), AeroSpace (macOS).
- **Editors**: Neovim (LazyVim), Doom Emacs, VS Code, IntelliJ IDEA.
- **Tools**: Git, Tmux, Mise, Topgrade, Flatpak, Yazi.
- **Input Methods**: Rime (Squirrel on macOS, Fcitx5 on Gentoo).
- **Networking**: dae (Gentoo) and Tailscale SSH config, decrypted from
  SOPS-encrypted secrets.

## Prerequisites

- `git`, `make`, and Python 3.13 with `venv` and `pip`.
- Administrator access for system provisioning (`macports`, Gentoo system roles).
- An age/SSH key listed in [`.sops.yaml`](.sops.yaml) (`~/.ssh/id_ed25519`) for
  decrypting `secrets.sops.yaml` (`dae` on Gentoo and `~/.ssh/config`).

## Installation and Usage

```bash
git clone https://github.com/centsent/dotfiles.git
cd dotfiles
make setup       # isolated Ansible tools and pinned Galaxy collections
make bootstrap   # system provisioning + user environment; also the default: make
```

`make setup` installs tools in `.venv/` and collections in `.ansible/collections/`.
The Makefile explicitly selects `ansible/ansible.cfg` and detects macOS or Gentoo.
Unknown hosts fail; use `INVENTORY_FILE=hosts_gentoo` to select an inventory.

- On **macOS**, `make bootstrap` runs `ansible/macos.yml` (`macports`, `homebrew`
  casks/fonts, `macos_home`, `neovim`, `doom_emacs`) without requiring Nix.
  `make home` runs only the user-space `--tags home` tasks (`macos_home` +
  `common`) with no `sudo` prompt. Conflicting unmanaged regular files at symlink
  targets are backed up beside their originals with a UTC timestamp suffix
  (`.backup-YYYYMMDDTHHMMSSZ`) without overwriting existing backups, and mutable
  directories (`~/Library/Rime/*.userdb`, `~/.config/tmux/plugins`) are preserved.
- On **Gentoo**, `make bootstrap` runs `ansible/gentoo.yml` (including
  `nix_installer`), then `make home` switches Home Manager using the CLI pinned
  by `nix/flake.lock`.

Start a new shell after the initial bootstrap to load the user environment.
Toolchain/CLI downloads and Doom initialization are explicit follow-up commands:

```bash
dotfiles-tools-sync          # install pinned Mise toolchains (and macOS CLI tools)
dotfiles-doom-sync --install # initialize Doom on first use
dotfiles-doom-sync           # synchronize Doom after later configuration changes
```

### Individual operations

```bash
make install       # full playbook for the detected inventory
make gentoo        # Gentoo system provisioning
make macos         # macOS full provisioning (MacPorts, Homebrew casks, home)
make home          # apply user environment (Ansible tags on macOS, Home Manager on Gentoo)
make macports      # any other target selects an Ansible tag (e.g. macports, homebrew, grub)
make nix_flakes    # configure Nix flakes on Gentoo
make edit          # edit SOPS-encrypted secrets
make test          # behavior tests using temporary files (runs nix/tests on Linux)
make check         # tests, syntax, yamllint, ansible-lint (plus Nix checks on Linux)
```

`ANSIBLE_ARGS` can override the default `--ask-become-pass`, for example
`make grub ANSIBLE_ARGS='--check --diff --ask-become-pass'`.
For a custom inventory, set `PLAYBOOK` (and `HOME_CONFIGURATION` if using Home
Manager).

### Removing a legacy Nix installation on Intel macOS (optional)

Migrating macOS via `make macos` removes legacy `/nix/store/*` symlinks from
`$HOME` and switches shells to MacPorts + Mise, leaving the `/nix` volume
untouched until you verify the new setup. Once verified, you can reclaim disk
space manually by unloading the Nix daemons and deleting the APFS volume:

```bash
sudo launchctl bootout system /Library/LaunchDaemons/org.nixos.nix-daemon.plist
sudo launchctl bootout system /Library/LaunchDaemons/org.nixos.darwin-store.plist
sudo rm -f /Library/LaunchDaemons/org.nixos.nix-daemon.plist /Library/LaunchDaemons/org.nixos.darwin-store.plist
sudo rm -rf /etc/nix /var/root/.nix-profile /var/root/.nix-defexpr /var/root/.nix-channels
sudo diskutil apfs deleteVolume /nix
```

Also remove the `nix` line from `/etc/synthetic.conf` and `/etc/fstab` (via
`sudo vifs`), then reboot.

### Storage migration

Storage migration is excluded from normal provisioning. Run it explicitly on
Gentoo:

```bash
make migrate_storage ANSIBLE_ARGS='--check --ask-become-pass'
make migrate_storage
```

Shut down all VMs first. The migration checks image contents with checksums,
retains the original VM directory as `images.pre-migration`, and restores
libvirt's previous running/stopped state even if copying fails. A failed link
switch restores the original directory where possible. Resolve an existing
`.pre-migration` backup before retrying; remove it manually only after validating
the migrated VMs. Use a dedicated destination directory for VM storage. Existing
destination images are preserved; checksum differences stop the migration so
conflicts or interrupted copies can be resolved without overwriting either copy.

The old Portage cache is copied without removing originals or overwriting
existing destination files. Portage alone manages `DISTDIR` in `make.conf`, using
`ansible/group_vars/gentoo/storage.yml`; the migration does not edit that file.

## Project Structure Overview

### Ansible

- `*.yml`: Top-level playbooks (`dotfiles.yml`, `macos.yml`, `gentoo.yml`)
  defining the high-level execution flow.
- `hosts_*`: Inventory file per environment (`hosts_macos`, `hosts_gentoo`),
  selected automatically by the Makefile.
- `group_vars/`: Variables per inventory group — `group_vars/macos/` holds
  MacPorts CLI packages and Homebrew casks/fonts, `group_vars/all/secrets.sops.yaml`
  holds encrypted secrets.
- `roles/`:
  - `macos` / `gentoo`: meta-roles listing the dependencies for each OS.
  - Platform roles (`macports`, `homebrew`, `macos_home`, `portage`, `flatpak`,
    `greetd`, `grub`, `dae`, `nix_installer`, …): self-contained, one concern each.

### CI and dependency updates

[CI](.github/workflows/ci.yml) lints Ansible, syntax-checks both inventories and
the migration playbook, and tests bootstrap ordering, tag execution, macOS
dotfile migration/convergence, repeat-run convergence, manifest ordering,
checksum verification and migration rollback in temporary directories. Nix checks
run on Linux to verify `gentoo`, exercise shell helpers, verify activation
contains no toolchain/editor download commands, and verify all pinned external
source hashes.

Python dependencies are locked in `requirements-dev.txt`; edit
`requirements-dev.in` and regenerate with:

```bash
uv pip compile --universal --python-version 3.13 requirements-dev.in -o requirements-dev.txt
make setup
```

Galaxy collection versions live in `ansible/requirements.yml`. Update them
explicitly and run `make check`.

## License

[MIT](LICENSE)
