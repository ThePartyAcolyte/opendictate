# Specification 03: IPC, D-Bus Services, and Client Contracts

**Document Version:** 1.0.0  
**Domain:** Inter-Process Communication & System Integration  
**Maintainer:** OpenDictate Architecture & Core Team  
**Invariants:** Zero Side-Effects Contract, strict single-instance socket binding, non-blocking asynchronous dispatch.

---

## 1. IPC Transports Overview

OpenDictate provides two distinct IPC endpoints to cater to different desktop integration scenarios:

1. **Unix Domain Socket (`/tmp/opendictate.socket`):**
   - Implemented in `core/ipc.py`.
   - Used primarily by `opendictate-client` CLI, keybind scripts, and lightweight desktop hooks.
   - Text-based line protocol: `toggle`, `start`, `stop`, `cancel`, `status`, `switch_model <name>`.

2. **D-Bus Session Service (`org.kirulab.OpenDictate`):**
   - Implemented in `core/dbus_service.py`.
   - Primary interface for third-party desktop applications, status widgets, and automation agents.
   - Fully documented in the canonical [IPC Protocol Specification](../IPC_PROTOCOL_SPECIFICATION.md).

---

## 2. The Zero Side-Effects Guarantee

When external applications trigger or reserve capture sessions via D-Bus, OpenDictate guarantees:
- **No Focus Hijacking:** Active window focus is never forcibly transferred away from the external app.
- **No Clipboard Overwrites:** Dictated text is never placed on the system clipboard unless the request explicitly specifies interactive desktop paste mode.
- **No Keystroke Emulation:** Virtual keystrokes (`ydotool`, `wtype`, `xdotool`) are disabled.
- **Pure Signal Delivery:** Output text is emitted directly via the `SessionFinished` D-Bus signal containing the session UUID, raw transcribed text, optional LLM-refined text, and status code.

---

## 3. Session Lifecycle & Reservation Protocol

```text
       ┌───────────────┐
       │     IDLE      │
       └───┬───────┬───┘
           │       │
ReserveCaptureSession()  StartCaptureSession() / Global Hotkey
           │       │
           ▼       │
   ┌───────────────┐│
   │   RESERVED    ││
   └───┬───────────┘│
       │           │
       │ Speech Detected / Trigger
       │           │
       ▼           ▼
   ┌───────────────────┐
   │     RECORDING     │◄─────────┐
   └───┬───────────┬───┘          │
       │           │              │
       │ Silence / │ Cancel Mid-Stream
       │ Stop      │ (Retain Reservation)
       ▼           ▼              │
   ┌───────────────┐ ┌────────────┴───┐
   │ TRANSCRIBING  │ │   RE-ARMED     │
   └───┬───────────┘ └────────────────┘
       │
SessionFinished Signal
       │
       ▼
   ┌───────────────┐
   │     IDLE      │
   └───────────────┘
```

### 3.1 Reservation Queues & Eviction
- External clients can call `ReserveCaptureSession(options)`.
- If an existing reservation exists from another client, an eviction signal `SessionReservationReleased` is sent to the previous holder, and the new reservation takes precedence.
- The UI immediately updates its accent color and app name badge to reflect the active reservation.

### 3.2 Dual-Cancellation Flow
- If the user cancels recording while speaking under a reserved session, audio is discarded without emitting garbage text.
- The reservation remains armed, allowing the user to immediately restart dictation without requiring the calling app to re-reserve.
