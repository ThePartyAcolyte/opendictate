# Specification 04: UI Components, Desktop Integrations, and Shell Plugins

**Document Version:** 1.0.0  
**Domain:** Graphical User Interface, Desktop Shell Integrations, Hardware Controls  
**Maintainer:** OpenDictate Frontend Specialist (`agents.ui`)  
**Invariants:** GTK3 compatibility, Cairo hardware-accelerated drawing, full multilingual string parity, non-blocking UI thread.

---

## 1. UI Subsystem Components

### 1.1 Cairo Floating Bubble OSD (`ui/bubble.py`)
- **Rendering:** Low-level 2D vector drawing via Cairo onto an un-decorated, transparent GTK3 window.
- **Wayland / Hyprland Positioning:** Configured with `layer-shell` or top-level placement rules so as not to steal input focus or obstruct active workspaces.
- **Visual Feedback:**
  - Real-time pulsating waveform visualizer driven by incoming audio RMS levels.
  - State badges (IDLE, RECORDING, TRANSCRIBING, RESERVED).
  - Live interim transcript preview string.
  - Reservation app badge with caller-defined accent colors.

### 1.2 System Tray (`ui/tray.py`)
- Standard FreeDesktop StatusNotifierItem / AppIndicator.
- Quick menu: Toggle Recording, Settings, Switch Backend / Model, Exit.

### 1.3 Configuration Dialog (`opendictate_config_ui.py`)
- GTK3 multi-tab configuration center:
  - **Audio:** Microphone device selector, VAD silence thresholds, AEC toggle.
  - **Inference:** Faster-Whisper model size, device selection (CPU/CUDA), Gemini API keys, prompt customization.
  - **Interface:** Bubble OSD positioning, theme styling, language selector.
  - **Integrations:** MPRIS media suppression settings, per-app profiles.

### 1.4 Setup Wizard & TUI (`ui/wizard.py`, `ui/wizard_tui.py`, `launch_wizard.py`)
- First-time onboarding assistant with dual graphical and terminal interfaces.
- Validates microphone input levels, downloads initial Whisper model weights, and verifies dependencies.

---

## 2. Desktop Shell Integrations

### 2.1 Omarchy Shell Native Plugin (Quickshell / QML)
- Located at `plugins/omarchy/opendictate/`.
- Integrates directly into Omarchy's Wayland status bar via QML.
- Displays live recording status, volume level meters, and reservation badges.
- Native notifications sent via `omarchy-notification-send` with DND bypass support.

### 2.2 OpenDeck & Stream Deck Plugin
- Located at `plugins/opendeck/`.
- Maps physical keys to dictation toggles and model switches.
- Updates button image displays dynamically to reflect daemon states.

---

## 3. Media Suppression: MPRIS Hook (`core/mpris.py`)

- Communicates with all active media players exposing `org.mpris.MediaPlayer2.*` on D-Bus.
- **Capture Start:** Emits `Pause` to active players and caches prior playback state.
- **Capture Finish / Cancel:** Restores playback for players that were playing prior to capture onset.
- Excludes recording applications or designated voice-call software from automatic resumption.
