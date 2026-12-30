# OpenDictate Domain Lexicon & Ubiquitous Language

**Version:** 1.0.0  
**Status:** Living Specification  
**Maintainer:** OpenDictate Architecture Team  

---

## 1. Core Terminology & Domain Glossary

### 1.1 Process & Daemon Architecture
- **Daemon (`opendictate-daemon`):** The persistent, single-instance background process managing audio recording streams, Voice Activity Detection, model inference pipelines, and IPC endpoints.
- **Client (`opendictate-client`):** The lightweight CLI utility for transmitting direct control commands (toggle, start, stop, cancel, model switch) to the daemon via the Unix domain socket.
- **IPC Transports:** The dual communication channels supported by OpenDictate:
  - **Unix Domain Socket (`/tmp/opendictate.socket`):** High-speed local stream socket for CLI actions and GUI triggers.
  - **D-Bus Session Bus (`org.kirulab.OpenDictate`):** Desktop-standard message bus for third-party client integrations and signals.

### 1.2 Session Lifecycle & Integration Concepts
- **Session:** A single discrete recording, transcription, and post-processing cycle identified by a unique session UUID (`session_id`).
- **Headless Capture:** A dictation session initiated programmatically by an external application where audio is captured and transcribed without triggering desktop paste operations.
- **Zero Side-Effects Contract:** The formal architectural guarantee that a headless session will not steal window focus, alter clipboard buffers, or emulate keystrokes.
- **Reservation (`ReserveCaptureSession`):** A pre-armed state where an external client claims the next user-initiated dictation. OpenDictate displays the reserving app's name and accent color in the UI and delivers the completed text exclusively to that client.
- **Interim Text:** Real-time, speculative partial transcripts streamed dynamically during continuous speech prior to boundary finalization.

### 1.3 Audio Pipeline & Inference
- **Dynamic Chunking:** The VAD-driven segmentation strategy that identifies natural conversational pauses (typically 0.6s) to slice audio buffers into discrete chunks for rapid batch inference.
- **Adaptive Noise Floor:** Continuous tracking of ambient acoustic energy to adjust VAD trigger thresholds dynamically across noisy and quiet environments.
- **Acoustic Echo Cancellation (AEC):** Real-time suppression of system audio output loopback into the recording stream.
- **Faster-Whisper Engine:** The default on-device inference engine utilizing CTranslate2 and quantized Whisper neural weights for fast, low-latency CPU/CUDA execution.
- **Gemini Live Engine:** The optional cloud-streaming STT backend connecting via bidirectional WebSockets for low-latency live streaming transcription.
- **Speculative Dual Execution:** The resilient fallback architecture where cloud streaming and local transcription race concurrently. If cloud streaming fails, times out, or encounters API rate limits, the local engine seamlessly produces the final result.

### 1.4 Desktop & User Experience
- **Bubble OSD:** The floating, translucent Cairo-rendered on-screen display showing live audio waveforms, recording status, and interim transcription previews.
- **MPRIS Hook:** The media controller module that monitors `org.mpris.MediaPlayer2.*` over D-Bus, pausing active playback when recording begins and resuming playback on completion.
- **Omarchy:** The reference Arch Linux desktop environment based on Hyprland and Quickshell, featuring a dedicated top bar widget for OpenDictate.
- **OpenDeck:** Physical macro controller integration allowing Stream Deck hardware buttons to toggle dictation and display status LEDs.
