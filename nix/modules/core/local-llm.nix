{ pkgs, lib, ... }:
let
  localLlmSyncPkg = pkgs.writeShellApplication {
    name = "local-llm-sync";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.curl
      pkgs.gnutar
      pkgs.gzip
      pkgs.findutils
      pkgs.python3
    ];
    text = ''
      set -euo pipefail

      LLAMA_TAG="b13002"
      LLAMA_BASE_DIR="$HOME/.local/share/llama-cpp"
      LLAMA_VERSION_DIR="$LLAMA_BASE_DIR/$LLAMA_TAG"
      MODEL_DIR="$HOME/.local/share/llama-models/Qwen4-35B-A3B-UD-IQ4_XS"
      CONFIG_DIR="$HOME/.config/llama-cpp"

      SHARD1_NAME="Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf"
      SHARD1_MS_URL="https://www.modelscope.cn/models/unsloth/Qwen4-35B-A3B-GGUF/resolve/master/UD-IQ4_XS/$SHARD1_NAME"
      SHARD1_HF_URL="https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/resolve/main/UD-IQ4_XS/$SHARD1_NAME"
      SHARD1_BYTES="20516282464"
      SHARD1_SHA256="513d029c8c267ee07c9d6742dd9958629bb73d4046604524ce3a6734b813120c"

      SHARD2_NAME="Qwen4-35B-A3B-UD-IQ4_XS-00002-of-00002.gguf"
      SHARD2_MS_URL="https://www.modelscope.cn/models/unsloth/Qwen4-35B-A3B-GGUF/resolve/master/UD-IQ4_XS/$SHARD2_NAME"
      SHARD2_HF_URL="https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/resolve/main/UD-IQ4_XS/$SHARD2_NAME"
      SHARD2_BYTES="11520258240"
      SHARD2_SHA256="419b93856e79a6f2338160d98d3b6b75042c57786af92c3010405b7b808dc4b4"

      DO_BIN=1
      DO_MODEL=1

      for arg in "$@"; do
        case "$arg" in
          --bin-only)
            DO_BIN=1
            DO_MODEL=0
            ;;
          --model-only)
            DO_BIN=0
            DO_MODEL=1
            ;;
          -h|--help)
            cat <<'EOF'
      Usage: local-llm-sync [--bin-only | --model-only]

      Downloads & verifies:
        1. Official ggml-org/llama.cpp b13002 binaries (CUDA 12.8 on Linux w/ NVIDIA, Vulkan fallback, or macOS)
        2. Unsloth Qwen4-35B-A3B-GGUF UD-IQ4_XS shards (~32.04 GB total) into ~/.local/share/llama-models/
      EOF
            exit 0
            ;;
          *)
            echo "local-llm-sync: unknown argument: $arg" >&2
            exit 2
            ;;
        esac
      done

      verify_sha256() {
        local file_path="$1"
        local expected="$2"
        python3 - "$file_path" "$expected" <<'PY'
      import hashlib
      import sys

      path, expected = sys.argv[1], sys.argv[2].lower()
      h = hashlib.sha256()
      with open(path, "rb") as fh:
          for chunk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
              h.update(chunk)
      got = h.hexdigest().lower()
      if got != expected:
          print(f"SHA-256 mismatch for {path}: expected {expected}, got {got}", file=sys.stderr)
          sys.exit(1)
      PY
      }

      file_size() {
        python3 - "$1" <<'PY'
      import os
      import sys

      path = sys.argv[1]
      print(os.path.getsize(path) if os.path.isfile(path) else 0)
      PY
      }

      download_and_extract_tar() {
        local url="$1"
        local expected_sha="$2"
        local dest_dir="$3"
        local archive_name
        archive_name="$(basename "$url")"
        local cache_dir="$LLAMA_BASE_DIR/.cache"
        mkdir -p "$cache_dir"
        local archive_path="$cache_dir/$archive_name"

        if [ -f "$archive_path" ] && verify_sha256 "$archive_path" "$expected_sha" 2>/dev/null; then
          echo "local-llm-sync: using cached $archive_name (SHA-256 verified)"
        else
          echo "local-llm-sync: downloading $archive_name ..."
          curl -fL -C - --retry 5 --retry-delay 3 -o "$archive_path.part" "$url"
          verify_sha256 "$archive_path.part" "$expected_sha"
          mv -f "$archive_path.part" "$archive_path"
        fi
        tar -xzf "$archive_path" -C "$dest_dir"
      }

      download_gguf_shard() {
        local ms_url="$1"
        local hf_url="$2"
        local dest_path="$3"
        local expected_bytes="$4"
        local expected_sha="$5"
        local name
        name="$(basename "$dest_path")"

        if [ -f "$dest_path" ]; then
          local current_bytes
          current_bytes="$(file_size "$dest_path")"
          if [ "$current_bytes" = "$expected_bytes" ]; then
            echo "local-llm-sync: $name already present ($current_bytes bytes)"
            return 0
          fi
          echo "local-llm-sync: $name size mismatch ($current_bytes != $expected_bytes); re-downloading" >&2
          mv -f "$dest_path" "$dest_path.part"
        fi

        local primary_url="$ms_url"
        local fallback_url="$hf_url"
        if [ "''${LLAMA_MODEL_MIRROR:-modelscope}" = "huggingface" ]; then
          primary_url="$hf_url"
          fallback_url="$ms_url"
        fi

        echo "local-llm-sync: downloading $name ($expected_bytes bytes, 8-stream range) ..."
        python3 - "$primary_url" "$fallback_url" "$dest_path.part" "$expected_bytes" "''${LLAMA_SYNC_WORKERS:-8}" <<'PY'
      import concurrent.futures
      import json
      import os
      import sys
      import threading
      import time
      import urllib.request

      primary_url, fallback_url, part_path = sys.argv[1], sys.argv[2], sys.argv[3]
      expected_bytes = int(sys.argv[4])
      workers = max(1, min(16, int(sys.argv[5])))
      chunk_size = 16 * 1024 * 1024
      num_chunks = (expected_bytes + chunk_size - 1) // chunk_size
      state_path = part_path + ".json"
      name = os.path.basename(part_path).removesuffix(".part")

      completed: set[int] = set()
      if os.path.isfile(state_path):
          try:
              with open(state_path, "r", encoding="utf-8") as sf:
                  st = json.load(sf)
              if st.get("chunk_size") == chunk_size and st.get("total_bytes") == expected_bytes:
                  completed = {int(i) for i in st.get("completed", []) if 0 <= int(i) < num_chunks}
          except Exception:
              completed = set()
      elif os.path.isfile(part_path):
          existing = min(os.path.getsize(part_path), expected_bytes)
          completed = set(range(existing // chunk_size))

      pending = [i for i in range(num_chunks) if i not in completed]
      if completed:
          reused_gib = sum(
              min(chunk_size, expected_bytes - i * chunk_size) for i in completed
          ) / (1024 ** 3)
          print(
              f"local-llm-sync: resuming {name} with {len(completed)}/{num_chunks} chunks "
              f"({reused_gib:.2f} GiB already on disk)",
              flush=True,
          )

      fd = os.open(part_path, os.O_CREAT | os.O_RDWR, 0o600)
      lock = threading.Lock()
      session_bytes = [0]
      done_bytes = [
          sum(min(chunk_size, expected_bytes - i * chunk_size) for i in completed)
      ]
      last_save_count = [len(completed)]
      last_log = [time.monotonic()]
      t_start = time.monotonic()

      def save_state() -> None:
          tmp = state_path + ".tmp"
          payload = {
              "chunk_size": chunk_size,
              "total_bytes": expected_bytes,
              "completed": sorted(completed),
          }
          with open(tmp, "w", encoding="utf-8") as sf:
              json.dump(payload, sf)
          os.replace(tmp, state_path)

      def pwrite_all(offset: int, data: bytes) -> None:
          view = memoryview(data)
          written = 0
          while written < len(view):
              n = os.pwrite(fd, view[written:], offset + written)
              if n <= 0:
                  raise OSError("short pwrite")
              written += n

      def fetch_chunk(idx: int) -> None:
          start = idx * chunk_size
          end = min(expected_bytes - 1, start + chunk_size - 1)
          want_len = end - start + 1
          last_err: Exception | None = None
          for attempt in range(6):
              url = primary_url if attempt < 4 else fallback_url
              req = urllib.request.Request(
                  url,
                  headers={
                      "Range": f"bytes={start}-{end}",
                      "User-Agent": "curl/8.10",
                  },
              )
              try:
                  with urllib.request.urlopen(req, timeout=45) as resp:
                      if resp.status != 206:
                          raise RuntimeError(f"expected HTTP 206, got {resp.status}")
                      buf = bytearray()
                      while len(buf) < want_len:
                          piece = resp.read(min(1024 * 1024, want_len - len(buf)))
                          if not piece:
                              break
                          buf.extend(piece)
                          with lock:
                              session_bytes[0] += len(piece)
                              now = time.monotonic()
                              if now - last_log[0] >= 15.0:
                                  elapsed = max(0.1, now - t_start)
                                  speed = session_bytes[0] / elapsed
                                  approx_done = min(expected_bytes, done_bytes[0] + session_bytes[0])
                                  # Use exact completed + in-flight estimate capped cleanly
                                  pct = 100.0 * done_bytes[0] / expected_bytes
                                  rem = max(0, expected_bytes - done_bytes[0])
                                  eta_m = (rem / speed / 60.0) if speed > 0 else 0.0
                                  print(
                                      f"local-llm-sync: {name} {pct:5.1f}% "
                                      f"({done_bytes[0]/(1024**3):.2f}/{expected_bytes/(1024**3):.2f} GiB) "
                                      f"@ {speed/(1024**2):.2f} MiB/s ETA {eta_m:.1f}m",
                                      flush=True,
                                  )
                                  last_log[0] = now
                      if len(buf) != want_len:
                          raise RuntimeError(f"short chunk {idx}: {len(buf)} != {want_len}")
                  pwrite_all(start, bytes(buf))
                  with lock:
                      completed.add(idx)
                      done_bytes[0] += want_len
                      if len(completed) - last_save_count[0] >= 4 or len(completed) == num_chunks:
                          save_state()
                          last_save_count[0] = len(completed)
                  return
              except Exception as exc:
                  last_err = exc
                  time.sleep(min(10, 2 ** attempt))
          raise RuntimeError(f"chunk {idx} failed after retries: {last_err}")

      try:
          if pending:
              save_state()
              with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
                  futs = [ex.submit(fetch_chunk, i) for i in pending]
                  for fut in concurrent.futures.as_completed(futs):
                      fut.result()
          if os.fstat(fd).st_size > expected_bytes:
              os.ftruncate(fd, expected_bytes)
          save_state()
      finally:
          os.close(fd)
      PY

        local got_bytes
        got_bytes="$(file_size "$dest_path.part")"
        if [ "$got_bytes" != "$expected_bytes" ]; then
          echo "local-llm-sync: $name size mismatch after download ($got_bytes != $expected_bytes)" >&2
          return 1
        fi
        echo "local-llm-sync: verifying SHA-256 of $name ..."
        verify_sha256 "$dest_path.part" "$expected_sha"
        rm -f "$dest_path.part.json" "$dest_path.part.json.tmp"
        mv -f "$dest_path.part" "$dest_path"
        echo "local-llm-sync: verified $name ($got_bytes bytes, SHA-256 OK)"
      }

      mkdir -p "$LLAMA_BASE_DIR" "$MODEL_DIR" "$CONFIG_DIR"
      chmod 700 "$CONFIG_DIR"

      umask 077
      cat > "$CONFIG_DIR/qwen4.env.example" <<'EOF'
      # Copy to ~/.config/llama-cpp/qwen4.env to override llama-qwen4-server defaults.
      LLAMA_QWEN4_HOST=127.0.0.1
      LLAMA_QWEN4_PORT=8081
      LLAMA_QWEN4_THREADS=16
      LLAMA_QWEN4_CTX=32768
      LLAMA_QWEN4_PARALLEL=1
      LLAMA_QWEN4_NGL=auto
      LLAMA_QWEN4_THINK_BUDGET=2048
      LLAMA_QWEN4_CACHE_K=q8_0
      LLAMA_QWEN4_CACHE_V=q8_0
      LLAMA_QWEN4_MOE_ARGS="--cpu-moe"
      LLAMA_QWEN4_SPEC_ARGS="--spec-type draft-mtp --spec-draft-cpu-moe"
      LLAMA_QWEN4_SLEEP_IDLE_SEC=600
      LLAMA_QWEN4_WEB_MCP=1
      OBSIDIAN_VAULT_PATH=/home/gentty/workspace/obsidian/obsidian-mining
      # Optional GGUF LoRA adapter (defaults to obsidian-specialist adapter when present; set 'none' to disable)
      LLAMA_QWEN4_LORA=
      LLAMA_QWEN4_LORA_SCALE=1.0
      # Optional search API keys (falls back to zero-key DuckDuckGo when empty)
      TAVILY_API_KEY=
      BRAVE_API_KEY=
      LLAMA_QWEN4_EXTRA_ARGS=""
      EOF
      chmod 600 "$CONFIG_DIR/qwen4.env.example"

      if [ "$DO_BIN" -eq 1 ]; then
        OS_NAME="$(uname -s)"
        ARCH_NAME="$(uname -m)"
        STAGE_DIR="$LLAMA_BASE_DIR/.stage-$LLAMA_TAG-$$"
        rm -rf "$STAGE_DIR"
        mkdir -p "$STAGE_DIR"
        trap 'rm -rf "$STAGE_DIR"' EXIT

        case "$OS_NAME:$ARCH_NAME" in
          Linux:x86_64)
            BACKEND="''${LLAMA_BACKEND:-auto}"
            if [ "$BACKEND" = "auto" ]; then
              if [ -e /usr/lib64/libcuda.so.1 ] || [ -e /usr/lib/x86_64-linux-gnu/libcuda.so.1 ]; then
                BACKEND="cuda"
              else
                BACKEND="vulkan"
              fi
            fi
            if [ "$BACKEND" = "cuda" ]; then
              download_and_extract_tar \
                "https://github.com/ggml-org/llama.cpp/releases/download/$LLAMA_TAG/llama-$LLAMA_TAG-bin-ubuntu-cuda-12.8-x64.tar.gz" \
                "12aa55a7011aa37c88c930a0b990caa56f3a9e1748c90a7e6a7df8a15fef2914" \
                "$STAGE_DIR"
              download_and_extract_tar \
                "https://github.com/ggml-org/llama.cpp/releases/download/$LLAMA_TAG/cudart-llama-$LLAMA_TAG-bin-ubuntu-cuda-12.8-x64.tar.gz" \
                "7de28d03b83699b938857a14202398a1de6ad3ff879ba603896ee85b4a337fe9" \
                "$STAGE_DIR"
            else
              download_and_extract_tar \
                "https://github.com/ggml-org/llama.cpp/releases/download/$LLAMA_TAG/llama-$LLAMA_TAG-bin-ubuntu-vulkan-x64.tar.gz" \
                "a29daa218a0d97d88371fbac51d4ec51be214bd6a807f77a3d18e497b825b3d1" \
                "$STAGE_DIR"
            fi
            ;;
          Darwin:x86_64)
            download_and_extract_tar \
              "https://github.com/ggml-org/llama.cpp/releases/download/$LLAMA_TAG/llama-$LLAMA_TAG-bin-macos-x64.tar.gz" \
              "9e630704fcb0068dc318f77877b11535bb88c19a200cbc74133d541fa8badb25" \
              "$STAGE_DIR"
            ;;
          Darwin:arm64)
            download_and_extract_tar \
              "https://github.com/ggml-org/llama.cpp/releases/download/$LLAMA_TAG/llama-$LLAMA_TAG-bin-macos-arm64.tar.gz" \
              "b5bed83367d570b3ba97f44b72c0b7a3a91d1d1200ee6d6036282cf1e4fb6d5d" \
              "$STAGE_DIR"
            ;;
          *)
            echo "local-llm-sync: unsupported platform $OS_NAME:$ARCH_NAME" >&2
            exit 1
            ;;
        esac

        rm -rf "$LLAMA_VERSION_DIR"
        mv "$STAGE_DIR" "$LLAMA_VERSION_DIR"
        ln -sfn "$LLAMA_VERSION_DIR" "$LLAMA_BASE_DIR/current"
        trap - EXIT
        echo "local-llm-sync: llama.cpp $LLAMA_TAG ready at $LLAMA_BASE_DIR/current"
      fi

      if [ "$DO_MODEL" -eq 1 ]; then
        download_gguf_shard "$SHARD1_MS_URL" "$SHARD1_HF_URL" "$MODEL_DIR/$SHARD1_NAME" "$SHARD1_BYTES" "$SHARD1_SHA256"
        download_gguf_shard "$SHARD2_MS_URL" "$SHARD2_HF_URL" "$MODEL_DIR/$SHARD2_NAME" "$SHARD2_BYTES" "$SHARD2_SHA256"
        echo "local-llm-sync: Qwen4-35B-A3B UD-IQ4_XS ready at $MODEL_DIR"
      fi
    '';
  };

  mkAiHubTool =
    {
      name,
      module,
      extraArgs ? [ ],
      preferVenv ? false,
    }:
    let
      extraArgsStr = lib.concatMapStrings (a: "${lib.escapeShellArg a} ") extraArgs;
    in
    pkgs.writeShellApplication {
      inherit name;
      runtimeInputs = [
        pkgs.coreutils
        pkgs.python3
      ];
      text = ''
        AI_HUB_DIR="''${AI_HUB_DIR:-$HOME/workspace/ai-hub}"
        VENV_DIR="''${AI_HUB_VENV_DIR:-$HOME/.local/share/ai-assistant/.venv}"
        if [ -d "$AI_HUB_DIR/src/ai_hub" ]; then
          export PYTHONPATH="$AI_HUB_DIR/src''${PYTHONPATH:+:$PYTHONPATH}"
          ${lib.optionalString preferVenv ''
            if [ -x "$VENV_DIR/bin/python" ]; then
              exec "$VENV_DIR/bin/python" -m ${module} ${extraArgsStr}"$@"
            fi
          ''}
          exec ${pkgs.python3}/bin/python3 -m ${module} ${extraArgsStr}"$@"
        elif [ -x "$VENV_DIR/bin/${name}" ]; then
          exec "$VENV_DIR/bin/${name}" ${extraArgsStr}"$@"
        else
          echo "${name}: ai-hub not found at $AI_HUB_DIR (clone ~/workspace/ai-hub or set AI_HUB_DIR)" >&2
          exit 1
        fi
      '';
    };

  qwen4WebMcpPkg = mkAiHubTool {
    name = "qwen4-web-mcp";
    module = "ai_hub.qwen4_web";
    extraArgs = [ "--mcp" ];
  };

  qwen4ObsidianMcpPkg = mkAiHubTool {
    name = "qwen4-obsidian-mcp";
    module = "ai_hub.qwen4_obsidian";
    extraArgs = [ "--mcp" ];
  };

  qwen4LoraToGgufPkg = mkAiHubTool {
    name = "qwen4-lora-to-gguf";
    module = "ai_hub.qwen4_lora_gguf";
    preferVenv = true;
  };

  qwen4ObsidianSftPkg = mkAiHubTool {
    name = "qwen4-obsidian-sft";
    module = "ai_hub.qwen4_obsidian_sft";
  };

  qwen4McpConfig = pkgs.writeText "qwen4-mcp-servers.json" (
    builtins.toJSON {
      mcpServers = {
        web-search = {
          command = "${qwen4WebMcpPkg}/bin/qwen4-web-mcp";
          args = [ ];
        };
        obsidian-vault = {
          command = "${qwen4ObsidianMcpPkg}/bin/qwen4-obsidian-mcp";
          args = [ ];
        };
      };
    }
  );

  llamaQwen4ServerPkg = pkgs.writeShellApplication {
    name = "llama-qwen4-server";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.findutils
    ];
    text = ''
      set -euo pipefail

      CURRENT_DIR="$HOME/.local/share/llama-cpp/current"
      MODEL_DIR="$HOME/.local/share/llama-models/Qwen4-35B-A3B-UD-IQ4_XS"
      SHARD1="$MODEL_DIR/Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf"
      ENV_FILE="$HOME/.config/llama-cpp/qwen4.env"

      if [ ! -d "$CURRENT_DIR" ]; then
        echo "llama-qwen4-server: llama.cpp binaries missing at $CURRENT_DIR; run local-llm-sync first" >&2
        exit 1
      fi

      LLAMA_SERVER_BIN="$(find "$CURRENT_DIR/" -maxdepth 4 -name 'llama-server' -type f -perm -u+x | head -n 1 || true)"
      if [ -z "$LLAMA_SERVER_BIN" ]; then
        echo "llama-qwen4-server: llama-server executable not found under $CURRENT_DIR" >&2
        exit 1
      fi

      if [ "$(uname -s)" = "Linux" ]; then
        EXTRA_LIBS=""
        while IFS= read -r lib_dir; do
          if [ -n "$lib_dir" ] && [ -d "$lib_dir" ]; then
            EXTRA_LIBS="''${EXTRA_LIBS:+$EXTRA_LIBS:}$lib_dir"
          fi
        done < <(find "$CURRENT_DIR/" -maxdepth 4 \( -name '*.so' -o -name '*.so.*' \) -exec dirname {} \; | sort -u)

        if [ -d /usr/lib64 ]; then
          EXTRA_LIBS="''${EXTRA_LIBS:+$EXTRA_LIBS:}/usr/lib64"
        fi

        for conf in /etc/ld.so.conf.d/05gcc-*.conf; do
          if [ -f "$conf" ]; then
            while IFS= read -r gcc_dir; do
              case "$gcc_dir" in
                ""|"#"*) continue ;;
              esac
              if [ -d "$gcc_dir" ]; then
                EXTRA_LIBS="''${EXTRA_LIBS:+$EXTRA_LIBS:}$gcc_dir"
              fi
            done < "$conf"
          fi
        done

        export LD_LIBRARY_PATH="''${EXTRA_LIBS}''${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
      fi

      if [ "''${1:-}" = "--version" ] || [ "''${1:-}" = "-h" ] || [ "''${1:-}" = "--help" ] || [ "''${1:-}" = "--list-devices" ]; then
        exec "$LLAMA_SERVER_BIN" "$@"
      fi

      if [ -f "$ENV_FILE" ]; then
        # shellcheck disable=SC1090
        source "$ENV_FILE"
      fi

      if [ ! -f "$SHARD1" ]; then
        echo "llama-qwen4-server: model shard missing at $SHARD1; run local-llm-sync first" >&2
        exit 1
      fi

      HOST="''${LLAMA_QWEN4_HOST:-127.0.0.1}"
      PORT="''${LLAMA_QWEN4_PORT:-8081}"
      THREADS="''${LLAMA_QWEN4_THREADS:-16}"
      CTX="''${LLAMA_QWEN4_CTX:-32768}"
      PARALLEL="''${LLAMA_QWEN4_PARALLEL:-1}"
      NGL="''${LLAMA_QWEN4_NGL:-auto}"
      THINK_BUDGET="''${LLAMA_QWEN4_THINK_BUDGET:-2048}"
      CACHE_K="''${LLAMA_QWEN4_CACHE_K:-q8_0}"
      CACHE_V="''${LLAMA_QWEN4_CACHE_V:-q8_0}"
      SLEEP_IDLE="''${LLAMA_QWEN4_SLEEP_IDLE_SEC:-600}"
      WEB_MCP="''${LLAMA_QWEN4_WEB_MCP:-1}"
      LORA_PATH="''${LLAMA_QWEN4_LORA:-}"
      LORA_SCALE="''${LLAMA_QWEN4_LORA_SCALE:-1.0}"

      MOE_ARGS_STR="''${LLAMA_QWEN4_MOE_ARGS---cpu-moe}"
      SPEC_ARGS_STR="''${LLAMA_QWEN4_SPEC_ARGS---spec-type draft-mtp --spec-draft-cpu-moe}"
      EXTRA_ARGS_STR="''${LLAMA_QWEN4_EXTRA_ARGS:-}"

      FORCE_CPU_ONLY=0
      if [ "$NGL" = "auto" ]; then
        if [ "$(uname -s)" = "Linux" ]; then
          NVIDIA_SMI=""
          for cand in /usr/bin/nvidia-smi /opt/bin/nvidia-smi "$(command -v nvidia-smi 2>/dev/null || true)"; do
            if [ -n "$cand" ] && [ -x "$cand" ]; then
              NVIDIA_SMI="$cand"
              break
            fi
          done
          FREE_MIB=""
          if [ -n "$NVIDIA_SMI" ]; then
            FREE_MIB="$("$NVIDIA_SMI" --query-gpu=memory.free --format=csv,noheader,nounits 2>/dev/null | head -n 1 | tr -d '[:space:]' || true)"
          fi
          if [[ "$FREE_MIB" =~ ^[0-9]+$ ]]; then
            if [ "$FREE_MIB" -ge 3900 ]; then
              NGL="99"
            elif [ "$FREE_MIB" -ge 2200 ]; then
              NGL="$(( (FREE_MIB - 1650) / 55 ))"
            else
              NGL="0"
              FORCE_CPU_ONLY=1
            fi
            echo "llama-qwen4-server: free_vram=''${FREE_MIB}MiB -> ngl=''${NGL}" >&2
          else
            NGL="99"
          fi
        else
          NGL="99"
        fi
      elif [ "$NGL" = "0" ]; then
        FORCE_CPU_ONLY=1
      fi

      cmd=(
        "$LLAMA_SERVER_BIN"
        --model "$SHARD1"
        --alias "qwen4-35b-a3b"
        --host "$HOST"
        --port "$PORT"
        --threads "$THREADS"
        --ctx-size "$CTX"
        --parallel "$PARALLEL"
        --n-gpu-layers "$NGL"
        --fit off
        --flash-attn on
        -ctk "$CACHE_K"
        -ctv "$CACHE_V"
        --load-mode mmap
        --lazy-mode on
        -ot "per_layer_token_embd=CPU"
        --jinja
        --temp 0.6
        --top-p 0.95
        --top-k 20
        --min-p 0.0
        --sleep-idle-seconds "$SLEEP_IDLE"
      )

      if [ "$FORCE_CPU_ONLY" -eq 1 ]; then
        cmd+=(--device none)
      fi

      if [ -n "$THINK_BUDGET" ] && [ "$THINK_BUDGET" != "-1" ]; then
        cmd+=(
          --reasoning-budget "$THINK_BUDGET"
          --reasoning-budget-message "Thinking budget reached. Provide the concise response or tool call now."
        )
      fi

      if [ -n "$MOE_ARGS_STR" ]; then
        read -r -a moe_arr <<< "$MOE_ARGS_STR"
        cmd+=("''${moe_arr[@]}")
      fi

      if [ -n "$SPEC_ARGS_STR" ]; then
        read -r -a spec_arr <<< "$SPEC_ARGS_STR"
        cmd+=("''${spec_arr[@]}")
      fi

      if [ "$WEB_MCP" = "1" ]; then
        case "$HOST" in
          127.0.0.1|localhost|::1)
            cmd+=(--ui-agent --mcp-servers-config "${qwen4McpConfig}")
            ;;
        esac
      fi

      if [ -n "$LORA_PATH" ] && [ "$LORA_PATH" != "none" ] && [ -f "$LORA_PATH" ]; then
        echo "llama-qwen4-server: applying LoRA adapter $LORA_PATH (scale=$LORA_SCALE)" >&2
        if [ "$LORA_SCALE" = "1.0" ] || [ "$LORA_SCALE" = "1" ]; then
          cmd+=(--lora "$LORA_PATH")
        else
          cmd+=(--lora-scaled "$LORA_PATH:$LORA_SCALE")
        fi
      fi

      if [ -n "$EXTRA_ARGS_STR" ]; then
        read -r -a extra_arr <<< "$EXTRA_ARGS_STR"
        cmd+=("''${extra_arr[@]}")
      fi

      exec "''${cmd[@]}" "$@"
    '';
  };

  qwen4CliPkg = mkAiHubTool {
    name = "qwen4";
    module = "ai_hub.qwen4_cli";
  };
in
{
  home.packages = [
    localLlmSyncPkg
    llamaQwen4ServerPkg
    qwen4CliPkg
    qwen4WebMcpPkg
    qwen4ObsidianMcpPkg
    qwen4LoraToGgufPkg
    qwen4ObsidianSftPkg
  ];

  systemd.user.services = lib.mkIf pkgs.stdenv.isLinux {
    llama-qwen4 = {
      Unit = {
        Description = "Local llama.cpp server for Unsloth Qwen4-35B-A3B (UD-IQ4_XS)";
        After = [ "network-online.target" ];
        ConditionPathExists = "%h/.local/share/llama-models/Qwen4-35B-A3B-UD-IQ4_XS/Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf";
      };
      Service = {
        ExecStart = "${llamaQwen4ServerPkg}/bin/llama-qwen4-server";
        Restart = "on-failure";
        RestartSec = 5;
        UMask = "0077";
        NoNewPrivileges = true;
      };
    };
  };
}
