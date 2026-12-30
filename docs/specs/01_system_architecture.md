# Specification 01: System Architecture & Subsystem Boundaries

**Document Version:** 1.0.0  
**Domain:** System Architecture & Process Topology  
**Maintainer:** OpenDictate Architecture Team  
**Invariants:** Multi-threaded non-blocking daemon, strict boundary decoupling between core audio and UI, unified configuration store.

---

## 1. Process & Topology Overview

OpenDictate is structured around a persistent background daemon (`opendictate-daemon.py`) that acts as the single source of truth for audio capture, inference dispatch, and desktop state synchronization.

```text
┌────────────────────────────────────────────────────────────────────────┐
│                        Desktop Clients & Integrations                  │
│                                                                        │
│  ┌──────────────────────┐  ┌────────────────────┐  ┌────────────────┐  │
│  │ Third-Party Apps     │  │ Omarchy / QML Bar  │  │ OpenDeck Keypad│  │
│  │ (D-Bus IPC Clients)  │  │ (Quickshell Widget)│  │ (Macro Plugin) │  │
│  └──────────┬───────────┘  └─────────┬──────────┘  └────────┬───────┘  │
│             │ D-Bus                  │ D-Bus                │ Socket    │
└─────────────┼────────────────────────┼──────────────────────┼──────────┘
              │                        │                      │
┌─────────────▼────────────────────────▼──────────────────────▼──────────┐
│                    OpenDictate Daemon (Single Instance)                │
│                                                                        │
│  ┌──────────────────────────────────────────────────────────────────┐  │
│  │ IPC & Dispatch Layer                                             │  │
│  │ - Unix Domain Socket Listener (/tmp/opendictate.socket)          │  │
│  │ - D-Bus Service Interface (org.kirulab.OpenDictate)              │  │
│  └──────────────────────────────────┬───────────────────────────────┘  │
│                                     │                                  │
│  ┌──────────────────────────────────▼───────────────────────────────┐  │
│  │ Audio Pipeline Engine                                            │  │
│  │ - Input Stream (SoundDevice / PyAudio @ 16kHz Mono)              │  │
│  │ - Acoustic Echo Cancellation (core/aec.py)                       │  │
│  │ - Adaptive VAD Chunking (core/vad.py)                            │  │
│  └──────────────────────────────────┬───────────────────────────────┘  │
│                                     │                                  │
│  ┌──────────────────────────────────▼───────────────────────────────┐  │
│  │ Inference Dispatch Engine (core/engine.py)                       │  │
│  │ - Faster-Whisper Local Engine (CTranslate2)                      │  │
│  │ - Gemini Live Engine (Streaming WebSockets)                      │  │
│  │ - Speculative Dual Execution Fallback Handler                    │  │
│  └──────────────────────────────────┬───────────────────────────────┘  │
│                                     │                                  │
│  ┌──────────────────────────────────▼───────────────────────────────┐  │
│  │ Desktop Output & Post-Processing                                 │  │
│  │ - Window Focus Tracker & Restorer (core/window_utils.py)         │  │
│  │ - LLM Contextual Rewriter (core/llm.py)                          │  │
│  │ - MPRIS Media Suppression Hook (core/mpris.py)                   │  │
│  │ - Cairo Floating Bubble OSD (ui/bubble.py)                       │  │
│  └──────────────────────────────────────────────────────────────────┘  │
└────────────────────────────────────────────────────────────────────────┘
```

---

## 2. Subsystem Ownership & Boundaries

| Subsystem | Directory / Files | Primary Responsibility | Strict Boundaries |
|---|---|---|---|
| **Daemon Entrypoint** | `opendictate-daemon.py` | Signal handling, single-instance lock (`/tmp/opendictate.lock`), mainloop orchestration. | Coordinates subsystems; must not contain hardcoded UI layouts or direct audio processing loops. |
| **Core Audio & DSP** | `core/audio.py`, `core/vad.py`, `core/aec.py` | Audio capture stream, VAD segmentation, ambient noise tracking, echo cancellation. | Pure DSP and audio stream processing. Zero knowledge of UI or D-Bus wire representations. |
| **Inference Backends** | `core/engine.py`, `core/gemini_live_engine.py` | Model weight loading, CPU/CUDA inference, Gemini WebSocket client, dual execution racing. | Dispatches transcription results; must not trigger keystrokes or clipboard modifications. |
| **IPC & Communication** | `core/ipc.py`, `core/dbus_service.py` | Socket server and D-Bus object registration, method dispatching, and signal broadcasts. | Implements the headless capture contract and client session reservations. |
| **Desktop Integrations** | `core/window_utils.py`, `core/mpris.py`, `core/llm.py` | Hyprland socket communication, MPRIS media control, per-app prompt enrichment. | Interacts with external system services and window managers. |
| **User Interfaces** | `ui/bubble.py`, `ui/tray.py`, `opendictate_config_ui.py`, `ui/wizard_tui.py` | GTK3 configuration UI, Cairo OSD overlay, system tray icon, Textual TUI assistant. | UI display and configuration edits only; all runtime actions route through IPC. |

---

## 3. Concurrency & Threading Model

1. **GLib Main Loop (`GLib.MainLoop`):** Runs the primary event loop handling D-Bus signals, socket listener callbacks, and Cairo OSD redraw timers.
2. **Audio Capture Thread:** Continuous audio reader thread capturing raw 16-bit PCM frames into ring buffers.
3. **Inference Worker Pool:** Threaded asynchronous queue for Whisper model computation, preventing audio capture starvation during intense GPU or CPU loads.
4. **Thread Marshalling:** Any updates originating from worker threads that mutate UI components or D-Bus state must be marshalled using `GLib.idle_add()`.
