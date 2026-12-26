#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat >&2 <<'EOF'
Usage: ai-sandbox.sh <MAIN_REPO> <WORKTREE_DIR> <COMMAND> [ARGS...]

Run an AI coding agent inside an isolated sandbox (Bubblewrap on Linux,
Seatbelt sandbox-exec on macOS) bound strictly to an independent Git worktree
and the main repository's .git metadata directory. Host credentials (~/.ssh,
~/.aws, ~/.gnupg, ~/.config/sops, ~/.config/ai-assistant) and the main repository
working tree are never exposed to writes or credential reads.
EOF
  exit 2
}

if [ "$#" -lt 3 ]; then
  usage
fi

resolve_path() {
  (cd "$1" && pwd -P)
}

OS_NAME="$(uname -s)"

if [ "$OS_NAME" = "Darwin" ]; then
  SANDBOX_EXEC_BIN="/usr/bin/sandbox-exec"
  if [ ! -x "$SANDBOX_EXEC_BIN" ]; then
    echo "ai-sandbox: macOS sandbox-exec not found at $SANDBOX_EXEC_BIN" >&2
    exit 127
  fi
else
  BWRAP_BIN="$(command -v bwrap || true)"
  if [ -z "$BWRAP_BIN" ] && [ -x /usr/bin/bwrap ]; then
    BWRAP_BIN="/usr/bin/bwrap"
  fi
  if [ -z "$BWRAP_BIN" ]; then
    echo "ai-sandbox: bubblewrap (bwrap) not found in PATH or /usr/bin/bwrap" >&2
    exit 127
  fi
fi

if [ ! -d "$1" ]; then
  echo "ai-sandbox: MAIN_REPO directory does not exist: $1" >&2
  exit 1
fi
if [ ! -d "$2" ]; then
  echo "ai-sandbox: WORKTREE_DIR directory does not exist: $2" >&2
  exit 1
fi

MAIN_REPO="$(resolve_path "$1")"
WORKTREE_DIR="$(resolve_path "$2")"
shift 2

if [ ! -d "$MAIN_REPO/.git" ]; then
  echo "ai-sandbox: MAIN_REPO must contain a .git directory (got: $MAIN_REPO)" >&2
  exit 1
fi

if [ "$MAIN_REPO" = "$WORKTREE_DIR" ]; then
  echo "ai-sandbox: refusing to run inside MAIN_REPO directly; create an isolated git worktree first" >&2
  exit 1
fi

case "$WORKTREE_DIR" in
  "$MAIN_REPO"/*)
    echo "ai-sandbox: WORKTREE_DIR must live outside MAIN_REPO ($WORKTREE_DIR is inside $MAIN_REPO)" >&2
    exit 1
    ;;
esac

HOME_ROOT="${AI_SANDBOX_HOME_ROOT:-/tmp/ai-homes}"
SANDBOX_NAME="$(basename "$WORKTREE_DIR")"
SANDBOX_HOME="$HOME_ROOT/$SANDBOX_NAME"
mkdir -p -m 0700 \
  "$SANDBOX_HOME" \
  "$SANDBOX_HOME/.claude" \
  "$SANDBOX_HOME/.gemini" \
  "$SANDBOX_HOME/.codex" \
  "$SANDBOX_HOME/.pi/agent" \
  "$SANDBOX_HOME/.pi/agent/sessions" \
  "$SANDBOX_HOME/.config" \
  "$SANDBOX_HOME/.cache"
SANDBOX_HOME="$(resolve_path "$SANDBOX_HOME")"
REAL_HOME="$(resolve_path "$HOME")"

TARGET_CMD_BASE="$(basename -- "$1")"
PI_AUTH_ENABLED=0
case "${AI_SANDBOX_PI_AUTH:-}" in
  1|true|TRUE|yes|YES|on|ON)
    PI_AUTH_ENABLED=1
    ;;
  0|false|FALSE|no|NO|off|OFF)
    PI_AUTH_ENABLED=0
    ;;
  "")
    if [ "$TARGET_CMD_BASE" = "pi" ]; then
      PI_AUTH_ENABLED=1
    fi
    ;;
esac

# Always clear any leftover auth.json mountpoint/symlink from prior runs in this sandbox home.
rm -f "$SANDBOX_HOME/.pi/agent/auth.json"

# Materialize credential-free Claude Code settings with CodeGraph MCP allow rules.
jq -n '{
  skipDangerousModePermissionPrompt: true,
  permissions: {
    allow: [
      "mcp__codegraph__codegraph_explore",
      "mcp__codegraph__codegraph_search",
      "mcp__codegraph__codegraph_node",
      "mcp__codegraph__codegraph_callers",
      "mcp__codegraph__codegraph_callees",
      "mcp__codegraph__codegraph_impact",
      "mcp__codegraph__codegraph_files",
      "mcp__codegraph__codegraph_status"
    ]
  }
}' > "$SANDBOX_HOME/.claude/settings.json"
chmod 600 "$SANDBOX_HOME/.claude/settings.json"

# Materialize credential-free Gemini CLI settings for direct official CLI/API usage.
GEMINI_MODEL="${AI_SANDBOX_GEMINI_MODEL:-gemini-2.5-pro}"
jq -n --arg model "$GEMINI_MODEL" '{
  mcpServers: {
    codegraph: {
      type: "stdio",
      command: "codegraph",
      args: ["serve", "--mcp"]
    }
  },
  model: {
    name: $model
  },
  ui: {
    theme: "GitHub"
  }
}' > "$SANDBOX_HOME/.gemini/settings.json"
chmod 600 "$SANDBOX_HOME/.gemini/settings.json"

# Copy global non-secret instruction and configuration files into the writable sandbox directories.
# Nix store sources are 0444 symlinks; remove any prior target and install at 0600 so repeat runs succeed.
copy_writable_file() {
  local src="$1"
  local dst="$2"
  if [ -r "$src" ]; then
    rm -f "$dst"
    install -m 600 "$src" "$dst"
  fi
}

copy_writable_file "$HOME/.claude/CLAUDE.md" "$SANDBOX_HOME/.claude/CLAUDE.md"
copy_writable_file "$HOME/.gemini/GEMINI.md" "$SANDBOX_HOME/.gemini/GEMINI.md"
copy_writable_file "$HOME/.pi/agent/AGENTS.md" "$SANDBOX_HOME/.pi/agent/AGENTS.md"
copy_writable_file "$HOME/.pi/agent/settings.json" "$SANDBOX_HOME/.pi/agent/settings.json"
copy_writable_file "$HOME/.pi/agent/models-store.json" "$SANDBOX_HOME/.pi/agent/models-store.json"

# Minimal git identity for local commits only (no credential helper, no SSH signing).
GIT_USER_NAME="$(git config --global --get user.name 2>/dev/null || echo "AI Sandbox")"
GIT_USER_EMAIL="$(git config --global --get user.email 2>/dev/null || echo "ai-sandbox@localhost")"
cat > "$SANDBOX_HOME/.gitconfig" <<EOF
[user]
	name = $GIT_USER_NAME
	email = $GIT_USER_EMAIL
[safe]
	directory = *
[credential]
	helper =
EOF
chmod 600 "$SANDBOX_HOME/.gitconfig"

if [ "$OS_NAME" = "Darwin" ]; then
  sb_escape() {
    printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'
  }
  SB_PROFILE="$SANDBOX_HOME/seatbelt.sb"
  ESC_HOME="$(sb_escape "$REAL_HOME")"
  ESC_REPO="$(sb_escape "$MAIN_REPO")"
  ESC_WT="$(sb_escape "$WORKTREE_DIR")"
  ESC_SB_HOME="$(sb_escape "$SANDBOX_HOME")"
  if [ -d "$REAL_HOME/.config/pi-hub-pack" ]; then
    ln -sfn "$REAL_HOME/.config/pi-hub-pack" "$SANDBOX_HOME/.config/pi-hub-pack"
  fi
  if [ -d "$REAL_HOME/.pi/agent/skills" ]; then
    ln -sfn "$REAL_HOME/.pi/agent/skills" "$SANDBOX_HOME/.pi/agent/skills"
  fi
  if [ -d "$REAL_HOME/.local/share/pi-node" ]; then
    mkdir -p -m 0700 "$SANDBOX_HOME/.local/share"
    ln -sfn "$REAL_HOME/.local/share/pi-node" "$SANDBOX_HOME/.local/share/pi-node"
  fi

  PI_DENY_READ_RULE=""
  PI_ALLOW_LOCK_WRITE_RULE=""
  if [ "$PI_AUTH_ENABLED" -eq 1 ]; then
    if [ -r "$REAL_HOME/.pi/agent/auth.json" ]; then
      ln -sfn "$REAL_HOME/.pi/agent/auth.json" "$SANDBOX_HOME/.pi/agent/auth.json"
      PI_ALLOW_LOCK_WRITE_RULE="  (subpath \"${ESC_HOME}/.pi/agent/auth.json.lock\")"
    fi
  else
    PI_DENY_READ_RULE="  (literal \"${ESC_HOME}/.pi/agent/auth.json\")"
  fi

  cat > "$SB_PROFILE" <<EOF
(version 1)
(allow default)
(deny file-read*
  (subpath "${ESC_HOME}/.ssh")
  (subpath "${ESC_HOME}/.aws")
  (subpath "${ESC_HOME}/.gnupg")
  (subpath "${ESC_HOME}/.config/sops")
  (subpath "${ESC_HOME}/.config/ai-assistant")
  (literal "${ESC_HOME}/.pi/agent/mcp-auth.json")
${PI_DENY_READ_RULE}
  (literal "${ESC_REPO}/.env")
  (literal "${ESC_REPO}/.env.local")
  (literal "${ESC_REPO}/.env.production"))
(deny file-write*
  (subpath "${ESC_HOME}")
  (subpath "${ESC_REPO}"))
(allow file-write*
  (subpath "${ESC_REPO}/.git")
  (subpath "${ESC_WT}")
  (subpath "${ESC_SB_HOME}")
${PI_ALLOW_LOCK_WRITE_RULE})
EOF
  chmod 600 "$SB_PROFILE"

  MAC_PATH="$REAL_HOME/.pi/agent/bin:$REAL_HOME/.local/bin:$REAL_HOME/.bun/bin:$REAL_HOME/.nix-profile/bin:$REAL_HOME/.local/share/mise/shims:$REAL_HOME/.cargo/bin:/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
  env_args=(
    "HOME=$SANDBOX_HOME"
    "USER=${USER:-$(id -un)}"
    "LOGNAME=${LOGNAME:-${USER:-$(id -un)}}"
    "TERM=${TERM:-xterm-256color}"
    "LANG=${LANG:-en_US.UTF-8}"
    "PATH=$MAC_PATH"
    "GIT_TERMINAL_PROMPT=0"
  )
  for safe_var in \
    COLORTERM TERM_PROGRAM TERM_PROGRAM_VERSION HC_TERMINAL_ID \
    PI_PROGRAM_STATUS PI_OFFLINE PI_SKIP_VERSION_CHECK PI_DISABLE_RTK \
    PI_HYPERLINKS PI_IMAGE_PROTOCOL PI_TRUE_COLOR PI_CLIPBOARD_OSC52 \
    PI_CLEAR_ON_SHRINK PI_HARDWARE_CURSOR AI_HUB_PI_DISABLE_DYNAMIC_MCP; do
    if [ -n "${!safe_var:-}" ]; then
      env_args+=("${safe_var}=${!safe_var}")
    fi
  done
  if [ "$PI_AUTH_ENABLED" -eq 1 ]; then
    if [ -n "${PI_DANGEROUSLY_SKIP_PERMISSIONS:-}" ]; then
      env_args+=("PI_DANGEROUSLY_SKIP_PERMISSIONS=${PI_DANGEROUSLY_SKIP_PERMISSIONS}")
    fi
    if [ -z "${PI_PROGRAM_STATUS:-}" ] && [ -n "${HC_TERMINAL_ID:-}" ]; then
      env_args+=("PI_PROGRAM_STATUS=1")
    fi
  fi
  cd "$WORKTREE_DIR"
  exec /usr/bin/env -i "${env_args[@]}" "$SANDBOX_EXEC_BIN" -f "$SB_PROFILE" "$@"
fi

bwrap_args=(
  --unshare-pid
  --unshare-ipc
  --unshare-uts
  --die-with-parent
  --ro-bind /usr /usr
)

# Preserve Gentoo merged-usr symlinks cleanly (/bin -> usr/bin, etc.).
for sys_path in /bin /sbin /lib /lib64; do
  if [ -L "$sys_path" ]; then
    bwrap_args+=(--symlink "$(readlink "$sys_path")" "$sys_path")
  elif [ -d "$sys_path" ]; then
    bwrap_args+=(--ro-bind "$sys_path" "$sys_path")
  fi
done

if [ -d /nix ]; then
  bwrap_args+=(--ro-bind /nix /nix)
fi

# Minimal /etc read-only whitelist (DNS, TLS roots, user/group names, dynamic linker cache).
for etc_path in \
  /etc/resolv.conf \
  /etc/hosts \
  /etc/nsswitch.conf \
  /etc/passwd \
  /etc/group \
  /etc/localtime \
  /etc/ssl \
  /etc/ca-certificates \
  /etc/ld.so.cache \
  /etc/ld.so.conf \
  /etc/ld.so.conf.d; do
  bwrap_args+=(--ro-bind-try "$etc_path" "$etc_path")
done

# Virtual filesystems first: --tmpfs /tmp MUST precede WORKTREE_DIR bind.
bwrap_args+=(
  --proc /proc
  --dev /dev
  --tmpfs /tmp
)

# Replace real $HOME with isolated SANDBOX_HOME BEFORE submounts and repo .git binds.
bwrap_args+=(
  --bind "$SANDBOX_HOME" "$HOME"
)

# Read-only toolchain & agent binary submounts under $HOME (never credential dirs).
for tool_dir in \
  "$HOME/.nix-profile" \
  "$HOME/.local/bin" \
  "$HOME/.local/share/claude" \
  "$HOME/.local/share/mise" \
  "$HOME/.local/share/pi-node" \
  "$HOME/.config/mise" \
  "$HOME/.config/pi-hub-pack" \
  "$HOME/.pi/agent/bin" \
  "$HOME/.pi/agent/install" \
  "$HOME/.pi/agent/skills" \
  "$HOME/.bun" \
  "$HOME/.codex/packages" \
  "$HOME/.codegraph" \
  "$HOME/.cargo" \
  "$HOME/.rustup"; do
  bwrap_args+=(--ro-bind-try "$tool_dir" "$tool_dir")
done

# Expose Pi's auth.json read-only ONLY when Pi auth mode is explicitly enabled (or target is pi).
# $SANDBOX_HOME/.pi/agent stays writable so proper-lockfile can create auth.json.lock for reads
# while host ~/.pi/agent/auth.json remains immutable.
if [ "$PI_AUTH_ENABLED" -eq 1 ]; then
  bwrap_args+=(--ro-bind-try "$HOME/.pi/agent/auth.json" "$HOME/.pi/agent/auth.json")
fi

# Mount ONLY main repo .git metadata and the isolated worktree (never main repo working tree).
bwrap_args+=(
  --bind "$MAIN_REPO/.git" "$MAIN_REPO/.git"
  --bind "$WORKTREE_DIR" "$WORKTREE_DIR"
  --chdir "$WORKTREE_DIR"
)

SANDBOX_PATH="$HOME/.pi/agent/bin:$HOME/.local/bin:$HOME/.bun/bin:$HOME/.nix-profile/bin:$HOME/.local/share/mise/shims:$HOME/.cargo/bin:/usr/local/bin:/usr/bin:/bin"

# Wipe all host environment variables (SSH_AUTH_SOCK, cloud keys, tokens) and set explicit safe ones.
bwrap_args+=(
  --clearenv
  --setenv HOME "$HOME"
  --setenv USER "${USER:-$(id -un)}"
  --setenv LOGNAME "${LOGNAME:-${USER:-$(id -un)}}"
  --setenv TERM "${TERM:-xterm-256color}"
  --setenv LANG "${LANG:-C.UTF-8}"
  --setenv PATH "$SANDBOX_PATH"
  --setenv GIT_TERMINAL_PROMPT "0"
)

# Preserve non-secret terminal/Herdr/Pi vars so interactive agents still report OSC 7501 status.
for safe_var in \
  COLORTERM TERM_PROGRAM TERM_PROGRAM_VERSION HC_TERMINAL_ID \
  PI_PROGRAM_STATUS PI_OFFLINE PI_SKIP_VERSION_CHECK PI_DISABLE_RTK \
  PI_HYPERLINKS PI_IMAGE_PROTOCOL PI_TRUE_COLOR PI_CLIPBOARD_OSC52 \
  PI_CLEAR_ON_SHRINK PI_HARDWARE_CURSOR AI_HUB_PI_DISABLE_DYNAMIC_MCP; do
  if [ -n "${!safe_var:-}" ]; then
    bwrap_args+=(--setenv "$safe_var" "${!safe_var}")
  fi
done
if [ "$PI_AUTH_ENABLED" -eq 1 ]; then
  if [ -n "${PI_DANGEROUSLY_SKIP_PERMISSIONS:-}" ]; then
    bwrap_args+=(--setenv PI_DANGEROUSLY_SKIP_PERMISSIONS "${PI_DANGEROUSLY_SKIP_PERMISSIONS}")
  fi
  if [ -z "${PI_PROGRAM_STATUS:-}" ] && [ -n "${HC_TERMINAL_ID:-}" ]; then
    bwrap_args+=(--setenv PI_PROGRAM_STATUS "1")
  fi
fi

exec "$BWRAP_BIN" "${bwrap_args[@]}" -- "$@"
