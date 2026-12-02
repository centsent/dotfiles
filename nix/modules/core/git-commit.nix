{ pkgs, lib, ... }:
{
  home.packages = [
    (pkgs.writeShellApplication {
      name = "dotfiles-git-commit";
      runtimeInputs = [
        pkgs.python3
        pkgs.git
      ];
      text = ''
        exec python3 ${./git-commit.py} "$@"
      '';
    })
  ];

  systemd.user.services = lib.mkIf pkgs.stdenv.isLinux {
    ollama = {
      Unit = {
        Description = "Local Ollama server for user CLI helpers";
        After = [ "network-online.target" ];
        ConditionFileIsExecutable = "/usr/bin/ollama";
      };
      Service = {
        ExecStart = "/usr/bin/ollama serve";
        Environment = [
          "OLLAMA_HOST=127.0.0.1:11434"
          "OLLAMA_MAX_LOADED_MODELS=1"
          "OLLAMA_NUM_PARALLEL=1"
          "OLLAMA_KEEP_ALIVE=3m"
          "OLLAMA_CONTEXT_LENGTH=16384"
          "OLLAMA_FLASH_ATTENTION=1"
          "OLLAMA_KV_CACHE_TYPE=q8_0"
          "OLLAMA_NO_CLOUD=1"
        ];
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
