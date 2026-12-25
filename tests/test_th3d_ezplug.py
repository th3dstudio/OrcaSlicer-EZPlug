"""Automated tests for th3d_ezplug.py (mocked OrcaSlicer + local HTTP servers)."""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import types
import unittest
import urllib.parse
import zipfile
from unittest import mock

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PLUGIN_DIR not in sys.path:
    sys.path.insert(0, PLUGIN_DIR)


def _install_mock_orca() -> types.ModuleType:
    orca = types.ModuleType("orca")

    class _Base:
        pass

    class _PrinterAgentBase:
        def __init__(self) -> None:
            self._cfg = "{}"

        def get_config(self) -> str:
            return self._cfg

        def save_config(self, raw: str) -> bool:
            json.loads(raw)
            self._cfg = raw
            return True

    class _AgentInfo:
        def __init__(self, agent_id: str = "", name: str = "", version: str = "", description: str = "") -> None:
            self.id = agent_id
            self.name = name
            self.version = version
            self.description = description

    class _ScriptBase:
        def __init__(self) -> None:
            self._cfg = "{}"

        def get_config(self) -> str:
            return self._cfg

        def save_config(self, raw: str) -> bool:
            self._cfg = raw
            return True

    class _ExecutionResult:
        @staticmethod
        def success(msg: str = "") -> dict:
            return {"ok": True, "msg": msg}

    class _LifecycleEvent:
        PresetSelected = "PresetSelected"
        DeviceSelected = "DeviceSelected"

    class _NotificationLevel:
        RegularNotificationLevel = "regular"
        HintNotificationLevel = "hint"
        PrintInfoNotificationLevel = "print_info"
        PrintInfoShortNotificationLevel = "print_info_short"

    class _Handle:
        def __init__(self) -> None:
            self.open = True
            self.posted: list[dict] = []

        def post(self, data: dict) -> None:
            self.posted.append(data)

        def show(self) -> None:
            self.open = True

        def close(self) -> None:
            self.open = False

        def is_open(self) -> bool:
            return self.open

    class _Ui:
        WINDOW_MODELESS = 0
        WINDOW_MODAL = 1
        NotificationLevel = _NotificationLevel

        def __init__(self) -> None:
            self.messages: list[dict] = []
            self.notifications: list[dict] = []
            self.message_handler = None
            self.window_handler = None

        def message(self, text: str, title: str = "", buttons: str = "ok", icon: str = "info") -> str:
            self.messages.append({"text": text, "title": title, "buttons": buttons, "icon": icon})
            if self.message_handler:
                return self.message_handler(text, title, buttons, icon)
            return "ok"

        def create_window(self, html: str, title: str = "", width: int = 820, height: int = 600,
                          on_message=None, on_close=None, style: int = 0, on_submit=None):
            if self.window_handler:
                return self.window_handler(
                    html=html, title=title, width=width, height=height,
                    on_message=on_message, on_close=on_close, style=style, on_submit=on_submit,
                )
            return _Handle()

        def create_dock_panel(self, **kwargs):
            return _Handle()

        def push_notification(self, level, text: str, hyper_text: str = "", on_click=None):
            self.notifications.append({"level": level, "text": text})

    class _Preset:
        def __init__(self, values: dict[str, str]) -> None:
            self._values = values

        def config_value(self, key: str):
            return self._values.get(key)

    class _Printers:
        def __init__(self) -> None:
            self.selected_name = "Voron 2.4"
            self.presets: dict[str, _Preset] = {}

        def get_selected_preset_name(self) -> str:
            return self.selected_name

        def get_selected_preset(self):
            return self.presets.get(self.selected_name)

        def find_preset(self, name: str):
            return self.presets.get(name)

        def preset_names(self) -> list[str]:
            return list(self.presets.keys())

    class _Bundle:
        def __init__(self) -> None:
            self.printers = _Printers()

        def current_printer_preset(self):
            return self.printers.get_selected_preset()

        def full_config_value(self, key: str):
            p = self.current_printer_preset()
            return p.config_value(key) if p else None

    class _Host:
        def __init__(self) -> None:
            self.ui = _Ui()
            self._bundle = _Bundle()

        def preset_bundle(self):
            return self._bundle

    orca.base = _Base
    orca.printer_agent = types.SimpleNamespace(PrinterAgentBase=_PrinterAgentBase, AgentInfo=_AgentInfo)
    orca.script = types.SimpleNamespace(ScriptPluginCapabilityBase=_ScriptBase)
    orca.host = _Host()
    orca.LifecycleEvent = _LifecycleEvent
    orca.ExecutionResult = _ExecutionResult
    orca.plugin = lambda cls: cls
    orca.register_capability = lambda cls: None
    orca.request_permissions = lambda **kwargs: True
    orca._Preset = _Preset
    orca._Handle = _Handle

    sys.modules["orca"] = orca
    return orca


ORCA = _install_mock_orca()
import th3d_ezplug as ez  # noqa: E402


# ---------------------------------------------------------------------------
# Mock HTTP Servers
# ---------------------------------------------------------------------------


class _HttpMock:
    def __init__(self, handler_cls) -> None:
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.host, self.port = self.server.server_address
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)


class _PlugState:
    def __init__(self, power: str = "OFF", label: str = "TH3D EZPlug", watts: float = 42.0) -> None:
        self.power = power
        self.label = label
        self.watts = watts
        self.commands: list[str] = []


def _plug_server(state: _PlugState) -> _HttpMock:
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            cmnd = (qs.get("cmnd") or [""])[0]
            state.commands.append(cmnd)
            low = cmnd.lower()
            if low.startswith("status"):
                payload = {
                    "Status": {"DeviceName": state.label, "FriendlyName": [state.label]},
                    "StatusNET": {"Hostname": "ezplug-001"},
                    "StatusFWR": {"Version": "13.4.0(ezhome)"},
                    "StatusSTS": {"POWER": state.power},
                    "StatusSNS": {"ENERGY": {"Power": state.watts}},
                }
            elif "on" in low:
                state.power = "ON"
                payload = {"POWER": "ON"}
            elif "off" in low:
                state.power = "OFF"
                payload = {"POWER": "OFF"}
            else:
                payload = {"POWER": state.power}
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    return _HttpMock(Handler)


class _KlipperState:
    def __init__(self) -> None:
        self.online = True
        self.state = "ready"
        self.state_message = ""
        self.print_state = "standby"
        self.nozzle_c = 25.0
        self.bed_c = 24.0
        self.job_name = ""
        self.progress = 0.0
        self.uploads: list[dict] = []
        self.started: list[str] = []


def _klipper_server(state: _KlipperState) -> _HttpMock:
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _json(self, code: int, obj: dict):
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if not state.online:
                self.connection.close()
                return
            if self.path.startswith("/printer/info"):
                return self._json(200, {"result": {"state": state.state, "state_message": state.state_message}})
            if self.path.startswith("/printer/objects/query"):
                return self._json(200, {"result": {"status": {
                    "print_stats": {"state": state.print_state, "filename": state.job_name},
                    "extruder": {"temperature": state.nozzle_c, "target": 0.0},
                    "heater_bed": {"temperature": state.bed_c, "target": 0.0},
                    "display_status": {"progress": state.progress},
                }}})
            return self._json(404, {})

        def do_POST(self):
            if not state.online:
                self.connection.close()
                return
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length)
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/server/files/upload":
                text = body.decode("latin1")
                fname = text.split('filename="', 1)[1].split('"', 1)[0]
                auto_print = 'name="print"' in text
                state.uploads.append({"filename": fname, "auto_print": auto_print})
                return self._json(201, {"item": {"path": fname}})
            if parsed.path == "/printer/print/start":
                fname = (urllib.parse.parse_qs(parsed.query).get("filename") or [""])[0]
                state.started.append(fname)
                return self._json(200, {"result": "ok"})
            return self._json(404, {})

    return _HttpMock(Handler)


class _OctoState:
    def __init__(self) -> None:
        self.online = True
        self.operational = True
        self.printing = False
        self.paused = False
        self.error = False
        self.nozzle_c = 26.0
        self.bed_c = 25.0
        self.job_name = ""
        self.completion = 0.0
        self.uploads: list[dict] = []
        self.started: list[str] = []


def _octoprint_server(state: _OctoState) -> _HttpMock:
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _json(self, code: int, obj: dict):
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if not state.online:
                self.connection.close()
                return
            if self.path.startswith("/api/version"):
                return self._json(200, {"api": "0.1", "server": "1.9.3"})
            if self.path.startswith("/api/printer"):
                return self._json(200, {
                    "state": {
                        "text": "Printing" if state.printing else "Operational",
                        "flags": {
                            "operational": state.operational,
                            "printing": state.printing,
                            "paused": state.paused,
                            "error": state.error,
                        },
                    },
                    "temperature": {
                        "tool0": {"actual": state.nozzle_c, "target": 0.0},
                        "bed": {"actual": state.bed_c, "target": 0.0},
                    },
                })
            if self.path.startswith("/api/job"):
                return self._json(200, {
                    "job": {"file": {"name": state.job_name}},
                    "progress": {"completion": state.completion},
                })
            return self._json(404, {})

        def do_POST(self):
            if not state.online:
                self.connection.close()
                return
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length)
            if self.path == "/api/files/local":
                text = body.decode("latin1")
                fname = text.split('filename="', 1)[1].split('"', 1)[0]
                auto_print = 'name="print"\r\n\r\ntrue' in text
                state.uploads.append({"filename": fname, "auto_print": auto_print})
                return self._json(201, {"files": {"local": {"path": fname}}})
            if self.path.startswith("/api/files/local/"):
                fname = urllib.parse.unquote(self.path[len("/api/files/local/"):])
                payload = json.loads(body.decode("utf-8"))
                if payload.get("command") == "select" and payload.get("print"):
                    state.started.append(fname)
                return self._json(204, {})
            return self._json(404, {})

    return _HttpMock(Handler)


class _JobParams:
    def __init__(self, **kw) -> None:
        self.project_name = kw.get("project_name", "part")
        self.task_name = kw.get("task_name", "")
        self.dst_file = kw.get("dst_file", "")
        self.filename = kw.get("filename", "")
        self.dev_id = kw.get("dev_id", "p1")
        self.dev_ip = kw.get("dev_ip", "")
        self.host = kw.get("host", "")
        self.port = kw.get("port", "")
        self.use_ssl = kw.get("use_ssl", False)
        self.password = kw.get("password", "")
        self.ftp_folder = kw.get("ftp_folder", "")
        self.plate_index = kw.get("plate_index", 1)


# ---------------------------------------------------------------------------
# Test Suites
# ---------------------------------------------------------------------------


class TestSettingsAndProfiles(unittest.TestCase):
    def setUp(self) -> None:
        ORCA.host._bundle.printers.selected_name = "Voron 2.4"
        ORCA.host._bundle.printers.presets = {
            "Voron 2.4": ORCA._Preset({
                "print_host": "http://192.168.1.50:7125",
                "print_host_webui": "http://192.168.1.50:8080/ui",
                "printhost_apikey": "abc-key",
            }),
            "Ender 3 Pro": ORCA._Preset({
                "print_host": "192.168.1.75:7125",
            }),
        }

    def test_profile_isolation_and_web_url(self) -> None:
        voron = ez.get_printer_profile_info("Voron 2.4")
        ender = ez.get_printer_profile_info("Ender 3 Pro")
        self.assertEqual(voron["screen_url"], "http://192.168.1.50:8080/ui")
        # Non-active preset must NOT inherit active preset's Web UI URL
        self.assertEqual(ender["screen_url"], "http://192.168.1.75/")

        agent = ez.EZPlugAgent()
        self.assertEqual(agent.get_printer_web_url("dev-1"), "http://192.168.1.50:8080/ui")

    def test_settings_normalization_and_auto_start_pref(self) -> None:
        agent = ez.EZPlugAgent()
        cfg = ez.SettingsStore.default_data()
        cfg["links"]["Voron 2.4"] = ez.SettingsStore.normalize_link({"plug_address": "http://192.168.1.105/"})
        agent.save_settings(cfg)
        self.assertEqual(agent.get_link("Voron 2.4")["plug_address"], "192.168.1.105")
        self.assertFalse(agent.get_link("Voron 2.4")["start_right_away_when_on"])
        agent.set_auto_start_pref("Voron 2.4", True)
        self.assertTrue(agent.get_link("Voron 2.4")["start_right_away_when_on"])


class TestPlugFinder(unittest.TestCase):
    def test_live_plug_status_and_power(self) -> None:
        ps = _PlugState(power="OFF", label="Voron EZPlug", watts=38.4)
        srv = _plug_server(ps)
        srv.start()
        try:
            link = {"plug_address": f"127.0.0.1:{srv.port}", "outlet": 1}
            info = ez.SmartPlugClient.get_status(link)
            self.assertTrue(info["is_ezplug"])
            self.assertEqual(info["power"], "OFF")
            self.assertAlmostEqual(info["watts"], 38.4)
            self.assertEqual(ez.SmartPlugClient.set_power(link, True), "ON")
            self.assertEqual(ps.power, "ON")
        finally:
            srv.stop()

    def test_scan_sorting_auth_and_permission_help(self) -> None:
        def fake_probe(addr, username="", password=""):
            if addr == "192.168.1.5":
                return {"address": addr, "label": "Generic", "is_ezplug": False, "password_needed": False}
            if addr == "192.168.1.20":
                return {"address": addr, "label": "TH3D EZPlug", "is_ezplug": True, "password_needed": False}
            if addr == "192.168.1.30":
                return {"address": addr, "label": "Password needed", "is_ezplug": False, "password_needed": True}
            return None

        with mock.patch.object(ez.PlugFinder, "probe_address", side_effect=fake_probe):
            res = ez.PlugFinder.scan(addresses_override=["192.168.1.5", "192.168.1.30", "192.168.1.20"])
            self.assertTrue(res["ok"])
            self.assertEqual([p["address"] for p in res["plugs"]], ["192.168.1.20", "192.168.1.5", "192.168.1.30"])

        with mock.patch.object(ez.socket, "create_connection"), mock.patch.object(
            ez.SmartPlugClient, "send_command", side_effect=ez.PlugAuthNeededError("401")
        ):
            res401 = ez.PlugFinder.scan(addresses_override=["192.168.1.99"])
            self.assertTrue(res401["plugs"][0]["password_needed"])

        with mock.patch.object(ez.socket, "create_connection", side_effect=PermissionError("denied")):
            blocked = ez.PlugFinder.scan(addresses_override=["192.168.1.10"])
            self.assertFalse(blocked["ok"])
            self.assertTrue(blocked["permission_blocked"])
            self.assertIn("Full Access", blocked["message"])


class TestKlipperAndOctoPrintBackends(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="th3d_ezplug_test_")
        self.gcode_path = os.path.join(self.tmpdir, "benchy.gcode")
        with open(self.gcode_path, "w", encoding="utf-8") as f:
            f.write("; benchy\nG28\n")
        self.threemf_path = os.path.join(self.tmpdir, "job.3mf")
        with zipfile.ZipFile(self.threemf_path, "w") as zf:
            zf.writestr("Metadata/plate_1.gcode", "; p1\nG28\n")
            zf.writestr("Metadata/plate_2.gcode", "; p2\nG28\n")

        self.plug_state = _PlugState(power="OFF")
        self.k_state = _KlipperState()
        self.o_state = _OctoState()

        self.plug_srv = _plug_server(self.plug_state)
        self.k_srv = _klipper_server(self.k_state)
        self.o_srv = _octoprint_server(self.o_state)
        self.plug_srv.start()
        self.k_srv.start()
        self.o_srv.start()

        self.client = ez.AutoPrinterClient()
        self.agent = ez.EZPlugAgent()
        self.panel = ez.EZPlugPowerPanel()
        self.panel.panel = ORCA._Handle()
        ORCA.host.ui.messages.clear()

    def tearDown(self) -> None:
        self.agent.disconnect_printer()
        self.plug_srv.stop()
        self.k_srv.stop()
        self.o_srv.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _configure_printer(self, name: str, port: int, auto_start: bool = False) -> None:
        ORCA.host._bundle.printers.selected_name = name
        ORCA.host._bundle.printers.presets[name] = ORCA._Preset({
            "print_host": f"http://127.0.0.1:{port}",
            "print_host_webui": f"http://127.0.0.1:{port}/",
        })
        cfg = ez.SettingsStore.default_data()
        cfg["links"][name] = ez.SettingsStore.normalize_link({
            "plug_address": f"127.0.0.1:{self.plug_srv.port}",
            "wait_timeout_sec": 15,
            "check_interval_sec": 2,
            "start_right_away_when_on": auto_start,
        })
        self.agent.save_settings(cfg)

    def test_auto_detect_klipper_and_octoprint_telemetry(self) -> None:
        self.k_state.print_state = "printing"
        self.k_state.nozzle_c = 215.0
        self.k_state.progress = 0.55
        ok, payload = self.client.read_device_telemetry({"host": "127.0.0.1", "port": str(self.k_srv.port)})
        self.assertTrue(ok)
        self.assertEqual(payload["print"]["gcode_state"], "RUNNING")
        self.assertEqual(payload["print"]["mc_percent"], 55)

        self.o_state.printing = True
        self.o_state.nozzle_c = 205.0
        self.o_state.job_name = "gear.gcode"
        self.o_state.completion = 33.4
        ok2, payload2 = self.client.read_device_telemetry({"host": "127.0.0.1", "port": str(self.o_srv.port)})
        self.assertTrue(ok2)
        self.assertEqual(payload2["print"]["gcode_state"], "RUNNING")
        self.assertEqual(payload2["print"]["nozzle_temper"], 205.0)
        self.assertEqual(payload2["print"]["mc_percent"], 33)
        self.assertEqual(payload2["print"]["subtask_name"], "gear.gcode")

    def test_power_off_safety_on_both_backends(self) -> None:
        # OFF -> ON turns on with no prompt
        self._configure_printer("Voron", self.k_srv.port)
        self.plug_state.power = "OFF"
        self.panel._handle_toggle()
        self.assertEqual(self.plug_state.power, "ON")
        self.assertEqual(len(ORCA.host.ui.messages), 0)

        # ON -> OFF on hot/printing OctoPrint warns & declining keeps power ON
        self._configure_printer("Ender Octo", self.o_srv.port)
        self.o_state.printing = True
        self.o_state.nozzle_c = 220.0
        ORCA.host.ui.message_handler = lambda *a: "no"
        self.panel._handle_toggle()
        self.assertEqual(self.plug_state.power, "ON")
        txt = ORCA.host.ui.messages[-1]["text"]
        self.assertIn("currently printing", txt)
        self.assertIn("220°C", txt)

        # Confirming turns power OFF even when printer is unreachable
        self.o_state.online = False
        ORCA.host.ui.message_handler = lambda *a: "yes"
        self.panel._handle_toggle()
        self.assertEqual(self.plug_state.power, "OFF")

    def test_klipper_wake_upload_3mf_and_start_print(self) -> None:
        self._configure_printer("Voron", self.k_srv.port)
        self.k_state.online = False
        self.plug_state.power = "OFF"

        orig_ready = ez._PRINTER_CLIENT.check_ready

        def wake_up_ready(target, timeout=2.5):
            if self.plug_state.power == "ON":
                self.k_state.online = True
            return orig_ready(target, timeout=timeout)

        ORCA.host.ui.window_handler = lambda on_submit=None, **kw: (
            threading.Timer(0.02, lambda: on_submit({"choice": "start_now"})).start() or ORCA._Handle()
        )
        try:
            with mock.patch.object(ez._PRINTER_CLIENT, "check_ready", side_effect=wake_up_ready):
                rc = self.agent.start_local_print(
                    _JobParams(filename=self.threemf_path, project_name="job", plate_index=2),
                    lambda s, p, m: None,
                    lambda: False,
                )
        finally:
            ORCA.host.ui.window_handler = None

        self.assertEqual(rc, 0)
        self.assertEqual(self.plug_state.power, "ON")
        self.assertEqual(self.k_state.uploads[0]["filename"], "job.gcode")
        self.assertFalse(self.k_state.uploads[0]["auto_print"])
        self.assertEqual(self.k_state.started, ["job.gcode"])

    def test_octoprint_remember_checkbox_and_open_screen(self) -> None:
        self._configure_printer("Ender Octo", self.o_srv.port)
        # First job: choose open_screen AND check "Start right away next time"
        ORCA.host.ui.window_handler = lambda on_submit=None, **kw: (
            threading.Timer(
                0.02,
                lambda: on_submit({"choice": "open_screen", "start_right_away_when_on": True}),
            ).start()
            or ORCA._Handle()
        )
        try:
            rc1 = self.agent.start_local_print(
                _JobParams(filename=self.gcode_path, project_name="benchy"),
                lambda s, p, m: None,
                lambda: False,
            )
        finally:
            ORCA.host.ui.window_handler = None

        self.assertEqual(rc1, 0)
        self.assertEqual(len(self.o_state.started), 0)
        self.assertTrue(self.agent.get_link("Ender Octo")["start_right_away_when_on"])

        # Second job while printer is already ON starts immediately with NO modal
        ORCA.host.ui.window_handler = lambda **kw: (_ for _ in ()).throw(AssertionError("Should not prompt!"))
        try:
            rc2 = self.agent.start_local_print(
                _JobParams(filename=self.gcode_path, project_name="benchy"),
                lambda s, p, m: None,
                lambda: False,
            )
        finally:
            ORCA.host.ui.window_handler = None

        self.assertEqual(rc2, 0)
        self.assertEqual(self.o_state.started, ["benchy.gcode"])

    def test_cancel_and_startup_error_keep_plug_on(self) -> None:
        self._configure_printer("Voron", self.k_srv.port)
        self.k_state.online = False
        cancel = threading.Event()
        threading.Timer(0.15, cancel.set).start()
        rc = self.agent.start_local_print(
            _JobParams(filename=self.gcode_path, project_name="benchy"),
            lambda s, p, m: None,
            cancel.is_set,
        )
        self.assertEqual(rc, ez.ERR_CANCELED)
        self.assertEqual(self.plug_state.power, "ON")

        self.k_state.online = True
        self.k_state.state = "shutdown"
        ORCA.host.ui.window_handler = lambda on_submit=None, **kw: (
            threading.Timer(0.02, lambda: on_submit({"choice": "cancel"})).start() or ORCA._Handle()
        )
        try:
            rc2 = self.agent.start_local_print(
                _JobParams(filename=self.gcode_path, project_name="benchy"),
                lambda s, p, m: None,
                lambda: False,
            )
        finally:
            ORCA.host.ui.window_handler = None
        self.assertEqual(rc2, ez.ERR_TIMEOUT)
        self.assertEqual(self.plug_state.power, "ON")

    def test_verify_job_and_offline_connect_alive(self) -> None:
        self._configure_printer("Voron", self.k_srv.port)
        self.assertEqual(self.agent.start_send_gcode_to_sdcard(_JobParams(project_name="verify_job"), None, None, None), 0)
        self.k_state.online = False
        connected: list = []
        msgs: list = []
        self.agent.set_on_local_connect_fn(lambda s, d, m: connected.append((s, d)))
        self.agent.set_on_local_message_fn(lambda d, j: msgs.append(json.loads(j)))
        self.assertEqual(self.agent.connect_printer(_JobParams(dev_id="v1", host="127.0.0.1", port=str(self.k_srv.port))), 0)
        self.assertEqual(connected[0], (0, "v1"))
        self.assertTrue(msgs[0]["print"]["support_mqtt_alive"])


class TestUpdaterAndZeroJargon(unittest.TestCase):
    def test_power_card_has_no_tech_jargon(self) -> None:
        forbidden = ["moonraker", "cidr", "sha-256", "sha256", "http 401", "status 0", "mcu", "tasmota"]
        lower_html = ez.POWER_CARD_HTML.lower()
        for term in forbidden:
            self.assertNotIn(term, lower_html, f"Found technical term '{term}' in POWER_CARD_HTML")

    def test_updater_verified_install_and_rejections(self) -> None:
        self.assertTrue(ez.is_newer_release("1.2.0", "1.0.0"))
        self.assertFalse(ez.is_newer_release("1.0.0", "1.0.0"))

        good = "# [tool.orcaslicer.plugin]\nclass EZPlugOrcaPlugin:\n    pass\n"
        good_sha = hashlib.sha256(good.encode("utf-8")).hexdigest()
        ok, _ = ez.ReleaseUpdater.verify_source(good, expected_digest=good_sha)
        self.assertTrue(ok)
        ok_bad_sha, msg = ez.ReleaseUpdater.verify_source(good, expected_digest="0" * 64)
        self.assertFalse(ok_bad_sha)
        self.assertNotIn("sha", msg.lower())  # friendly message!
        ok_bad_syn, _ = ez.ReleaseUpdater.verify_source("# [tool.orcaslicer.plugin]\nclass EZPlugOrcaPlugin:\n  def (:\n")
        self.assertFalse(ok_bad_syn)

        holder: dict[str, int] = {}

        class RelHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                p = holder["port"]
                if self.path == "/latest":
                    body = json.dumps({
                        "tag_name": "v1.1.0",
                        "assets": [
                            {"name": "th3d_ezplug.py", "browser_download_url": f"http://127.0.0.1:{p}/plug.py"},
                            {"name": "th3d_ezplug.py.sha256", "browser_download_url": f"http://127.0.0.1:{p}/plug.sha256"},
                        ],
                    }).encode("utf-8")
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/plug.py":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(good.encode("utf-8"))
                elif self.path == "/plug.sha256":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(f"{good_sha}  th3d_ezplug.py\n".encode("utf-8"))

        srv = _HttpMock(RelHandler)
        holder["port"] = srv.port
        srv.start()
        tmpdir = tempfile.mkdtemp(prefix="th3d_upd_")
        try:
            info = ez.ReleaseUpdater.check_latest(current_version="1.0.0", api_url=f"http://127.0.0.1:{srv.port}/latest")
            self.assertTrue(info["ok"])
            self.assertTrue(info["update_available"])
            self.assertEqual(info["latest_version"], "1.1.0")

            dest = os.path.join(tmpdir, "th3d_ezplug.py")
            with open(dest, "w", encoding="utf-8") as f:
                f.write("# old\n")
            res = ez.ReleaseUpdater.install(info, target_path=dest)
            self.assertTrue(res["ok"])
            self.assertTrue(res["verified"])
            with open(dest, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), good)
        finally:
            srv.stop()
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
