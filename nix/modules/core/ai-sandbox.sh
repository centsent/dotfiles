#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat >&2 <<'EOF'
Usage: ai-sandbox.sh <MAIN_REPO> <WORKTREE_DIR> <COMMAND> [ARGS...]

Run an AI coding agent inside an isolated sandbox (Bubblewrap on Linux,
Seatbelt sandbox-exec on macOS) bound strictly to an independent Git worktree
and the main repository's .git metadata directory. Host credentials (~/.ssh,
~/.aws, ~/.gnupg, ~/.config/sops, ~/.config/magpie) and the main repository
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
  "$SANDBOX_HOME/.config" \
  "$SANDBOX_HOME/.cache"
SANDBOX_HOME="$(resolve_path "$SANDBOX_HOME")"
REAL_HOME="$(resolve_path "$HOME")"

GATEWAY_URL="${AI_SANDBOX_GATEWAY_URL:-http://127.0.0.1:3425}"
GATEWAY_KEY_FILE="${AI_SANDBOX_GATEWAY_KEY_FILE:-$HOME/.config/ai-workflow/sandbox-gateway.key}"
SANDBOX_GATEWAY_KEY="${MAGPIE_GATEWAY_KEY:-}"
if [ -z "$SANDBOX_GATEWAY_KEY" ] && [ -r "$GATEWAY_KEY_FILE" ]; then
  SANDBOX_GATEWAY_KEY="$(tr -d '\r\n' < "$GATEWAY_KEY_FILE")"
fi

DEFAULT_MODEL_PREFIX="group"
if [ -n "$SANDBOX_GATEWAY_KEY" ] && [ "${AI_SANDBOX_SKIP_MAGPIE_CONFIG:-0}" != "1" ] && command -v magpie >/dev/null 2>&1; then
  if magpie models 2>/dev/null | grep 'hub/group/coding-main' >/dev/null; then
    DEFAULT_MODEL_PREFIX="hub/group"
  fi
  CLAUDE_MODEL="${AI_SANDBOX_CLAUDE_MODEL:-${DEFAULT_MODEL_PREFIX}/coding-main}"
  if CLAUDE_JSON="$(magpie agent config claude --gateway "$GATEWAY_URL" --key-env MAGPIE_GATEWAY_KEY --model "$CLAUDE_MODEL" --json 2>/dev/null)"; then
    while IFS= read -r item; do
      rel_path="$(printf '%s' "$item" | jq -r '.path')"
      content="$(printf '%s' "$item" | jq -r '.content')"
      target="$SANDBOX_HOME/$rel_path"
      mkdir -p "$(dirname "$target")"
      if [ "$rel_path" = ".claude/settings.json" ]; then
        printf '%s' "$content" | jq '
          .skipDangerousModePermissionPrompt = true
          | .permissions = ((.permissions // {}) + {
              allow: (((.permissions.allow // []) + [
                "mcp__codegraph__codegraph_explore",
                "mcp__codegraph__codegraph_search",
                "mcp__codegraph__codegraph_node",
                "mcp__codegraph__codegraph_callers",
                "mcp__codegraph__codegraph_callees",
                "mcp__codegraph__codegraph_impact",
                "mcp__codegraph__codegraph_files",
                "mcp__codegraph__codegraph_status"
              ]) | unique)
            })
        ' > "$target"
      else
        printf '%s' "$content" > "$target"
      fi
      chmod 600 "$target"
    done < <(printf '%s' "$CLAUDE_JSON" | jq -c '.files[]')
  fi

  CODEX_MODEL="${AI_SANDBOX_CODEX_MODEL:-${DEFAULT_MODEL_PREFIX}/second-opinion}"
  if CODEX_JSON="$(magpie agent config codex --gateway "$GATEWAY_URL" --key-env MAGPIE_GATEWAY_KEY --model "$CODEX_MODEL" --json 2>/dev/null)"; then
    while IFS= read -r item; do
      rel_path="$(printf '%s' "$item" | jq -r '.path')"
      content="$(printf '%s' "$item" | jq -r '.content')"
      target="$SANDBOX_HOME/$rel_path"
      mkdir -p "$(dirname "$target")"
      printf '%s' "$content" > "$target"
      chmod 600 "$target"
    done < <(printf '%s' "$CODEX_JSON" | jq -c '.files[]')
  fi
fi

# Materialize credential-free Gemini CLI settings (uses GEMINI_API_KEY + GOOGLE_GEMINI_BASE_URL).
GEMINI_MODEL="${AI_SANDBOX_GEMINI_MODEL:-${DEFAULT_MODEL_PREFIX}/deep-context}"
jq -n --arg model "$GEMINI_MODEL" '{
  mcpServers: {
    codegraph: {
      type: "stdio",
      command: "codegraph",
      args: ["serve", "--mcp"]
    }
  },
  security: {
    auth: {
      selectedType: "gemini-api-key"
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

# Copy global non-secret instruction files into the writable sandbox directories.
if [ -r "$HOME/.claude/CLAUDE.md" ]; then
  cp "$HOME/.claude/CLAUDE.md" "$SANDBOX_HOME/.claude/CLAUDE.md"
fi
if [ -r "$HOME/.gemini/GEMINI.md" ]; then
  cp "$HOME/.gemini/GEMINI.md" "$SANDBOX_HOME/.gemini/GEMINI.md"
fi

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
  cat > "$SB_PROFILE" <<EOF
(version 1)
(allow default)
(deny file-read*
  (subpath "${ESC_HOME}/.ssh")
  (subpath "${ESC_HOME}/.aws")
  (subpath "${ESC_HOME}/.gnupg")
  (subpath "${ESC_HOME}/.config/sops")
  (subpath "${ESC_HOME}/.config/magpie")
  (subpath "${ESC_HOME}/.config/ai-workflow")
  (literal "${ESC_REPO}/.env")
  (literal "${ESC_REPO}/.env.local")
  (literal "${ESC_REPO}/.env.production"))
(deny file-write*
  (subpath "${ESC_HOME}")
  (subpath "${ESC_REPO}"))
(allow file-write*
  (subpath "${ESC_REPO}/.git")
  (subpath "${ESC_WT}")
  (subpath "${ESC_SB_HOME}"))
EOF
  chmod 600 "$SB_PROFILE"

  MAC_PATH="$REAL_HOME/.local/bin:$REAL_HOME/.bun/bin:$REAL_HOME/.nix-profile/bin:$REAL_HOME/.local/share/mise/shims:$REAL_HOME/.cargo/bin:/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
  env_args=(
    "HOME=$SANDBOX_HOME"
    "USER=${USER:-$(id -un)}"
    "LOGNAME=${LOGNAME:-${USER:-$(id -un)}}"
    "TERM=${TERM:-xterm-256color}"
    "LANG=${LANG:-en_US.UTF-8}"
    "PATH=$MAC_PATH"
    "GIT_TERMINAL_PROMPT=0"
  )
  for safe_term_var in COLORTERM TERM_PROGRAM TERM_PROGRAM_VERSION HC_TERMINAL_ID; do
    if [ -n "${!safe_term_var:-}" ]; then
      env_args+=("${safe_term_var}=${!safe_term_var}")
    fi
  done
  if [ -n "$SANDBOX_GATEWAY_KEY" ]; then
    env_args+=(
      "MAGPIE_GATEWAY_KEY=$SANDBOX_GATEWAY_KEY"
      "ANTHROPIC_BASE_URL=$GATEWAY_URL"
      "GOOGLE_GEMINI_BASE_URL=$GATEWAY_URL"
      "GEMINI_API_KEY=$SANDBOX_GATEWAY_KEY"
      "OPENAI_BASE_URL=$GATEWAY_URL/v1"
      "OPENAI_API_KEY=$SANDBOX_GATEWAY_KEY"
    )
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
  "$HOME/.config/mise" \
  "$HOME/.bun" \
  "$HOME/.codex/packages" \
  "$HOME/.codegraph" \
  "$HOME/.cargo" \
  "$HOME/.rustup"; do
  bwrap_args+=(--ro-bind-try "$tool_dir" "$tool_dir")
done

# Mount ONLY main repo .git metadata and the isolated worktree (never main repo working tree).
bwrap_args+=(
  --bind "$MAIN_REPO/.git" "$MAIN_REPO/.git"
  --bind "$WORKTREE_DIR" "$WORKTREE_DIR"
  --chdir "$WORKTREE_DIR"
)

SANDBOX_PATH="$HOME/.local/bin:$HOME/.bun/bin:$HOME/.nix-profile/bin:$HOME/.local/share/mise/shims:$HOME/.cargo/bin:/usr/local/bin:/usr/bin:/bin"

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

# Preserve non-secret terminal/Herdr identity vars so interactive agents still report OSC 7501 status.
for safe_term_var in COLORTERM TERM_PROGRAM TERM_PROGRAM_VERSION HC_TERMINAL_ID; do
  if [ -n "${!safe_term_var:-}" ]; then
    bwrap_args+=(--setenv "$safe_term_var" "${!safe_term_var}")
  fi
done

if [ -n "$SANDBOX_GATEWAY_KEY" ]; then
  bwrap_args+=(
    --setenv MAGPIE_GATEWAY_KEY "$SANDBOX_GATEWAY_KEY"
    --setenv ANTHROPIC_BASE_URL "$GATEWAY_URL"
    --setenv GOOGLE_GEMINI_BASE_URL "$GATEWAY_URL"
    --setenv GEMINI_API_KEY "$SANDBOX_GATEWAY_KEY"
    --setenv OPENAI_BASE_URL "$GATEWAY_URL/v1"
    --setenv OPENAI_API_KEY "$SANDBOX_GATEWAY_KEY"
  )
fi

exec "$BWRAP_BIN" "${bwrap_args[@]}" -- "$@"
