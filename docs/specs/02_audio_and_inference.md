# Specification 02: Audio Capture, VAD, and Inference Pipeline

**Document Version:** 1.0.0  
**Domain:** Audio Ingestion, Digital Signal Processing, Neural STT  
**Maintainer:** OpenDictate Core Audio Specialist (`agents.core`)  
**Invariants:** Zero audio buffer drops, adaptive ambient noise floor, local inference by default, seamless cloud fallback.

---

## 1. Audio Ingestion Pipeline

### 1.1 Capture Specifications
- **Sampling Rate:** 16,000 Hz (16 kHz).
- **Channels:** Single-channel mono.
- **Bit Depth / Format:** 16-bit signed PCM (`int16` converted to `float32` normalized in range `[-1.0, 1.0]`).
- **Backend Drivers:** `sounddevice` / `pyaudio` with automatic fallback to default ALSA/PulseAudio/PipeWire source.

### 1.2 Acoustic Echo Cancellation (AEC)
Implemented in `core/aec.py`. When enabled:
- OpenDictate monitors monitor/sink audio streams to prevent desktop speaker audio from triggering false positive speech detection.
- Adaptive filtering subtracts reference sink audio from microphone capture frames.

---

## 2. Voice Activity Detection (VAD) & Dynamic Chunking

Implemented in `core/vad.py`.

### 2.1 Adaptive Noise Floor
- OpenDictate maintains an exponential moving average (EMA) of ambient root-mean-square (RMS) energy.
- Trigger thresholds dynamically scale to adapt to varying background acoustic environments (quiet rooms vs. mechanical keyboard typing).

### 2.2 Dynamic Chunking Strategy
1. **Speech Onset:** Continuous audio frames exceeding the threshold activate the recording state.
2. **Boundary Detection:** When a silence duration exceeds the configured threshold (default: 0.6 seconds), a chunk boundary is declared.
3. **Retroactive Search & Energy Valleys:** Boundary detection analyzes energy valleys retroactively to prevent clipping trailing consonants or quiet syllables.

---

## 3. Inference Engines

### 3.1 Local Engine: Faster-Whisper (CTranslate2)
Implemented in `core/engine.py`.
- **Engine Type:** `faster-whisper` using quantized CTranslate2 execution.
- **Device Support:** Automatic selection of `cuda` (float16/int8_float16) with graceful fallback to `cpu` (int8/float32).
- **Models Supported:** `tiny`, `base`, `small`, `medium`, `large-v3`, `large-v3-turbo`.
- **Model Unloading:** When cloud engine is active, local weights can be unloaded to maintain a sub-100MB RAM footprint.

### 3.2 Cloud Engine: Gemini Live STT
Implemented in `core/gemini_live_engine.py`.
- **Protocol:** Bidirectional WebSocket streaming to Gemini Live STT API.
- **Streaming Hypotheses:** Emits live interim text hypotheses as the user speaks.
- **Smart Punctuation:** Real-time semantic punctuation and casing restoration.

### 3.3 Speculative Dual Execution & Adaptive Fallback
To ensure zero audio loss during cloud latency or transient network disconnects:
1. When cloud mode is enabled, audio chunks are streamed to Gemini Live while simultaneously buffered in local memory.
2. If the cloud connection encounters HTTP 429 (rate limit), 503 (service unavailable), or a network timeout:
   - The local Faster-Whisper worker immediately triggers on the buffered audio.
   - The user is notified via desktop toast of the seamless fallback.
   - Zero speech audio is dropped or lost.
