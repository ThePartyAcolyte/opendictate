# OpenDictate Manifesto & Architectural Invariants

**Version:** 1.0.0  
**Status:** Living Specification  
**Maintainer:** OpenDictate Architecture Team  

---

## 1. Vision & Core Mission

OpenDictate is an omnipresent, background voice dictation daemon and IPC service for Linux desktop environments. Built with an uncompromising privacy-first philosophy, OpenDictate provides system-wide speech-to-text input directly into focused applications or third-party workflows via D-Bus, without requiring external cloud connectivity by default.

---

## 2. Core Architectural Invariants

### 2.1 Privacy First & Local Invariance
- Speech audio and transcriptions are processed 100% locally by default via Faster-Whisper (CTranslate2).
- Network transmission is strictly opt-in (such as Gemini Live streaming STT or LLM prompt formatting).
- When cloud backends are active, speculative dual execution ensures instant local fallback if network latency exceeds thresholds or connectivity degrades.

### 2.2 Zero Side-Effect Headless Capture
- When external applications interact via D-Bus (`org.kirulab.OpenDictate`), the daemon MUST adhere to the Zero Side-Effects Contract:
  1. **No window focus hijacking**: OpenDictate will not steal, alter, or restore window focus to any external application.
  2. **No unsolicited clipboard tampering**: Transcripts are not forced into the system clipboard (`wl-copy`/`xclip`).
  3. **No synthetic keystroke injection**: Virtual keyboard emulation (`ydotool`/`wtype`/`xdotool`) is completely bypassed.
- Transcription results are emitted solely over IPC signals (`SessionFinished`).

### 2.3 Non-Blocking Audio & UI Loop
- The audio capture stream (`opendictate-daemon.py`) must never block on disk I/O, network requests, or model loading.
- All heavy operations run in dedicated background worker threads, dispatching to GTK/GLib loops exclusively via `GLib.idle_add`.

### 2.4 Desktop Integration & Modern Linux Focus
- First-class desktop tier is Arch Linux with Hyprland and Quickshell (Omarchy).
- System-level interactions leverage native Wayland protocols, MPRIS player suppression, and standard D-Bus session interfaces.
- Legacy GNOME Shell extension and Debian packaging are maintained in compatibility mode without blocking Wayland-native enhancements.

### 2.5 Multi-Lingual Consistency
- Every user-facing UI string, toast notification, and status bubble message must maintain complete parity across all supported locales (`en`, `es`, `de`, `fr`).

---

## 3. Non-Goals

- **Cloud-Tethered Surveillance:** OpenDictate will never require an account, phone home, or harvest telemetry from dictation transcripts or audio buffers.
- **Accessibility-Only Virtual Keyboard:** While accessibility is a natural consequence of voice input, OpenDictate is engineered as a programmable, headless desktop microphone layer serving interactive users, scripts, terminals, and autonomous AI agents alike.
