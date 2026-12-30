"""
Unit and Integration Test for OpenDictate D-Bus Service (org.kirulab.OpenDictate).

Verifies D-Bus method call dispatching and signal lifecycle using unittest mocks.
"""

import json
import unittest
from unittest.mock import patch, MagicMock
import gi
gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib


class TestDBusIntegration(unittest.TestCase):
    """Test suite for OpenDictate D-Bus interface."""

    @patch("gi.repository.Gio.bus_get_sync")
    def test_dbus_get_status_mock(self, mock_bus_get):
        mock_bus = MagicMock()
        mock_bus_get.return_value = mock_bus
        mock_res = MagicMock()
        mock_res.unpack.return_value = ['{"state": "IDLE", "stt_backend": "local_whisper"}']
        mock_bus.call_sync.return_value = mock_res

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        res = bus.call_sync(
            "org.kirulab.OpenDictate",
            "/org/kirulab/OpenDictate",
            "org.kirulab.OpenDictate",
            "GetStatus",
            None,
            GLib.VariantType("(s)"),
            Gio.DBusCallFlags.NONE,
            2000,
            None,
        )
        status_str = res.unpack()[0]
        status = json.loads(status_str)
        self.assertEqual(status.get("state"), "IDLE")
        self.assertEqual(status.get("stt_backend"), "local_whisper")

    @patch("gi.repository.Gio.bus_get_sync")
    def test_dbus_start_capture_mock(self, mock_bus_get):
        mock_bus = MagicMock()
        mock_bus_get.return_value = mock_bus
        mock_res = MagicMock()
        mock_res.unpack.return_value = ["test_session_123"]
        mock_bus.call_sync.return_value = mock_res

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        opts = {"session_id": GLib.Variant("s", "test_session_123")}
        res = bus.call_sync(
            "org.kirulab.OpenDictate",
            "/org/kirulab/OpenDictate",
            "org.kirulab.OpenDictate",
            "StartCaptureSession",
            GLib.Variant("(a{sv})", (opts,)),
            GLib.VariantType("(s)"),
            Gio.DBusCallFlags.NONE,
            2000,
            None,
        )
        session_id = res.unpack()[0]
        self.assertEqual(session_id, "test_session_123")

    def test_dbus_service_signal_emissions(self):
        from core.dbus_service import OpenDictateDBusService

        service = OpenDictateDBusService(
            on_start_capture=MagicMock(),
            on_stop_capture=MagicMock(),
            on_cancel_capture=MagicMock(),
            on_reserve_capture=MagicMock(),
            on_release_reserved=MagicMock(),
            on_get_status=MagicMock(),
        )
        mock_conn = MagicMock()
        service.connection = mock_conn

        # Test InterimText signal
        service.emit_interim_text("session-abc", "Texto provisional")
        mock_conn.emit_signal.assert_called_with(
            None,
            "/org/kirulab/OpenDictate",
            "org.kirulab.OpenDictate",
            "InterimText",
            GLib.Variant("(ss)", ("session-abc", "Texto provisional")),
        )

        # Test SessionStarted signal
        service.emit_session_started("session-abc")
        mock_conn.emit_signal.assert_called_with(
            None,
            "/org/kirulab/OpenDictate",
            "org.kirulab.OpenDictate",
            "SessionStarted",
            GLib.Variant("(s)", ("session-abc",)),
        )

        # Test SessionFinished signal
        service.emit_session_finished("session-abc", "raw", "clean", "ok")
        mock_conn.emit_signal.assert_called_with(
            None,
            "/org/kirulab/OpenDictate",
            "org.kirulab.OpenDictate",
            "SessionFinished",
            GLib.Variant("(ssss)", ("session-abc", "raw", "clean", "ok")),
        )

    def test_reserve_capture_session_protection_when_busy(self):
        import importlib
        daemon_mod = importlib.import_module("opendictate-daemon")

        class MockDaemon:
            _dbus_reserve_capture_session = daemon_mod.DictationDaemon._dbus_reserve_capture_session

        daemon = MockDaemon()
        daemon.audio = MagicMock()
        daemon.dbus_service = MagicMock()
        daemon.export_state = MagicMock()
        daemon.reserved_dbus_session = None
        daemon.active_dbus_session_id = "active_session_999"

        # Verify protection across all busy states
        busy_states = ["RECORDING", "PAUSED", "TRANSCRIBING", "CLEANING"]
        for busy_state in busy_states:
            daemon.state = busy_state
            res = daemon._dbus_reserve_capture_session({"app_name": "Oneship", "session_id": "new_req_123"})
            self.assertEqual(res, "", f"Expected empty string return value when busy in state {busy_state}")
            daemon.audio.stop_recording.assert_not_called()
            self.assertIsNone(daemon.reserved_dbus_session)
            self.assertEqual(daemon.active_dbus_session_id, "active_session_999")
            daemon.dbus_service.emit_session_reserved.assert_not_called()
            daemon.dbus_service.emit_session_cancelled.assert_not_called()

    def test_reserve_capture_session_allowed_when_idle(self):
        import importlib
        daemon_mod = importlib.import_module("opendictate-daemon")

        class MockDaemon:
            _dbus_reserve_capture_session = daemon_mod.DictationDaemon._dbus_reserve_capture_session

        daemon = MockDaemon()
        daemon.state = "IDLE"
        daemon.audio = MagicMock()
        daemon.dbus_service = MagicMock()
        daemon.export_state = MagicMock()
        daemon.active_dbus_session_id = None
        daemon.reserved_dbus_session = {
            "session_id": "old_res_111",
            "app_name": "OldApp",
            "accent_color": "#111111",
            "options": {}
        }

        res = daemon._dbus_reserve_capture_session({"app_name": "NewApp", "session_id": "new_res_222"})
        self.assertEqual(res, "new_res_222")
        daemon.dbus_service.emit_session_cancelled.assert_called_with("old_res_111")
        daemon.dbus_service.emit_session_reservation_released.assert_called_with("old_res_111")
        daemon.dbus_service.emit_session_reserved.assert_called_with("new_res_222", "NewApp", "#FF5500")
        self.assertEqual(daemon.reserved_dbus_session["session_id"], "new_res_222")
        daemon.audio.stop_recording.assert_not_called()

    def test_get_status_includes_is_busy(self):
        import importlib
        daemon_mod = importlib.import_module("opendictate-daemon")

        class MockDaemon:
            _dbus_get_status = daemon_mod.DictationDaemon._dbus_get_status

        daemon = MockDaemon()
        daemon.active_dbus_session_id = None
        daemon.reserved_dbus_session = None
        daemon.engine = MagicMock()
        daemon.engine.model_size = "medium"
        daemon.config = {"stt_backend": "gemini_live", "ai_enabled": False}

        daemon.state = "IDLE"
        status_idle = daemon._dbus_get_status()
        self.assertFalse(status_idle["is_busy"])
        self.assertEqual(status_idle["state"], "IDLE")

        daemon.state = "RECORDING"
        status_rec = daemon._dbus_get_status()
        self.assertTrue(status_rec["is_busy"])
        self.assertEqual(status_rec["state"], "RECORDING")

    def test_dbus_send_message_dispatch(self):
        from core.dbus_service import OpenDictateDBusService

        mock_send = MagicMock(return_value=True)
        service = OpenDictateDBusService(
            on_start_capture=MagicMock(),
            on_stop_capture=MagicMock(),
            on_cancel_capture=MagicMock(),
            on_reserve_capture=MagicMock(),
            on_release_reserved=MagicMock(),
            on_get_status=MagicMock(),
            on_send_message=mock_send,
        )
        invocation = MagicMock()
        params = GLib.Variant("(ss)", ("hello world", "enter"))

        service._handle_method_call(
            MagicMock(),
            "sender",
            "/org/kirulab/OpenDictate",
            "org.kirulab.OpenDictate",
            "SendMessage",
            params,
            invocation,
        )

        mock_send.assert_called_once_with("hello world", "enter")
        invocation.return_value.assert_called_once_with(GLib.Variant("(b)", (True,)))

    def test_send_mode_sync_and_send_message_modes(self):
        import importlib
        daemon_mod = importlib.import_module("opendictate-daemon")

        class MockDaemon:
            _get_send_mode = daemon_mod.DictationDaemon._get_send_mode
            _apply_send_mode = daemon_mod.DictationDaemon._apply_send_mode
            action_toggle_autosend = daemon_mod.DictationDaemon.action_toggle_autosend
            send_message = daemon_mod.DictationDaemon.send_message

        daemon = MockDaemon()
        daemon.config = {"auto_send": False, "send_mode": "paste", "ai_enabled": False}
        daemon.config_manager = MagicMock()
        daemon.tray = MagicMock()
        daemon.i18n = MagicMock()
        daemon.i18n.t.return_value = "msg"
        daemon.export_state = MagicMock()
        daemon.show_notification = MagicMock()
        daemon._inject_text_and_enter = MagicMock()

        # Sync: enter -> auto_send=True
        self.assertTrue(daemon._apply_send_mode("enter"))
        self.assertEqual(daemon.config["send_mode"], "enter")
        self.assertTrue(daemon.config["auto_send"])

        # Sync: paste -> auto_send=False
        self.assertTrue(daemon._apply_send_mode("paste"))
        self.assertEqual(daemon.config["send_mode"], "paste")
        self.assertFalse(daemon.config["auto_send"])

        # Invalid mode returns False
        self.assertFalse(daemon._apply_send_mode("invalid"))
        self.assertFalse(daemon.send_message("hi", "invalid"))

        # Toggle autosend updates send_mode
        daemon.action_toggle_autosend()
        self.assertTrue(daemon.config["auto_send"])
        self.assertEqual(daemon.config["send_mode"], "auto")

        # send_message schedules injection for valid modes
        class ImmediateThread:
            def __init__(self, target=None, daemon=False):
                self._target = target
            def start(self):
                self._target()

        with patch.object(daemon_mod.threading, "Thread", ImmediateThread), \
             patch.object(daemon_mod, "get_active_window_info", return_value=("kitty", "shell", "0x1")), \
             patch.object(daemon_mod.GLib, "idle_add"):
            self.assertTrue(daemon.send_message("", "enter"))
            daemon._inject_text_and_enter.assert_called_with("", False, True, "kitty", "shell", "0x1")

            daemon._inject_text_and_enter.reset_mock()
            self.assertTrue(daemon.send_message("hola", "paste"))
            daemon._inject_text_and_enter.assert_called_with("hola", True, False, "kitty", "shell", "0x1")

            daemon._inject_text_and_enter.reset_mock()
            self.assertTrue(daemon.send_message("hola", ""))
            daemon._inject_text_and_enter.assert_called_with("hola", True, True, "kitty", "shell", "0x1")

    def test_send_message_and_finalize_during_recording(self):
        import importlib
        daemon_mod = importlib.import_module("opendictate-daemon")

        class MockDaemon:
            _get_send_mode = daemon_mod.DictationDaemon._get_send_mode
            send_message = daemon_mod.DictationDaemon.send_message
            finalize_text = daemon_mod.DictationDaemon.finalize_text

        class ImmediateThread:
            def __init__(self, target=None, kwargs=None, daemon=False):
                self._target = target
                self._kwargs = kwargs or {}
            def start(self):
                self._target(**self._kwargs)

        # Case 1: --send-enter (empty text + enter) during RECORDING triggers action_send with forced Enter
        d1 = MockDaemon()
        d1.state = "RECORDING"
        d1.config = {"auto_send": False, "send_mode": "paste"}
        d1.action_send = MagicMock()
        d1._force_enter_on_next_paste = False
        self.assertTrue(d1.send_message("", "enter"))
        self.assertTrue(d1._force_enter_on_next_paste)
        d1.action_send.assert_called_once()

        # Case 2: send_message with text during RECORDING stops audio & gemini, clears state, injects immediately
        d2 = MockDaemon()
        d2.state = "RECORDING"
        d2.config = {"auto_send": False, "send_mode": "auto"}
        d2.audio = MagicMock()
        d2.gemini_live_engine = MagicMock()
        d2.gemini_live_engine.is_active.return_value = True
        d2.dbus_service = MagicMock()
        d2.active_dbus_session_id = "sid-1"
        d2.dbus_session_options = {"k": "v"}
        d2.bubble = MagicMock()
        d2.tray = MagicMock()
        d2.media = MagicMock()
        d2.export_state = MagicMock()
        d2._inject_text_and_enter = MagicMock()

        with patch.object(daemon_mod.threading, "Thread", ImmediateThread), \
             patch.object(daemon_mod, "get_active_window_info", return_value=("kitty", "shell", "0x2")), \
             patch.object(daemon_mod.GLib, "idle_add"):
            self.assertTrue(d2.send_message("mensaje urgente", "auto"))

        d2.audio.stop_recording.assert_called_once()
        d2.gemini_live_engine.stop_session.assert_called_once()
        self.assertEqual(d2.state, "IDLE")
        self.assertIsNone(d2.active_dbus_session_id)
        d2.dbus_service.emit_session_cancelled.assert_called_once_with("sid-1")
        d2._inject_text_and_enter.assert_called_once_with("mensaje urgente", True, True, "kitty", "shell", "0x2")

        # Case 3: finalize_text with next_action == "SEND" calls execute_paste(..., immediate=True) with no 600ms delay
        d3 = MockDaemon()
        d3.state = "TRANSCRIBING"
        d3.next_action = "SEND"
        d3._force_enter_on_next_paste = False
        d3.last_original_text = "hola"
        d3.current_app_class = "kitty"
        d3.current_window_title = "shell"
        d3.active_dbus_session_id = None
        d3.config = {"auto_send": False, "send_mode": "enter"}
        d3.config_manager = MagicMock()
        d3.execute_paste = MagicMock()

        with patch.object(daemon_mod.GLib, "timeout_add") as mock_timeout:
            d3.finalize_text("hola")
            mock_timeout.assert_not_called()
            d3.execute_paste.assert_called_once_with("hola", True, immediate=True)
            self.assertIsNone(d3.next_action)

        # Case 4: finalize_text with _force_enter_on_next_paste forces Enter even in paste mode
        d4 = MockDaemon()
        d4.state = "TRANSCRIBING"
        d4.next_action = None
        d4._force_enter_on_next_paste = True
        d4.last_original_text = "hola"
        d4.current_app_class = "kitty"
        d4.current_window_title = "shell"
        d4.active_dbus_session_id = None
        d4.config = {"auto_send": False, "send_mode": "paste"}
        d4.config_manager = MagicMock()
        d4.execute_paste = MagicMock()

        with patch.object(daemon_mod.GLib, "timeout_add") as mock_timeout:
            d4.finalize_text("hola")
            mock_timeout.assert_not_called()
            d4.execute_paste.assert_called_once_with("hola", True, immediate=True)
            self.assertFalse(d4._force_enter_on_next_paste)

        # Case 5: send_message with empty text and mode='auto' during RECORDING finishes with forced Enter
        d5 = MockDaemon()
        d5.state = "RECORDING"
        d5.config = {"auto_send": False, "send_mode": "paste"}
        d5.action_send = MagicMock()
        d5._force_enter_on_next_paste = False
        self.assertTrue(d5.send_message("", "auto"))
        self.assertTrue(d5._force_enter_on_next_paste)
        d5.action_send.assert_called_once()

        # Case 6: finalize_text respects send_mode='paste' even if stale auto_send=True when force_enter is False
        d6 = MockDaemon()
        d6.state = "TRANSCRIBING"
        d6.next_action = "SEND"
        d6._force_enter_on_next_paste = False
        d6.last_original_text = "hola"
        d6.current_app_class = "kitty"
        d6.current_window_title = "shell"
        d6.active_dbus_session_id = None
        d6.config = {"auto_send": True, "send_mode": "paste"}
        d6.config_manager = MagicMock()
        d6.execute_paste = MagicMock()

        with patch.object(daemon_mod.GLib, "timeout_add") as mock_timeout:
            d6.finalize_text("hola")
            mock_timeout.assert_not_called()
            d6.execute_paste.assert_called_once_with("hola", False, immediate=True)


if __name__ == "__main__":
    unittest.main()
