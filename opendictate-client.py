#!/usr/bin/env python3
"""
Command-Line Interface (CLI) client for OpenDictate.

Dispatches IPC commands (record, pause, cancel, send, toggle flags, open settings/wizard)
to the running background daemon via Unix Domain Socket, with offline fallback window launchers.
"""

import json
import os
import socket
import subprocess
import sys

# Allow running from the install directory or the repo root
_script_dir = os.path.dirname(os.path.abspath(__file__))
if _script_dir not in sys.path:
    sys.path.insert(0, _script_dir)

from core.ipc import SOCKET_PATH


def start_daemon() -> None:
    """Spawn opendictate-daemon.py detached in background."""
    daemon_path = os.path.join(_script_dir, "opendictate-daemon.py")
    if not os.path.exists(daemon_path):
        daemon_path = os.path.expanduser("~/.local/share/opendictate/opendictate-daemon.py")

    venv_py = os.path.expanduser("~/.local/share/opendictate/.venv/bin/python")
    py_exec = venv_py if os.path.exists(venv_py) else sys.executable

    args = [py_exec, "-u", daemon_path, "--force-start"]
    subprocess.Popen(
        args,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL
    )
    print("OpenDictate daemon started in background.")


def main() -> None:
    """Parse CLI arguments and dispatch command to OpenDictate daemon or open offline windows."""
    if "--start" in sys.argv or "start" in sys.argv:
        cmd = "start"
    elif "--quit" in sys.argv or "quit" in sys.argv:
        cmd = "quit"
    elif "--record" in sys.argv or "record" in sys.argv:
        cmd = "record"
    elif "--pause" in sys.argv or "pause" in sys.argv:
        cmd = "pause"
    elif "--cancel" in sys.argv or "cancel" in sys.argv:
        cmd = "cancel"
    elif "--send" in sys.argv or "send" in sys.argv:
        cmd = "send"
    elif "--finish-normal" in sys.argv or "finish-normal" in sys.argv:
        cmd = "finish-normal"
    elif "--finish-ai" in sys.argv or "finish-ai" in sys.argv:
        cmd = "finish-ai"
    elif "--toggle-bubble" in sys.argv:
        cmd = "toggle-bubble"
    elif "--toggle-record-send" in sys.argv:
        cmd = "toggle-record-send"
    elif "--cycle-model" in sys.argv:
        cmd = "cycle-model"
    elif "--toggle-ai" in sys.argv:
        cmd = "toggle-ai"
    elif "--toggle-autosend" in sys.argv:
        cmd = "toggle-autosend"
    elif "--send-enter" in sys.argv:
        cmd = "send-enter"
    elif "--send-message" in sys.argv:
        idx = sys.argv.index("--send-message")
        if len(sys.argv) < idx + 2:
            print("Usage: opendictate --send-message <text> [--send-mode paste|enter|auto]")
            sys.exit(1)
        text = sys.argv[idx + 1]
        mode = ""
        if "--send-mode" in sys.argv:
            m_idx = sys.argv.index("--send-mode")
            if len(sys.argv) < m_idx + 2 or sys.argv[m_idx + 1] not in ("paste", "enter", "auto"):
                print("Usage: opendictate --send-message <text> [--send-mode paste|enter|auto]")
                sys.exit(1)
            mode = sys.argv[m_idx + 1]
        cmd = f"send-message:{json.dumps({'text': text, 'mode': mode})}"
    elif "--set-send-mode" in sys.argv:
        idx = sys.argv.index("--set-send-mode")
        if len(sys.argv) >= idx + 2 and sys.argv[idx + 1] in ("paste", "enter", "auto"):
            cmd = f"set-send-mode:{sys.argv[idx + 1]}"
        else:
            print("Usage: opendictate --set-send-mode <paste|enter|auto>")
            sys.exit(1)
    elif "--toggle-realtime" in sys.argv:
        cmd = "toggle-realtime"
    elif "--retry-cloud" in sys.argv:
        cmd = "retry-cloud"
    elif "--use-local" in sys.argv:
        cmd = "use-local"
    elif "--set-config" in sys.argv:
        idx = sys.argv.index("--set-config")
        if len(sys.argv) >= idx + 3:
            key = sys.argv[idx + 1]
            val = sys.argv[idx + 2]
            cmd = f"set-config:{key}:{val}"
        else:
            print("Usage: opendictate --set-config <key> <value>")
            sys.exit(1)
    elif "--save-profile" in sys.argv:
        idx = sys.argv.index("--save-profile")
        if len(sys.argv) >= idx + 4:
            app_class = sys.argv[idx + 1]
            prompt = sys.argv[idx + 2]
            vision = sys.argv[idx + 3].lower() in ["true", "1", "yes"]
            payload = json.dumps({"app_class": app_class, "system_prompt": prompt, "enable_vision": vision})
            cmd = f"save-profile:{payload}"
        elif len(sys.argv) >= idx + 2:
            payload = sys.argv[idx + 1]
            cmd = f"save-profile:{payload}"
        else:
            print("Usage: opendictate --save-profile <app_class> <system_prompt> <enable_vision>")
            sys.exit(1)
    elif "--delete-profile" in sys.argv:
        idx = sys.argv.index("--delete-profile")
        if len(sys.argv) >= idx + 2:
            app_class = sys.argv[idx + 1]
            cmd = f"delete-profile:{app_class}"
        else:
            print("Usage: opendictate --delete-profile <app_class>")
            sys.exit(1)
    elif "--set-json" in sys.argv:
        idx = sys.argv.index("--set-json")
        if len(sys.argv) >= idx + 2:
            json_str = sys.argv[idx + 1]
            cmd = f"set-json:{json_str}"
        else:
            print("Usage: opendictate --set-json '<json>'")
            sys.exit(1)
    elif "--tui" in sys.argv or "tui" in sys.argv:
        try:
            from ui.settings_tui import run_tui
            run_tui()
            sys.exit(0)
        except Exception as e:
            print(f"Error launching TUI settings: {e}. Falling back to GTK/socket...")
            cmd = "settings"
    elif "--settings" in sys.argv or "settings" in sys.argv or "--settings-gtk" in sys.argv:
        cmd = "settings"
    elif "--wizard-tui" in sys.argv:
        try:
            from ui.wizard_tui import run_wizard
            run_wizard()
            sys.exit(0)
        except Exception as e:
            print(f"Error launching TUI wizard: {e}. Falling back to GTK/socket...")
            cmd = "wizard"
    elif "--wizard" in sys.argv or "wizard" in sys.argv or "--wizard-gtk" in sys.argv:
        cmd = "wizard"
    elif "--toggle-autostart" in sys.argv:
        autostart_path = os.path.expanduser("~/.config/autostart/opendictate.desktop")
        if os.path.exists(autostart_path):
            config_manager.set_autostart_enabled(False)
            print("Autostart disabled.")
        else:
            config_manager.set_autostart_enabled(True)
            print("Autostart enabled.")
        sys.exit(0)
    elif "--set-bar-position" in sys.argv:
        idx = sys.argv.index("--set-bar-position")
        if len(sys.argv) >= idx + 2:
            target_pos = sys.argv[idx + 1].lower()
            shell_path = os.path.expanduser("~/.config/omarchy/shell.json")
            if os.path.exists(shell_path) and target_pos in ["left", "center", "right"]:
                try:
                    with open(shell_path, "r") as f:
                        data = json.load(f)
                    bar = data.setdefault("bar", {}).setdefault("layout", {})
                    for section in ["left", "center", "right"]:
                        items = bar.setdefault(section, [])
                        bar[section] = [it for it in items if not (isinstance(it, dict) and it.get("id") == "com.kirulab.opendictate")]
                    if target_pos == "left":
                        bar["left"].append({"id": "com.kirulab.opendictate"})
                    elif target_pos == "center":
                        bar["center"].append({"id": "com.kirulab.opendictate"})
                    else:
                        bar["right"].insert(0, {"id": "com.kirulab.opendictate"})
                    with open(shell_path, "w") as f:
                        json.dump(data, f, indent=2)
                    print(f"Widget moved to '{target_pos}' in shell.json.")
                    subprocess.run(["omarchy-shell", "shell", "rescanPlugins"], capture_output=True)
                except Exception as e:
                    print(f"Error updating shell.json: {e}")
            sys.exit(0)
    elif "--check-updates" in sys.argv or "check-updates" in sys.argv:
        cmd = "check-updates"
    elif "--update" in sys.argv or "update" in sys.argv:
        cmd = "update-dialog"
    elif "--status" in sys.argv or "status" in sys.argv or "--dbus-status" in sys.argv:
        try:
            res = subprocess.run([
                "gdbus", "call", "--session",
                "--dest", "org.kirulab.OpenDictate",
                "--object-path", "/org/kirulab/OpenDictate",
                "--method", "org.kirulab.OpenDictate.GetStatus"
            ], capture_output=True, text=True, timeout=2.0)
            if res.returncode == 0:
                print(res.stdout.strip())
            else:
                print(f"Error querying D-Bus status: {res.stderr.strip()}")
        except Exception as e:
            print(f"Error querying D-Bus: {e}")
        sys.exit(0)
    elif "--dbus-reserve" in sys.argv:
        idx = sys.argv.index("--dbus-reserve")
        app_name = sys.argv[idx + 1] if len(sys.argv) > idx + 1 and not sys.argv[idx + 1].startswith("-") else "CLI Test"
        hide_bubble = "--hide-bubble" in sys.argv
        arg = f"{{'app_name': <'{app_name}'>, 'hide_bubble': <{str(hide_bubble).lower()}>}}"
        try:
            res = subprocess.run([
                "gdbus", "call", "--session",
                "--dest", "org.kirulab.OpenDictate",
                "--object-path", "/org/kirulab/OpenDictate",
                "--method", "org.kirulab.OpenDictate.ReserveCaptureSession",
                arg
            ], capture_output=True, text=True, timeout=2.0)
            print(res.stdout.strip() if res.returncode == 0 else res.stderr.strip())
        except Exception as e:
            print(f"Error: {e}")
        sys.exit(0)
    elif "--dbus-release" in sys.argv:
        idx = sys.argv.index("--dbus-release")
        sid = sys.argv[idx + 1] if len(sys.argv) > idx + 1 else ""
        arg = f"'{sid}'"
        try:
            res = subprocess.run([
                "gdbus", "call", "--session",
                "--dest", "org.kirulab.OpenDictate",
                "--object-path", "/org/kirulab/OpenDictate",
                "--method", "org.kirulab.OpenDictate.ReleaseReservedSession",
                arg
            ], capture_output=True, text=True, timeout=2.0)
            print("Session released." if res.returncode == 0 else res.stderr.strip())
        except Exception as e:
            print(f"Error: {e}")
        sys.exit(0)
    elif "--dbus-monitor" in sys.argv:
        print("Monitoring org.kirulab.OpenDictate D-Bus signals (Ctrl+C to quit)...")
        try:
            subprocess.run([
                "gdbus", "monitor", "--session",
                "--dest", "org.kirulab.OpenDictate"
            ])
        except KeyboardInterrupt:
            pass
        sys.exit(0)
    else:
        print("Usage: opendictate [--start|--quit|--record|--pause|--cancel|--send|--send-message <text> [--send-mode paste|enter|auto]|--send-enter|--set-send-mode <paste|enter|auto>|--status|--dbus-reserve|--dbus-release|--dbus-monitor|--finish-normal|--finish-ai|--settings|--settings-gtk|--wizard|--wizard-gtk|--check-updates|--update|--toggle-bubble|--toggle-record-send|--toggle-ai|--toggle-autosend|--toggle-realtime|--cycle-model]")
        sys.exit(0)

    if cmd == "start":
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(0.5)
            s.connect(SOCKET_PATH)
            s.close()
            print("OpenDictate daemon is already running.")
            sys.exit(0)
        except Exception:
            start_daemon()
            sys.exit(0)

    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(SOCKET_PATH)
        s.sendall(cmd.encode('utf-8'))
        s.close()
    except Exception as e:
        if cmd == "quit":
            print("OpenDictate daemon is already offline.")
            sys.exit(0)
        elif cmd in ("record", "toggle-record-send"):
            print("OpenDictate daemon is offline. Starting daemon...")
            start_daemon()
            sys.exit(0)
        elif cmd == "settings":
            try:
                from ui.settings_tui import run_tui
                run_tui()
                sys.exit(0)
            except Exception:
                try:
                    import gi
                    gi.require_version('Gtk', '3.0')
                    from gi.repository import Gtk
                    from opendictate_config_ui import ConfigWindow
                    from core.config import CONFIG_PATH
                    db = os.path.expanduser("~/.local/share/opendictate/opendictate.db")
                    win = ConfigWindow(db, CONFIG_PATH)
                    win.connect("destroy", Gtk.main_quit)
                    Gtk.main()
                    sys.exit(0)
                except Exception as ex:
                    print(f"Error opening settings window: {ex}")
                    sys.exit(1)
        elif cmd == "wizard":
            try:
                from ui.wizard_tui import run_wizard
                run_wizard()
                sys.exit(0)
            except Exception:
                try:
                    import gi
                    gi.require_version('Gtk', '3.0')
                    from gi.repository import Gtk
                    from ui.wizard import FirstRunWizard
                    from core.config import ConfigManager
                    cm = ConfigManager()
                    win = FirstRunWizard(cm, on_finish=cm.save_config)
                    win.connect("destroy", Gtk.main_quit)
                    Gtk.main()
                    sys.exit(0)
                except Exception as ex:
                    print(f"Error opening wizard window: {ex}")
                    sys.exit(1)
        elif cmd in ("check-updates", "update-dialog"):
            try:
                import gi
                gi.require_version('Gtk', '3.0')
                from gi.repository import Gtk
                from core.config import ConfigManager
                from core.updater import check_for_updates
                from ui.update_dialog import show_update_dialog
                cm = ConfigManager()
                cfg = cm.load_config()

                def _on_found(uinfo):
                    win = show_update_dialog(cfg, cm, uinfo)
                    win.connect("destroy", Gtk.main_quit)

                def _on_latest():
                    print("OpenDictate is already up to date.")
                    sys.exit(0)

                def _on_err(err):
                    print(f"Error checking updates: {err}")
                    sys.exit(1)

                check_for_updates(cfg, cm, force=True, on_update_found=_on_found, on_up_to_date=_on_latest, on_error=_on_err)
                Gtk.main()
                sys.exit(0)
            except Exception as ex:
                print(f"Error checking updates offline: {ex}")
                sys.exit(1)
        print(f"Error connecting to daemon: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
