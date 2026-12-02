{ ... }:

{
  programs.zsh.shellAliases = {
    l = "eza -al --icons";
    ls = "eza --grid --color --icons --all";
    ll = "eza -l";
    tree = "eza --tree --git-ignore";

    # Use rip, xcp, bat, and procs by name: their flags differ from the
    # standard rm, cp, cat, and ps commands.
    tg = "topgrade";
    pn = "pnpm";

    claudef = "claude --dangerously-skip-permissions";
    codexf = "codex --dangerously-bypass-approvals-and-sandbox";
    agyf = "agy --dangerously-skip-permissions";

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
  '';
}
