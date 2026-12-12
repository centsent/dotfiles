{
  pkgs,
  lib,
  flake,
  ...
}:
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
      pkgs.coreutils
      pkgs.python3
      pkgs.git
    ];
    text = ''
      AI_HUB_DIR="''${AI_HUB_DIR:-$HOME/workspace/ai-hub}"
      VENV_DIR="''${AI_HUB_VENV_DIR:-$HOME/.local/share/ai-assistant/.venv}"
      if [ -d "$AI_HUB_DIR/src/ai_hub" ]; then
        export PYTHONPATH="$AI_HUB_DIR/src''${PYTHONPATH:+:$PYTHONPATH}"
        exec ${pkgs.python3}/bin/python3 -m ai_hub.ai_task "$@"
      elif [ -x "$VENV_DIR/bin/ai-task" ]; then
        exec "$VENV_DIR/bin/ai-task" "$@"
      else
        echo "ai-task: ai-hub not found at $AI_HUB_DIR (clone ~/workspace/ai-hub or set AI_HUB_DIR)" >&2
        exit 1
      fi
    '';
  };

  # Reload the running hub after a sync: the venv's ai_hub is an editable install, so new
  # code is on disk at once but the service keeps the routes it imported (new routes 404).
  aiAssistantRestartPkg = pkgs.writeShellApplication {
    name = "ai-assistant-restart";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.gnused
      pkgs.curl
    ];
    text = ''
      exec ${pkgs.bash}/bin/bash ${./ai-assistant-restart.sh} "$@"
    '';
  };

  aiAssistantSyncPkg = pkgs.writeShellApplication {
    name = "ai-assistant-sync";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.uv
    ];
    text = ''
      AI_HUB_DIR="''${AI_HUB_DIR:-$HOME/workspace/ai-hub}"
      VENV_DIR="''${AI_HUB_VENV_DIR:-$HOME/.local/share/ai-assistant/.venv}"
      CONFIG_DIR="$HOME/.config/ai-assistant"
      mkdir -p "$(dirname "$VENV_DIR")" "$CONFIG_DIR"
      chmod 700 "$CONFIG_DIR"

      if [ ! -f "$AI_HUB_DIR/pyproject.toml" ]; then
        echo "ai-assistant-sync: pyproject.toml not found at $AI_HUB_DIR (clone ~/workspace/ai-hub or set AI_HUB_DIR)" >&2
        exit 1
      fi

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
        uv venv --python "$PYTHON_BIN" --no-python-downloads "$VENV_DIR"
      fi

      SYNC_EXTRAS=(--extra assistant --extra web)
      if [ "$(uname -s)" = "Linux" ] && { [ -e /usr/lib64/libcuda.so.1 ] || [ -e /usr/lib/x86_64-linux-gnu/libcuda.so.1 ]; }; then
        SYNC_EXTRAS+=(--extra cuda)
      fi

      VIRTUAL_ENV="$VENV_DIR" uv sync \
        --active \
        --frozen \
        --no-dev \
        --no-python-downloads \
        --project "$AI_HUB_DIR" \
        --python "$VENV_DIR/bin/python" \
        "''${SYNC_EXTRAS[@]}"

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
      WHISPER_IDLE_UNLOAD_SEC=600
      # Voice language: auto (smart Cantonese/Mandarin/English) | yue (Cantonese) | zh | en
      WHISPER_LANGUAGE=auto

      # Default Q&A backend: claude | claude-fable | agy | gemini | codex | qwen4 | http (switchable in Telegram via /claude, /fable, /agy, /gemini, /codex, /qwen4, /agent)
      ASSISTANT_BACKEND=claude
      MAGPIE_GATEWAY_URL=http://127.0.0.1:3425
      CONVERSATION_HISTORY_TURNS=6

      # Optional web search API keys for local /qwen4 (falls back to zero-key DuckDuckGo when empty)
      TAVILY_API_KEY=
      BRAVE_API_KEY=

      # Workspace root for Telegram /task remote sandbox dispatch (Bubblewrap + Git Worktree + Herdr)
      AI_WORKSPACE_ROOT=/home/gentty/workspace
      TASK_REQUIRE_CONFIRM=1

      # Persistent state, notes inbox, Obsidian Vault, and proactive monitoring
      AI_ASSISTANT_STATE_DIR=
      AI_ASSISTANT_NOTES_DIR=
      OBSIDIAN_VAULT_PATH=/home/gentty/workspace/obsidian/obsidian-mining
      PROACTIVE_MONITOR_SEC=300
      QUOTA_ALERT_THRESHOLD=90

      # Optional daily scheduled briefing (leave empty to disable)
      DAILY_BRIEFING_HHMM=
      DAILY_BRIEFING_TZ=Asia/Taipei
      # Silent nightly Obsidian Vault consolidation (set to off to disable; NIGHTLY_DREAM_NOTIFY=1 pushes at night)
      NIGHTLY_DREAM_HHMM=03:30
      NIGHTLY_DREAM_NOTIFY=0

      # Co-hosted Web Management UI (FastAPI + HTMX; loopback-only by default, set token for Tailscale)
      AI_HUB_WEB_ENABLED=1
      AI_HUB_WEB_HOST=127.0.0.1
      AI_HUB_WEB_PORT=8425
      AI_HUB_WEB_TOKEN=
      EOF
      chmod 600 "$CONFIG_DIR/env.example"

      echo "ai-assistant-sync: ready at $VENV_DIR (from $AI_HUB_DIR)"
      echo "Configure credentials: cp $CONFIG_DIR/env.example $CONFIG_DIR/env && chmod 600 $CONFIG_DIR/env"

      # A running hub keeps serving the old code until it restarts.
      ${aiAssistantRestartPkg}/bin/ai-assistant-restart "$VENV_DIR"
    '';
  };

  aiAssistantRunPkg = pkgs.writeShellApplication {
    name = "ai-assistant-run";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.ffmpeg-headless
      aiSandboxPkg
      aiTaskPkg
    ];
    text = ''
      AI_HUB_DIR="''${AI_HUB_DIR:-$HOME/workspace/ai-hub}"
      VENV_DIR="''${AI_HUB_VENV_DIR:-$HOME/.local/share/ai-assistant/.venv}"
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
      export PATH="${aiTaskPkg}/bin:${aiSandboxPkg}/bin:$HOME/.pi/agent/bin:$HOME/.local/bin:$HOME/.bun/bin:$HOME/.nix-profile/bin:$HOME/.local/share/mise/shims:/usr/local/bin:/usr/bin:/bin"
      if [ -d "$AI_HUB_DIR/src/ai_hub" ]; then
        export PYTHONPATH="$AI_HUB_DIR/src''${PYTHONPATH:+:$PYTHONPATH}"
      fi

      exec "$VENV_DIR/bin/python" -m ai_hub.ai_assistant "$@"
    '';
  };

  aiWebPkg = pkgs.writeShellApplication {
    name = "ai-web";
    runtimeInputs = [
      pkgs.coreutils
      aiSandboxPkg
      aiTaskPkg
    ];
    text = ''
      AI_HUB_DIR="''${AI_HUB_DIR:-$HOME/workspace/ai-hub}"
      VENV_DIR="''${AI_HUB_VENV_DIR:-$HOME/.local/share/ai-assistant/.venv}"
      if [ ! -x "$VENV_DIR/bin/python" ]; then
        echo "ai-web: virtualenv missing at $VENV_DIR; run ai-assistant-sync first" >&2
        exit 1
      fi
      export PATH="${aiTaskPkg}/bin:${aiSandboxPkg}/bin:$HOME/.pi/agent/bin:$HOME/.local/bin:$HOME/.bun/bin:$HOME/.nix-profile/bin:$HOME/.local/share/mise/shims:/usr/local/bin:/usr/bin:/bin"
      if [ -d "$AI_HUB_DIR/src/ai_hub" ]; then
        export PYTHONPATH="$AI_HUB_DIR/src''${PYTHONPATH:+:$PYTHONPATH}"
      fi
      exec "$VENV_DIR/bin/python" -m ai_hub.web "$@"
    '';
  };

  aiHubAppPkg = pkgs.writeShellApplication {
    name = "ai-hub-app";
    runtimeInputs = [
      pkgs.bash
      pkgs.coreutils
      pkgs.gawk
      pkgs.python3
    ];
    text = ''
      AI_HUB_DIR="''${AI_HUB_DIR:-$HOME/workspace/ai-hub}"
      if [ "$(uname -s)" = "Darwin" ]; then
        MAC_BIN="$AI_HUB_DIR/apps/ai_hub_app/build/macos/Build/Products/Release/AI Hub.app/Contents/MacOS/AI Hub"
        if [ -x "$MAC_BIN" ]; then
          exec "$MAC_BIN" "$@"
        fi
        echo "ai-hub-app: macOS bundle not found at $MAC_BIN" >&2
        exit 1
      fi
      if [ -x "$AI_HUB_DIR/scripts/ai-hub-app" ]; then
        exec "$AI_HUB_DIR/scripts/ai-hub-app" "$@"
      fi
      echo "ai-hub-app: script not found at $AI_HUB_DIR/scripts/ai-hub-app (clone ~/workspace/ai-hub or set AI_HUB_DIR)" >&2
      exit 1
    '';
  };

  aiHubTogglePkg = pkgs.writeShellApplication {
    name = "ai-hub-toggle";
    runtimeInputs = [
      pkgs.bash
      pkgs.coreutils
      pkgs.python3
    ];
    text = ''
      AI_HUB_DIR="''${AI_HUB_DIR:-$HOME/workspace/ai-hub}"
      if [ -x "$AI_HUB_DIR/scripts/ai-hub-toggle.sh" ]; then
        exec "$AI_HUB_DIR/scripts/ai-hub-toggle.sh" "$@"
      fi
      echo "ai-hub-toggle: script not found at $AI_HUB_DIR/scripts/ai-hub-toggle.sh (clone ~/workspace/ai-hub or set AI_HUB_DIR)" >&2
      exit 1
    '';
  };

  aiHubWaybarPkg = pkgs.writeShellApplication {
    name = "ai-hub-waybar";
    runtimeInputs = [
      pkgs.bash
      pkgs.coreutils
      pkgs.gawk
      pkgs.curl
    ];
    text = ''
      AI_HUB_DIR="''${AI_HUB_DIR:-$HOME/workspace/ai-hub}"
      if [ -x "$AI_HUB_DIR/scripts/ai-hub-waybar.sh" ]; then
        exec "$AI_HUB_DIR/scripts/ai-hub-waybar.sh" "$@"
      fi
      printf '{"text":"AI Offline","tooltip":"ai-hub not found","class":"offline","percentage":0}\n'
    '';
  };
in
{
  home.packages = [
    aiSandboxPkg
    aiTaskPkg
    aiAssistantSyncPkg
    aiAssistantRestartPkg
    aiAssistantRunPkg
    aiWebPkg
    aiHubAppPkg
    aiHubTogglePkg
    aiHubWaybarPkg
  ];

  home.sessionVariables = {
    AGY_CLI_OSC7501 = "on";
  };

  # Keep ~/bin/ai-sandbox.sh compatibility path documented in the workflow spec.
  home.file."bin/ai-sandbox.sh".source = "${aiSandboxPkg}/bin/ai-sandbox";
  home.file.".pi/agent/AGENTS.md".source = "${flake}/.config/pi-hub-pack/AGENTS.md";

  home.activation.piAgentSettings = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
    ${pkgs.python3}/bin/python3 ${flake}/.config/pi-hub-pack/sync-settings.py \
      "$HOME/.pi/agent/settings.json" "~/.config/pi-hub-pack" >/dev/null
  '';

  # Herdr (herdr-core) configuration and ready-made coding agent templates.
  xdg.configFile = {
    "pi-hub-pack" = {
      source = "${flake}/.config/pi-hub-pack";
      recursive = true;
    };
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

    "herdr-core/templates/pi-agent.md".text = ''
      ---
      name: pi-agent
      description: Pi multi-provider coding agent with native OSC 7501 status reporting
      command: pi
      ---

      You are running via the Pi coding agent in a persistent Herdr terminal on the Gentoo AI hub.
      - Inspect CodeGraph first when `.codegraph/` is present.
      - Prefer small, verified commits on an isolated branch; never `git push` without explicit confirmation.
      - Report concise results and verification output when finished or blocked.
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
          "PATH=%h/.pi/agent/bin:%h/.local/bin:%h/.bun/bin:%h/.nix-profile/bin:%h/.local/share/mise/shims:%h/.cargo/bin:/usr/local/bin:/usr/bin:/bin"
          "AGY_CLI_OSC7501=on"
          "PI_PROGRAM_STATUS=1"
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
          "herdr-core.service"
        ];
        Wants = [ "herdr-core.service" ];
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
