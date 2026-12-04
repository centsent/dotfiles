{ pkgs, lib, ... }:
let
  aiSandboxPkg = pkgs.writeShellApplication {
    name = "ai-sandbox";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.git
      pkgs.jq
    ];
    text = ''
      exec ${pkgs.bash}/bin/bash ${./ai-sandbox.sh} "$@"
    '';
  };

  aiTaskPkg = pkgs.writeShellApplication {
    name = "ai-task";
    runtimeInputs = [
      pkgs.python3
      pkgs.git
    ];
    text = ''
      exec ${pkgs.python3}/bin/python3 ${./ai-task.py} "$@"
    '';
  };

  aiAssistantSyncPkg = pkgs.writeShellApplication {
    name = "ai-assistant-sync";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.uv
    ];
    text = ''
      set -euo pipefail
      VENV_DIR="$HOME/.local/share/ai-assistant/.venv"
      CONFIG_DIR="$HOME/.config/ai-assistant"
      mkdir -p "$(dirname "$VENV_DIR")" "$CONFIG_DIR"
      chmod 700 "$CONFIG_DIR"

      # Prefer the system/host Python (glibc /lib64/ld-linux-x86-64.so.2) so CUDA
      # driver libraries (/usr/lib64/libcuda.so.1) load cleanly on Gentoo.
      PYTHON_BIN=""
      for candidate in \
        /usr/bin/python3 \
        "$HOME/.local/share/mise/shims/python3" \
        "$(command -v python3 || true)"; do
        if [ -n "$candidate" ] && [ -x "$candidate" ]; then
          PYTHON_BIN="$candidate"
          break
        fi
      done
      if [ -z "$PYTHON_BIN" ]; then
        echo "ai-assistant-sync: no host python3 found" >&2
        exit 1
      fi

      if [ ! -x "$VENV_DIR/bin/python" ]; then
        uv venv --python "$PYTHON_BIN" "$VENV_DIR"
      fi
      uv pip install --python "$VENV_DIR/bin/python" \
        faster-whisper \
        "av<17" \
        nvidia-cublas-cu12 \
        nvidia-cudnn-cu12 \
        "python-telegram-bot[job-queue]>=21.0" \
        httpx

      umask 077
      cat > "$CONFIG_DIR/env.example" <<'EOF'
      # Copy this file to ~/.config/ai-assistant/env (chmod 600) and fill in your credentials.
      # Once non-empty, start the service: systemctl --user enable --now ai-telegram-assistant.service
      TELEGRAM_BOT_TOKEN=
      TELEGRAM_USER_ID=

      # Local RTX 3070 faster-whisper settings
      WHISPER_MODEL=turbo
      WHISPER_DEVICE=cuda
      WHISPER_COMPUTE_TYPE=float16

      # Default Q&A backend: claude | claude-fable | agy | gemini | codex | http (switchable in Telegram via /claude, /fable, /agy, /gemini, /codex, /agent)
      ASSISTANT_BACKEND=claude
      MAGPIE_GATEWAY_URL=http://127.0.0.1:3425

      # Workspace root for Telegram /task remote sandbox dispatch (Bubblewrap + Git Worktree + Herdr)
      AI_WORKSPACE_ROOT=/home/gentty/workspace
      TASK_REQUIRE_CONFIRM=1

      # Optional daily scheduled briefing (leave empty to disable)
      DAILY_BRIEFING_HHMM=
      DAILY_BRIEFING_TZ=Asia/Taipei
      EOF
      chmod 600 "$CONFIG_DIR/env.example"

      echo "ai-assistant-sync: ready at $VENV_DIR"
      echo "Configure credentials: cp $CONFIG_DIR/env.example $CONFIG_DIR/env && chmod 600 $CONFIG_DIR/env"
    '';
  };

  aiAssistantRunPkg = pkgs.writeShellApplication {
    name = "ai-assistant-run";
    runtimeInputs = [
      pkgs.coreutils
      aiSandboxPkg
      aiTaskPkg
    ];
    text = ''
      set -euo pipefail
      VENV_DIR="$HOME/.local/share/ai-assistant/.venv"
      if [ ! -x "$VENV_DIR/bin/python" ]; then
        echo "ai-assistant-run: virtualenv missing at $VENV_DIR; run ai-assistant-sync first" >&2
        exit 1
      fi

      # Expose pip-installed NVIDIA cuBLAS/cuDNN libraries alongside host /usr/lib64/libcuda.so.1.
      EXTRA_LIBS=""
      for lib_dir in "$VENV_DIR"/lib/python*/site-packages/nvidia/*/lib; do
        if [ -d "$lib_dir" ]; then
          EXTRA_LIBS="''${EXTRA_LIBS:+$EXTRA_LIBS:}$lib_dir"
        fi
      done
      if [ -d /usr/lib64 ]; then
        EXTRA_LIBS="''${EXTRA_LIBS:+$EXTRA_LIBS:}/usr/lib64"
      fi
      export LD_LIBRARY_PATH="''${EXTRA_LIBS}''${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
      export PATH="${aiTaskPkg}/bin:${aiSandboxPkg}/bin:$HOME/.local/bin:$HOME/.bun/bin:$HOME/.nix-profile/bin:$HOME/.local/share/mise/shims:/usr/local/bin:/usr/bin:/bin"

      exec "$VENV_DIR/bin/python" ${./ai-assistant.py} "$@"
    '';
  };
in
{
  home.packages = [
    aiSandboxPkg
    aiTaskPkg
    aiAssistantSyncPkg
    aiAssistantRunPkg
  ];

  home.sessionVariables = {
    AGY_CLI_OSC7501 = "on";
  };

  # Keep ~/bin/ai-sandbox.sh compatibility path documented in the workflow spec.
  home.file."bin/ai-sandbox.sh".source = "${aiSandboxPkg}/bin/ai-sandbox";

  # Herdr (herdr-core) configuration and ready-made coding agent templates.
  xdg.configFile = {
    "herdr-core/config.toml".text = ''
      shell = ["zsh"]
      draft_wait = 15
    '';

    "herdr-core/templates/claude-coder.md".text = ''
      ---
      name: claude-coder
      description: Main coding agent routed through local Magpie (Claude Opus 5.5 primary; no silent Fable/Codex failover)
      command: claude
      ---

      You are running in a persistent Herdr terminal on the Gentoo AI hub.
      - Inspect CodeGraph first when `.codegraph/` is present.
      - Prefer small, verified commits on an isolated branch; never `git push` without explicit confirmation.
      - Report concise results and verification output when finished or blocked.
    '';

    "herdr-core/templates/claude-fable.md".text = ''
      ---
      name: claude-fable
      description: Explicit Claude Fable 5.2 coding agent (falls back to Claude Opus 5.5 in Magpie when 7d Fable quota is exhausted)
      command: claude --model group/claude-fable --dangerously-skip-permissions
      ---

      You are running in a persistent Herdr terminal on the Gentoo AI hub with explicit Claude Fable 5.2 routing.
      - Inspect CodeGraph first when `.codegraph/` is present.
      - Prefer small, verified commits on an isolated branch; never `git push` without explicit confirmation.
      - Report concise results and verification output when finished or blocked.
    '';

    "herdr-core/templates/agy-ultra.md".text = ''
      ---
      name: agy-ultra
      description: Official Antigravity CLI (Google AI Ultra 20x direct connection, zero OAuth proxy risk)
      command: agy --dangerously-skip-permissions
      ---

      You are running via the official Antigravity CLI in a persistent Herdr terminal on the Gentoo AI hub.
      - Inspect CodeGraph first when `.codegraph/` is present.
      - Leverage large context for full-repository audits, architecture analysis, and verified edits.
      - Commit verified changes locally on isolated branches; never `git push` without explicit confirmation.
    '';

    "herdr-core/templates/gemini-auditor.md".text = ''
      ---
      name: gemini-auditor
      description: Large-context architecture auditor and researcher routed through local Magpie (Gemini Ultra primary)
      command: gemini
      ---

      You are running in a persistent Herdr terminal on the Gentoo AI hub.
      - Perform deep cross-file analysis, architecture reviews, and long-document synthesis.
      - Do not modify files unless explicitly asked to apply changes.
      - Summarize concrete findings with exact file paths and line numbers.
    '';

    "herdr-core/templates/codex-advisor.md".text = ''
      ---
      name: codex-advisor
      description: Second-opinion algorithm and debugging advisor routed through local Magpie (ChatGPT Plus primary)
      command: codex --no-daemon
      ---

      You are running in a persistent Herdr terminal as a second-opinion reviewer.
      - Challenge assumptions, inspect edge cases, and propose concrete alternatives.
      - Keep changes strictly scoped and never push to remotes.
    '';
  };

  # Note: magpie.service is managed directly by `magpie daemon install` so self-updates work.
  systemd.user.services = lib.mkIf pkgs.stdenv.isLinux {
    herdr-core = {
      Unit = {
        Description = "Herdr persistent terminal core for AI agents";
        After = [ "network-online.target" ];
        ConditionFileIsExecutable = "%h/.local/bin/herdr-core";
      };
      Service = {
        ExecStart = "%h/.local/bin/herdr-core serve";
        Environment = [
          "PATH=%h/.local/bin:%h/.bun/bin:%h/.nix-profile/bin:%h/.local/share/mise/shims:%h/.cargo/bin:/usr/local/bin:/usr/bin:/bin"
          "AGY_CLI_OSC7501=on"
        ];
        Restart = "on-failure";
        RestartSec = 3;
        UMask = "0077";
      };
      Install = {
        WantedBy = [ "default.target" ];
      };
    };

    ai-telegram-assistant = {
      Unit = {
        Description = "Telegram daily assistant with RTX 3070 faster-whisper";
        After = [
          "network-online.target"
          "magpie.service"
        ];
        ConditionFileIsExecutable = "%h/.local/share/ai-assistant/.venv/bin/python";
        ConditionFileNotEmpty = "%h/.config/ai-assistant/env";
      };
      Service = {
        EnvironmentFile = "%h/.config/ai-assistant/env";
        ExecStart = "${aiAssistantRunPkg}/bin/ai-assistant-run";
        Restart = "on-failure";
        RestartSec = 5;
        UMask = "0077";
        NoNewPrivileges = true;
      };
      Install = {
        WantedBy = [ "default.target" ];
      };
    };
  };
}
