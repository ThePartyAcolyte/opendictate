#!/usr/bin/env python3
"""
OpenDictate Daemon Entry Point.

Modularized master service orchestrating Speech-to-Text inference (Faster-Whisper),
audio capture, Gemini LLM text post-processing, IPC Unix Socket server, GTK OSD bubble,
and System Tray integration.
"""

import os
os.environ["GDK_BACKEND"] = "x11"

import sys
import re
import json
import time
import socket
import shutil
import logging
import threading
import subprocess
import signal
import numpy as np
from typing import Dict, Any, Optional, Tuple
from logging.handlers import RotatingFileHandler

# Initialize logging
LOG_DIR = os.path.expanduser("~/.local/share/opendictate")
os.makedirs(LOG_DIR, exist_ok=True)
LOG_FILE = os.path.join(LOG_DIR, "daemon.log")
logging.basicConfig(
    handlers=[RotatingFileHandler(LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=1)],
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    force=True
)

import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk, GLib

import uuid
from i18n import get_translator
from core.config import ConfigManager, CONFIG_PATH, is_api_available
from core.audio import AudioRecorder
from core.engine import WhisperEngine
from core.gemini_live_engine import GeminiLiveEngine, classify_gemini_error
from core.vad import VADStreamSegmenter
from core.llm import LLMService
from core.mpris import MediaController
from core.aec import EchoCancelManager
from core.voice_commands import VoiceCommandManager
from core.audio_concurrency import is_microphone_in_use_by_other_apps
from core.ipc import IPCServer, SOCKET_PATH
from core.dbus_service import OpenDictateDBusService
from core.window_utils import (
    get_active_window_info, 
    restore_window_focus, 
    get_open_windows_list, 
    is_terminal_window,
    is_herder_window,
    get_herder_context,
    restore_herder_tab_focus
)
from ui.bubble import BubbleWindow
from ui.tray import TrayManager


class DictationDaemon:
    """Master orchestrator for OpenDictate services and UI state machine."""

    def __init__(self) -> None:
        self.config_manager = ConfigManager()
        self.config = self.config_manager.load_config()
        self.i18n = get_translator(self.config.get("ui_language", "en"))

        self.audio = AudioRecorder()
        self.engine = WhisperEngine()
        self.gemini_live_engine = GeminiLiveEngine()
        self.vad_segmenter = VADStreamSegmenter(config=self.config)
        self.llm = LLMService(self.config_manager)
        self.media = MediaController()
        self.aec = EchoCancelManager()
        self.saturation_detector = self.aec.saturation_detector
        self.saturation_detector.on_state_change = self._on_saturation_state_changed
        self.voice_commands = VoiceCommandManager(self.config, on_command_detected=self._on_voice_command_detected)
        self._idle_voice_proc: Optional[subprocess.Popen] = None
        self._idle_voice_running: bool = False
        self._idle_voice_lock = threading.Lock()
        self.voice_listener_paused_by_ui: bool = False

        self.state: str = "IDLE"
        self.next_action: Optional[str] = None
        self._force_enter_on_next_paste: bool = False
        self.last_original_text: str = ""
        self.current_text: str = ""
        self.confirmed_text: str = ""
        self.last_transcribed_time: float = 0.0
        self.transcribe_lock = threading.Lock()
        self.pending_cloud_audio_bytes: Optional[bytes] = None
        self.retry_timer_id: Optional[int] = None
        self.retry_countdown: int = 0
        self.retry_attempt: int = 0
        self.connection_error_type: str = ""
        self._reconnecting_live_stream: bool = False
        self._last_live_recovery_time: float = 0.0
        self._last_speech_active_time: float = 0.0
        self._live_watchdog_timer_id: Optional[int] = None
        self._live_session_start_time: float = 0.0
        self._live_session_audio_start_idx: int = 0
        self._live_committed_segments: List[str] = []
        self._live_silence_start_time: float = 0.0

        self.start_time: float = 0.0
        self.pause_start_time: float = 0.0
        self.total_paused_time: float = 0.0
        self.processing_start_time: float = 0.0
        self._last_state_export_time: float = 0.0
        self._cache_windows = []
        self._cache_windows_ts = 0.0
        self._cache_profiles = []
        self._cache_profiles_ts = 0.0
        self._cache_shell = None
        self._cache_shell_ts = 0.0
        self.timer_id: Optional[int] = None
        self.config_window = None
        self.wizard_window = None
        self.update_window = None

        # On Omarchy environments, hide the GTK floating bubble by default unless overridden
        is_omarchy = os.path.exists(os.path.expanduser("~/.config/omarchy")) or bool(shutil.which("omarchy-shell"))
        if is_omarchy:
            if "hide_bubble" not in self.config:
                self.config["hide_bubble"] = True
                self.config_manager.save_config(self.config)

        # UI Components
        self.bubble = BubbleWindow(
            config=self.config,
            i18n=self.i18n,
            on_toggle_record_pause=self.action_record,
            on_send=self.action_send,
            on_cancel=self.action_cancel,
            on_retry=self.action_retry_cloud,
            on_use_local=self.action_use_local
        )
        if self.config.get("hide_bubble", False):
            self.bubble.hide()

        self.tray = TrayManager(
            config=self.config,
            i18n=self.i18n,
            on_toggle_record_pause=self.on_tray_record_clicked,
            on_toggle_auto_send=self.on_auto_send_toggled,
            on_toggle_ai=self.on_ai_toggled,
            on_open_config=self.open_config_window,
            on_quit=self.quit_app,
            show_notification=self.show_notification
        )
        self.resolve_bubble_mode()

        # Start IPC socket server thread
        self.ipc_handlers = {
            "record": lambda: GLib.idle_add(self.action_record),
            "pause": lambda: GLib.idle_add(self.action_pause),
            "cancel": lambda: GLib.idle_add(self.action_cancel),
            "send": lambda: GLib.idle_add(self.action_send),
            "cycle-model": lambda: GLib.idle_add(self.action_cycle_model),
            "toggle-ai": lambda: GLib.idle_add(self.action_toggle_ai),
            "toggle-autosend": lambda: GLib.idle_add(self.action_toggle_autosend),
            "toggle-realtime": lambda: GLib.idle_add(self.action_toggle_realtime),
            "toggle-bubble": lambda: GLib.idle_add(self.action_toggle_bubble),
            "toggle-record-send": lambda: GLib.idle_add(self.action_record),
            "finish-normal": lambda: GLib.idle_add(self.action_finish_normal),
            "finish-ai": lambda: GLib.idle_add(self.action_finish_ai),
            "retry-cloud": lambda: GLib.idle_add(self.action_retry_cloud),
            "use-local": lambda: GLib.idle_add(self.action_use_local),
            "quit": lambda: GLib.idle_add(self.quit_app),
            "settings": lambda: GLib.idle_add(self.open_config_window),
            "wizard": lambda: GLib.idle_add(self.open_wizard_window),
            "check-updates": lambda: GLib.idle_add(self.action_check_updates),
            "update-dialog": lambda: GLib.idle_add(self.open_update_window),
            "reload-config": lambda: GLib.idle_add(self.on_config_saved),
            "set-config:": lambda p: GLib.idle_add(self._handle_set_config, p),
            "set-json:": lambda p: GLib.idle_add(self._handle_set_json, p),
            "save-profile:": lambda p: GLib.idle_add(self._handle_save_profile, p),
            "delete-profile:": lambda p: GLib.idle_add(self._handle_delete_profile, p),
            "pause-voice-listener": lambda: GLib.idle_add(self._pause_voice_listener_by_ui),
            "resume-voice-listener": lambda: GLib.idle_add(self._resume_voice_listener_by_ui),
            "send-message:": lambda p: GLib.idle_add(self._handle_send_message_ipc, p),
            "send-enter": lambda: GLib.idle_add(self.send_message, "", "enter"),
            "set-send-mode:": lambda p: GLib.idle_add(self._handle_set_send_mode, p),
        }
        self.ipc = IPCServer(self.ipc_handlers)
        threading.Thread(target=self.ipc.start, daemon=True).start()

        # D-Bus Session API (org.kirulab.OpenDictate)
        self.active_dbus_session_id = None
        self.dbus_session_options = {}
        self.reserved_dbus_session = None
        self.dbus_service = OpenDictateDBusService(
            on_start_capture=self._dbus_start_capture_session,
            on_stop_capture=self._dbus_stop_capture_session,
            on_cancel_capture=self._dbus_cancel_capture_session,
            on_reserve_capture=self._dbus_reserve_capture_session,
            on_release_reserved=self._dbus_release_reserved_session,
            on_get_status=self._dbus_get_status,
            on_send_message=self._dbus_send_message,
        )
        self.dbus_service.start()

        # Check first run onboarding
        if not self.config.get("initial_setup_completed", False):
            GLib.idle_add(self.open_wizard_window)
        else:
            self._start_idle_voice_command_listener()

        # Initial model load
        backend = self.config.get("stt_backend", "local_whisper")
        if backend == "gemini_live":
            logging.info("STT backend is Gemini Live. Skipping local Faster-Whisper model load to save RAM.")
            self.state = "IDLE"
            self.export_state()
        else:
            model_size = self.config.get("whisper_model_size", "medium")
            self.load_model_async(model_size)

        # Check for updates in background
        from core.updater import check_for_updates
        check_for_updates(self.config, self.config_manager, on_update_found=self.open_update_window)

    # -------------------------------------------------------------------------
    # Notification & Sound Helpers
    # -------------------------------------------------------------------------
    def show_notification(self, title: str, message: str, timeout: int = 1500) -> None:
        """Dispatch desktop notification using omarchy-notification-send or libnotify/notify-send.

        Args:
            title: Notification title string.
            message: Notification body text string.
            timeout: Display duration in milliseconds (default 1500).
        """
        if not self.config.get("show_notifications", True):
            return
        try:
            omarchy_notify = shutil.which("omarchy-notification-send")
            if not omarchy_notify and os.path.exists("/usr/share/omarchy/bin/omarchy-notification-send"):
                omarchy_notify = "/usr/share/omarchy/bin/omarchy-notification-send"

            if omarchy_notify:
                cmd = [
                    omarchy_notify,
                    "--app-name", "omarchy-action",
                    "-g", "🎙️",
                    "-t", str(timeout),
                    title,
                    message,
                ]
                subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return

            base_dir = os.path.dirname(os.path.abspath(__file__))
            icon_candidates = [
                os.path.join(base_dir, "img", "logo.png"),
                os.path.join(base_dir, "assets", "logo.png"),
                os.path.expanduser("~/.local/share/opendictate/img/logo.png"),
                "audio-input-microphone",
            ]
            icon_arg = None
            for cand in icon_candidates:
                if cand.startswith("/") and os.path.exists(cand):
                    icon_arg = cand
                    break
                elif not cand.startswith("/"):
                    icon_arg = cand

            cmd = [
                "notify-send",
                "-a", "OpenDictate",
                "-h", "string:x-canonical-private-synchronous:dictate",
                "-t", str(timeout),
            ]
            if icon_arg:
                cmd.extend(["-i", icon_arg])
            cmd.extend([title, message])
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            logging.error(f"Error dispatching system notification: {e}")

    def play_sound(self, sound_path: str) -> None:
        """Play feedback audio cue using PipeWire pw-play.

        Args:
            sound_path: Absolute file path to audio cue asset.
        """
        if os.path.exists(sound_path):
            subprocess.Popen(["pw-play", sound_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def export_state(self, force: bool = True) -> None:
        """Export state telemetry to /tmp/opendictate_state.json for GNOME extension / OpenDeck.

        Args:
            force: If True, bypasses throttling interval check (0.1s).
        """
        now = time.time()
        if not force and (now - self._last_state_export_time < 0.1):
            return
        self._last_state_export_time = now

        status_key_map = {
            "RECORDING": "recording",
            "PAUSED": "paused",
            "TRANSCRIBING": "transcribing",
            "CLEANING": "cleaning",
            "PROCESSING": "processing",
            "LOADING": "loading_model",
            "IDLE": "ready",
            "OFFLINE": "offline_no_models"
        }
        key = status_key_map.get(self.state, "processing")
        backend = self.config.get("stt_backend", "local_whisper")
        if key == "ready":
            if backend == "gemini_live" and self.config.get("api_key"):
                status_text = self.i18n.t("status_gemini_ready")
            else:
                status_text = self.i18n.t("ready", self.engine.model_size)
        elif key == "recording" and backend == "gemini_live":
            status_text = self.i18n.t("status_gemini_recording")
        elif self.state == "CONNECTION_ERROR":
            status_text = self.i18n.t("status_connection_error", seconds=self.retry_countdown)
        else:
            status_text = self.i18n.t(key)

        bar_pos = "right"
        if now - self._cache_shell_ts > 3.0:
            try:
                shell_p = os.path.expanduser("~/.config/omarchy/shell.json")
                if os.path.exists(shell_p):
                    with open(shell_p, "r") as f:
                        self._cache_shell = json.load(f)
                else:
                    self._cache_shell = None
            except Exception:
                self._cache_shell = None
            self._cache_shell_ts = now

        if self._cache_shell:
            try:
                b_layout = self._cache_shell.get("bar", {}).get("layout", {})
                for section in ["left", "center", "right"]:
                    if any(isinstance(it, dict) and it.get("id") == "com.kirulab.opendictate" for it in b_layout.get(section, [])):
                        bar_pos = section
                        break
            except Exception:
                pass

        if now - self._cache_profiles_ts > 3.0:
            self._cache_profiles = self.config_manager.get_all_app_profiles()
            self._cache_profiles_ts = now
        if now - self._cache_windows_ts > 3.0:
            self._cache_windows = get_open_windows_list()
            self._cache_windows_ts = now

        state_data = {
            "state": self.state,
            "status_text": status_text,
            "stt_backend": backend,
            "ui_language": self.config.get("ui_language", "en"),
            "time_str": getattr(self, "last_time_str", "00:00"),
            "model": self.engine.model_size,
            "level": getattr(self.audio, "audio_level", 0.0),
            "ai_enabled": self.config.get("ai_enabled", False),
            "autosend_enabled": self.config.get("auto_send", False),
            "send_mode": self._get_send_mode(),
            "autopause_enabled": self.config.get("auto_pause_media", True),
            "voice_commands_enabled": self.config.get("voice_commands_enabled", False),
            "mic_health": self.saturation_detector.current_state,
            "realtime_enabled": self.config.get("realtime_mode", True),
            "hide_bubble": self.config.get("hide_bubble", False),
            "restore_window_focus": self.config.get("restore_window_focus", False),
            "send_status": getattr(self, "send_status", "idle"),
            "retry_in_seconds": self.retry_countdown if self.state == "CONNECTION_ERROR" else 0,
            "retry_attempt": self.retry_attempt if self.state == "CONNECTION_ERROR" else 0,
            "connection_error_type": self.connection_error_type if self.state == "CONNECTION_ERROR" else "",
            "start_time": self.start_time,
            "pause_start_time": self.pause_start_time,
            "total_paused_time": self.total_paused_time,
            "bar_position": bar_pos,
            "reserved_session": getattr(self, "reserved_dbus_session", None),
            "app_profiles": self._cache_profiles,
            "open_windows": self._cache_windows,
            "voice_actions": [
                {"action": "START", "label": self.i18n.t("voice_cmd_start"), "icon": "▶", "phrases": [p.name for p in self.voice_commands.get_phrases_for_action("START")]},
                {"action": "SEND", "label": self.i18n.t("voice_cmd_send"), "icon": "📤", "phrases": [p.name for p in self.voice_commands.get_phrases_for_action("SEND")]},
                {"action": "PAUSE", "label": self.i18n.t("voice_cmd_pause"), "icon": "⏸️", "phrases": [p.name for p in self.voice_commands.get_phrases_for_action("PAUSE")]},
                {"action": "CANCEL", "label": self.i18n.t("voice_cmd_cancel"), "icon": "❌", "phrases": [p.name for p in self.voice_commands.get_phrases_for_action("CANCEL")]},
            ],
            "config": self.config
        }
        tmp_path = f"/tmp/opendictate_state_{os.getpid()}.json.tmp"
        try:
            with open(tmp_path, "w") as f:
                json.dump(state_data, f)
            os.replace(tmp_path, "/tmp/opendictate_state.json")
        except Exception as e:
            logging.debug(f"Error exporting state JSON: {e}")

    # -------------------------------------------------------------------------
    # D-Bus Session API Handlers (org.kirulab.OpenDictate)
    # -------------------------------------------------------------------------
    def _dbus_start_capture_session(self, options: dict) -> str:
        """Handle StartCaptureSession called by an external process over D-Bus with eviction support."""
        session_id = str(options.get("session_id") or uuid.uuid4())
        logging.info(f"D-Bus StartCaptureSession requested: session_id='{session_id}', options={options}")

        # Evict previous reservation if different UUID
        if self.reserved_dbus_session:
            old_res = self.reserved_dbus_session.get("session_id")
            if old_res and old_res != session_id:
                logging.info(f"Evicting previous reserved session '{old_res}' due to direct StartCaptureSession '{session_id}'")
                self.dbus_service.emit_session_cancelled(old_res)
                self.dbus_service.emit_session_reservation_released(old_res)
                self.reserved_dbus_session = None

        # Evict previous active session if different UUID
        if self.active_dbus_session_id and self.active_dbus_session_id != session_id:
            old_act = self.active_dbus_session_id
            logging.info(f"Evicting active session '{old_act}' in favor of '{session_id}'")
            self.dbus_service.emit_session_cancelled(old_act)

        self.active_dbus_session_id = session_id
        self.dbus_session_options = options

        if self.state in ["RECORDING", "PAUSED"]:
            logging.info("Already recording. Binding active recording to D-Bus session.")
        else:
            GLib.idle_add(self.start_recording)

        self.dbus_service.emit_session_started(session_id)
        return session_id

    def _dbus_stop_capture_session(self, session_id: str) -> None:
        """Handle StopCaptureSession called over D-Bus."""
        logging.info(f"D-Bus StopCaptureSession requested: session_id='{session_id}'")
        if self.state in ["RECORDING", "PAUSED"]:
            GLib.idle_add(self.action_send)

    def _dbus_cancel_capture_session(self, session_id: str) -> None:
        """Handle CancelCaptureSession called over D-Bus."""
        logging.info(f"D-Bus CancelCaptureSession requested: session_id='{session_id}'")
        if self.state in ["RECORDING", "PAUSED"]:
            GLib.idle_add(self.action_cancel)
        elif self.reserved_dbus_session and self.reserved_dbus_session.get("session_id") == session_id:
            self._dbus_release_reserved_session(session_id)

    def _dbus_reserve_capture_session(self, options: dict) -> str:
        """Arm OpenDictate for the next dictation with client UUID and explicit eviction of prior sessions."""
        session_id = str(options.get("session_id") or uuid.uuid4())
        app_name = str(options.get("app_name") or "App Externa")
        accent_color = str(options.get("accent_color") or "#FF5500")

        # 1. Absolute protection: Reject reservation if mic is actively capturing or processing
        if self.state in ["RECORDING", "PAUSED", "TRANSCRIBING", "CLEANING"]:
            logging.warning(
                f"Rejecting ReserveCaptureSession for '{app_name}' (session_id='{session_id}'): "
                f"Microphone is actively busy (state='{self.state}')"
            )
            return ""

        # 2. Evict previous idle reservation if a new UUID was submitted
        if self.reserved_dbus_session:
            old_sid = self.reserved_dbus_session.get("session_id")
            if old_sid and old_sid != session_id:
                logging.info(f"Evicting previous reserved session '{old_sid}' in favor of new reservation '{session_id}' ({app_name})")
                self.dbus_service.emit_session_cancelled(old_sid)
                self.dbus_service.emit_session_reservation_released(old_sid)

        logging.info(f"D-Bus ReserveCaptureSession armed: session_id='{session_id}', app='{app_name}', color='{accent_color}'")
        self.reserved_dbus_session = {
            "session_id": session_id,
            "app_name": app_name,
            "accent_color": accent_color,
            "options": options
        }
        self.export_state(force=True)
        self.dbus_service.emit_session_reserved(session_id, app_name, accent_color)
        return session_id

    def _dbus_release_reserved_session(self, session_id: str) -> None:
        """Release armed dictation reservation."""
        logging.info(f"D-Bus ReleaseReservedSession requested: session_id='{session_id}'")
        if self.reserved_dbus_session and (not session_id or self.reserved_dbus_session.get("session_id") == session_id):
            sid = self.reserved_dbus_session.get("session_id", session_id)
            self.reserved_dbus_session = None
            if self.active_dbus_session_id == sid:
                self.active_dbus_session_id = None
                self.dbus_session_options = {}
            self.export_state(force=True)
            self.dbus_service.emit_session_reservation_released(sid)

    def _dbus_get_status(self) -> dict:
        """Return daemon status dictionary for GetStatus D-Bus method."""
        is_busy = self.state in ["RECORDING", "PAUSED", "TRANSCRIBING", "CLEANING"]
        send_mode = self.config.get("send_mode")
        if send_mode not in ("paste", "enter", "auto"):
            send_mode = "auto" if self.config.get("auto_send", False) else "paste"
        return {
            "state": self.state,
            "is_busy": is_busy,
            "active_dbus_session": self.active_dbus_session_id,
            "reserved_session": self.reserved_dbus_session,
            "model": self.engine.model_size,
            "stt_backend": self.config.get("stt_backend", "local_whisper"),
            "ai_enabled": self.config.get("ai_enabled", False),
            "send_mode": send_mode,
        }

    def _dbus_send_message(self, text: str, mode: str) -> bool:
        """Handle SendMessage D-Bus method by injecting text/Enter into active window."""
        return self.send_message(text, mode)

    def _handle_save_profile(self, payload: str) -> None:
        """Handle saving an app profile over IPC."""
        try:
            data = json.loads(payload)
            app_class = data.get("app_class", "").strip()
            prompt = data.get("system_prompt", "")
            vision = bool(data.get("enable_vision", False))
            if app_class:
                self.config_manager.save_app_profile(app_class, prompt, vision)
                self.export_state(force=True)
                self.show_notification("OpenDictate", self.i18n.t("notif_profile_saved", app_class=app_class))
        except Exception as e:
            logging.error(f"Error handling save-profile IPC command: {e}")

    def _handle_delete_profile(self, app_class: str) -> None:
        """Handle deleting an app profile over IPC."""
        try:
            if app_class and app_class.strip():
                self.config_manager.delete_app_profile(app_class.strip())
                self.export_state(force=True)
                self.show_notification("OpenDictate", f"Perfil '{app_class.strip()}' eliminado")
        except Exception as e:
            logging.error(f"Error handling delete-profile IPC command: {e}")

    def _handle_set_config(self, payload: str) -> None:
        """Handle key:value single configuration update over IPC."""
        parts = payload.split(":", 1)
        if len(parts) == 2:
            key, val_str = parts[0].strip(), parts[1].strip()
            if val_str.lower() == "true":
                val = True
            elif val_str.lower() == "false":
                val = False
            else:
                try:
                    val = float(val_str) if "." in val_str else int(val_str)
                except ValueError:
                    val = val_str
            self.config[key] = val
            if key == "send_mode" and str(val) in ("paste", "enter", "auto"):
                self.config["auto_send"] = str(val) in ("auto", "enter")
            elif key == "auto_send":
                self.config["send_mode"] = "auto" if bool(val) else "paste"
            self.config_manager.save_config(self.config, explicit_api_key_update=(key == "api_key"))
            self.on_config_saved(self.config)
            self.export_state(force=True)

    def _handle_set_json(self, payload: str) -> None:
        """Handle bulk JSON configuration dictionary update over IPC."""
        try:
            updates = json.loads(payload)
            if isinstance(updates, dict):
                has_api_key = "api_key" in updates
                self.config.update(updates)
                if "send_mode" in updates and updates["send_mode"] in ("paste", "enter", "auto"):
                    self.config["auto_send"] = updates["send_mode"] in ("auto", "enter")
                elif "auto_send" in updates:
                    self.config["send_mode"] = "auto" if bool(updates["auto_send"]) else "paste"
                self.config_manager.save_config(self.config, explicit_api_key_update=has_api_key)
                self.on_config_saved(self.config)
                self.export_state(force=True)
        except Exception as e:
            logging.error(f"Error handling set-json IPC command: {e}")

    def _handle_set_send_mode(self, mode: str) -> None:
        """Handle set-send-mode IPC command."""
        self._apply_send_mode(mode)

    def _handle_send_message_ipc(self, payload: str) -> None:
        """Handle send-message IPC command with JSON payload {'text': str, 'mode': str}."""
        try:
            data = json.loads(payload)
            if isinstance(data, dict):
                text = str(data.get("text", ""))
                mode = str(data.get("mode", ""))
                self.send_message(text, mode)
        except Exception as e:
            logging.error(f"Error handling send-message IPC command: {e}")

    def quit_app(self) -> None:
        """Export OFFLINE state telemetry, clean up resources, and exit process cleanly."""
        logging.info("Shutting down OpenDictate daemon...")
        try:
            state_data = {
                "state": "OFFLINE",
                "status_text": "Offline",
                "ui_language": self.config.get("ui_language", "en")
            }
            tmp_path = f"/tmp/opendictate_state_{os.getpid()}.json.tmp"
            with open(tmp_path, "w") as f:
                json.dump(state_data, f)
            os.replace(tmp_path, "/tmp/opendictate_state.json")
        except Exception as e:
            logging.debug(f"Error exporting OFFLINE state: {e}")

        try:
            if hasattr(self, "engine") and self.engine:
                self.engine.unload_model()
            if hasattr(self, "ipc") and self.ipc:
                self.ipc.stop()
            if hasattr(self, "dbus_service") and self.dbus_service:
                self.dbus_service.stop()
            if hasattr(self, "audio") and self.audio:
                self.audio.stop_recording()
            self._stop_idle_voice_command_listener()
        except Exception as e:
            logging.debug(f"Error cleaning up daemon resources on quit: {e}")

        Gtk.main_quit()
        os._exit(0)

    # -------------------------------------------------------------------------
    # Model Loading
    # -------------------------------------------------------------------------
    def load_model_async(self, size: str) -> None:
        """Asynchronously load specified Whisper model size with multi-tier fallback.

        Args:
            size: Model size identifier string (e.g. 'tiny', 'base', 'small', 'medium').
        """
        backend = self.config.get("stt_backend", "local_whisper")
        if backend == "gemini_live":
            logging.info("Skipping load_model_async because STT backend is gemini_live.")
            self.reset_state()
            return

        self.state = "LOADING"
        self.update_status(self.i18n.t("loading_model_param", size=size))
        self.export_state()

        def _loader():
            success, loaded_size, status_code = self.engine.load_model(size, self.config)
            current_backend = self.config.get("stt_backend", "local_whisper")
            if current_backend == "gemini_live":
                logging.info("Backend changed to gemini_live during loading. Unloading model.")
                self.engine.unload_model()
                GLib.idle_add(self.reset_state)
                return

            if success and loaded_size:
                self.config["whisper_model_size"] = loaded_size
                self.config_manager.save_config(self.config)
                if status_code == "fallback_local":
                    GLib.idle_add(
                        self.show_notification,
                        "OpenDictate",
                        self.i18n.t("fallback_model_loaded", requested=size, loaded=loaded_size),
                        4000
                    )
                GLib.idle_add(self.reset_state)
            else:
                GLib.idle_add(self.handle_initialization_failure)

        threading.Thread(target=_loader, daemon=True).start()

    def handle_initialization_failure(self) -> None:
        """Handle total failure when no models are cached and no internet connection exists."""
        self.state = "OFFLINE"
        status_text = self.i18n.t("offline_no_models")
        self.update_status(status_text)
        self.export_state()
        self.show_notification(
            self.i18n.t("error_whisper"),
            self.i18n.t("error_no_models_offline"),
            5000
        )

    def resolve_bubble_mode(self) -> None:
        """Resolve whether the floating bubble should be in interactive or minimalist text mode."""
        mode = self.config.get("bubble_mode", "auto")
        if mode == "interactive":
            self.bubble.set_interactive_mode(True)
        elif mode == "text":
            self.bubble.set_interactive_mode(False)
        else:  # "auto"
            is_gnome_ext = False
            try:
                res = subprocess.run(
                    ["gnome-extensions", "show", "com.kirulab.opendictate@kirulab.com"],
                    capture_output=True, text=True, timeout=0.8
                )
                if res.returncode == 0 and ("State: ENABLED" in res.stdout or "State: 1" in res.stdout or "ENABLED" in res.stdout):
                    is_gnome_ext = True
            except Exception:
                pass
            self.bubble.set_interactive_mode(not is_gnome_ext)
        if self.config.get("hide_bubble", False):
            self.bubble.hide()

    # -------------------------------------------------------------------------
    # Voice Commands & Saturation Monitoring
    # -------------------------------------------------------------------------
    def _on_saturation_state_changed(self, new_state: str) -> None:
        """Callback when microphone saturation changes (HEALTHY vs CLIPPED)."""
        GLib.idle_add(self.tray.set_mic_health, new_state)
        self.export_state(force=True)

    def _on_voice_command_detected(self, action: str, confidence: float, duration_sec: float = 0.8) -> None:
        """Handle recognized voice commands and trim command utterance audio from the stream."""
        logging.info(f"Triggering action for voice command: {action} (confidence: {confidence:.2f}, duration: {duration_sec:.2f}s)")
        self.voice_commands.reset_buffer(cooldown=2.0)

        # Trim command utterance from audio buffer so it does not get transcribed by Whisper
        if action in ("SEND", "CANCEL", "PAUSE") and self.state in ("RECORDING", "PAUSED"):
            trim_bytes = int((duration_sec + 0.20) * 16000 * 2)
            if len(self.audio.audio_buffer) > trim_bytes:
                del self.audio.audio_buffer[-trim_bytes:]
                logging.info(f"Trimmed {trim_bytes} trailing PCM bytes ({duration_sec + 0.20:.2f}s) of '{action}' command from audio buffer.")

        if action == "START" and self.state == "IDLE":
            GLib.idle_add(self.action_record)
        elif action == "SEND" and self.state in ("RECORDING", "PAUSED"):
            GLib.idle_add(self.action_send)
        elif action == "PAUSE" and self.state in ("RECORDING", "PAUSED"):
            GLib.idle_add(self.action_pause)
        elif action == "CANCEL" and self.state in ("RECORDING", "PAUSED"):
            GLib.idle_add(self.action_cancel)

    def _pause_voice_listener_by_ui(self) -> None:
        """Explicitly pause idle listening when a modal configuration or sample recording UI is open."""
        self.voice_listener_paused_by_ui = True
        self._stop_idle_voice_command_listener()

    def _resume_voice_listener_by_ui(self) -> None:
        """Resume idle listening when modal UI closes."""
        self.voice_listener_paused_by_ui = False
        if self.config.get("voice_commands_enabled", False) and self.state == "IDLE":
            self._start_idle_voice_command_listener()

    def _start_idle_voice_command_listener(self) -> None:
        """Start background microphone listener for START wake word when in IDLE."""
        if not self.config.get("voice_commands_enabled", False) or self.state != "IDLE" or self.voice_listener_paused_by_ui:
            return

        with self._idle_voice_lock:
            self._stop_idle_voice_command_listener_locked()
            self.voice_commands.reset_buffer(cooldown=1.2)
            self._idle_voice_running = True
            threading.Thread(target=self._idle_voice_worker, daemon=True).start()

    def _stop_idle_voice_command_listener(self) -> None:
        """Stop idle background microphone listener safely."""
        with self._idle_voice_lock:
            self._stop_idle_voice_command_listener_locked()

    def _stop_idle_voice_command_listener_locked(self) -> None:
        """Internal lock-guarded process termination."""
        self._idle_voice_running = False
        if self._idle_voice_proc:
            proc = self._idle_voice_proc
            self._idle_voice_proc = None
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                proc.wait(timeout=0.3)
            except Exception:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    pass

    def _idle_voice_worker(self) -> None:
        """Worker loop reading low-overhead PCM chunks for wake word during IDLE with auto mic-release."""
        dev = self.aec.get_preferred_capture_device()
        cmd = ["arecord", "-t", "raw", "-f", "S16_LE", "-c", "1", "-r", "16000"]
        if dev and dev != "default":
            cmd.extend(["-D", dev])

        last_concurrency_check = 0.0
        active_proc = None

        try:
            with self._idle_voice_lock:
                if not self._idle_voice_running or self.state != "IDLE" or self.voice_listener_paused_by_ui:
                    return
                self._idle_voice_proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True
                )
                active_proc = self._idle_voice_proc

            while self._idle_voice_running and self.state == "IDLE" and not self.voice_listener_paused_by_ui and active_proc and active_proc.stdout:
                # Periodic mic concurrency check every 2.0s
                now = time.time()
                if now - last_concurrency_check > 2.0:
                    last_concurrency_check = now
                    is_in_use, ext_app = is_microphone_in_use_by_other_apps(os.getpid())
                    if is_in_use:
                        logging.info(f"Microphone requested by external app '{ext_app}'. Suspending idle listener.")
                        with self._idle_voice_lock:
                            if self._idle_voice_proc == active_proc:
                                self._stop_idle_voice_command_listener_locked()
                        # Sleep loop until external app finishes
                        while self._idle_voice_running and self.state == "IDLE" and not self.voice_listener_paused_by_ui:
                            time.sleep(1.5)
                            still_in_use, _ = is_microphone_in_use_by_other_apps(os.getpid())
                            if not still_in_use:
                                logging.info("External application released microphone. Resuming idle listener.")
                                break
                        if self._idle_voice_running and self.state == "IDLE" and not self.voice_listener_paused_by_ui:
                            self._start_idle_voice_command_listener()
                        return

                chunk = active_proc.stdout.read(1024)
                if not chunk:
                    break
                self.saturation_detector.process_pcm_chunk(chunk)
                self.voice_commands.process_pcm_stream(
                    chunk,
                    current_daemon_state="IDLE",
                    is_saturated=self.saturation_detector.is_clipped
                )
        except Exception as e:
            logging.debug(f"Idle voice worker ended: {e}")
        finally:
            with self._idle_voice_lock:
                if self._idle_voice_proc == active_proc:
                    self._stop_idle_voice_command_listener_locked()

    def _combine_live_segments(self, current_text: str = "") -> str:
        """Combine finalized rollover segments with current active Live session text."""
        parts = [s for s in self._live_committed_segments if s]
        if current_text and current_text.strip():
            parts.append(current_text.strip())
        return " ".join(parts).strip()

    def _on_live_interim_text(self, interim: str) -> None:
        """Render speculative live partial transcription in OSD bubble and broadcast via D-Bus."""
        if self.state in ["RECORDING", "TRANSCRIBING"]:
            display = f"{self.confirmed_text} {interim}".strip() if self.confirmed_text else interim
            if not bool(self.dbus_session_options.get("hide_bubble", False)):
                self.bubble.set_live_text(display)
            if self.active_dbus_session_id:
                self.dbus_service.emit_interim_text(self.active_dbus_session_id, display)

    def _on_live_final_text(self, final_text: str) -> None:
        """Update confirmed transcript from Gemini Live STT and broadcast via D-Bus."""
        if self.state in ["RECORDING", "TRANSCRIBING"]:
            self.confirmed_text = self._combine_live_segments(final_text)
            if not bool(self.dbus_session_options.get("hide_bubble", False)):
                self.bubble.set_live_text(self.confirmed_text)
            if self.active_dbus_session_id:
                self.dbus_service.emit_interim_text(self.active_dbus_session_id, self.confirmed_text)

    def _on_live_stt_error(self, err: Exception) -> None:
        """Handle Live STT connection error."""
        logging.error(f"Gemini Live STT error: {err}")

    # -------------------------------------------------------------------------
    # Recording Lifecycle
    # -------------------------------------------------------------------------
    def start_recording(self) -> None:
        """Initiate audio capture lifecycle and spawn processing threads."""
        use_gemini_live = (self.config.get("stt_backend", "local_whisper") == "gemini_live" and is_api_available(self.config))
        if not use_gemini_live and not self.engine.model:
            self.show_notification("OpenDictate", self.i18n.t("error_no_models_offline"))
            return

        self._stop_idle_voice_command_listener()
        self.voice_commands.reset_buffer(cooldown=1.5)
        self.current_app_class, self.current_window_title, self.current_window_address = get_active_window_info()
        
        # Capture Herder context if running in a Herder window
        self.current_herder_tab_id = None
        self.current_herder_workspace_id = None
        if is_herder_window(self.current_window_address):
            tab_id, ws_id = get_herder_context()
            if tab_id and ws_id:
                self.current_herder_tab_id = tab_id
                self.current_herder_workspace_id = ws_id
                logging.info(f"Captured Herder context at recording start: workspace='{ws_id}', tab='{tab_id}'")

        self.play_sound("/usr/share/sounds/freedesktop/stereo/audio-volume-change.oga")
        self.media.pause_media(self.config)

        # Bind armed reserved D-Bus session if present
        if self.reserved_dbus_session and not self.active_dbus_session_id:
            self.active_dbus_session_id = self.reserved_dbus_session["session_id"]
            self.dbus_session_options = self.reserved_dbus_session.get("options", {})
            logging.info(f"Binding active recording to armed reserved D-Bus session='{self.active_dbus_session_id}'")
            self.dbus_service.emit_session_started(self.active_dbus_session_id)

        self.state = "RECORDING"
        self.start_time = time.time()
        self.total_paused_time = 0
        self.pause_start_time = 0
        self.confirmed_text = ""
        self.last_transcribed_time = 0.0
        self.vad_segmenter.reset()
        self.vad_segmenter.update_config(self.config)

        self.resolve_bubble_mode()
        hide_bubble = self.config.get("hide_bubble", False) or bool(self.dbus_session_options.get("hide_bubble", False))
        if not hide_bubble:
            self.bubble.show_recording_state(start_time=self.start_time, total_paused_time=self.total_paused_time)

        self.tray.set_daemon_state("RECORDING")

        if self.timer_id:
            GLib.source_remove(self.timer_id)
        self.timer_id = GLib.timeout_add(100, self.update_timer)

        self.audio.start_recording(device=self.aec.get_preferred_capture_device())
        threading.Thread(target=self._audio_stream_loop, daemon=True).start()

        if use_gemini_live:
            api_key = self.config.get("api_key", "").strip()
            self._reconnecting_live_stream = False
            self._last_speech_active_time = time.monotonic()
            self._live_session_start_time = time.monotonic()
            self._live_session_audio_start_idx = 0
            self._live_committed_segments = []
            self._live_silence_start_time = 0.0
            self.gemini_live_engine.start_session(
                api_key=api_key,
                config=self.config,
                on_interim_text=lambda interim: GLib.idle_add(self._on_live_interim_text, interim),
                on_final_text=lambda final_text: GLib.idle_add(self._on_live_final_text, final_text),
                on_error=lambda err: GLib.idle_add(self._on_live_stt_error, err),
                on_stream_stalled=lambda reason: GLib.idle_add(self._recover_stalled_live_stream, reason)
            )
            if self._live_watchdog_timer_id:
                GLib.source_remove(self._live_watchdog_timer_id)
            self._live_watchdog_timer_id = GLib.timeout_add_seconds(1, self._check_live_stream_health)
        elif self.config.get("realtime_mode", True):
            self.streaming_thread = threading.Thread(target=self._streaming_transcriber_loop, daemon=True)
            self.streaming_thread.start()

    def _check_live_stream_health(self) -> bool:
        """Check proactive VAD rollover (120s + 1.0s silence, 180s cap) and 10s speech-stall watchdog."""
        if self.state not in ["RECORDING", "PAUSED"]:
            self._live_watchdog_timer_id = None
            return False

        if (
            self.state == "RECORDING"
            and self.config.get("stt_backend", "local_whisper") == "gemini_live"
            and not self._reconnecting_live_stream
            and self.gemini_live_engine.is_active()
        ):
            now = time.monotonic()
            session_age = now - self._live_session_start_time
            silence_dur = (now - self._live_silence_start_time) if self._live_silence_start_time > 0.0 else 0.0

            if (session_age >= 120.0 and silence_dur >= 1.0) or session_age >= 180.0:
                logging.info(f"Proactive Gemini Live rollover triggered (age={session_age:.1f}s, silence={silence_dur:.1f}s).")
                self._rollover_live_session()
                return True

            speech_recent = (now - self._last_speech_active_time) <= 3.0
            last_text_ts = self.gemini_live_engine.last_text_received_time or now
            stall_sec = now - last_text_ts
            if speech_recent and stall_sec >= 10.0:
                logging.warning(f"Live stream speech-stall detected ({stall_sec:.1f}s with speech and no text). Recovering...")
                self._recover_stalled_live_stream("speech_stall_timeout")

        return True

    def _rollover_live_session(self) -> None:
        """Cleanly finalize current Live session on a natural pause and open a fresh session."""
        if self.state != "RECORDING" or self._reconnecting_live_stream:
            return

        self._reconnecting_live_stream = True
        self._last_live_recovery_time = time.monotonic()

        def _worker() -> None:
            try:
                seg_text = self.gemini_live_engine.stop_session(timeout=3.5)
                if seg_text:
                    self._live_committed_segments.append(seg_text)
                    self.confirmed_text = self._combine_live_segments()

                if self.state != "RECORDING":
                    return

                snapshot_len = len(self.audio.audio_buffer)
                if snapshot_len % 2 != 0:
                    snapshot_len -= 1
                self._live_session_audio_start_idx = snapshot_len
                self._live_session_start_time = time.monotonic()
                self._live_silence_start_time = 0.0

                api_key = self.config.get("api_key", "").strip()
                self.gemini_live_engine.start_session(
                    api_key=api_key,
                    config=self.config,
                    on_interim_text=lambda interim: GLib.idle_add(self._on_live_interim_text, interim),
                    on_final_text=lambda final_text: GLib.idle_add(self._on_live_final_text, final_text),
                    on_error=lambda err: GLib.idle_add(self._on_live_stt_error, err),
                    on_stream_stalled=lambda r: GLib.idle_add(self._recover_stalled_live_stream, r)
                )

                tail_len = len(self.audio.audio_buffer)
                if tail_len > snapshot_len and self.gemini_live_engine.is_active():
                    tail_bytes = bytes(self.audio.audio_buffer[snapshot_len:tail_len])
                    if tail_bytes:
                        self.gemini_live_engine.send_audio_chunk(tail_bytes)
            except Exception as e:
                logging.error(f"Error during proactive Live rollover: {e}", exc_info=True)
            finally:
                self._reconnecting_live_stream = False

        threading.Thread(target=_worker, daemon=True).start()

    def _recover_stalled_live_stream(self, reason: str) -> None:
        """Reconnect Gemini Live in a fresh session and replay current unfinalized segment at normal pace."""
        if self.state != "RECORDING" or self._reconnecting_live_stream:
            return
        if time.monotonic() - self._last_live_recovery_time < 15.0:
            return

        self._reconnecting_live_stream = True
        self._last_live_recovery_time = time.monotonic()
        logging.warning(f"Recovering stalled Gemini Live stream (reason={reason})...")
        self.show_notification("OpenDictate", self.i18n.t("toast_live_reconnecting"), timeout=3000)

        def _worker() -> None:
            try:
                self.gemini_live_engine.stop_session(timeout=0.5)
                if self.state != "RECORDING":
                    return

                start_idx = self._live_session_audio_start_idx
                snapshot_len = len(self.audio.audio_buffer)
                if snapshot_len % 2 != 0:
                    snapshot_len -= 1
                snapshot = bytes(self.audio.audio_buffer[start_idx:snapshot_len])
                api_key = self.config.get("api_key", "").strip()
                self._live_session_start_time = time.monotonic()
                self._live_silence_start_time = 0.0

                self.gemini_live_engine.start_session(
                    api_key=api_key,
                    config=self.config,
                    on_interim_text=lambda interim: GLib.idle_add(self._on_live_interim_text, interim),
                    on_final_text=lambda final_text: GLib.idle_add(self._on_live_final_text, final_text),
                    on_error=lambda err: GLib.idle_add(self._on_live_stt_error, err),
                    on_stream_stalled=lambda r: GLib.idle_add(self._recover_stalled_live_stream, r),
                    initial_pcm_bytes=snapshot
                )

                tail_len = len(self.audio.audio_buffer)
                if tail_len > snapshot_len and self.gemini_live_engine.is_active():
                    tail_bytes = bytes(self.audio.audio_buffer[snapshot_len:tail_len])
                    if tail_bytes:
                        self.gemini_live_engine.send_audio_chunk(tail_bytes)
            except Exception as e:
                logging.error(f"Error recovering Gemini Live stream: {e}", exc_info=True)
            finally:
                self._reconnecting_live_stream = False

        threading.Thread(target=_worker, daemon=True).start()

    def _audio_stream_loop(self) -> None:
        """Lightweight non-blocking audio streaming worker thread reading PCM buffers from arecord stdout."""
        while self.state in ["RECORDING", "PAUSED"]:
            last_buf_len = len(self.audio.audio_buffer)
            success = self.audio.process_stream_chunk(
                chunk_size=1024,
                is_paused=(self.state == "PAUSED"),
                on_level_update=lambda lvl: (self.export_state(force=False), GLib.idle_add(self.bubble.update_audio_level, lvl))
            )
            if not success:
                break

            new_buf_len = len(self.audio.audio_buffer)
            if new_buf_len > last_buf_len:
                new_chunk = bytes(self.audio.audio_buffer[last_buf_len:new_buf_len])
                self.saturation_detector.process_pcm_chunk(new_chunk)
                if self.audio.audio_level >= float(self.config.get("chunk_vad_energy_threshold", 0.030)):
                    self._last_speech_active_time = time.monotonic()
                    self._live_silence_start_time = 0.0
                elif self._live_silence_start_time == 0.0:
                    self._live_silence_start_time = time.monotonic()
                if not self._reconnecting_live_stream and self.gemini_live_engine.is_active():
                    self.gemini_live_engine.send_audio_chunk(new_chunk)

    def _transcribe_and_accumulate_chunk(self, chunk_start: float, chunk_end: float, bytes_per_sec: int = 32000) -> None:
        """Helper to slice and transcribe a speech chunk with Faster-Whisper."""
        start_idx = int(chunk_start * bytes_per_sec)
        end_idx = int(chunk_end * bytes_per_sec)
        chunk_bytes = bytes(self.audio.audio_buffer[start_idx:end_idx])
        if len(chunk_bytes) % 2 != 0:
            chunk_bytes = chunk_bytes[:-1]

        if len(chunk_bytes) >= 9600:  # Minimum 0.3s audio slice
            try:
                audio_int16 = np.frombuffer(chunk_bytes, dtype=np.int16)
                audio_float32 = audio_int16.astype(np.float32) / 32768.0

                with self.transcribe_lock:
                    prompt = self.confirmed_text[-200:] if self.confirmed_text else None
                    t_start = time.perf_counter()
                    segments, _ = self.engine.transcribe_chunk(audio_float32, self.config, initial_prompt=prompt)
                    t_transcribe = time.perf_counter() - t_start

                    chunk_text = "".join(seg.text for seg in segments).strip()

                    if chunk_text and self.state in ["RECORDING", "TRANSCRIBING"]:
                        if self.confirmed_text and not self.confirmed_text.endswith(" ") and not chunk_text.startswith(" "):
                            self.confirmed_text += " "
                        self.confirmed_text += chunk_text
                        if not bool(self.dbus_session_options.get("hide_bubble", False)):
                            GLib.idle_add(self.bubble.set_live_text, self.confirmed_text)
                        if self.active_dbus_session_id:
                            GLib.idle_add(self.dbus_service.emit_interim_text, self.active_dbus_session_id, self.confirmed_text)

                    logging.info(
                        f"VAD chunk transcribed in {t_transcribe:.2f}s | "
                        f"Audio: [{chunk_start:.2f}s -> {chunk_end:.2f}s] ({chunk_end - chunk_start:.2f}s) | "
                        f"Text: '{chunk_text}'"
                    )
            except Exception as e:
                logging.error(f"Streaming transcription error: {e}", exc_info=True)

    def _streaming_transcriber_loop(self) -> None:
        """Adaptive VAD-based streaming transcription with non-blocking keyword holding queue."""
        bytes_per_sec = 16000 * 2
        last_vad_byte_offset = 0
        
        # Structure of pending_chunk: (chunk_start_sec, chunk_cut_sec, cut_audio_time_sec)
        pending_chunk: Optional[Tuple[float, float, float]] = None

        while self.state in ["RECORDING", "PAUSED"]:
            if self.state == "PAUSED":
                time.sleep(0.1)
                continue

            current_buffer_len = len(self.audio.audio_buffer)

            # Ingest newly captured PCM bytes into VAD segmenter
            if current_buffer_len > last_vad_byte_offset:
                new_pcm = bytes(self.audio.audio_buffer[last_vad_byte_offset:current_buffer_len])
                self.vad_segmenter.process_pcm_chunk(new_pcm)
                last_vad_byte_offset = current_buffer_len

            current_time = current_buffer_len / bytes_per_sec
            voice_enabled = self.config.get("voice_commands_enabled", False)
            silence_pause_timeout = float(self.config.get("voice_command_silence_pause", 1.5))

            # -----------------------------------------------------------------
            # 1. Evaluate Holding Queue if a chunk is pending
            # -----------------------------------------------------------------
            if pending_chunk is not None:
                chunk_start, chunk_end, cut_time = pending_chunk
                silence_elapsed = current_time - cut_time
                speech_resumed = (self.vad_segmenter.last_speech_time > chunk_end)

                if speech_resumed or (not voice_enabled):
                    # User resumed speaking before silence timeout (normal speech cadence) -> dispatch chunk
                    self._transcribe_and_accumulate_chunk(chunk_start, chunk_end, bytes_per_sec)
                    self.last_transcribed_time = chunk_end
                    pending_chunk = None

                elif silence_elapsed >= silence_pause_timeout:
                    # Silence exceeded configured timeout -> evaluate keyword on chunk's trailing speech
                    speech_start = max(chunk_start, chunk_end - 1.5)
                    start_b = int(speech_start * bytes_per_sec)
                    end_b = int(chunk_end * bytes_per_sec)
                    tail_bytes = bytes(self.audio.audio_buffer[start_b:end_b])

                    cmd_res = None
                    if len(tail_bytes) >= 6400:
                        tail_float32 = np.frombuffer(tail_bytes, dtype=np.int16).astype(np.float32) / 32768.0
                        cmd_res = self.voice_commands.evaluate_audio_segment(tail_float32, current_daemon_state=self.state)

                    if cmd_res:
                        action, conf, duration = cmd_res
                        logging.info(
                            f"Holding-stage voice command triggered: {action} "
                            f"(confidence: {conf:.2f}, silence: {silence_elapsed:.2f}s, cmd_duration: {duration:.2f}s)"
                        )
                        vad_pad = float(self.config.get("vad_speech_pad_ms", 400)) / 1000.0
                        clean_end = max(chunk_start, chunk_end - vad_pad - duration - 0.10)

                        # Completely trim trailing audio (command + pause + dtw latency) from master buffer
                        trim_byte_offset = int(clean_end * bytes_per_sec)
                        if len(self.audio.audio_buffer) > trim_byte_offset:
                            del self.audio.audio_buffer[trim_byte_offset:]

                        # Transcribe clean speech portion before the command if non-empty
                        if clean_end - chunk_start > 0.3:
                            self._transcribe_and_accumulate_chunk(chunk_start, clean_end, bytes_per_sec)

                        self.last_transcribed_time = clean_end
                        pending_chunk = None

                        if action == "SEND":
                            GLib.idle_add(self.action_send)
                            break
                        elif action == "PAUSE":
                            GLib.idle_add(self.action_pause)
                        elif action == "CANCEL":
                            GLib.idle_add(self.action_cancel)
                            break
                    else:
                        # No command detected on pause -> dispatch chunk to Whisper
                        self._transcribe_and_accumulate_chunk(chunk_start, chunk_end, bytes_per_sec)
                        self.last_transcribed_time = chunk_end
                        pending_chunk = None

            # -----------------------------------------------------------------
            # 2. Check for new VAD cut point
            # -----------------------------------------------------------------
            if pending_chunk is None:
                cut_point = self.vad_segmenter.find_cut_point(current_time, self.last_transcribed_time)
                if cut_point is not None and cut_point > self.last_transcribed_time:
                    chunk_start = self.last_transcribed_time
                    chunk_end = cut_point
                    self.vad_segmenter.advance_cut(chunk_end)

                    if voice_enabled:
                        # Hold the chunk in non-blocking queue to await silence timeout or resumed speech
                        pending_chunk = (chunk_start, chunk_end, current_time)
                    else:
                        # Voice commands disabled: direct dispatch
                        self._transcribe_and_accumulate_chunk(chunk_start, chunk_end, bytes_per_sec)
                        self.last_transcribed_time = chunk_end

            time.sleep(0.1)

    def stop_recording(self) -> None:
        """Stop audio capture, resume external media playback, and trigger final STT decoding."""
        self.state = "TRANSCRIBING"
        self.processing_start_time = time.time()
        self.update_status(self.i18n.t("transcribing"))

        trailing_pcm = self.audio.stop_recording()
        if trailing_pcm and self.gemini_live_engine.is_active():
            self.gemini_live_engine.send_audio_chunk(trailing_pcm)

        self.media.resume_media()
        self.play_sound("/usr/share/sounds/freedesktop/stereo/device-removed.oga")

        if not self.config.get("hide_bubble", False):
            self.bubble.show_processing_state(self.i18n.t("transcribing"))
        self.tray.set_daemon_state("TRANSCRIBING")

        threading.Thread(target=self._final_transcribe_loop, daemon=True).start()

    def _transcribe_audio_cloud_sync(self, audio_bytes: bytes) -> str:
        """Transcribe raw PCM 16kHz audio bytes via Gemini Live WebSocket at normal pace."""
        api_key = self.config.get("api_key", "").strip()
        if not api_key or not audio_bytes:
            return ""

        return GeminiLiveEngine.transcribe_audio_sync(
            api_key=api_key,
            config=self.config,
            pcm_bytes=audio_bytes,
            on_interim_text=lambda interim: GLib.idle_add(self._on_live_interim_text, interim),
            on_final_text=lambda final_text: GLib.idle_add(self._on_live_final_text, final_text)
        )

    def _final_transcribe_loop(self) -> None:
        """Execute final transcription pass with Speculative Dual Execution & Error Diagnostics."""
        if hasattr(self, 'streaming_thread') and self.streaming_thread and self.streaming_thread.is_alive():
            logging.info("Waiting for streaming loop to finish current chunk...")
            self.streaming_thread.join()

        try:
            bytes_per_sec = 16000 * 2
            current_audio_time = len(self.audio.audio_buffer) / bytes_per_sec

            with self.transcribe_lock:
                if self.config.get("stt_backend", "local_whisper") == "gemini_live":
                    live_text = ""
                    if self.gemini_live_engine.is_active():
                        live_text = self.gemini_live_engine.stop_session(timeout=3.0)

                    if not self.gemini_live_engine.last_error and (live_text or self._live_committed_segments):
                        self.confirmed_text = self._combine_live_segments(live_text)
                    else:
                        start_idx = self._live_session_audio_start_idx
                        chunk_bytes = bytes(self.audio.audio_buffer[start_idx:])
                        if len(chunk_bytes) % 2 != 0:
                            chunk_bytes = chunk_bytes[:-1]

                        if len(chunk_bytes) >= 9600:
                            err_type = classify_gemini_error(self.gemini_live_engine.last_error)
                            logging.warning(f"Gemini Live session failed/empty (error_type={err_type}). Attempting Live replay retry...")

                            cloud_text = ""
                            cloud_err = self.gemini_live_engine.last_error
                            if err_type != "INVALID_API_KEY":
                                try:
                                    cloud_text = self._transcribe_audio_cloud_sync(chunk_bytes)
                                except Exception as e:
                                    cloud_err = e
                                    logging.warning(f"Initial Live replay retry failed: {e}")

                            if self.state == "IDLE":
                                logging.info("Transcription canceled during Live replay retry; aborting error transition.")
                                return

                            if cloud_text:
                                self.confirmed_text = self._combine_live_segments(cloud_text)
                                self.show_notification("OpenDictate", self.i18n.t("toast_gemini_recovered_cloud"), timeout=2500)
                            else:
                                final_err_type = classify_gemini_error(cloud_err)
                                self.pending_cloud_audio_bytes = chunk_bytes
                                self.retry_attempt = 0
                                GLib.idle_add(self._enter_connection_error_state, final_err_type)
                                return
                        elif self._live_committed_segments:
                            self.confirmed_text = self._combine_live_segments()

                elif not self.config.get("realtime_mode", True):
                    logging.info("Executing full audio batch transcription...")
                    chunk_bytes = bytes(self.audio.audio_buffer)
                    if len(chunk_bytes) % 2 != 0:
                        chunk_bytes = chunk_bytes[:-1]

                    if chunk_bytes:
                        if self.engine.model is None:
                            logging.info("On-demand load of Faster-Whisper for full audio batch...")
                            self.engine.load_model(self.config.get("whisper_model_size", "medium"), self.config)

                        audio_int16 = np.frombuffer(chunk_bytes, dtype=np.int16)
                        audio_float32 = audio_int16.astype(np.float32) / 32768.0

                        segments, _ = self.engine.transcribe_chunk(audio_float32, self.config)
                        full_text = "".join(seg.text for seg in segments).strip()
                        self.confirmed_text = full_text
                else:
                    remaining_duration = current_audio_time - self.last_transcribed_time
                    if remaining_duration > 0.35:
                        start_idx = int(self.last_transcribed_time * bytes_per_sec)
                        chunk_bytes = bytes(self.audio.audio_buffer[start_idx:])
                        if len(chunk_bytes) % 2 != 0:
                            chunk_bytes = chunk_bytes[:-1]

                        if chunk_bytes:
                            if self.engine.model is None:
                                logging.info("On-demand load of Faster-Whisper for remaining tail...")
                                self.engine.load_model(self.config.get("whisper_model_size", "medium"), self.config)

                            audio_int16 = np.frombuffer(chunk_bytes, dtype=np.int16)
                            audio_float32 = audio_int16.astype(np.float32) / 32768.0

                            prompt = self.confirmed_text[-200:] if self.confirmed_text else None
                            t_start = time.perf_counter()
                            segments, _ = self.engine.transcribe_chunk(audio_float32, self.config, initial_prompt=prompt)
                            t_transcribe = time.perf_counter() - t_start

                            chunk_text = "".join(seg.text for seg in segments).strip()
                            if chunk_text:
                                if self.confirmed_text and not self.confirmed_text.endswith(" ") and not chunk_text.startswith(" "):
                                    self.confirmed_text += " "
                                self.confirmed_text += chunk_text

                            logging.info(
                                f"Final audio tail transcribed in {t_transcribe:.2f}s | "
                                f"Audio: [{self.last_transcribed_time:.2f}s -> {current_audio_time:.2f}s] ({remaining_duration:.2f}s) | "
                                f"Text: '{chunk_text}'"
                            )
                            self.last_transcribed_time = current_audio_time

            final_text = self.confirmed_text.strip()
            logging.info(f"Final transcript text: '{final_text}'")
            GLib.idle_add(self._process_transcribed_text, final_text)

        except Exception as e:
            logging.error(f"Error during final transcription: {e}", exc_info=True)
            GLib.idle_add(self.reset_state)

    def _stop_retry_timer(self) -> None:
        """Cancel active connection retry countdown timer if running."""
        if getattr(self, "retry_timer_id", None):
            try:
                GLib.source_remove(self.retry_timer_id)
            except Exception:
                pass
            self.retry_timer_id = None

    def _enter_connection_error_state(self, err_type: str) -> bool:
        """Enter CONNECTION_ERROR state with exponential backoff auto-retry and manual controls."""
        self._stop_retry_timer()
        if not self.pending_cloud_audio_bytes:
            self.reset_state()
            return False

        self.state = "CONNECTION_ERROR"
        self.connection_error_type = err_type or "NETWORK_ERROR"

        base_sec = max(1, int(self.config.get("gemini_retry_interval_seconds", 5)))
        max_sec = max(base_sec, int(self.config.get("gemini_retry_max_interval_seconds", 60)))
        delay = min(max_sec, base_sec * (2 ** self.retry_attempt))
        self.retry_countdown = delay

        status_msg = self.i18n.t("connection_retrying_in", seconds=self.retry_countdown)
        detail_msg = f"{self.i18n.t('connection_lost_title')}\n{status_msg}"

        if not self.config.get("hide_bubble", False):
            self.bubble.show_connection_error_state(status_text=status_msg, detail_text=detail_msg)
        self.tray.set_daemon_state("CONNECTION_ERROR")
        self.update_status(self.i18n.t("status_connection_error", seconds=self.retry_countdown))
        self.export_state(force=True)

        if self.retry_attempt == 0:
            self.show_notification(
                "OpenDictate",
                self.i18n.t("toast_connection_lost_retrying", seconds=self.retry_countdown),
                timeout=4500
            )

        self.retry_timer_id = GLib.timeout_add_seconds(1, self._connection_retry_tick)
        return False

    def _connection_retry_tick(self) -> bool:
        """Decrement retry countdown every second and trigger cloud retry at zero."""
        if self.state != "CONNECTION_ERROR" or not self.pending_cloud_audio_bytes:
            self.retry_timer_id = None
            return False

        self.retry_countdown -= 1
        if self.retry_countdown <= 0:
            self.retry_timer_id = None
            self.action_retry_cloud()
            return False

        status_msg = self.i18n.t("connection_retrying_in", seconds=self.retry_countdown)
        if not self.config.get("hide_bubble", False):
            self.bubble.update_connection_error_countdown(status_msg)
        self.export_state(force=True)
        return True

    def action_retry_cloud(self) -> None:
        """Retry sending the preserved full audio buffer to Gemini Cloud API."""
        if self.state != "CONNECTION_ERROR" or not self.pending_cloud_audio_bytes:
            return

        self._stop_retry_timer()
        self.retry_attempt += 1
        self.state = "TRANSCRIBING"
        retrying_label = self.i18n.t("connection_retrying_now")
        if not self.config.get("hide_bubble", False):
            self.bubble.show_processing_state(retrying_label)
        self.tray.set_daemon_state("TRANSCRIBING")
        self.update_status(retrying_label)
        self.export_state(force=True)

        audio_bytes = self.pending_cloud_audio_bytes

        def _worker() -> None:
            try:
                text = self._transcribe_audio_cloud_sync(audio_bytes)
                if self.state == "IDLE":
                    return
                if text or self._live_committed_segments:
                    self.pending_cloud_audio_bytes = None
                    self.retry_attempt = 0
                    combined = self._combine_live_segments(text)
                    self.confirmed_text = combined
                    self.show_notification("OpenDictate", self.i18n.t("toast_gemini_recovered_cloud"), timeout=2500)
                    GLib.idle_add(self._process_transcribed_text, combined)
                else:
                    GLib.idle_add(self._enter_connection_error_state, "UNKNOWN")
            except Exception as e:
                logging.warning(f"Cloud retry attempt #{self.retry_attempt} failed: {e}")
                if self.state != "IDLE":
                    err_type = classify_gemini_error(e)
                    GLib.idle_add(self._enter_connection_error_state, err_type)

        threading.Thread(target=_worker, daemon=True).start()

    def action_use_local(self) -> None:
        """Manually switch to local Faster-Whisper for the pending audio buffer."""
        if self.state != "CONNECTION_ERROR" or not self.pending_cloud_audio_bytes:
            return

        self._stop_retry_timer()
        self.state = "TRANSCRIBING"
        if not self.config.get("hide_bubble", False):
            self.bubble.show_processing_state(self.i18n.t("transcribing"))
        self.tray.set_daemon_state("TRANSCRIBING")
        self.update_status(self.i18n.t("transcribing"))
        self.export_state(force=True)

        audio_bytes = self.pending_cloud_audio_bytes

        def _local_worker() -> None:
            try:
                with self.transcribe_lock:
                    if self.engine.model is None:
                        self.engine.load_model(self.config.get("whisper_model_size", "medium"), self.config)
                    audio_int16 = np.frombuffer(audio_bytes, dtype=np.int16)
                    audio_float32 = audio_int16.astype(np.float32) / 32768.0
                    segments, _ = self.engine.transcribe_chunk(audio_float32, self.config)
                    text = "".join(seg.text for seg in segments).strip()

                if self.state == "IDLE":
                    return
                self.pending_cloud_audio_bytes = None
                self.retry_attempt = 0
                combined = self._combine_live_segments(text)
                self.confirmed_text = combined
                GLib.idle_add(self._process_transcribed_text, combined)
            except Exception as e:
                logging.error(f"Manual local transcription error: {e}", exc_info=True)
                GLib.idle_add(self.reset_state)

        threading.Thread(target=_local_worker, daemon=True).start()

    def _strip_trailing_command_phrases(self, text: str) -> str:
        """Sanitize transcription tail by removing matching command trigger phrases."""
        if not text or not hasattr(self, "voice_commands"):
            return text

        try:
            phrases_to_strip = []
            for action in ("SEND", "PAUSE", "CANCEL"):
                for phrase in self.voice_commands.phrases_by_action.get(action, []):
                    name = phrase.name.strip()
                    if name:
                        phrases_to_strip.append(re.escape(name))
                        clean_name = re.sub(r'[,.!?]', '', name).strip()
                        if clean_name and clean_name != name:
                            phrases_to_strip.append(re.escape(clean_name))

            if not phrases_to_strip:
                return text

            pattern = re.compile(
                r'[\s,.;:!?]+(?:' + '|'.join(phrases_to_strip) + r')[\s,.;:!?]*$',
                re.IGNORECASE
            )
            return pattern.sub('', text).strip()
        except Exception as e:
            logging.error(f"Error in _strip_trailing_command_phrases: {e}", exc_info=True)
            return text

    def _process_transcribed_text(self, text: str) -> None:
        """Route finalized transcript through AI cleanup if enabled or directly to paste.

        Args:
            text: Transcribed text string.
        """
        try:
            if self.state == "IDLE":
                logging.info("Transcribed text received while IDLE (canceled). Aborting.")
                return

            text = self._strip_trailing_command_phrases(text)

            if not text:
                logging.info("Transcription yielded empty text after command stripping. Resetting state.")
                if self.active_dbus_session_id:
                    self.dbus_service.emit_session_finished(
                        session_id=self.active_dbus_session_id,
                        raw_text="",
                        processed_text="",
                        status="empty"
                    )
                    self.active_dbus_session_id = None
                    self.reserved_dbus_session = None
                    self.dbus_session_options = {}
                self.reset_state()
                return

            self.last_original_text = text

            app_prompt, enable_vision = self.config_manager.get_app_profile(self.current_app_class)
            has_app_override = bool(app_prompt or enable_vision)

            use_llm = False
            if self.next_action == "FINISH_AI":
                use_llm = True
            elif self.next_action == "FINISH_NORMAL":
                use_llm = False
            elif self.active_dbus_session_id and "ai_processing" in self.dbus_session_options:
                use_llm = bool(self.dbus_session_options["ai_processing"])
            else:
                use_llm = self.config.get("ai_enabled", False) or has_app_override

            # Bypass separate LLM pass if using Gemini Live SMART mode without AI toggle or overrides
            is_gemini_live = (self.config.get("stt_backend", "local_whisper") == "gemini_live")
            is_smart_mode = (self.config.get("gemini_live_mode", "SMART") == "SMART")
            if is_gemini_live and is_smart_mode and not use_llm:
                self.finalize_text(text)
                return

            if use_llm and is_api_available(self.config):
                self.state = "CLEANING"
                self.processing_start_time = time.time()
                if not self.config.get("hide_bubble", False):
                    self.bubble.show_processing_state(self.i18n.t("cleaning"))
                self.tray.set_daemon_state("CLEANING")
                self.update_status(self.i18n.t("cleaning"))
                threading.Thread(target=self._llm_clean_loop, args=(text,), daemon=True).start()
            else:
                self.finalize_text(text)
        except Exception as e:
            logging.error(f"Error in _process_transcribed_text: {e}", exc_info=True)
            self.reset_state()

    def _llm_clean_loop(self, text: str) -> None:
        """Execute Gemini LLM post-processing and text cleanup in a background thread.

        Args:
            text: Raw speech text to process.
        """
        custom_prompt = self.dbus_session_options.get("ai_prompt") if self.active_dbus_session_id else None

        def _on_llm_chunk(chunk: str) -> None:
            if self.state != "IDLE":
                if not bool(self.dbus_session_options.get("hide_bubble", False)):
                    self.bubble.set_live_text(chunk)
                if self.active_dbus_session_id:
                    self.dbus_service.emit_interim_text(self.active_dbus_session_id, chunk)

        cleaned = self.llm.clean_text(
            text, self.config, self.current_app_class,
            on_chunk=lambda chunk: GLib.idle_add(_on_llm_chunk, chunk) if self.state != "IDLE" else None,
            custom_prompt=custom_prompt
        )
        if self.state != "IDLE":
            GLib.idle_add(self.finalize_text, cleaned)

    def finalize_text(self, text: str) -> None:
        """Store dictation into SQLite history and dispatch to D-Bus or automatic paste.

        Args:
            text: Finalized (and optionally AI-cleaned) text string.
        """
        if self.state == "IDLE":
            logging.info("finalize_text called while IDLE (canceled). Aborting.")
            return

        original = getattr(self, 'last_original_text', text)
        llm_text = text if original != text else None
        self.config_manager.save_history_record(self.current_app_class, self.current_window_title, original, llm_text)

        # Route to D-Bus signal if this was an external capture session
        if self.active_dbus_session_id:
            sid = self.active_dbus_session_id
            logging.info(f"D-Bus capture session finalized: session_id='{sid}'")
            self.dbus_service.emit_session_finished(
                session_id=sid,
                raw_text=original,
                processed_text=text,
                status="ok" if original else "empty"
            )
            self.active_dbus_session_id = None
            self.reserved_dbus_session = None
            self.dbus_session_options = {}
            self.bubble.hide()
            self.reset_state()
            return

        self.current_text = text
        is_explicit_send = (getattr(self, "next_action", None) == "SEND")
        force_enter = getattr(self, "_force_enter_on_next_paste", False)
        self._force_enter_on_next_paste = False
        self.next_action = None

        send_mode = self._get_send_mode() if hasattr(self, "_get_send_mode") else (
            self.config.get("send_mode") if self.config.get("send_mode") in ("paste", "enter", "auto")
            else ("auto" if self.config.get("auto_send", False) else "paste")
        )
        auto_send = bool(force_enter) or send_mode in ("enter", "auto")

        if is_explicit_send or force_enter:
            self.execute_paste(text, auto_send, immediate=True)
        else:
            GLib.timeout_add(600, self.execute_paste, text, auto_send)

    def _get_send_mode(self) -> str:
        """Return validated send_mode ('paste', 'enter', or 'auto') synchronized with auto_send."""
        mode = self.config.get("send_mode")
        if mode in ("paste", "enter", "auto"):
            return mode
        return "auto" if self.config.get("auto_send", False) else "paste"

    def _apply_send_mode(self, mode: str) -> bool:
        """Set send_mode ('paste', 'enter', 'auto') and synchronize auto_send."""
        normalized = (mode or "").strip().lower()
        if normalized not in ("paste", "enter", "auto"):
            logging.warning(f"Invalid send_mode '{mode}'; expected 'paste', 'enter', or 'auto'")
            return False
        new_auto_send = normalized in ("auto", "enter")
        self.config["send_mode"] = normalized
        self.config["auto_send"] = new_auto_send
        self.config_manager.save_config(self.config)
        if hasattr(self, "tray") and self.tray:
            self.tray.update_toggles(new_auto_send, self.config.get("ai_enabled", False))
        self.export_state(force=True)
        return True

    def _inject_text_and_enter(
        self,
        text: str,
        should_paste: bool,
        should_enter: bool,
        app_class: str,
        window_title: str,
        window_address: Optional[str],
    ) -> None:
        """Inject clipboard paste and/or Return key into the target Wayland window."""
        wl_copy_path = shutil.which("wl-copy")
        wtype_path = shutil.which("wtype")
        ydotool_path = shutil.which("ydotool")

        is_terminal = is_terminal_window(app_class, window_title, window_address)
        logging.info(
            f"Executing injection: target_class='{app_class}', is_terminal={is_terminal}, "
            f"should_paste={should_paste}, should_enter={should_enter}"
        )

        if should_paste:
            if wl_copy_path:
                subprocess.run([wl_copy_path], input=text, text=True)
                time.sleep(0.05)
                if wtype_path:
                    if is_terminal:
                        logging.info("Sending terminal paste shortcut (Ctrl+Shift+V) via wtype")
                        subprocess.run([
                            wtype_path,
                            "-M", "ctrl", "-s", "20",
                            "-M", "shift", "-s", "20",
                            "-k", "v", "-s", "20",
                            "-m", "shift", "-s", "20",
                            "-m", "ctrl"
                        ])
                    else:
                        logging.info("Sending standard paste shortcut (Ctrl+V) via wtype")
                        subprocess.run([
                            wtype_path,
                            "-M", "ctrl", "-s", "20",
                            "-k", "v", "-s", "20",
                            "-m", "ctrl"
                        ])
                    if should_enter:
                        time.sleep(0.12)
                        logging.info("Auto-send: emitting Return key via wtype")
                        subprocess.run([wtype_path, "-k", "Return"])
                elif ydotool_path:
                    if is_terminal:
                        logging.info("Sending terminal paste shortcut (Ctrl+Shift+V) via ydotool")
                        subprocess.run([ydotool_path, "key", "29:1", "42:1", "47:1", "47:0", "42:0", "29:0"])
                    else:
                        subprocess.run([ydotool_path, "key", "29:1", "47:1", "47:0", "29:0"])
                    if should_enter:
                        time.sleep(0.05)
                        subprocess.run([ydotool_path, "key", "28:1", "28:0"])
            elif wtype_path:
                subprocess.run([wtype_path, text])
                if should_enter:
                    time.sleep(0.12)
                    subprocess.run([wtype_path, "-k", "Return"])
            elif ydotool_path:
                subprocess.run([ydotool_path, "type", text])
                if should_enter:
                    time.sleep(0.05)
                    subprocess.run([ydotool_path, "key", "28:1", "28:0"])
        elif should_enter:
            if wtype_path:
                logging.info("Direct Enter: emitting Return key via wtype")
                subprocess.run([wtype_path, "-k", "Return"])
            elif ydotool_path:
                logging.info("Direct Enter: emitting Return key via ydotool")
                subprocess.run([ydotool_path, "key", "28:1", "28:0"])

    def send_message(self, text: str, mode: str = "") -> bool:
        """Directly inject text and/or Return key into the currently active window.

        Args:
            text: Text to paste (may be empty when mode is 'enter').
            mode: 'paste', 'enter', 'auto', or '' to use configured send_mode.

        Returns:
            True if the request is valid and scheduled, False otherwise.
        """
        effective_mode = (mode or "").strip().lower() or self._get_send_mode()
        if effective_mode not in ("paste", "enter", "auto"):
            logging.warning(f"SendMessage rejected invalid mode '{mode}'")
            return False

        current_state = getattr(self, "state", "IDLE")
        if current_state in ("RECORDING", "PAUSED"):
            if not text and effective_mode in ("enter", "auto"):
                logging.info(
                    f"SendMessage (empty + {effective_mode}) during capture: cutting audio and triggering immediate action_send with forced Enter"
                )
                self._force_enter_on_next_paste = True
                self.action_send()
                return True
            if text:
                logging.info("SendMessage (text) during capture: stopping audio immediately and clearing capture state")
                if hasattr(self, "gemini_live_engine") and self.gemini_live_engine and self.gemini_live_engine.is_active():
                    threading.Thread(target=self.gemini_live_engine.stop_session, kwargs={"timeout": 0.5}, daemon=True).start()
                if hasattr(self, "audio") and self.audio:
                    self.audio.stop_recording()
                self.next_action = None
                self._force_enter_on_next_paste = False
                if getattr(self, "active_dbus_session_id", None):
                    sid = self.active_dbus_session_id
                    if hasattr(self, "dbus_service") and self.dbus_service:
                        self.dbus_service.emit_interim_text(sid, "")
                        self.dbus_service.emit_session_cancelled(sid)
                    self.active_dbus_session_id = None
                    self.dbus_session_options = {}
                if hasattr(self, "bubble") and self.bubble:
                    self.bubble.hide()
                self.state = "IDLE"
                if hasattr(self, "tray") and self.tray:
                    self.tray.set_daemon_state("IDLE")
                if hasattr(self, "media") and self.media:
                    self.media.resume_media()
                self.export_state(force=True)

        should_paste = bool(text)
        should_enter = effective_mode in ("enter", "auto")
        if not should_paste and not should_enter:
            return True

        self.send_status = "pasting"
        self.export_state()

        def _worker() -> None:
            try:
                app_class, win_title, win_addr = get_active_window_info()
                self._inject_text_and_enter(
                    text, should_paste, should_enter, app_class, win_title, win_addr
                )
            except Exception as e:
                logging.error(f"Error during SendMessage injection: {e}", exc_info=True)
            finally:
                def _finish() -> bool:
                    self.send_status = "idle"
                    self.export_state(force=True)
                    return False
                GLib.idle_add(_finish)

        threading.Thread(target=_worker, daemon=True).start()
        return True

    def execute_paste(self, text: str, auto_send: bool, immediate: bool = False) -> bool:
        """Inject dictated text into active window using wl-copy and ydotool.

        Args:
            text: Text to paste.
            auto_send: Whether to emit Enter key event after paste.
            immediate: If True, execute immediately in a background thread without artificial timeout.

        Returns:
            Always returns False for GLib timeout removal.
        """
        suffix = " " if not auto_send else ""
        full_text = text + suffix
        self.bubble.hide()

        self.send_status = "pasting"
        self.export_state()

        def _do_paste():
            try:
                if self.config.get("restore_window_focus", False):
                    # 1. Restore OS window focus
                    restore_window_focus(self.current_app_class, self.current_window_title, getattr(self, "current_window_address", None))
                    time.sleep(0.15)
                    
                    # 2. Restore exact Herder tab if context was captured
                    tab_id = getattr(self, "current_herder_tab_id", None)
                    ws_id = getattr(self, "current_herder_workspace_id", None)
                    if tab_id and ws_id:
                        restore_herder_tab_focus(tab_id, ws_id)
                        time.sleep(0.15)

                self._inject_text_and_enter(
                    full_text,
                    True,
                    bool(auto_send),
                    self.current_app_class,
                    getattr(self, "current_window_title", ""),
                    getattr(self, "current_window_address", None),
                )
            except Exception as e:
                logging.error(f"Error during automatic paste: {e}", exc_info=True)
            finally:
                self.send_status = "idle"
                if immediate:
                    GLib.idle_add(self.reset_state)
                else:
                    self.reset_state()
            return False

        if immediate:
            threading.Thread(target=_do_paste, daemon=True).start()
        else:
            GLib.timeout_add(100, _do_paste)
        return False

    def execute_copy(self) -> bool:
        """Copy current transcription buffer into system clipboard via wl-copy.

        Returns:
            Always returns False for GLib timeout removal.
        """
        wl_copy_path = shutil.which("wl-copy")
        if wl_copy_path:
            subprocess.run([wl_copy_path], input=self.current_text, text=True)
        self.reset_state()
        return False

    def reset_state(self) -> bool:
        """Reset daemon orchestrator state to IDLE and synchronize UI widgets.

        Returns:
            Always returns False for GLib idle handler removal.
        """
        logging.info("Resetting state to IDLE")
        self._stop_retry_timer()
        if getattr(self, "_live_watchdog_timer_id", None):
            try:
                GLib.source_remove(self._live_watchdog_timer_id)
            except Exception:
                pass
            self._live_watchdog_timer_id = None
        self._reconnecting_live_stream = False
        self.pending_cloud_audio_bytes = None
        self.retry_attempt = 0
        self.retry_countdown = 0
        self.connection_error_type = ""
        self.media.resume_media()
        if self.bubble.window.get_realized():
            pos = self.bubble.window.get_position()
            size = self.bubble.window.get_size()
            self.config["window_x"] = pos[0]
            self.config["window_y"] = pos[1]
            self.config["window_width"] = size[0]
            self.config["window_height"] = size[1]
            self.config_manager.save_config(self.config)

        if getattr(self, "active_dbus_session_id", None):
            self.dbus_service.emit_interim_text(self.active_dbus_session_id, "")
            self.dbus_service.emit_session_cancelled(self.active_dbus_session_id)
            self.active_dbus_session_id = None
            self.dbus_session_options = {}

        self.bubble.hide()
        self.state = "IDLE"
        self.voice_commands.reset_buffer(cooldown=1.5)
        self.tray.set_daemon_state("IDLE")
        self.tray.update_toggles(self.config.get("auto_send", False), self.config.get("ai_enabled", False))
        self.update_status(self.i18n.t("ready", self.engine.model_size))
        self.export_state()
        self._start_idle_voice_command_listener()
        return False

    def reset_state_keep_reservation(self) -> bool:
        """Reset state to IDLE while keeping external app reservation ARMED."""
        logging.info("Resetting state to IDLE (keeping external app reservation ARMED)")
        self._stop_retry_timer()
        if getattr(self, "_live_watchdog_timer_id", None):
            try:
                GLib.source_remove(self._live_watchdog_timer_id)
            except Exception:
                pass
            self._live_watchdog_timer_id = None
        self._reconnecting_live_stream = False
        self.pending_cloud_audio_bytes = None
        self.retry_attempt = 0
        self.retry_countdown = 0
        self.connection_error_type = ""
        self.media.resume_media()
        self.bubble.hide()
        self.state = "IDLE"
        self.voice_commands.reset_buffer(cooldown=1.5)
        self.tray.set_daemon_state("IDLE")
        self.tray.update_toggles(self.config.get("auto_send", False), self.config.get("ai_enabled", False))
        app_name = self.reserved_dbus_session.get("app_name", "App") if self.reserved_dbus_session else "App"
        self.update_status(f"Listo (Reservado para {app_name})")
        self.export_state(force=True)
        self._start_idle_voice_command_listener()
        return False

    def update_status(self, text: str) -> None:
        """Log state transition string.

        Args:
            text: Status description string.
        """
        logging.info(f"State Update: {text}")

    def update_timer(self) -> bool:
        """Periodic 100ms timer updating elapsed recording/cleaning time and telemetry.

        Returns:
            True to continue timer ticks, False to stop.
        """
        if self.state in ["RECORDING", "PAUSED"]:
            if self.state == "RECORDING":
                elapsed = time.time() - self.start_time - self.total_paused_time
            else:
                elapsed = self.pause_start_time - self.start_time - self.total_paused_time

            mins, secs = int(elapsed) // 60, int(elapsed) % 60
            self.last_time_str = f"{mins:02d}:{secs:02d}"
            self.export_state()
            return True
        elif self.state in ["TRANSCRIBING", "CLEANING"]:
            if hasattr(self, 'processing_start_time') and self.state == "CLEANING":
                elapsed = time.time() - self.processing_start_time
                mins, secs = int(elapsed) // 60, int(elapsed) % 60
                self.last_time_str = f"{mins:02d}:{secs:02d}"
            self.export_state()
            return True

        self.timer_id = None
        return False

    # -------------------------------------------------------------------------
    # Actions & Commands
    # -------------------------------------------------------------------------
    def action_record(self) -> None:
        """Handle primary record action (toggle between idle, recording, and finish)."""
        if self.state == "IDLE":
            self.start_recording()
        elif self.state == "PAUSED":
            self.total_paused_time += time.time() - self.pause_start_time
            self.state = "RECORDING"
            if not self.config.get("hide_bubble", False):
                self.bubble.show_recording_state(start_time=self.start_time, total_paused_time=self.total_paused_time)
            self.tray.set_daemon_state("RECORDING")
            self.export_state()
        elif self.state == "RECORDING":
            self.action_finish_normal()

    def action_pause(self) -> None:
        """Handle pause/resume toggle during active recording."""
        if self.state == "RECORDING":
            self.state = "PAUSED"
            self.pause_start_time = time.time()
            if not self.config.get("hide_bubble", False):
                self.bubble.show_paused_state(start_time=self.start_time, pause_start_time=self.pause_start_time, total_paused_time=self.total_paused_time)
            self.tray.set_daemon_state("PAUSED")
            self.export_state()
        elif self.state == "PAUSED":
            self.action_record()

    def action_cancel(self) -> None:
        """Cancel ongoing recording/processing and discard audio, with smart double-cancellation."""
        logging.info(f"Action: Cancel triggered (current state: {self.state}, reserved: {bool(self.reserved_dbus_session)})")
        if self.gemini_live_engine.is_active():
            threading.Thread(target=self.gemini_live_engine.stop_session, kwargs={"timeout": 0.5}, daemon=True).start()

        # Case 1: Cancel while actively recording / transcribing / cleaning / connection error
        if self.state in ["RECORDING", "PAUSED", "TRANSCRIBING", "CLEANING", "CONNECTION_ERROR"]:
            self.audio.stop_recording()
            # If recording for a reserved session, keep reservation ARMED for retry!
            if self.reserved_dbus_session:
                sid = self.reserved_dbus_session["session_id"]
                logging.info(f"Discarding audio for reserved session '{sid}'. Reservation remains ARMED for retry.")
                self.dbus_service.emit_interim_text(sid, "")
                self.active_dbus_session_id = None
                self.reset_state_keep_reservation()
                return
            elif self.active_dbus_session_id:
                sid = self.active_dbus_session_id
                logging.info(f"Discarding audio for direct D-Bus session '{sid}'.")
                self.dbus_service.emit_interim_text(sid, "")
                self.dbus_service.emit_session_cancelled(sid)
                self.active_dbus_session_id = None
                self.dbus_session_options = {}

            self.reset_state()
            return

        # Case 2: Cancel while IDLE and reservation is armed -> Release the reservation!
        if self.state == "IDLE" and self.reserved_dbus_session:
            sid = self.reserved_dbus_session.get("session_id", "")
            logging.info(f"Cancel pressed in IDLE: Releasing armed reservation for session '{sid}'")
            self.reserved_dbus_session = None
            self.active_dbus_session_id = None
            self.dbus_session_options = {}
            self.dbus_service.emit_session_cancelled(sid)
            self.dbus_service.emit_session_reservation_released(sid)
            self.export_state(force=True)
            self.show_notification("OpenDictate", "Reserva de dictado cancelada")

    def action_send(self) -> None:
        """Finish recording and immediately stop audio capture."""
        if self.state in ["RECORDING", "PAUSED"]:
            self.next_action = "SEND"
            self.stop_recording()

    def action_finish_normal(self) -> None:
        """Finish recording explicitly without applying LLM post-processing."""
        if self.state in ["RECORDING", "PAUSED"]:
            self.next_action = "FINISH_NORMAL"
            self.stop_recording()

    def action_finish_ai(self) -> None:
        """Finish recording and force Gemini AI text cleanup."""
        if self.state in ["RECORDING", "PAUSED"]:
            self.next_action = "FINISH_AI"
            self.stop_recording()

    def action_toggle_ai(self) -> None:
        """Toggle global AI post-processing flag and notify desktop."""
        new_state = not self.config.get("ai_enabled", False)
        self.config["ai_enabled"] = new_state
        self.config_manager.save_config(self.config)
        if hasattr(self.tray, 'ai_check') and self.tray.ai_check:
            self.tray.ai_check.set_active(new_state)
        self.export_state(force=True)
        self.show_notification("OpenDictate", self.i18n.t("ai_enabled") if new_state else self.i18n.t("ai_disabled"))

    def action_toggle_autosend(self) -> None:
        """Toggle automatic Enter key emission flag upon paste."""
        new_state = not self.config.get("auto_send", False)
        self.config["auto_send"] = new_state
        self.config["send_mode"] = "auto" if new_state else "paste"
        self.config_manager.save_config(self.config)
        if hasattr(self, "tray") and self.tray:
            self.tray.update_toggles(new_state, self.config.get("ai_enabled", False))
        self.export_state(force=True)
        self.show_notification("OpenDictate", self.i18n.t("autosend_enabled") if new_state else self.i18n.t("autosend_disabled"))

    def action_toggle_realtime(self) -> None:
        """Toggle real-time streaming VAD chunking transcription."""
        new_state = not self.config.get("realtime_mode", True)
        self.config["realtime_mode"] = new_state
        self.config_manager.save_config(self.config)
        self.export_state(force=True)
        self.show_notification("OpenDictate", self.i18n.t("realtime_enabled") if new_state else self.i18n.t("realtime_disabled"))

    def action_toggle_bubble(self) -> None:
        """Toggle floating GTK OSD text bubble visibility."""
        new_state = not self.config.get("hide_bubble", False)
        self.config["hide_bubble"] = new_state
        self.config_manager.save_config(self.config)
        self.export_state(force=True)
        if new_state:
            self.bubble.hide()
        self.show_notification("OpenDictate", self.i18n.t("bubble_hidden") if new_state else self.i18n.t("bubble_visible"))

    def action_cycle_model(self) -> None:
        """Cycle sequentially through available Whisper model sizes."""
        sizes = ["tiny", "base", "small", "medium", "large-v3"]
        curr = self.engine.model_size
        idx = sizes.index(curr) if curr in sizes else 0
        next_model = sizes[(idx + 1) % len(sizes)]
        if self.state == "IDLE":
            self.load_model_async(next_model)

    def on_auto_send_toggled(self, active: bool) -> None:
        """Callback triggered by tray auto-send check item toggle.

        Args:
            active: Checked boolean state.
        """
        self.config["auto_send"] = active
        if active:
            if self.config.get("send_mode") not in ("auto", "enter"):
                self.config["send_mode"] = "auto"
        else:
            self.config["send_mode"] = "paste"
        self.config_manager.save_config(self.config)
        self.export_state()

    def on_ai_toggled(self, active: bool) -> None:
        """Callback triggered by tray AI cleanup check item toggle.

        Args:
            active: Checked boolean state.
        """
        self.config["ai_enabled"] = active
        self.config_manager.save_config(self.config)
        self.export_state()

    def open_config_window(self) -> None:
        """Instantiate and present the settings window."""
        is_omarchy = os.path.exists(os.path.expanduser("~/.config/omarchy")) or bool(shutil.which("omarchy-shell"))
        if is_omarchy:
            try:
                res = subprocess.run(["omarchy-shell", "opendictate", "openSettings"], capture_output=True, timeout=1)
                if res.returncode == 0:
                    return
            except Exception as e:
                logging.debug(f"Could not open QML settings dialog via omarchy-shell: {e}")

        if self.config_window:
            self.config_window.update_ui_from_config(self.config)
            self.config_window.present()
            return

        try:
            from opendictate_config_ui import ConfigWindow
            self.config_window = ConfigWindow(
                self.config_manager.db_path,
                CONFIG_PATH,
                on_config_saved=self.on_config_saved,
                daemon_ref=self
            )
            self.config_window.connect("destroy", lambda w: setattr(self, 'config_window', None))
            self.config_window.show_all()
        except Exception as e:
            logging.error(f"Error opening config window: {e}", exc_info=True)
            self.show_notification(self.i18n.t("error"), self.i18n.t("error_opening_config"), timeout=5000)

    def on_tray_record_clicked(self) -> None:
        """Handle single primary action on system tray icon click."""
        if self.state == "IDLE":
            self.start_recording()
        else:
            if not self.config.get("hide_bubble", False):
                self.bubble.window.present()

    def open_wizard_window(self) -> None:
        """Launch the First-Run Setup & Onboarding Wizard."""
        try:
            from ui.wizard import FirstRunWizard
            self.wizard_window = FirstRunWizard(
                self.config_manager,
                on_finish=self.on_config_saved
            )
            self.wizard_window.connect("destroy", lambda w: setattr(self, 'wizard_window', None))
            self.wizard_window.present()
        except Exception as e:
            logging.error(f"Error opening wizard window: {e}", exc_info=True)

    def open_update_window(self, update_info: Optional[Dict[str, Any]] = None) -> None:
        """Instantiate and present the native GTK UpdateDialog window."""
        if self.update_window:
            self.update_window.present()
            return

        if not update_info:
            update_info = {
                "version": self.config.get("available_update_version", ""),
                "url": self.config.get("available_update_url", ""),
                "notes": self.config.get("available_update_notes", "")
            }

        if not update_info.get("version"):
            return

        try:
            from ui.update_dialog import show_update_dialog
            self.update_window = show_update_dialog(self.config, self.config_manager, update_info)
            self.update_window.connect("destroy", lambda w: setattr(self, 'update_window', None))
        except Exception as e:
            logging.error(f"Error opening update dialog: {e}", exc_info=True)

    def action_check_updates(self) -> None:
        """Trigger explicit check for updates and present dialog if update is found."""
        from core.updater import check_for_updates
        check_for_updates(
            self.config,
            self.config_manager,
            force=True,
            on_update_found=self.open_update_window
        )

    def on_config_saved(self, new_config: Optional[Dict[str, Any]] = None) -> None:
        """Reload daemon configuration, refresh UI locales, and trigger model reload if necessary.

        Args:
            new_config: Optional updated config dictionary.
        """
        old_model = self.engine.model_size
        old_device = self.engine.device
        old_compute = self.engine.compute_type
        old_threads = self.engine.cpu_threads

        if new_config is not None:
            self.config = new_config
            self.config_manager.save_config(self.config, explicit_api_key_update=True)
        else:
            self.config = self.config_manager.load_config()

        self.i18n = get_translator(self.config.get("ui_language", "en"))
        self.bubble.config = self.config
        self.bubble.i18n = self.i18n
        self.resolve_bubble_mode()

        self.tray.config = self.config
        self.tray.i18n = self.i18n
        self.tray.build_menu()

        self.voice_commands.config = self.config
        self.voice_commands.load_templates()

        if self.config.get("voice_commands_enabled", False) and not self.voice_listener_paused_by_ui:
            self._start_idle_voice_command_listener()
        else:
            self._stop_idle_voice_command_listener()

        new_model = self.config.get("whisper_model_size", old_model)
        new_device = self.config.get("whisper_device", "auto")
        new_compute = self.config.get("whisper_compute_type", "default")
        new_threads = int(self.config.get("whisper_cpu_threads", 0))

        backend_changed = (
            old_device != new_device or
            old_compute != new_compute or
            old_threads != new_threads
        )

        stt_backend = self.config.get("stt_backend", "local_whisper")
        if stt_backend == "gemini_live":
            if self.engine.model is not None:
                self.engine.unload_model()
            if self.state in ["IDLE", "LOADING"]:
                self.reset_state()
            else:
                self.export_state(force=True)
        elif stt_backend == "local_whisper":
            if self.engine.model is None or old_model != new_model or backend_changed:
                if self.state == "IDLE":
                    self.load_model_async(new_model)
            else:
                self.export_state(force=True)
        else:
            self.export_state(force=True)


if __name__ == "__main__":
    if "--force-start" not in sys.argv:
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(0.5)
            s.connect(SOCKET_PATH)
            s.sendall(b"settings")
            s.close()
            print("OpenDictate is already running. Opening settings window.")
            sys.exit(0)
        except Exception:
            pass

    app = DictationDaemon()
    Gtk.main()
