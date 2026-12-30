"""
Media playback control module for OpenDictate.

Pauses active media players during voice recording via:
1. MPRIS2 D-Bus interfaces (Spotify, Firefox, VLC, mpv with mpv-mpris, etc.)
2. mpv JSON IPC sockets (embedded libmpv / standalone mpv exposing input-ipc-server)
3. Per-stream PipeWire/PulseAudio muting (or master sink fallback if unavailable)

Resumes only the players paused by OpenDictate and unmutes only streams muted by OpenDictate.
"""

import glob
import json
import logging
import os
import re
import shutil
import socket
import stat
import subprocess
import time
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    import dbus
    HAS_DBUS = True
except ImportError:
    HAS_DBUS = False


_IGNORED_STREAM_KEYWORDS = ("pw-play", "paplay", "canberra", "opendictate")
_MPV_IPC_TIMEOUT_SEC = 0.2
_PAUSE_SETTLE_SEC = 0.12


def _is_ignored_stream(name: str, media_name: str = "") -> bool:
    """Return True for short feedback sound streams emitted by OpenDictate/desktop cues."""
    combined = f"{name} {media_name}".lower()
    return any(keyword in combined for keyword in _IGNORED_STREAM_KEYWORDS)


class MediaController:
    """Manages MPRIS2 D-Bus, mpv JSON IPC pause/resume, and fallback audio stream muting."""

    def __init__(self) -> None:
        self.paused_players: List[str] = []
        self.paused_mpv_sockets: List[str] = []
        self.muted_stream_ids: Set[int] = set()
        self.muted_sink_input_ids: Set[int] = set()
        self.master_muted: bool = False
        self._has_wpctl = shutil.which("wpctl") is not None
        self._has_pw_dump = shutil.which("pw-dump") is not None
        self._has_pactl = shutil.which("pactl") is not None

    def pause_media(self, config: Dict[str, Any]) -> None:
        """Pause active media players and mute remaining unpaused audio streams.

        Args:
            config: Application configuration dictionary.
        """
        if not config.get("auto_pause_media", True):
            return

        self.paused_players.clear()
        self.paused_mpv_sockets.clear()
        self.muted_stream_ids.clear()
        self.muted_sink_input_ids.clear()

        # Step 1: Semantic MPRIS2 Pause via D-Bus
        if HAS_DBUS:
            try:
                bus = dbus.SessionBus()
                for service in bus.list_names():
                    service_name = str(service)
                    if service_name.startswith("org.mpris.MediaPlayer2"):
                        self._try_pause_mpris_service(bus, service_name)
            except Exception as e:
                logging.error(f"D-Bus error while querying MPRIS services: {e}")
        else:
            logging.warning("python-dbus is not installed. Skipping MPRIS pause.")

        # Step 2: Semantic mpv JSON IPC Pause (for mpv/embedded libmpv without MPRIS)
        for sock_path in self._discover_mpv_ipc_sockets(config):
            self._try_pause_mpv_socket(sock_path)

        # Allow PipeWire/PulseAudio a brief moment to reflect paused streams as idle/corked
        if self.paused_players or self.paused_mpv_sockets:
            time.sleep(_PAUSE_SETTLE_SEC)

        # Step 3: Mute only remaining active streams, falling back to master sink if needed
        self._mute_remaining_audio()

    def _try_pause_mpris_service(self, bus: Any, service: str) -> None:
        """Attempt to pause a single MPRIS2 service with fallbacks.

        Args:
            bus: D-Bus session bus.
            service: Service name (e.g. 'org.mpris.MediaPlayer2.mpv').
        """
        try:
            player = bus.get_object(service, "/org/mpris/MediaPlayer2")
            props_iface = dbus.Interface(player, "org.freedesktop.DBus.Properties")
            player_iface = dbus.Interface(player, "org.mpris.MediaPlayer2.Player")

            is_playing = False
            try:
                status = str(props_iface.Get("org.mpris.MediaPlayer2.Player", "PlaybackStatus")).lower()
                is_playing = (status == "playing")
            except Exception:
                try:
                    can_pause = bool(props_iface.Get("org.mpris.MediaPlayer2.Player", "CanPause"))
                    is_playing = can_pause
                except Exception:
                    is_playing = False

            if is_playing:
                paused_successfully = False
                try:
                    player_iface.Pause()
                    paused_successfully = True
                except Exception as pause_err:
                    logging.debug(f"Pause() failed on {service}, attempting PlayPause(): {pause_err}")
                    try:
                        player_iface.PlayPause()
                        paused_successfully = True
                    except Exception as pp_err:
                        logging.warning(f"Failed to pause MPRIS player {service}: {pp_err}")

                if paused_successfully:
                    self.paused_players.append(service)
                    logging.info(f"Media automatically paused via MPRIS: {service}")
        except Exception as e:
            logging.debug(f"Could not inspect or control MPRIS service {service}: {e}")

    def _discover_mpv_ipc_sockets(self, config: Dict[str, Any]) -> List[str]:
        """Discover live UNIX domain sockets for mpv JSON IPC control."""
        patterns: List[str] = []

        configured = config.get("mpv_ipc_sockets", [])
        if isinstance(configured, list):
            for item in configured:
                if isinstance(item, str) and item.strip():
                    patterns.append(os.path.expanduser(item.strip()))

        xdg_runtime = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        patterns.extend([
            os.path.join(xdg_runtime, "stremio-enhanced-mpv.sock"),
            "/tmp/stremio-enhanced-mpv.sock",
            os.path.join(xdg_runtime, "mpv*.sock"),
            "/tmp/mpv*.sock",
            "/tmp/mpvsocket*",
        ])

        seen: Set[str] = set()
        sockets: List[str] = []
        for pattern in patterns:
            matches = glob.glob(pattern) if any(ch in pattern for ch in "*?[") else [pattern]
            for path in matches:
                try:
                    if not os.path.exists(path):
                        continue
                    mode = os.stat(path).st_mode
                    if not stat.S_ISSOCK(mode):
                        continue
                    real = os.path.realpath(path)
                    if real in seen:
                        continue
                    seen.add(real)
                    sockets.append(path)
                except OSError:
                    continue

        return sockets

    def _mpv_ipc_request(self, sock_path: str, command: List[Any], request_id: int = 1) -> Optional[Dict[str, Any]]:
        """Send a single JSON IPC command to an mpv socket and return its matching response."""
        payload = (json.dumps({"command": command, "request_id": request_id}) + "\n").encode("utf-8")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(_MPV_IPC_TIMEOUT_SEC)
                sock.connect(sock_path)
                sock.sendall(payload)

                buf = b""
                for _ in range(64):
                    while b"\n" not in buf:
                        chunk = sock.recv(4096)
                        if not chunk:
                            return None
                        buf += chunk
                        if len(buf) > 65536:
                            return None
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    try:
                        msg = json.loads(line.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError:
                        continue
                    if isinstance(msg, dict) and msg.get("request_id") == request_id:
                        return msg
        except OSError as e:
            logging.debug(f"mpv IPC connection failed for {sock_path}: {e}")
        return None

    def _try_pause_mpv_socket(self, sock_path: str) -> None:
        """Pause an active mpv instance over JSON IPC if it is loaded and currently playing."""
        idle_resp = self._mpv_ipc_request(sock_path, ["get_property", "idle-active"], request_id=1)
        if idle_resp and idle_resp.get("error") == "success" and idle_resp.get("data") is True:
            return

        pause_resp = self._mpv_ipc_request(sock_path, ["get_property", "pause"], request_id=2)
        if not pause_resp or pause_resp.get("error") != "success":
            return

        if pause_resp.get("data") is False:
            set_resp = self._mpv_ipc_request(sock_path, ["set_property", "pause", True], request_id=3)
            if set_resp and set_resp.get("error") == "success":
                self.paused_mpv_sockets.append(sock_path)
                logging.info(f"Media automatically paused via mpv IPC: {sock_path}")

    def _mute_remaining_audio(self) -> None:
        """Mute any remaining active output streams, falling back to master sink if needed."""
        if self._mute_active_pipewire_streams():
            return
        if self._mute_active_pulse_sink_inputs():
            return
        self._mute_master_audio()

    def _mute_active_pipewire_streams(self) -> bool:
        """Mute active PipeWire Stream/Output/Audio nodes via pw-dump + wpctl.

        Returns:
            True if PipeWire stream inspection succeeded (even if 0 streams needed muting).
        """
        if not (self._has_pw_dump and self._has_wpctl):
            return False

        try:
            proc = subprocess.run(
                ["pw-dump", "Node"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return False
            nodes = json.loads(proc.stdout)
            if not isinstance(nodes, list):
                return False
        except Exception as e:
            logging.debug(f"pw-dump stream inspection failed: {e}")
            return False

        for node in nodes:
            if not isinstance(node, dict):
                continue
            node_id = node.get("id")
            info = node.get("info") or {}
            props = info.get("props") or {}
            if not isinstance(node_id, int):
                continue
            if props.get("media.class") != "Stream/Output/Audio":
                continue
            if info.get("state") != "running":
                continue

            name = str(props.get("application.name") or props.get("node.name") or "")
            media_name = str(props.get("media.name") or "")
            if _is_ignored_stream(name, media_name):
                continue

            try:
                vol_proc = subprocess.run(
                    ["wpctl", "get-volume", str(node_id)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=1,
                )
                if vol_proc.returncode == 0 and "[MUTED]" not in vol_proc.stdout:
                    mute_proc = subprocess.run(["wpctl", "set-mute", str(node_id), "1"], timeout=1)
                    if mute_proc.returncode == 0:
                        self.muted_stream_ids.add(node_id)
                        logging.info(f"Active PipeWire stream muted as fallback: {name or node_id} (id={node_id})")
            except Exception as e:
                logging.debug(f"Error muting PipeWire stream {node_id}: {e}")

        return True

    def _parse_pactl_sink_inputs(self, output: str) -> List[Tuple[int, bool, bool, str, str]]:
        """Parse `pactl list sink-inputs` into (id, corked, muted, app_name, media_name) tuples."""
        entries: List[Tuple[int, bool, bool, str, str]] = []
        current_id: Optional[int] = None
        corked = False
        muted = False
        app_name = ""
        media_name = ""

        def flush() -> None:
            if current_id is not None:
                entries.append((current_id, corked, muted, app_name, media_name))

        for raw_line in output.splitlines():
            line = raw_line.strip()
            match = re.match(r"^Sink Input #(\d+)$", line)
            if match:
                flush()
                current_id = int(match.group(1))
                corked = False
                muted = False
                app_name = ""
                media_name = ""
                continue
            if current_id is None:
                continue
            if line.startswith("Corked:"):
                corked = line.split(":", 1)[1].strip().lower() == "yes"
            elif line.startswith("Mute:"):
                muted = line.split(":", 1)[1].strip().lower() == "yes"
            elif line.startswith("application.name ="):
                app_name = line.split("=", 1)[1].strip().strip('"')
            elif line.startswith("media.name ="):
                media_name = line.split("=", 1)[1].strip().strip('"')

        flush()
        return entries

    def _mute_active_pulse_sink_inputs(self) -> bool:
        """Mute active uncorked PulseAudio sink inputs via pactl.

        Returns:
            True if sink-input inspection succeeded (even if 0 inputs needed muting).
        """
        if not self._has_pactl:
            return False

        try:
            proc = subprocess.run(
                ["pactl", "list", "sink-inputs"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1,
            )
            if proc.returncode != 0:
                return False
        except Exception as e:
            logging.debug(f"pactl list sink-inputs failed: {e}")
            return False

        for sink_input_id, corked, muted, app_name, media_name in self._parse_pactl_sink_inputs(proc.stdout):
            if corked or muted or _is_ignored_stream(app_name, media_name):
                continue
            try:
                mute_proc = subprocess.run(["pactl", "set-sink-input-mute", str(sink_input_id), "1"], timeout=1)
                if mute_proc.returncode == 0:
                    self.muted_sink_input_ids.add(sink_input_id)
                    logging.info(
                        f"Active sink input muted as fallback: {app_name or sink_input_id} (id={sink_input_id})"
                    )
            except Exception as e:
                logging.debug(f"Error muting sink input {sink_input_id}: {e}")

        return True

    def _mute_master_audio(self) -> None:
        """Mute the master audio output sink as a last-resort fallback."""
        if self._has_wpctl:
            try:
                proc = subprocess.run(
                    ["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=1,
                )
                if proc.returncode == 0:
                    if "[MUTED]" not in proc.stdout:
                        subprocess.run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1"], timeout=1)
                        self.master_muted = True
                        logging.info("Master audio sink muted as recording fallback.")
                return
            except Exception as e:
                logging.debug(f"Error muting master sink via wpctl: {e}")

        if self._has_pactl:
            try:
                subprocess.run(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "1"], timeout=1)
                self.master_muted = True
                logging.info("Master audio sink muted via pactl.")
            except Exception as e:
                logging.debug(f"Error muting sink via pactl: {e}")

    def _unmute_streams(self) -> None:
        """Unmute any PipeWire streams or PulseAudio sink inputs muted by OpenDictate."""
        if self._has_wpctl and self.muted_stream_ids:
            for node_id in sorted(self.muted_stream_ids):
                try:
                    subprocess.run(["wpctl", "set-mute", str(node_id), "0"], timeout=1)
                    logging.info(f"PipeWire stream unmuted (id={node_id}).")
                except Exception as e:
                    logging.warning(f"Error unmuting PipeWire stream {node_id}: {e}")
        self.muted_stream_ids.clear()

        if self._has_pactl and self.muted_sink_input_ids:
            for sink_input_id in sorted(self.muted_sink_input_ids):
                try:
                    subprocess.run(["pactl", "set-sink-input-mute", str(sink_input_id), "0"], timeout=1)
                    logging.info(f"PulseAudio sink input unmuted (id={sink_input_id}).")
                except Exception as e:
                    logging.warning(f"Error unmuting sink input {sink_input_id}: {e}")
        self.muted_sink_input_ids.clear()

    def _unmute_master_audio(self) -> None:
        """Unmute the master audio output sink if muted by OpenDictate."""
        if self.master_muted:
            if self._has_wpctl:
                try:
                    subprocess.run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0"], timeout=1)
                    logging.info("Master audio sink unmuted.")
                except Exception as e:
                    logging.warning(f"Error unmuting master sink via wpctl: {e}")
            elif self._has_pactl:
                try:
                    subprocess.run(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "0"], timeout=1)
                    logging.info("Master audio sink unmuted via pactl.")
                except Exception as e:
                    logging.warning(f"Error unmuting master sink via pactl: {e}")
            self.master_muted = False

    def resume_media(self) -> None:
        """Restore muted streams/sink and resume playback for paused media players."""
        # Step 1: Unmute streams and master sink first so playback resumes without clipping
        self._unmute_streams()
        self._unmute_master_audio()

        # Step 2: Resume mpv JSON IPC players
        for sock_path in self.paused_mpv_sockets:
            resp = self._mpv_ipc_request(sock_path, ["set_property", "pause", False], request_id=4)
            if resp and resp.get("error") == "success":
                logging.info(f"Media automatically resumed via mpv IPC: {sock_path}")
            else:
                logging.warning(f"Error resuming mpv IPC player: {sock_path}")
        self.paused_mpv_sockets.clear()

        # Step 3: Resume MPRIS2 players
        if HAS_DBUS and self.paused_players:
            try:
                bus = dbus.SessionBus()
                for service in self.paused_players:
                    try:
                        player = bus.get_object(service, "/org/mpris/MediaPlayer2")
                        player_iface = dbus.Interface(player, "org.mpris.MediaPlayer2.Player")
                        try:
                            player_iface.Play()
                        except Exception:
                            player_iface.PlayPause()
                        logging.info(f"Media automatically resumed: {service}")
                    except Exception as e:
                        logging.warning(f"Error resuming MPRIS player {service}: {e}")
            except Exception as e:
                logging.error(f"D-Bus error while resuming media: {e}")

        self.paused_players.clear()
