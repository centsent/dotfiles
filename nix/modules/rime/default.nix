{ flake, ... }:

{
  home.file.".local/share/fcitx5/rime" = {
    source = "${flake}/.config/rime";
    recursive = true;
  };
}
