---
name: flutter-obsidian-oled
description: Architecture, zero-plugin native bridge constraints, Outbox state invariants, and Obsidian OLED visual design rules for apps/ai_hub_app (Flutter 3.47+ on Linux, iOS, and macOS). Use when editing Dart, Swift, or Linux desktop code in ai_hub_app.
---

# Flutter AI Hub App (`apps/ai_hub_app`) & Obsidian OLED

Follow these invariants when working on `apps/ai_hub_app`.

## Architecture & Plugin-Free Rule

- Keep `apps/ai_hub_app` **plugin-free**: do not add third-party Flutter platform plugins (`pubspec.yaml` stays lean). Use first-party native bridges (`AppDelegate.swift` for iOS/macOS Keychain, APNs, Dynamic Island, `AVAudioEngine`, `WKWebView`, `pickFiles`; Linux `secret-tool`, `zenity`/`kdialog`, Pulse/PipeWire).
- Never report native capability `apns: true` without a verified working token path (`getCapabilities`).

## State & Security Invariants

- **Offline Outbox**: An item may leave the Outbox ONLY on `message.created` / `chat.deduplicated` for its `client_msg_id` or on a non-retryable `error` frame — never when bytes are written to the WebSocket.
- **Secret storage**: Hub access tokens live in `SecureTokenStore` (Linux `secret-tool` / Apple Keychain via `secureGet`/`secureSet`/`secureDelete`); fall back to JSON state only when no platform keystore is available.
- **Attachments**: Upload local device files via `POST /api/v1/uploads` (`MAX_UPLOAD_BYTES` 20 MB); messages reference hub paths.

## Obsidian OLED Visual System

- Consult `apps/ai_hub_app/DESIGN.md`, `DESKTOP_DESIGN.md`, and `MOBILE_DESIGN.md` before changing theme or layout code.
- Surfaces: `#000000` / `#0E0E11` / `#161619`, optical white hairlines, `#F5F5F7` primary monochrome CTAs, amber `#FFC247` live lamp, and distinct per-agent cord colors (`claude`, `claude-fable`, `agy`, `gemini`, `codex`, `qwen4`, `http`).
- Preserve reduced-motion invariants in `HubMotion` and plain-language routing reasons.
