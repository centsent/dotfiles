{ ... }: {
  imports = [
    ./packages.nix
    ./ssh.nix
    ./environment.nix
    ./font.nix
    ./git.nix
    ./git-commit.nix
    ./local-llm.nix
    ./ai-workflow.nix
    ./shell.nix
  ];
}
