{ pkgs, flake, ... }:

{
  home.packages = [ pkgs.zellij ];

  xdg.configFile."zellij" = {
    source = "${flake}/.config/zellij";
    recursive = true;
  };
}
