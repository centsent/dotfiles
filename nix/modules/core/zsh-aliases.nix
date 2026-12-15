{ ... }:

{
  programs.zsh.shellAliases = {
    l = "eza -al --icons=auto";
    ls = "eza --grid --color=auto --icons=auto --all";
    ll = "eza -l";
    tree = "eza --tree --git-ignore";

    # Use rip, xcp, bat, and procs by name: their flags differ from the
    # standard rm, cp, cat, and ps commands.
    tg = "topgrade";
    pn = "pnpm";

    # Pin the on-demand CLI versions; gh is installed directly by packages.nix.
    bw = "bunx @bitwarden/cli@2026.8.0";
    ctx7 = "bunx ctx7@0.5.10";
    copilot = "bunx @github/copilot@1.0.83";
    degit = "bunx degit@3.10.0";
    lighthouse = "bunx lighthouse@13.4.1";
    npkill = "bunx npkill@0.12.2";
    playwright = "bunx @playwright/cli@0.1.19";
    qwen = "bunx @qwen-code/qwen-code@0.23.0";
    wrangler = "bunx wrangler@4.129.0";
  };

  programs.zsh.initContent = ''
        # Run in a subshell so changing to the repository root leaves the caller's
        # directory intact, including when the commit helper fails.
        _git_commit() (
          emulate -L zsh
          local mode="$1"
          shift

          local root
          root=$(command git rev-parse --show-toplevel) || return
          builtin cd -- "$root" || return

          if [[ "$mode" == grouped ]] && ! command git diff --cached --quiet --; then
            print -u2 -- "aim: commit or unstage existing staged changes before grouping commits."
            return 1
          fi

          command dotfiles-git-commit --mode "$mode" --repo "$root" "$@"
        )

        aic() { _git_commit all "$@"; }
        aim() { _git_commit grouped "$@"; }

        # Resolve a local Herdr App Space ID (`sp<32hex>`) for a directory so CLI-started
        # sessions opt into the desktop Herdr App window (reusing an existing space if open).
        _hc_space_id() {
          emulate -L zsh
          local target_dir="''${1:-$PWD}"
          local app_home="''${HERDR_APP_HOME:-$HOME/.config/herdr-app}"
          local existing=""
          if [[ -S "''${app_home}/herdr-app.sock" ]] && (( $+commands[herdr-app] )) && (( $+commands[python3] )); then
            existing="$(command herdr-app ls 2>/dev/null | command python3 -c '
    import json, sys
    target = sys.argv[1]
    try:
        data = json.load(sys.stdin)
    except Exception:
        sys.exit(0)
    for s in data.get("spaces") or []:
        if s.get("machine") is None and s.get("folder") == target and s.get("id"):
            print(s["id"])
            break
    ' "$target_dir" 2>/dev/null || true)"
          fi
          if [[ -n "$existing" ]]; then
            print -r -- "$existing"
            return 0
          fi

          local digest=""
          if (( $+commands[sha256sum] )); then
            digest="$(printf '%s' "$target_dir" | command sha256sum 2>/dev/null | command awk '{print $1}')"
          elif (( $+commands[shasum] )); then
            digest="$(printf '%s' "$target_dir" | command shasum -a 256 2>/dev/null | command awk '{print $1}')"
          elif (( $+commands[python3] )); then
            digest="$(command python3 -c 'import hashlib, sys; print(hashlib.sha256(sys.argv[1].encode()).hexdigest())' "$target_dir" 2>/dev/null || true)"
          fi
          if [[ -n "$digest" ]]; then
            print -r -- "sp''${digest[1,32]}"
          else
            print -r -- "sp''${target_dir:t:l}"
          fi
        }

        # Automatically run interactive coding agents inside Herdr (hc) so sessions
        # and OSC 7501 progress are visible in Herdr App and Telegram /tasks.
        # Bypass with HC_BYPASS=1 or non-interactive flags (-p/--print/subcommands).
        _hc_interactive_agent() {
          emulate -L zsh
          local agent_label="$1"
          local bin="$2"
          shift 2

          local -a default_flags=()
          while (( $# > 0 )); do
            if [[ "$1" == "--" ]]; then
              shift
              break
            fi
            default_flags+=("$1")
            shift
          done

          local direct=0
          if [[ ! -t 0 || ! -t 1 || -n "''${HC_TERMINAL_ID:-}" || "''${HC_BYPASS:-0}" == "1" ]] \
            || (( ! $+commands[hc] )) || (( ! $+commands[$bin] )); then
            direct=1
          else
            local skip_next=0
            local check_mode_val=0
            local saw_positional=0
            local arg
            for arg in "$@"; do
              if (( check_mode_val )); then
                check_mode_val=0
                case "$arg" in
                  json|rpc)
                    direct=1
                    break
                    ;;
                esac
                continue
              fi
              if (( skip_next )); then
                skip_next=0
                continue
              fi
              case "$arg" in
                --)
                  break
                  ;;
                -p|--print|--prompt|--print=*|--prompt=*|-h|--help|-v|-V|--version|--list-models|--list-models=*|--export|--export=*|--mode=json|--mode=rpc)
                  direct=1
                  break
                  ;;
                --mode)
                  check_mode_val=1
                  continue
                  ;;
                -i|--prompt-interactive|-r|--resume|--conversation|--model|--models|--provider|--api-key|--system-prompt|--append-system-prompt|--session|--session-id|--fork|--session-dir|--agent-dir|--agent|--effort|--thinking|--project|--add-dir|--settings|--log-file|--tools|-t|--exclude-tools|-xt|--extension|-e|--skill|--prompt-template|--theme|--use-theme|--tui-mode|--name|-n|-m|-s|-o)
                  skip_next=1
                  continue
                  ;;
                -*)
                  continue
                  ;;
                *)
                  if (( ! saw_positional )); then
                    saw_positional=1
                    case "$arg" in
                      acp|agent|agents|changelog|conversations|help|install|remove|uninstall|list|mcp|mic-serve|models|plugin|plugins|remote-control|update|usage|exec|auth|login|logout|doctor|config|status)
                        direct=1
                        break
                        ;;
                    esac
                  fi
                  ;;
              esac
            done
          fi

          if (( direct )); then
            AGY_CLI_OSC7501=on command "$bin" "''${default_flags[@]}" "$@"
            return $?
          fi

          local repo_name="''${PWD:t}"
          [[ -z "$repo_name" || "$repo_name" == "/" ]] && repo_name="shell"
          local slug="''${repo_name:l}"
          slug="''${slug//[^a-z0-9_-]/-}"
          while [[ "$slug" == -* ]]; do slug="''${slug#-}"; done
          while [[ "$slug" == *- ]]; do slug="''${slug%-}"; done
          [[ -z "$slug" ]] && slug="shell"

          local base="''${agent_label}-''${slug}"
          base="''${base[1,26]}"
          while [[ "$base" == *- ]]; do base="''${base%-}"; done
          [[ -z "$base" ]] && base="$agent_label"

          local live_json live_compact term_name cand idx
          live_json="$(command hc ls --json 2>/dev/null || true)"
          live_compact="''${live_json//[[:space:]]/}"
          term_name="$base"
          if [[ "$live_compact" == *"\"name\":\"''${term_name}\""* ]]; then
            for idx in 2 3 4 5 6 7 8 9; do
              cand="''${base}-''${idx}"
              if [[ "$live_compact" != *"\"name\":\"''${cand}\""* ]]; then
                term_name="$cand"
                break
              fi
            done
          fi

          local -a name_args=(--name "$term_name")
          if [[ "$live_compact" == *"\"name\":\"''${term_name}\""* ]]; then
            name_args=()
          fi

          local space_id
          space_id="$(_hc_space_id "$PWD")"

          local out addr
          out="$(command hc run --json --bg --keep --no-parent \
            "''${name_args[@]}" \
            --cwd "$PWD" \
            --label "herdr.space=$space_id" \
            --label "agent=$agent_label" \
            --label "repo=$repo_name" \
            --label "repo_path=$PWD" \
            -- "$bin" "''${default_flags[@]}" "$@" 2>/dev/null)" || out=""
          addr="$(printf '%s\n' "$out" | command sed -nE 's/.*"address"[[:space:]]*:[[:space:]]*"([^"]+)".*/\1/p' | command head -n 1)"
          if [[ -n "$addr" ]]; then
            command hc attach "$addr"
            return $?
          fi

          AGY_CLI_OSC7501=on command "$bin" "''${default_flags[@]}" "$@"
        }

        _claude_fable_group() {
          emulate -L zsh
          if (( $+commands[magpie] )) && command magpie models 2>/dev/null | command grep 'hub/group/claude-fable' >/dev/null 2>&1; then
            print -r -- "hub/group/claude-fable"
          else
            print -r -- "group/claude-fable"
          fi
        }

        agy() { _hc_interactive_agent agy agy -- "$@"; }
        agyf() { _hc_interactive_agent agy agy --dangerously-skip-permissions -- "$@"; }
        claudef() { _hc_interactive_agent claude claude --dangerously-skip-permissions -- "$@"; }
        claudefable() { _hc_interactive_agent claude-fable claude --model "$(_claude_fable_group)" --dangerously-skip-permissions -- "$@"; }
        claude-fable() { claudefable "$@"; }
        claude-fabel() { claudefable "$@"; }
        codexf() { _hc_interactive_agent codex codex --no-daemon --dangerously-bypass-approvals-and-sandbox -- "$@"; }
        pi() { _hc_interactive_agent pi pi -- "$@"; }
        pif() { _hc_interactive_agent pi pi --approve --dangerously-skip-permissions -- "$@"; }
  '';
}
