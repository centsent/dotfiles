{ ... }: {
  imports = [
    ./packages.nix
    ./ssh.nix
    ./environment.nix
    ./font.nix
    ./git.nix
    ./git-commit.nix
    ./ai-workflow.nix
    ./shell.nix
  ];
}
