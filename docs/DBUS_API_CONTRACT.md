# OpenDictate D-Bus API Contract & External Client Integration Guide

**Service Bus Name:** `org.kirulab.OpenDictate`  
**Object Path:** `/org/kirulab/OpenDictate`  
**Interface Name:** `org.kirulab.OpenDictate`  
**Bus Type:** D-Bus Session Bus (`DBUS_BUS_SESSION`)  
**Specification Version:** 1.3.0  
**Target Environments:** Linux / Wayland / Hyprland / Omarchy / Desktop Apps (Tauri, Electron, Qt, GTK, Python, CLI)

---

## 1. Architectural Model & Guarantees

OpenDictate provides a first-class D-Bus service allowing external Linux applications to seamlessly integrate speech-to-text dictation into their own user interfaces.

### Zero Side-Effects Contract (External App Isolation)
When an external application integrates via D-Bus using either `ReserveCaptureSession` or `StartCaptureSession`:
1. **No Clipboard Overwrite:** OpenDictate bypasses `wl-copy` / `xclip`. The user's system clipboard is never modified or overwritten.
2. **No Keystroke Emulation:** OpenDictate disables synthetic keystrokes (`wtype`, `ydotool`, `Ctrl+V`, `Return`).
3. **No Window Focus Theft:** OpenDictate does not alter or re-target window focus.
4. **Pure Data Signal Delivery:** Transcribed text is delivered strictly as typed D-Bus events (`InterimText`, `SessionFinished`).

---

## 2. Interaction Flow

```
+-----------------------------------------------------------------------------------+
|                        CLIENT INTERACTION LIFECYCLE                               |
+-----------------------------------------------------------------------------------+

   [ Client Application ]                                 [ OpenDictate Daemon ]
             |                                                       |
   (1)       | ---- ReserveCaptureSession(options) ----------------> | (Arms reservation)
             |<---- SessionReserved(session_id, app, color) -------- |
             |                                                       |
   (2)       | [ User activates speech via hotkey, mic, or wake ]    |
             |<---- SessionStarted(session_id) --------------------- | (Capture active)
             |                                                       |
   (3)       |      [ Audio Capture & STT Processing Loop ]          |
             |<---- InterimText(session_id, "Hola") ---------------- |
             |<---- InterimText(session_id, "Hola, estamos") ------- |
             |<---- InterimText(session_id, "Hola, estamos viendo")- | (Cumulative buffer)
             |                                                       |
   (4)       | [ User concludes utterance or VAD detects silence ]   |
             |<---- SessionFinished(session_id, raw, processed, ok)- | (Final text)
             |                                                       |
             v                                                       v
```

---

## 3. Real-Time Streaming Semantics (`InterimText`)

### Cumulative / Retroactive Streaming
Unlike simple token-stream APIs that only append words, modern speech models (particularly **Gemini Live STT**) evaluate acoustic context dynamically:
- As the user continues speaking, the model may revise earlier words in the phrase to correct phonetic ambiguities based on subsequent grammar.
- **Contract Rule:** Each `InterimText(session_id, interim_text)` signal delivers the **full cumulative transcribed buffer** for the active utterance.
- **Client Handling:** The client application should replace its provisional input field content directly with `interim_text`. No complex diff-patching or delta reconciliation is required.

---

## 4. D-Bus Interface Specification

### 4.1 Methods

#### `ReserveCaptureSession(a{sv} options) -> (s session_id)`
Arms OpenDictate to bind the next user speech capture to the caller.

* **Parameters:** `options` (`a{sv}` dictionary of variants):
  * `session_id` (`s`, optional): Unique client session UUID. Auto-generated if omitted.
  * `app_name` (`s`, optional): Display name shown on desktop status indicators (default: `"App Externa"`).
  * `accent_color` (`s`, optional): Hexadecimal color (`"#RRGGBB"`) adopted by OpenDictate indicators while armed.
  * `hide_bubble` (`b`, optional): If `true`, suppresses OpenDictate's floating GTK OSD window, allowing the client to host the entire streaming UI in-app.
  * `ai_processing` (`b`, optional): Explicitly toggle LLM post-processing and text cleanup for this session.
  * `ai_prompt` (`s`, optional): Custom system prompt for LLM post-processing.
* **Returns:** `session_id` (`s`): The active session UUID, or `""` (empty string) if the request was rejected because the microphone is busy.
* **Concurrency & Protection Rules:**
  * **Absolute Recording Protection:** If OpenDictate is actively capturing or processing audio (`state` in `RECORDING`, `PAUSED`, `TRANSCRIBING`, `CLEANING`), `ReserveCaptureSession` is **safely rejected** and returns `""`. Ongoing user dictations are NEVER interrupted, aborted, or hijacked.
  * **Idle Eviction:** If OpenDictate is in `IDLE` state with an armed reservation where the user has not yet spoken, a new `ReserveCaptureSession` replaces the previous reservation, emitting `SessionCancelled` and `SessionReservationReleased` to notify the displaced client.

#### `ReleaseReservedSession(s session_id) -> ()`
Releases an armed dictation reservation if the user cancels before speaking.
* **Parameters:** `session_id` (`s`): The session UUID to release.

#### `StartCaptureSession(a{sv} options) -> (s session_id)`
Imperatively starts microphone recording immediately under client control.
* **Parameters:** Same `options` as `ReserveCaptureSession`.
* **Returns:** `session_id` (`s`): The active session UUID.

#### `StopCaptureSession(s session_id) -> ()`
Stops an active recording and triggers final transcription.
* **Parameters:** `session_id` (`s`): The active session UUID.

#### `CancelCaptureSession(s session_id) -> ()`
Aborts an ongoing capture session, discards audio buffers, and resets state.
* **Parameters:** `session_id` (`s`): The active session UUID.

#### `GetStatus() -> (s status_json)`
Retrieves real-time JSON status from the daemon.
* **Returns:** `status_json` (`s`): JSON-encoded daemon telemetry:
  ```json
  {
    "state": "IDLE" | "RECORDING" | "PAUSED" | "TRANSCRIBING" | "CLEANING",
    "is_busy": false,
    "active_dbus_session": "uuid" | null,
    "reserved_session": {
      "session_id": "uuid",
      "app_name": "Oneship",
      "accent_color": "#00FF9D",
      "options": { "hide_bubble": true }
    } | null,
    "model": "medium",
    "stt_backend": "gemini_live" | "local_whisper",
    "ai_enabled": false
  }
  ```

---

### 4.2 Signals

| Signal | Signature | Description |
|---|---|---|
| `SessionReserved` | `(sss)`: `session_id`, `app_name`, `accent_color` | Emitted when a reservation is armed in memory. |
| `SessionReservationReleased` | `(s)`: `session_id` | Emitted when an armed reservation is dropped without capture. |
| `SessionStarted` | `(s)`: `session_id` | Emitted as soon as audio capture begins for the session. |
| `InterimText` | `(ss)`: `session_id`, `interim_text` | Real-time cumulative transcription buffer stream. |
| `SessionFinished` | `(ssss)`: `session_id`, `raw_text`, `processed_text`, `status` | Emitted when transcription completes (`status` is `"ok"` or `"empty"`). |
| `SessionCancelled` | `(s)`: `session_id` | Emitted if session was cancelled, aborted, or evicted by another client. |

---

## 5. Client Integration Recipes

### 5.1 Rust / Tauri Backend Recipe

```rust
use std::process::{Command, Stdio};
use tokio::io::AsyncBufReadExt;
use tokio_util::sync::CancellationToken;

/// Monitor OpenDictate D-Bus signals and dispatch events to frontend.
pub fn spawn_opendictate_listener(app_handle: tauri::AppHandle, cancel: CancellationToken) {
    tauri::async_runtime::spawn(async move {
        let mut child = match tokio::process::Command::new("gdbus")
            .args(&["monitor", "--session", "--dest", "org.kirulab.OpenDictate"])
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn() {
                Ok(c) => c,
                Err(e) => {
                    eprintln!("Failed to spawn gdbus monitor: {}", e);
                    return;
                }
            };

        if let Some(stdout) = child.stdout.take() {
            let mut reader = tokio::io::BufReader::new(stdout).lines();
            loop {
                tokio::select! {
                    _ = cancel.cancelled() => {
                        let _ = child.kill().await;
                        break;
                    }
                    line_res = reader.next_line() => {
                        match line_res {
                            Ok(Some(line)) => {
                                if line.contains("InterimText") {
                                    // Parse: (session_id, interim_text)
                                    if let (Some(sid), Some(text)) = (extract_arg(&line, 0), extract_arg(&line, 1)) {
                                        let _ = app_handle.emit("opendictate_interim_text", serde_json::json!({
                                            "session_id": sid,
                                            "text": text
                                        }));
                                    }
                                } else if line.contains("SessionFinished") {
                                    // Parse: (session_id, raw_text, processed_text, status)
                                    if let (Some(sid), Some(final_text)) = (extract_arg(&line, 0), extract_arg(&line, 2)) {
                                        let _ = app_handle.emit("opendictate_session_finished", serde_json::json!({
                                            "session_id": sid,
                                            "text": final_text
                                        }));
                                    }
                                } else if line.contains("SessionCancelled") {
                                    if let Some(sid) = extract_arg(&line, 0) {
                                        let _ = app_handle.emit("opendictate_session_cancelled", serde_json::json!({
                                            "session_id": sid
                                        }));
                                    }
                                }
                            }
                            Ok(None) | Err(_) => break,
                        }
                    }
                }
            }
        }
    });
}
```

### 5.2 TypeScript / Vue Frontend Recipe

```typescript
import { ref, onMounted, onUnmounted } from 'vue';
import { listen, UnlistenFn } from '@tauri-apps/api/event';
import { invoke } from '@tauri-apps/api/core';

export function useVoiceDictation(inputTextRef: Ref<string>) {
  const isDictating = ref(false);
  const activeSessionId = ref<string | null>(null);
  let unlistenInterim: UnlistenFn | null = null;
  let unlistenFinished: UnlistenFn | null = null;
  let unlistenCancelled: UnlistenFn | null = null;

  async function startReservation(appName = 'Oneship') {
    const sessionId = `client-${Date.now()}`;
    activeSessionId.value = sessionId;
    isDictating.value = true;

    await invoke('reserve_voice_capture', {
      options: {
        session_id: sessionId,
        app_name: appName,
        accent_color: '#00FF9D',
        hide_bubble: true // Client displays live text inside its own textarea!
      }
    });
  }

  onMounted(async () => {
    unlistenInterim = await listen<{ session_id: string; text: string }>('opendictate_interim_text', (e) => {
      if (e.payload.session_id === activeSessionId.value) {
        // Direct cumulative replacement
        inputTextRef.value = e.payload.text;
      }
    });

    unlistenFinished = await listen<{ session_id: string; text: string }>('opendictate_session_finished', (e) => {
      if (e.payload.session_id === activeSessionId.value) {
        inputTextRef.value = e.payload.text;
        isDictating.value = false;
        activeSessionId.value = null;
      }
    });

    unlistenCancelled = await listen<{ session_id: string }>('opendictate_session_cancelled', (e) => {
      if (e.payload.session_id === activeSessionId.value) {
        isDictating.value = false;
        activeSessionId.value = null;
      }
    });
  });

  onUnmounted(() => {
    unlistenInterim?.();
    unlistenFinished?.();
    unlistenCancelled?.();
  });

  return { isDictating, startReservation };
}
```

### 5.3 Shell / CLI Developer Testing

```bash
# 1. Arm reservation with in-app streaming (hide_bubble=true)
opendictate --dbus-reserve "Oneship" --hide-bubble

# 2. Monitor D-Bus signals in terminal
opendictate --dbus-monitor

# 3. Query daemon status
opendictate --status

# 4. Release reservation manually if needed
opendictate --dbus-release
```
