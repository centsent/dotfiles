{ config, ... }:

{
  sops = {
    defaultSopsFile = ../../../ansible/group_vars/all/secrets.sops.yaml;
    age.sshKeyPaths = [ "${config.home.homeDirectory}/.ssh/id_ed25519" ];

    secrets.tailscale_ssh_config.path = "${config.home.homeDirectory}/.ssh/config.d/10-tailscale-sops.conf";
  };

  home.file.".ssh/config".force = true;

  programs.ssh = {
    enable = true;
    enableDefaultConfig = false;
    includes = [ "config.d/*.conf" ];
    matchBlocks = {
      "tailscale-nodes" = {
        host = builtins.concatStringsSep " " [
          "100.*"
          "fd7a:115c:a1e0:*"
          "*.fluxo.local"
          "mo-*"
          "sz-*"
          "cn-*"
          "derp-*"
          "kderp-*"
          "racknerd-*"
          "parking-node-*"
          "rancher-manager"
          "syno"
          "decaf-drew-retrace"
          "izwz*"
          "theodosimacpro"
        ];
        controlMaster = "auto";
        controlPath = "~/.ssh/cm-%C";
        controlPersist = "15m";
        serverAliveInterval = 25;
        serverAliveCountMax = 3;
        compression = false;
        extraOptions = {
          ConnectTimeout = "10";
          Ciphers = "aes128-gcm@openssh.com,chacha20-poly1305@openssh.com,aes256-gcm@openssh.com";
          IPQoS = "af21 none";
          TCPKeepAlive = "yes";
        };
      };
    };
  };
}
