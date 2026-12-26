#!/usr/bin/env python3
"""Idempotently merge managed baseline Pi settings into a writable settings.json.

Preserves runtime keys written by Pi (lastChangelogVersion, radiusIntroShown,
user defaultProvider/defaultModel/defaultThinkingLevel, user-installed packages,
user-edited compaction overrides, and custom enabledModels).
Prints "CHANGED" when the file is created or modified, and "UNCHANGED" otherwise.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any

SETTINGS_SCHEMA = "https://pi.dev/schemas/settings.schema.json"
DEFAULT_PACK_SOURCE = "~/.config/pi-hub-pack"
DEFAULT_TOOLS = ["+grep", "+find", "+ls", "+codemode"]
DEFAULT_MODEL_THINKING_LEVELS: dict[str, str] = {
    "google-ai-ultra/gemini-helium": "xhigh",
    "google-ai-ultra/gemini-4-neon": "xhigh",
    "google-ai-ultra/gemini-4-carbon": "high",
    "google-ai-ultra/gemini-3.5-flash-lite": "low",
    "anthropic/claude-opus-5-6": "xhigh",
    "anthropic/claude-sonnet-5-6": "high",
    "openai-codex/gpt-6.3-astra": "high",
    "deepseek/deepseek-v4-pro": "high",
    "deepseek/deepseek-flash": "low",
    "local-qwen4/qwen4-35b-a3b": "medium",
}
DEFAULT_COMPACTION_MODEL_OVERRIDES: dict[str, dict[str, int]] = {
    "local-qwen4/qwen4-35b-a3b": {
        "reserveTokens": 4096,
        "keepRecentTokens": 6144,
    },
    "google-ai-ultra/gemini-helium": {
        "reserveTokens": 24576,
        "keepRecentTokens": 32768,
    },
    "google-ai-ultra/gemini-4-neon": {
        "reserveTokens": 24576,
        "keepRecentTokens": 32768,
    },
    "google-ai-ultra/gemini-4-carbon": {
        "reserveTokens": 24576,
        "keepRecentTokens": 32768,
    },
    "anthropic/claude-opus-5-6": {
        "reserveTokens": 24576,
        "keepRecentTokens": 32768,
    },
    "anthropic/claude-sonnet-5-6": {
        "reserveTokens": 24576,
        "keepRecentTokens": 32768,
    },
    "deepseek/deepseek-v4-pro": {
        "reserveTokens": 24576,
        "keepRecentTokens": 32768,
    },
}
DEFAULT_ENABLED_MODELS: list[str] = [
    "ai-hub/auto",
    "google-ai-ultra/gemini-helium:xhigh",
    "google-ai-ultra/gemini-4-neon:high",
    "google-ai-ultra/gemini-3.5-flash-lite:low",
    "deepseek/deepseek-v4-pro:high",
    "deepseek/deepseek-flash:low",
    "local-qwen4/qwen4-35b-a3b:medium",
]
DEFAULT_NOTICES: dict[str, bool] = {
    "cacheMisses": True,
    "compactionCosts": True,
    "reasoningDrops": True,
}
DEFAULT_TERMINAL: dict[str, bool] = {
    "showTerminalProgress": True,
    "clearOnShrink": True,
}


def _pack_matches(entry: Any, pack_source: str, expanded_pack: str) -> bool:
    if isinstance(entry, str):
        candidate = entry
    elif isinstance(entry, dict) and isinstance(entry.get("source"), str):
        candidate = entry["source"]
    else:
        return False
    if candidate == pack_source:
        return True
    try:
        return str(Path(candidate).expanduser().resolve()) == expanded_pack
    except OSError:
        return False


def merge_settings(data: dict[str, Any], pack_source: str) -> dict[str, Any]:
    merged = dict(data)
    merged["$schema"] = SETTINGS_SCHEMA

    expanded_pack = str(Path(pack_source).expanduser().resolve())
    raw_packages = merged.get("packages")
    packages: list[Any] = list(raw_packages) if isinstance(raw_packages, list) else []
    if not any(_pack_matches(item, pack_source, expanded_pack) for item in packages):
        packages.append(pack_source)
    merged["packages"] = packages

    if merged.get("theme") in (None, "", "dark"):
        merged["theme"] = "obsidian-oled"

    merged.setdefault("defaultProvider", "google-ai-ultra")
    merged.setdefault("defaultModel", "gemini-4-neon")
    merged.setdefault("defaultThinkingLevel", "xhigh")

    if "defaultTools" not in merged:
        merged["defaultTools"] = list(DEFAULT_TOOLS)

    if "enabledModels" not in merged:
        merged["enabledModels"] = list(DEFAULT_ENABLED_MODELS)

    merged.setdefault("cacheWarming", "idle")
    merged.setdefault("collapseChangelog", True)

    thinking_levels = merged.get("modelThinkingLevels")
    if not isinstance(thinking_levels, dict):
        thinking_levels = {}
    else:
        thinking_levels = dict(thinking_levels)
    for model_key, level in DEFAULT_MODEL_THINKING_LEVELS.items():
        thinking_levels.setdefault(model_key, level)
    merged["modelThinkingLevels"] = thinking_levels

    compaction = merged.get("compaction")
    if not isinstance(compaction, dict):
        compaction = {}
    else:
        compaction = dict(compaction)
    raw_overrides = compaction.get("modelOverrides")
    if not isinstance(raw_overrides, dict):
        model_overrides: dict[str, Any] = {}
    else:
        model_overrides = {
            key: (dict(val) if isinstance(val, dict) else val)
            for key, val in raw_overrides.items()
        }
    for model_key, defaults in DEFAULT_COMPACTION_MODEL_OVERRIDES.items():
        existing_override = model_overrides.get(model_key)
        if not isinstance(existing_override, dict):
            if model_key not in model_overrides:
                model_overrides[model_key] = dict(defaults)
        else:
            for field, val in defaults.items():
                existing_override.setdefault(field, val)
    compaction["modelOverrides"] = model_overrides
    merged["compaction"] = compaction

    notices = merged.get("notices")
    if not isinstance(notices, dict):
        notices = {}
    else:
        notices = dict(notices)
    for key, value in DEFAULT_NOTICES.items():
        notices.setdefault(key, value)
    merged["notices"] = notices

    terminal = merged.get("terminal")
    if not isinstance(terminal, dict):
        terminal = {}
    else:
        terminal = dict(terminal)
    for key, value in DEFAULT_TERMINAL.items():
        terminal.setdefault(key, value)
    merged["terminal"] = terminal

    return merged


def main(argv: list[str]) -> int:
    settings_path = Path(argv[1]).expanduser() if len(argv) > 1 else Path.home() / ".pi" / "agent" / "settings.json"
    pack_source = argv[2] if len(argv) > 2 else DEFAULT_PACK_SOURCE

    settings_path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)

    existing_raw: str | None = None
    existing_mode: int = 0o644
    existing_data: dict[str, Any] = {}

    if settings_path.exists() or settings_path.is_symlink():
        try:
            existing_mode = settings_path.stat().st_mode & 0o777
        except OSError:
            existing_mode = 0o644
        if settings_path.is_file():
            existing_raw = settings_path.read_text(encoding="utf-8")
            try:
                parsed = json.loads(existing_raw)
                if isinstance(parsed, dict):
                    existing_data = parsed
                else:
                    shutil.copy2(settings_path, settings_path.with_suffix(".json.bak"))
            except json.JSONDecodeError:
                shutil.copy2(settings_path, settings_path.with_suffix(".json.bak"))

    merged = merge_settings(existing_data, pack_source)
    rendered = json.dumps(merged, indent=2, ensure_ascii=False) + "\n"

    # Never leave settings.json as a read-only symlink; replace with a regular writable file.
    if not settings_path.is_symlink() and existing_raw == rendered:
        print("UNCHANGED")
        return 0

    tmp_path = settings_path.with_name(f".{settings_path.name}.tmp.{os.getpid()}")
    tmp_path.write_text(rendered, encoding="utf-8")
    os.chmod(tmp_path, existing_mode or 0o644)
    os.replace(tmp_path, settings_path)
    print("CHANGED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
