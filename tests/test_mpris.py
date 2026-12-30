"""
Unit tests for MediaController (MPRIS2 D-Bus, mpv JSON IPC, and fallback muting).
"""

import json
import os
import socket
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from core import mpris
from core.mpris import MediaController


class _FakeMpvServer:
    """Minimal UNIX domain socket server emulating mpv JSON IPC."""

    def __init__(self, sock_path: str, initial_pause: bool = False, idle_active: bool = False) -> None:
        self.sock_path = sock_path
        self.paused = initial_pause
        self.idle_active = idle_active
        self.commands = []
        self._stop = threading.Event()
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(sock_path)
        self._server.listen(4)
        self._server.settimeout(0.1)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(0.5)
                try:
                    data = conn.recv(4096)
                except OSError:
                    continue
                if not data:
                    continue
                for line in data.splitlines():
                    if not line.strip():
                        continue
                    msg = json.loads(line.decode("utf-8"))
                    cmd = msg.get("command", [])
                    req_id = msg.get("request_id")
                    self.commands.append(cmd)
                    # Emit an unrelated async event before replying to verify filtering
                    event_line = json.dumps({"event": "property-change", "name": "time-pos"}).encode("utf-8") + b"\n"
                    conn.sendall(event_line)
                    if cmd == ["get_property", "idle-active"]:
                        reply = {"data": self.idle_active, "error": "success", "request_id": req_id}
                    elif cmd == ["get_property", "pause"]:
                        reply = {"data": self.paused, "error": "success", "request_id": req_id}
                    elif len(cmd) == 3 and cmd[:2] == ["set_property", "pause"]:
                        self.paused = bool(cmd[2])
                        reply = {"data": None, "error": "success", "request_id": req_id}
                    else:
                        reply = {"error": "unknown", "request_id": req_id}
                    conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))

    def close(self) -> None:
        self._stop.set()
        self._server.close()
        self._thread.join(timeout=1.0)


class TestMediaController(unittest.TestCase):
    """Test suite for MediaController pause/resume and fallback behavior."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="opendictate_mpris_test_")

    def tearDown(self) -> None:
        for name in os.listdir(self.tmpdir):
            try:
                os.unlink(os.path.join(self.tmpdir, name))
            except OSError:
                pass
        os.rmdir(self.tmpdir)

    def test_auto_pause_disabled_does_nothing(self) -> None:
        controller = MediaController()
        with patch.object(controller, "_discover_mpv_ipc_sockets") as mock_discover, \
             patch.object(controller, "_mute_remaining_audio") as mock_mute:
            controller.pause_media({"auto_pause_media": False})
            mock_discover.assert_not_called()
            mock_mute.assert_not_called()

    def test_mpv_ipc_pause_and_resume_skips_unrelated_events(self) -> None:
        sock_path = os.path.join(self.tmpdir, "mpv-test.sock")
        server = _FakeMpvServer(sock_path, initial_pause=False, idle_active=False)
        try:
            controller = MediaController()
            with patch.object(mpris, "HAS_DBUS", False), \
                 patch.object(mpris, "_PAUSE_SETTLE_SEC", 0), \
                 patch.object(controller, "_mute_remaining_audio"):
                controller.pause_media({"auto_pause_media": True, "mpv_ipc_sockets": [sock_path]})
                self.assertTrue(server.paused)
                self.assertEqual(controller.paused_mpv_sockets, [sock_path])

                controller.resume_media()
                self.assertFalse(server.paused)
                self.assertEqual(controller.paused_mpv_sockets, [])
        finally:
            server.close()

    def test_mpv_ipc_skips_already_paused_and_idle(self) -> None:
        paused_sock = os.path.join(self.tmpdir, "mpv-paused.sock")
        idle_sock = os.path.join(self.tmpdir, "mpv-idle.sock")
        paused_server = _FakeMpvServer(paused_sock, initial_pause=True, idle_active=False)
        idle_server = _FakeMpvServer(idle_sock, initial_pause=False, idle_active=True)
        try:
            controller = MediaController()
            with patch.object(mpris, "HAS_DBUS", False), \
                 patch.object(controller, "_mute_remaining_audio"):
                controller.pause_media({"auto_pause_media": True, "mpv_ipc_sockets": [paused_sock, idle_sock]})
                self.assertEqual(controller.paused_mpv_sockets, [])
                self.assertTrue(paused_server.paused)
                self.assertFalse(idle_server.paused)
        finally:
            paused_server.close()
            idle_server.close()

    def test_pipewire_per_stream_mute_ignores_pw_play_and_unmutes_only_muted_streams(self) -> None:
        nodes = [
            {
                "id": 91,
                "info": {
                    "state": "running",
                    "props": {
                        "media.class": "Stream/Output/Audio",
                        "application.name": "Stremio Enhanced",
                        "media.name": "Stremio Enhanced",
                    },
                },
            },
            {
                "id": 92,
                "info": {
                    "state": "running",
                    "props": {
                        "media.class": "Stream/Output/Audio",
                        "application.name": "pw-play",
                        "media.name": "audio-volume-change.oga",
                    },
                },
            },
            {
                "id": 93,
                "info": {
                    "state": "paused",
                    "props": {
                        "media.class": "Stream/Output/Audio",
                        "application.name": "Firefox",
                        "media.name": "YouTube",
                    },
                },
            },
            {
                "id": 94,
                "info": {
                    "state": "running",
                    "props": {
                        "media.class": "Stream/Output/Audio",
                        "application.name": "MutedApp",
                        "media.name": "MutedApp",
                    },
                },
            },
        ]

        controller = MediaController()
        controller._has_pw_dump = True
        controller._has_wpctl = True
        controller._has_pactl = False

        def fake_run(cmd, **kwargs):
            proc = MagicMock()
            proc.returncode = 0
            if cmd == ["pw-dump", "Node"]:
                proc.stdout = json.dumps(nodes)
            elif cmd == ["wpctl", "get-volume", "91"]:
                proc.stdout = "Volume: 1.00\n"
            elif cmd == ["wpctl", "get-volume", "94"]:
                proc.stdout = "Volume: 1.00 [MUTED]\n"
            else:
                proc.stdout = ""
            return proc

        with patch("core.mpris.subprocess.run", side_effect=fake_run) as mock_run:
            handled = controller._mute_active_pipewire_streams()
            self.assertTrue(handled)
            self.assertEqual(controller.muted_stream_ids, {91})
            mock_run.assert_any_call(["wpctl", "set-mute", "91", "1"], timeout=1)

            controller._unmute_streams()
            self.assertEqual(controller.muted_stream_ids, set())
            mock_run.assert_any_call(["wpctl", "set-mute", "91", "0"], timeout=1)

    def test_pipewire_no_active_streams_does_not_mute_master_sink(self) -> None:
        controller = MediaController()
        controller._has_pw_dump = True
        controller._has_wpctl = True
        controller._has_pactl = True

        proc = MagicMock()
        proc.returncode = 0
        proc.stdout = json.dumps([
            {
                "id": 50,
                "info": {
                    "state": "idle",
                    "props": {"media.class": "Stream/Output/Audio", "application.name": "Spotify"},
                },
            }
        ])

        with patch("core.mpris.subprocess.run", return_value=proc), \
             patch.object(controller, "_mute_master_audio") as mock_master:
            controller._mute_remaining_audio()
            mock_master.assert_not_called()
            self.assertEqual(controller.muted_stream_ids, set())

    def test_falls_back_to_pactl_and_then_master_sink(self) -> None:
        controller = MediaController()
        controller._has_pw_dump = False
        controller._has_wpctl = True
        controller._has_pactl = True

        pactl_output = """Sink Input #110
\tCorked: no
\tMute: no
\tProperties:
\t\tapplication.name = "Stremio Enhanced"
\t\tmedia.name = "Stremio Enhanced"

Sink Input #111
\tCorked: yes
\tMute: no
\tProperties:
\t\tapplication.name = "Firefox"
\t\tmedia.name = "Video"
"""

        def fake_pactl(cmd, **kwargs):
            proc = MagicMock()
            proc.returncode = 0
            proc.stdout = pactl_output if cmd == ["pactl", "list", "sink-inputs"] else ""
            return proc

        with patch("core.mpris.subprocess.run", side_effect=fake_pactl) as mock_run:
            controller._mute_remaining_audio()
            self.assertEqual(controller.muted_sink_input_ids, {110})
            mock_run.assert_any_call(["pactl", "set-sink-input-mute", "110", "1"], timeout=1)
            controller._unmute_streams()
            mock_run.assert_any_call(["pactl", "set-sink-input-mute", "110", "0"], timeout=1)

        # If both pw-dump and pactl fail, master sink fallback runs
        controller._has_pw_dump = False
        controller._has_pactl = False
        with patch.object(controller, "_mute_master_audio") as mock_master:
            controller._mute_remaining_audio()
            mock_master.assert_called_once()


if __name__ == "__main__":
    unittest.main()
