# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "EZPlug for OrcaSlicer"
# description = "Turn your TH3D EZPlug (or compatible smart plug) on and off right inside OrcaSlicer, with automatic wake-up before printing and safety checks."
# author = "TH3D Studio"
# version = "1.0.0"
# ///

"""EZPlug for OrcaSlicer — official clean-room TH3D Studio plugin.

Single drop-in Python 3.12+ plugin using only the Python standard library.
Provides friendly, jargon-free power control for TH3D EZPlug and compatible
smart plugs, automatic wake-up before printing, safety checks, native
OrcaSlicer Device screen support for both Klipper and OctoPrint, and
silent verified updates from GitHub.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import html
import ipaddress
import json
import os
import re
import socket
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from typing import Any, Callable

import orca

_pa = orca.printer_agent

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

PLUGIN_NAME = "EZPlug for OrcaSlicer"
PLUGIN_VERSION = "1.0.0"
PLUGIN_FILENAME = "th3d_ezplug.py"
GITHUB_REPO = "th3dstudio/OrcaSlicer-EZPlug"
GITHUB_REPO_URL = f"https://github.com/{GITHUB_REPO}"
MAX_RELEASE_BYTES = 2 * 1024 * 1024

# OrcaSlicer job progress stages
STAGE_CREATE = 0
STAGE_UPLOAD = 1
STAGE_WAITING = 2
STAGE_SENDING = 3
STAGE_RECORD = 4
STAGE_WAIT_PRINTER = 5
STAGE_FINISHED = 6
STAGE_ERROR = 7

# OrcaSlicer agent return codes
ERR_SUCCESS = 0
ERR_GENERIC = -1
ERR_FILE_NOT_FOUND = -14
ERR_TIMEOUT = -17
ERR_CANCELED = -18
ERR_UPLOAD_FAILED = -4020
ERR_UNSUPPORTED = -7010

DEFAULT_WAIT_TIMEOUT_SEC = 180
DEFAULT_CHECK_INTERVAL_SEC = 15
PANEL_REFRESH_SEC = 15.0
DEVICE_REFRESH_SEC = 5.0
HOT_NOZZLE_WARNING_C = 50.0
MAX_SCAN_ADDRESSES = 1024

_TH3D_MARKERS = ("ezplug", "th3d", "ezhome")

_RUNTIME_LOCK = threading.RLock()
_AGENT_REF: EZPlugAgent | None = None
_PANEL_REF: EZPlugPowerPanel | None = None


def _debug(msg: str) -> None:
    try:
        print(f"[EZPlug] {msg}")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Layer 1: Settings Store
# ---------------------------------------------------------------------------


def _clamp_int(value: Any, fallback: int, low: int, high: int) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, num))


def _to_bool(value: Any, fallback: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off", ""):
            return False
    return fallback


def _strip_address(raw: str) -> str:
    cleaned = (raw or "").strip()
    lower = cleaned.lower()
    if lower.startswith("http://"):
        cleaned = cleaned[7:]
    elif lower.startswith("https://"):
        cleaned = cleaned[8:]
    return cleaned.split("/", 1)[0].strip()


class SettingsStore:
    """Normalizes and validates plugin configuration JSON."""

    @staticmethod
    def default_app() -> dict[str, Any]:
        return {
            "check_updates": True,
            "auto_update": False,
            "wait_timeout_sec": DEFAULT_WAIT_TIMEOUT_SEC,
            "check_interval_sec": DEFAULT_CHECK_INTERVAL_SEC,
            "custom_network": "",
            "plug_username": "",
            "plug_password": "",
        }

    @classmethod
    def default_data(cls) -> dict[str, Any]:
        return {
            "app": cls.default_app(),
            "links": {},
        }

    @classmethod
    def normalize_link(cls, raw: Any, app_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        src = raw if isinstance(raw, dict) else {}
        app = app_cfg if isinstance(app_cfg, dict) else cls.default_app()
        default_wait = _clamp_int(app.get("wait_timeout_sec"), DEFAULT_WAIT_TIMEOUT_SEC, 15, 900)
        default_interval = _clamp_int(app.get("check_interval_sec"), DEFAULT_CHECK_INTERVAL_SEC, 2, 120)
        return {
            "plug_address": _strip_address(str(src.get("plug_address") or "")),
            "plug_label": str(src.get("plug_label") or "").strip(),
            "outlet": _clamp_int(src.get("outlet"), 1, 1, 8),
            "plug_username": str(src.get("plug_username") or "").strip(),
            "plug_password": str(src.get("plug_password") or ""),
            "wait_timeout_sec": _clamp_int(src.get("wait_timeout_sec"), default_wait, 15, 900),
            "check_interval_sec": _clamp_int(src.get("check_interval_sec"), default_interval, 2, 120),
            "start_right_away_when_on": _to_bool(src.get("start_right_away_when_on"), False),
        }

    @classmethod
    def normalize(cls, raw: str | dict[str, Any] | None) -> dict[str, Any]:
        parsed: Any = raw
        if isinstance(raw, str):
            raw_text = raw.strip()
            if not raw_text:
                return cls.default_data()
            try:
                parsed = json.loads(raw_text)
            except (TypeError, ValueError):
                return cls.default_data()

        if not isinstance(parsed, dict):
            return cls.default_data()

        raw_app = parsed.get("app") if isinstance(parsed.get("app"), dict) else {}
        defaults = cls.default_app()
        app_cfg = {
            "check_updates": _to_bool(raw_app.get("check_updates"), defaults["check_updates"]),
            "auto_update": _to_bool(raw_app.get("auto_update"), defaults["auto_update"]),
            "wait_timeout_sec": _clamp_int(raw_app.get("wait_timeout_sec"), DEFAULT_WAIT_TIMEOUT_SEC, 15, 900),
            "check_interval_sec": _clamp_int(raw_app.get("check_interval_sec"), DEFAULT_CHECK_INTERVAL_SEC, 2, 120),
            "custom_network": str(raw_app.get("custom_network") or "").strip(),
            "plug_username": str(raw_app.get("plug_username") or "").strip(),
            "plug_password": str(raw_app.get("plug_password") or ""),
        }

        links: dict[str, dict[str, Any]] = {}
        raw_links = parsed.get("links")
        if isinstance(raw_links, dict):
            for printer_name, entry in raw_links.items():
                name = str(printer_name or "").strip()
                if not name:
                    continue
                normalized = cls.normalize_link(entry, app_cfg)
                if normalized["plug_address"]:
                    links[name] = normalized

        return {"app": app_cfg, "links": links}


# ---------------------------------------------------------------------------
# Layer 2: Smart Plug Client & Home Network Plug Finder
# ---------------------------------------------------------------------------


class PlugAuthNeededError(RuntimeError):
    """Raised when a smart plug asks for a username and password."""


class SmartPlugClient:
    """Talks to TH3D EZPlug (EZHome) and compatible Tasmota smart plugs."""

    @staticmethod
    def _power_keyword(outlet: int = 1) -> str:
        num = _clamp_int(outlet, 1, 1, 8)
        return "Power" if num <= 1 else f"Power{num}"

    @staticmethod
    def build_command_url(address: str, command: str, username: str = "", password: str = "") -> str:
        clean = _strip_address(address)
        if not clean:
            raise ValueError("Plug address is missing.")
        params: dict[str, str] = {}
        if username:
            params["user"] = username
        if password:
            params["password"] = password
        params["cmnd"] = command
        query = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
        return f"http://{clean}/cm?{query}"

    @classmethod
    def send_command(
        cls,
        address: str,
        command: str,
        username: str = "",
        password: str = "",
        timeout: float = 3.0,
    ) -> dict[str, Any]:
        url = cls.build_command_url(address, command, username=username, password=password)
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw)
                return data if isinstance(data, dict) else {}
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise PlugAuthNeededError("This plug is protected by a password.") from exc
            raise
        except PermissionError:
            raise

    @staticmethod
    def read_power_state(payload: dict[str, Any], outlet: int = 1) -> str:
        if not isinstance(payload, dict):
            return "UNKNOWN"
        num = _clamp_int(outlet, 1, 1, 8)
        keys = [f"POWER{num}", "POWER"] if num > 1 else ["POWER", "POWER1"]

        for k in keys:
            if payload.get(k) is not None:
                return str(payload[k]).strip().upper()

        sts = payload.get("StatusSTS")
        if isinstance(sts, dict):
            for k in keys:
                if sts.get(k) is not None:
                    return str(sts[k]).strip().upper()

        st = payload.get("Status")
        if isinstance(st, dict) and isinstance(st.get("Power"), int):
            mask = 1 << max(0, num - 1)
            return "ON" if (st["Power"] & mask) else "OFF"
        return "UNKNOWN"

    @staticmethod
    def is_th3d_ezplug(status_data: dict[str, Any]) -> bool:
        if not isinstance(status_data, dict):
            return False
        st = status_data.get("Status") if isinstance(status_data.get("Status"), dict) else {}
        net = status_data.get("StatusNET") if isinstance(status_data.get("StatusNET"), dict) else {}
        fwr = status_data.get("StatusFWR") if isinstance(status_data.get("StatusFWR"), dict) else {}

        pieces: list[str] = [
            str(st.get("DeviceName") or ""),
            str(st.get("Topic") or ""),
            str(st.get("Module") or ""),
            str(net.get("Hostname") or ""),
            str(fwr.get("Version") or ""),
        ]
        friendly = st.get("FriendlyName")
        if isinstance(friendly, list):
            pieces.extend(str(item) for item in friendly)
        elif friendly:
            pieces.append(str(friendly))

        combined = " ".join(pieces).lower()
        return any(marker in combined for marker in _TH3D_MARKERS)

    @staticmethod
    def count_outlets(status_data: dict[str, Any]) -> int:
        sts = status_data.get("StatusSTS") if isinstance(status_data.get("StatusSTS"), dict) else {}
        numbered = [int(k[5:]) for k in sts.keys() if re.fullmatch(r"POWER\d+", str(k))]
        if numbered:
            return max(numbered)
        st = status_data.get("Status") if isinstance(status_data.get("Status"), dict) else {}
        friendly = st.get("FriendlyName")
        if isinstance(friendly, list) and friendly:
            return len(friendly)
        return 1

    @classmethod
    def parse_status(cls, address: str, status_data: dict[str, Any], outlet: int = 1) -> dict[str, Any]:
        st = status_data.get("Status") if isinstance(status_data.get("Status"), dict) else {}
        net = status_data.get("StatusNET") if isinstance(status_data.get("StatusNET"), dict) else {}
        sns = status_data.get("StatusSNS") if isinstance(status_data.get("StatusSNS"), dict) else {}
        energy = sns.get("ENERGY") if isinstance(sns.get("ENERGY"), dict) else {}

        friendly_list = st.get("FriendlyName")
        friendly_name = ""
        if isinstance(friendly_list, list):
            idx = max(0, _clamp_int(outlet, 1, 1, 8) - 1)
            if idx < len(friendly_list) and friendly_list[idx]:
                friendly_name = str(friendly_list[idx]).strip()
            elif friendly_list and friendly_list[0]:
                friendly_name = str(friendly_list[0]).strip()
        elif friendly_list:
            friendly_name = str(friendly_list).strip()

        label = str(st.get("DeviceName") or friendly_name or net.get("Hostname") or address).strip()
        raw_watts = energy.get("Power")
        watts = float(raw_watts) if isinstance(raw_watts, (int, float)) else None

        return {
            "address": address,
            "label": label,
            "power": cls.read_power_state(status_data, outlet=outlet),
            "watts": watts,
            "is_ezplug": cls.is_th3d_ezplug(status_data),
            "outlets": cls.count_outlets(status_data),
            "password_needed": False,
        }

    @classmethod
    def get_status(cls, link: dict[str, Any], timeout: float = 3.0) -> dict[str, Any]:
        address = str(link.get("plug_address") or "").strip()
        outlet = _clamp_int(link.get("outlet"), 1, 1, 8)
        user = str(link.get("plug_username") or "")
        password = str(link.get("plug_password") or "")

        status_data = cls.send_command(address, "Status 0", username=user, password=password, timeout=timeout)
        if any(k in status_data for k in ("Status", "StatusSTS", "StatusNET", "StatusFWR")):
            return cls.parse_status(address, status_data, outlet=outlet)

        fallback = cls.send_command(address, cls._power_keyword(outlet), username=user, password=password, timeout=timeout)
        return {
            "address": address,
            "label": str(link.get("plug_label") or address),
            "power": cls.read_power_state(fallback, outlet=outlet),
            "watts": None,
            "is_ezplug": False,
            "outlets": 1,
            "password_needed": False,
        }

    @classmethod
    def set_power(cls, link: dict[str, Any], turn_on: bool, timeout: float = 3.0) -> str:
        address = str(link.get("plug_address") or "").strip()
        outlet = _clamp_int(link.get("outlet"), 1, 1, 8)
        user = str(link.get("plug_username") or "")
        password = str(link.get("plug_password") or "")
        cmd = f"{cls._power_keyword(outlet)} {'On' if turn_on else 'Off'}"
        resp = cls.send_command(address, cmd, username=user, password=password, timeout=timeout)
        return cls.read_power_state(resp, outlet=outlet)


_PERMISSION_HELP = (
    "OrcaSlicer needs permission to search your home network. "
    "Open File → Plugins → EZPlug for OrcaSlicer → Permissions and turn on Full Access, then try again."
)


class PlugFinder:
    """Discovers TH3D EZPlug and compatible smart plugs on the home network."""

    @staticmethod
    def _is_usable_local_ip(ip_str: str) -> bool:
        try:
            addr = ipaddress.IPv4Address(ip_str)
        except ValueError:
            return False
        return not (addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified)

    @classmethod
    def detect_local_networks(cls) -> list[str]:
        found_ips: list[str] = []

        for probe in (("8.8.8.8", 80), ("192.168.1.1", 80), ("10.0.0.1", 80)):
            sock = None
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.settimeout(0.2)
                sock.connect(probe)
                ip = sock.getsockname()[0]
                if cls._is_usable_local_ip(ip) and ip not in found_ips:
                    found_ips.append(ip)
            except PermissionError:
                raise
            except OSError:
                pass
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass

        try:
            host = socket.gethostname()
            for info in socket.getaddrinfo(host, None, socket.AF_INET):
                ip = info[4][0]
                if cls._is_usable_local_ip(ip) and ip not in found_ips:
                    found_ips.append(ip)
        except PermissionError:
            raise
        except OSError:
            pass

        networks: list[str] = []
        for ip in found_ips:
            cidr = str(ipaddress.IPv4Network(f"{ip}/24", strict=False))
            if cidr not in networks:
                networks.append(cidr)
        return networks

    @staticmethod
    def probe_address(ip_str: str, username: str = "", password: str = "") -> dict[str, Any] | None:
        try:
            with socket.create_connection((ip_str, 80), timeout=0.45):
                pass
        except PermissionError:
            raise
        except OSError:
            return None

        try:
            resp = SmartPlugClient.send_command(ip_str, "Status 0", username=username, password=password, timeout=1.5)
        except PermissionError:
            raise
        except PlugAuthNeededError:
            return {
                "address": ip_str,
                "label": "Password needed",
                "power": "LOCKED",
                "watts": None,
                "is_ezplug": False,
                "outlets": 1,
                "password_needed": True,
            }
        except Exception:
            return None

        if not any(k in resp for k in ("Status", "StatusSTS", "StatusNET", "StatusFWR", "StatusPRM")):
            return None
        return SmartPlugClient.parse_status(ip_str, resp, outlet=1)

    @classmethod
    def scan(
        cls,
        custom_network: str = "",
        username: str = "",
        password: str = "",
        on_progress: Callable[[int, int, dict[str, Any] | None], None] | None = None,
        cancel_event: threading.Event | None = None,
        max_workers: int = 64,
        addresses_override: list[str] | None = None,
    ) -> dict[str, Any]:
        addresses: list[str] = []
        try:
            if addresses_override is not None:
                addresses = list(addresses_override)
            elif custom_network and custom_network.strip():
                for part in re.split(r"[,;\s]+", custom_network.strip()):
                    if not part:
                        continue
                    net = ipaddress.IPv4Network(part, strict=False)
                    if net.num_addresses > MAX_SCAN_ADDRESSES:
                        return {
                            "ok": False,
                            "permission_blocked": False,
                            "cancelled": False,
                            "plugs": [],
                            "checked": 0,
                            "total": 0,
                            "message": "That network range is too large to search quickly. Try a smaller range like 192.168.1.0/24.",
                        }
                    addresses.extend(str(h) for h in net.hosts())
            else:
                nets = cls.detect_local_networks()
                if not nets:
                    return {
                        "ok": False,
                        "permission_blocked": False,
                        "cancelled": False,
                        "plugs": [],
                        "checked": 0,
                        "total": 0,
                        "message": "Could not detect your home network automatically. Open More Options to type it in.",
                    }
                for n in nets:
                    net = ipaddress.IPv4Network(n, strict=False)
                    addresses.extend(str(h) for h in net.hosts())
        except PermissionError:
            return {
                "ok": False,
                "permission_blocked": True,
                "cancelled": False,
                "plugs": [],
                "checked": 0,
                "total": 0,
                "message": _PERMISSION_HELP,
            }
        except ValueError:
            return {
                "ok": False,
                "permission_blocked": False,
                "cancelled": False,
                "plugs": [],
                "checked": 0,
                "total": 0,
                "message": "That network range doesn't look right. Try something like 192.168.1.0/24.",
            }

        unique_addrs = list(dict.fromkeys(addresses))
        total = len(unique_addrs)
        if total == 0:
            return {
                "ok": True,
                "permission_blocked": False,
                "cancelled": False,
                "plugs": [],
                "checked": 0,
                "total": 0,
                "message": "",
            }

        checked = 0
        found_plugs: list[dict[str, Any]] = []
        permission_blocked = False
        cancelled = False
        message = ""

        workers = max(1, min(max_workers, total))
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
        try:
            future_map = {}
            for addr in unique_addrs:
                if cancel_event and cancel_event.is_set():
                    cancelled = True
                    break
                future_map[pool.submit(cls.probe_address, addr, username, password)] = addr

            for fut in concurrent.futures.as_completed(future_map):
                if cancel_event and cancel_event.is_set():
                    cancelled = True
                    for pending in future_map:
                        pending.cancel()
                    break

                checked += 1
                plug: dict[str, Any] | None = None
                try:
                    plug = fut.result()
                except PermissionError:
                    permission_blocked = True
                    message = _PERMISSION_HELP
                    for pending in future_map:
                        pending.cancel()
                    break
                except Exception:
                    plug = None

                if plug is not None:
                    found_plugs.append(plug)
                if on_progress:
                    try:
                        on_progress(checked, total, plug)
                    except Exception:
                        pass
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        # Put TH3D EZPlug devices first, then other compatible plugs, then password-locked plugs
        def _rank(item: dict[str, Any]) -> tuple[int, tuple[int, ...]]:
            try:
                octets = tuple(int(p) for p in str(item.get("address", "0.0.0.0")).split("."))
            except ValueError:
                octets = (255, 255, 255, 255)
            group = 0 if item.get("is_ezplug") else (2 if item.get("password_needed") else 1)
            return (group, octets)

        found_plugs.sort(key=_rank)

        return {
            "ok": not permission_blocked,
            "permission_blocked": permission_blocked,
            "cancelled": cancelled,
            "plugs": found_plugs,
            "checked": checked,
            "total": total,
            "message": message,
        }


# ---------------------------------------------------------------------------
# Layer 3: Automatic Klipper + OctoPrint Support
# ---------------------------------------------------------------------------


def _parse_address_parts(raw: str, default_port: str = "") -> tuple[str, str, bool]:
    text = (raw or "").strip()
    if not text:
        return ("", "", False)
    if "://" in text:
        parsed = urllib.parse.urlparse(text)
        use_ssl = parsed.scheme.lower() == "https"
        host = parsed.hostname or ""
        port = str(parsed.port) if parsed.port else (default_port or ("443" if use_ssl else ""))
        return (host, port, use_ssl)

    parsed = urllib.parse.urlparse(f"http://{text}")
    host = parsed.hostname or text.split("/", 1)[0].split(":", 1)[0]
    port = str(parsed.port) if parsed.port else default_port
    return (host, port, False)


def _format_base_url(host: str, port: str, use_ssl: bool) -> str:
    host_fmt = f"[{host}]" if ":" in host and not host.startswith("[") else host
    scheme = "https" if use_ssl else "http"
    if port and not ((use_ssl and port == "443") or (not use_ssl and port == "80")):
        return f"{scheme}://{host_fmt}:{port}"
    return f"{scheme}://{host_fmt}"


def _derive_printer_screen_url(profile: dict[str, Any], conn_params: Any = None) -> str:
    ui_url = str(profile.get("print_host_webui") or "").strip()
    if ui_url:
        if ui_url.lower().startswith(("http://", "https://")):
            return ui_url
        scheme = "https" if profile.get("use_ssl") else "http"
        return f"{scheme}://{ui_url}"

    host = str(profile.get("host") or "")
    port = str(profile.get("port") or "")
    use_ssl = bool(profile.get("use_ssl"))
    if not host and conn_params is not None and getattr(conn_params, "host", ""):
        host, parsed_port, parsed_ssl = _parse_address_parts(str(conn_params.host), default_port="")
        port = str(getattr(conn_params, "port", "") or parsed_port)
        use_ssl = bool(getattr(conn_params, "use_ssl", False) or parsed_ssl)

    if not host:
        return ""
    # Strip Klipper API port 7125 when deriving the browser screen URL
    display_port = "" if port in ("", "7125", "80", "443") else port
    return _format_base_url(host, display_port, use_ssl) + "/"


def get_active_printer_name() -> str:
    try:
        bundle = orca.host.preset_bundle()
        if bundle and hasattr(bundle, "printers"):
            name = bundle.printers.get_selected_preset_name()
            if name:
                return str(name)
    except Exception:
        pass
    return "My Printer"


def list_orca_printers() -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    try:
        bundle = orca.host.preset_bundle()
        if bundle and hasattr(bundle, "printers"):
            raw_list = bundle.printers.preset_names() if hasattr(bundle.printers, "preset_names") else []
            for item in raw_list:
                clean = str(item or "").strip()
                if clean and clean not in seen and clean.lower() != "default printer":
                    seen.add(clean)
                    names.append(clean)
            active = bundle.printers.get_selected_preset_name()
            if active:
                active_str = str(active).strip()
                if active_str and active_str not in seen:
                    names.insert(0, active_str)
    except Exception:
        pass
    return sorted(names, key=lambda s: s.lower())


def _get_preset_field(preset: Any, key: str) -> str:
    if preset is None or not hasattr(preset, "config_value"):
        return ""
    try:
        val = preset.config_value(key)
        return str(val).strip() if val is not None else ""
    except Exception:
        return ""


def get_printer_profile_info(printer_name: str | None = None) -> dict[str, Any]:
    info: dict[str, Any] = {
        "name": printer_name or "",
        "print_host": "",
        "print_host_webui": "",
        "api_key": "",
        "host": "",
        "port": "",
        "use_ssl": False,
        "screen_url": "",
    }
    try:
        bundle = orca.host.preset_bundle()
        if not bundle:
            return info
        printers = getattr(bundle, "printers", None)
        preset = None
        if printer_name and printers and hasattr(printers, "find_preset"):
            preset = printers.find_preset(printer_name)
        if preset is None and hasattr(bundle, "current_printer_preset"):
            preset = bundle.current_printer_preset()
        if preset is None and printers and hasattr(printers, "get_selected_preset"):
            preset = printers.get_selected_preset()

        print_host = _get_preset_field(preset, "print_host")
        print_host_webui = _get_preset_field(preset, "print_host_webui")
        api_key = _get_preset_field(preset, "printhost_apikey")

        selected_name = ""
        if printers and hasattr(printers, "get_selected_preset_name"):
            try:
                selected_name = str(printers.get_selected_preset_name() or "")
            except Exception:
                selected_name = ""

        # Only read merged full_config_value() for the active printer so other
        # printer lookups never inherit the active printer's settings.
        if ((not printer_name) or (printer_name == selected_name) or (preset is None)) and hasattr(
            bundle, "full_config_value"
        ):
            if not print_host:
                v = bundle.full_config_value("print_host")
                print_host = str(v).strip() if v is not None else ""
            if not print_host_webui:
                v = bundle.full_config_value("print_host_webui")
                print_host_webui = str(v).strip() if v is not None else ""
            if not api_key:
                v = bundle.full_config_value("printhost_apikey")
                api_key = str(v).strip() if v is not None else ""

        host, port, use_ssl = _parse_address_parts(print_host, default_port="")
        info.update({
            "print_host": print_host,
            "print_host_webui": print_host_webui,
            "api_key": api_key,
            "host": host,
            "port": port,
            "use_ssl": use_ssl,
        })
        info["screen_url"] = _derive_printer_screen_url(info)
    except Exception:
        pass
    return info


def extract_print_file(local_path: str, desired_name: str, plate_index: int = 1) -> tuple[bytes, str]:
    """Read print data from a .gcode file or extract the matching plate from a .3mf package."""
    if not local_path or not os.path.exists(local_path):
        raise FileNotFoundError("Could not find the print file to send.")

    filename = os.path.basename(desired_name or local_path)
    if local_path.lower().endswith(".3mf") and zipfile.is_zipfile(local_path):
        with zipfile.ZipFile(local_path, "r") as zf:
            entries = [name for name in zf.namelist() if name.lower().endswith(".gcode")]
            if not entries:
                raise ValueError("This project file doesn't contain printable data yet. Try slicing first.")
            wanted = f"metadata/plate_{plate_index}.gcode"
            chosen = next((n for n in entries if n.lower() == wanted), entries[0])
            data = zf.read(chosen)
            if not filename.lower().endswith(".gcode"):
                if filename.lower().endswith(".gcode.3mf"):
                    filename = filename[:-10]
                elif filename.lower().endswith(".3mf"):
                    filename = filename[:-4]
                filename = f"{filename}.gcode"
            return data, filename

    with open(local_path, "rb") as f:
        if not filename.lower().endswith((".gcode", ".gco")):
            filename = f"{filename}.gcode"
        return f.read(), filename


def _build_multipart_upload(
    file_bytes: bytes,
    filename: str,
    fields: list[tuple[str, str]],
) -> tuple[bytes, str]:
    safe_name = filename.replace('"', "_").replace("\r", "").replace("\n", "")
    boundary = f"----TH3DEZPlug{uuid.uuid4().hex}"
    body = bytearray()
    for name, val in fields:
        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n{val}\r\n'.encode("utf-8"))
    body.extend(f"--{boundary}\r\n".encode("utf-8"))
    body.extend(
        f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
    )
    body.extend(file_bytes)
    body.extend(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return bytes(body), f"multipart/form-data; boundary={boundary}"


def _map_status_to_orca_state(raw_state: str) -> str:
    s = (raw_state or "").strip().lower()
    if "print" in s and "pause" not in s:
        return "RUNNING"
    if "pause" in s:
        return "PAUSE"
    if s in ("complete", "finished"):
        return "FINISH"
    if s in ("error", "cancelled", "offline"):
        return "FAILED"
    return "IDLE"


def build_device_status_payload(
    online: bool,
    raw_state: str = "idle",
    nozzle_c: float | None = None,
    nozzle_target_c: float | None = None,
    bed_c: float | None = None,
    bed_target_c: float | None = None,
    progress_pct: int = 0,
    job_name: str = "",
) -> dict[str, Any]:
    orca_state = _map_status_to_orca_state(raw_state) if online else "IDLE"
    return {
        "print": {
            "command": "push_status",
            "msg": 0,
            "support_mqtt_alive": True,
            "gcode_state": orca_state,
            "mc_print_stage": 2 if orca_state in ("RUNNING", "PAUSE") else 0,
            "mc_percent": max(0, min(100, int(progress_pct))),
            "nozzle_temper": round(float(nozzle_c), 1) if isinstance(nozzle_c, (int, float)) else 0.0,
            "nozzle_target_temper": round(float(nozzle_target_c), 1) if isinstance(nozzle_target_c, (int, float)) else 0.0,
            "bed_temper": round(float(bed_c), 1) if isinstance(bed_c, (int, float)) else 0.0,
            "bed_target_temper": round(float(bed_target_c), 1) if isinstance(bed_target_c, (int, float)) else 0.0,
            "subtask_name": str(job_name or ""),
        }
    }


class AutoPrinterClient:
    """Automatically detects and talks to either Klipper (Mainsail/Fluidd) or OctoPrint."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._detected_cache: dict[str, tuple[str, str]] = {}  # host_key -> (backend, base_url)

    @staticmethod
    def _http_call(
        base_url: str,
        path: str,
        api_key: str = "",
        method: str = "GET",
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 2.5,
    ) -> tuple[int, str]:
        req_headers: dict[str, str] = {}
        if api_key:
            req_headers["X-Api-Key"] = api_key
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(base_url + path, data=data, headers=req_headers, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")

    @staticmethod
    def _candidate_ports(port: str, use_ssl: bool, backend: str) -> list[str]:
        if port:
            return [port]
        if backend == "klipper":
            return ["443", "7125"] if use_ssl else ["7125", "80"]
        return ["443", "5000"] if use_ssl else ["80", "5000"]

    def _host_key(self, target: dict[str, Any]) -> str:
        return f"{'s' if target.get('use_ssl') else 'h'}://{target.get('host')}:{target.get('port')}"

    def detect_backend(self, target: dict[str, Any], timeout: float = 2.0) -> tuple[str | None, str, bool]:
        """Auto-detect whether target is Klipper or OctoPrint.

        Returns (backend, base_url, permission_denied).
        """
        host = str(target.get("host") or "").strip()
        if not host:
            return (None, "", False)
        port = str(target.get("port") or "").strip()
        use_ssl = bool(target.get("use_ssl"))
        api_key = str(target.get("api_key") or "").strip()
        key = self._host_key(target)

        with self._lock:
            cached = self._detected_cache.get(key)
        if cached:
            backend, base_url = cached
            try:
                probe_path = "/printer/info" if backend == "klipper" else "/api/version"
                code, raw = self._http_call(base_url, probe_path, api_key=api_key, timeout=timeout)
                if code == 200 and raw:
                    return (backend, base_url, False)
            except PermissionError:
                return (None, "", True)
            except Exception:
                # Re-probe below in case the backend changed or went offline
                pass

        # 1. Try Klipper / Moonraker
        for cand_port in self._candidate_ports(port, use_ssl, "klipper"):
            base_url = _format_base_url(host, cand_port, use_ssl)
            try:
                code, raw = self._http_call(base_url, "/printer/info", api_key=api_key, timeout=timeout)
                if code == 200:
                    data = json.loads(raw)
                    if isinstance(data, dict) and isinstance(data.get("result"), dict) and "state" in data["result"]:
                        with self._lock:
                            self._detected_cache[key] = ("klipper", base_url)
                        return ("klipper", base_url, False)
            except PermissionError:
                return (None, "", True)
            except Exception:
                continue

        # 2. Try OctoPrint
        for cand_port in self._candidate_ports(port, use_ssl, "octoprint"):
            base_url = _format_base_url(host, cand_port, use_ssl)
            try:
                code, raw = self._http_call(base_url, "/api/version", api_key=api_key, timeout=timeout)
                if code == 200:
                    data = json.loads(raw)
                    if isinstance(data, dict) and ("server" in data or "api" in data):
                        with self._lock:
                            self._detected_cache[key] = ("octoprint", base_url)
                        return ("octoprint", base_url, False)
            except urllib.error.HTTPError as exc:
                # OctoPrint responds 403/401 when reachable without/with wrong key
                if exc.code in (401, 403):
                    with self._lock:
                        self._detected_cache[key] = ("octoprint", base_url)
                    return ("octoprint", base_url, False)
            except PermissionError:
                return (None, "", True)
            except Exception:
                continue

        return (None, "", False)

    def check_ready(self, target: dict[str, Any], timeout: float = 2.5) -> tuple[bool, bool, bool, str, str]:
        """Return (reachable, is_ready, has_error, friendly_detail, backend)."""
        backend, base_url, perm_denied = self.detect_backend(target, timeout=timeout)
        if perm_denied:
            return (False, False, True, _PERMISSION_HELP, "permission_denied")
        if not backend:
            return (False, False, False, "Printer is still starting up.", "")

        api_key = str(target.get("api_key") or "").strip()
        if backend == "klipper":
            try:
                code, raw = self._http_call(base_url, "/printer/info", api_key=api_key, timeout=timeout)
                if code == 200:
                    data = json.loads(raw)
                    result = data.get("result", {}) if isinstance(data, dict) else {}
                    state = str(result.get("state") or "").strip().lower()
                    detail = str(result.get("state_message") or "").strip()
                    if state == "ready":
                        return (True, True, False, "", "klipper")
                    if state in ("error", "shutdown"):
                        return (True, False, True, detail or "Your printer reported a startup problem.", "klipper")
                    return (True, False, False, detail or "Finishing startup...", "klipper")
            except PermissionError:
                return (False, False, True, _PERMISSION_HELP, "permission_denied")
            except Exception:
                return (False, False, False, "Printer is still starting up.", "klipper")

        # OctoPrint
        try:
            code, raw = self._http_call(base_url, "/api/printer", api_key=api_key, timeout=timeout)
            if code == 200:
                data = json.loads(raw)
                flags = (data.get("state") or {}).get("flags") or {}
                if flags.get("error"):
                    text = str((data.get("state") or {}).get("text") or "Your printer reported an error.")
                    return (True, False, True, text, "octoprint")
                if flags.get("operational"):
                    return (True, True, False, "", "octoprint")
                return (True, False, False, "Waiting for the printer to connect...", "octoprint")
        except urllib.error.HTTPError as exc:
            if exc.code == 409:
                # OctoPrint is running, serial printer connection still coming up
                return (True, False, False, "Waiting for the printer to finish connecting...", "octoprint")
            if exc.code in (401, 403):
                return (True, False, True, "Please check your printer connection key in OrcaSlicer settings.", "octoprint")
        except PermissionError:
            return (False, False, True, _PERMISSION_HELP, "permission_denied")
        except Exception:
            pass
        return (False, False, False, "Printer is still starting up.", "octoprint")

    def check_safety(self, target: dict[str, Any], timeout: float = 1.8) -> dict[str, Any]:
        """Check whether the printer is printing or still hot before turning power off."""
        empty = {"reachable": False, "is_printing": False, "nozzle_c": None, "nozzle_target_c": None, "bed_c": None, "bed_target_c": None, "job_name": "", "raw_state": "offline", "progress_pct": 0}
        backend, base_url, perm_denied = self.detect_backend(target, timeout=timeout)
        if perm_denied or not backend:
            return empty

        api_key = str(target.get("api_key") or "").strip()
        if backend == "klipper":
            try:
                code, raw = self._http_call(
                    base_url,
                    "/printer/objects/query?print_stats&extruder&heater_bed&display_status&virtual_sdcard",
                    api_key=api_key,
                    timeout=timeout,
                )
                if code != 200:
                    return empty
                status = (json.loads(raw).get("result") or {}).get("status") or {}
                ps = status.get("print_stats") if isinstance(status.get("print_stats"), dict) else {}
                ext = status.get("extruder") if isinstance(status.get("extruder"), dict) else {}
                bed = status.get("heater_bed") if isinstance(status.get("heater_bed"), dict) else {}
                disp = status.get("display_status") if isinstance(status.get("display_status"), dict) else {}
                vsd = status.get("virtual_sdcard") if isinstance(status.get("virtual_sdcard"), dict) else {}
                raw_state = str(ps.get("state") or "standby").lower()
                prog = disp.get("progress") if isinstance(disp.get("progress"), (int, float)) else vsd.get("progress")
                return {
                    "reachable": True,
                    "is_printing": raw_state in ("printing", "paused"),
                    "nozzle_c": float(ext["temperature"]) if isinstance(ext.get("temperature"), (int, float)) else None,
                    "nozzle_target_c": float(ext["target"]) if isinstance(ext.get("target"), (int, float)) else None,
                    "bed_c": float(bed["temperature"]) if isinstance(bed.get("temperature"), (int, float)) else None,
                    "bed_target_c": float(bed["target"]) if isinstance(bed.get("target"), (int, float)) else None,
                    "job_name": str(ps.get("filename") or ""),
                    "raw_state": raw_state,
                    "progress_pct": int(round(float(prog) * 100)) if isinstance(prog, (int, float)) else 0,
                }
            except Exception:
                return empty

        # OctoPrint
        try:
            code, raw = self._http_call(base_url, "/api/printer", api_key=api_key, timeout=timeout)
            if code != 200:
                return empty
            data = json.loads(raw)
            st = data.get("state") if isinstance(data.get("state"), dict) else {}
            flags = st.get("flags") if isinstance(st.get("flags"), dict) else {}
            temps = data.get("temperature") if isinstance(data.get("temperature"), dict) else {}
            tool0 = temps.get("tool0") if isinstance(temps.get("tool0"), dict) else {}
            bed = temps.get("bed") if isinstance(temps.get("bed"), dict) else {}

            is_printing = bool(flags.get("printing") or flags.get("paused"))
            raw_state = "paused" if flags.get("paused") else ("printing" if flags.get("printing") else "idle")
            job_name = ""
            progress_pct = 0
            try:
                j_code, j_raw = self._http_call(base_url, "/api/job", api_key=api_key, timeout=timeout)
                if j_code == 200:
                    j_data = json.loads(j_raw)
                    job_name = str(((j_data.get("job") or {}).get("file") or {}).get("name") or "")
                    completion = (j_data.get("progress") or {}).get("completion")
                    if isinstance(completion, (int, float)):
                        progress_pct = int(round(float(completion)))
            except Exception:
                pass

            return {
                "reachable": True,
                "is_printing": is_printing,
                "nozzle_c": float(tool0["actual"]) if isinstance(tool0.get("actual"), (int, float)) else None,
                "nozzle_target_c": float(tool0["target"]) if isinstance(tool0.get("target"), (int, float)) else None,
                "bed_c": float(bed["actual"]) if isinstance(bed.get("actual"), (int, float)) else None,
                "bed_target_c": float(bed.get("target")) if isinstance(bed.get("target"), (int, float)) else None,
                "job_name": job_name,
                "raw_state": raw_state,
                "progress_pct": progress_pct,
            }
        except Exception:
            return empty

    def read_device_telemetry(self, target: dict[str, Any], timeout: float = 1.8) -> tuple[bool, dict[str, Any]]:
        safety = self.check_safety(target, timeout=timeout)
        payload = build_device_status_payload(
            online=bool(safety.get("reachable")),
            raw_state=str(safety.get("raw_state") or "idle"),
            nozzle_c=safety.get("nozzle_c"),
            nozzle_target_c=safety.get("nozzle_target_c"),
            bed_c=safety.get("bed_c"),
            bed_target_c=safety.get("bed_target_c"),
            progress_pct=int(safety.get("progress_pct") or 0),
            job_name=str(safety.get("job_name") or ""),
        )
        return (bool(safety.get("reachable")), payload)

    def upload_gcode(
        self,
        target: dict[str, Any],
        local_path: str,
        desired_name: str,
        plate_index: int = 1,
        folder: str = "",
        timeout: float = 60.0,
    ) -> tuple[bool, str, str]:
        """Upload print file without starting it. Returns (ok, saved_path, friendly_error)."""
        backend, base_url, perm_denied = self.detect_backend(target, timeout=3.0)
        if perm_denied:
            return (False, "", _PERMISSION_HELP)
        if not backend:
            return (False, "", "Could not reach your printer to send the file.")

        try:
            file_bytes, filename = extract_print_file(local_path, desired_name, plate_index=plate_index)
        except Exception as exc:
            return (False, "", str(exc))

        api_key = str(target.get("api_key") or "").strip()
        clean_folder = (folder or "").strip().strip("/").replace("\\", "/")

        if backend == "klipper":
            fields = [("root", "gcodes")]
            if clean_folder:
                fields.append(("path", clean_folder))
            body, content_type = _build_multipart_upload(file_bytes, filename, fields)
            try:
                code, raw = self._http_call(
                    base_url,
                    "/server/files/upload",
                    api_key=api_key,
                    method="POST",
                    data=body,
                    headers={"Content-Type": content_type},
                    timeout=timeout,
                )
            except PermissionError:
                return (False, "", _PERMISSION_HELP)
            except Exception:
                return (False, "", "Something went wrong while sending the file to your printer.")
            if code not in (200, 201):
                return (False, "", "Your printer didn't accept the file. Please try again.")
            saved = f"{clean_folder}/{filename}" if clean_folder else filename
            try:
                item_path = (json.loads(raw).get("item") or {}).get("path")
                if item_path:
                    saved = str(item_path)
            except Exception:
                pass
            return (True, saved, "")

        # OctoPrint
        fields = [("select", "false"), ("print", "false")]
        if clean_folder:
            fields.append(("path", clean_folder))
        body, content_type = _build_multipart_upload(file_bytes, filename, fields)
        try:
            code, raw = self._http_call(
                base_url,
                "/api/files/local",
                api_key=api_key,
                method="POST",
                data=body,
                headers={"Content-Type": content_type},
                timeout=timeout,
            )
        except PermissionError:
            return (False, "", _PERMISSION_HELP)
        except Exception:
            return (False, "", "Something went wrong while sending the file to your printer.")
        if code not in (200, 201, 204):
            return (False, "", "Your printer didn't accept the file. Please try again.")
        saved = f"{clean_folder}/{filename}" if clean_folder else filename
        try:
            local_info = (json.loads(raw).get("files") or {}).get("local") or {}
            if local_info.get("path"):
                saved = str(local_info["path"])
        except Exception:
            pass
        return (True, saved, "")

    def start_print(self, target: dict[str, Any], remote_path: str, timeout: float = 15.0) -> tuple[bool, str]:
        backend, base_url, perm_denied = self.detect_backend(target, timeout=3.0)
        if perm_denied:
            return (False, _PERMISSION_HELP)
        if not backend:
            return (False, "Could not reach your printer to start printing.")

        api_key = str(target.get("api_key") or "").strip()
        encoded = urllib.parse.quote(remote_path, safe="/")

        if backend == "klipper":
            try:
                code, _ = self._http_call(
                    base_url,
                    f"/printer/print/start?filename={encoded}",
                    api_key=api_key,
                    method="POST",
                    data=b"",
                    timeout=timeout,
                )
                if code in (200, 201):
                    return (True, "")
                return (False, "The file was saved, but your printer couldn't start it automatically.")
            except Exception:
                return (False, "The file was saved, but your printer couldn't start it automatically.")

        # OctoPrint
        payload = json.dumps({"command": "select", "print": True}).encode("utf-8")
        try:
            code, _ = self._http_call(
                base_url,
                f"/api/files/local/{encoded}",
                api_key=api_key,
                method="POST",
                data=payload,
                headers={"Content-Type": "application/json"},
                timeout=timeout,
            )
            if code in (200, 201, 204):
                return (True, "")
            return (False, "The file was saved, but your printer couldn't start it automatically.")
        except Exception:
            return (False, "The file was saved, but your printer couldn't start it automatically.")


_PRINTER_CLIENT = AutoPrinterClient()


def build_power_off_prompt_text(printer_name: str, safety: dict[str, Any]) -> str:
    lines = [f"Turn off {printer_name}?"]
    warnings: list[str] = []

    if safety.get("reachable"):
        nozzle_c = safety.get("nozzle_c")
        bed_c = safety.get("bed_c")
        if safety.get("is_printing"):
            job = safety.get("job_name")
            extra = f' ("{job}")' if job else ""
            warnings.append(f"Hold on! {printer_name} is currently printing{extra}. Turning it off now will stop your print.")
        if isinstance(nozzle_c, (int, float)) and nozzle_c > HOT_NOZZLE_WARNING_C:
            warnings.append(
                f"Heads up! The nozzle is still hot ({nozzle_c:.0f}°C). "
                "Turning off power stops the cooling fan and can cause a clog."
            )
        temp_bits = []
        if isinstance(nozzle_c, (int, float)):
            temp_bits.append(f"Nozzle: {nozzle_c:.0f}°C")
        if isinstance(bed_c, (int, float)):
            temp_bits.append(f"Bed: {bed_c:.0f}°C")
        if temp_bits:
            lines.append("")
            lines.append("  •  ".join(temp_bits))
    else:
        lines.append("")
        lines.append(f"Couldn't check if {printer_name} is busy or still cooling down right now.")

    if warnings:
        lines.append("")
        lines.extend(warnings)

    lines.append("")
    lines.append("Are you sure you want to turn the power off?")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Layer 4: Silent Verified GitHub Updater (Zero Jargon Messages)
# ---------------------------------------------------------------------------


def _version_tuple(text: str) -> tuple[int, ...]:
    cleaned = str(text or "").strip().lstrip("vV")
    core = re.split(r"[-+]", cleaned, maxsplit=1)[0]
    nums: list[int] = []
    for part in core.split("."):
        match = re.match(r"(\d+)", part.strip())
        if not match:
            break
        nums.append(int(match.group(1)))
    return tuple(nums) if nums else (0,)


def is_newer_release(latest: str, current: str) -> bool:
    lv = _version_tuple(latest)
    cv = _version_tuple(current)
    width = max(len(lv), len(cv))
    return lv + (0,) * (width - len(lv)) > cv + (0,) * (width - len(cv))


def _fetch_bytes(url: str, accept: str, timeout: float = 8.0) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"TH3D-EZPlug-OrcaSlicer/{PLUGIN_VERSION}",
            "Accept": accept,
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(MAX_RELEASE_BYTES + 1)
        if len(data) > MAX_RELEASE_BYTES:
            raise ValueError("Update file is unexpectedly large.")
        return data


def _extract_checksum(text: str) -> str:
    match = re.search(r"\b([0-9a-fA-F]{64})\b", (text or "").strip())
    return match.group(1).lower() if match else ""


class ReleaseUpdater:
    """Checks and installs verified updates from GitHub Releases silently."""

    @staticmethod
    def verify_source(source_text: str, expected_digest: str = "") -> tuple[bool, str]:
        raw = source_text.encode("utf-8")
        if not raw or len(raw) > MAX_RELEASE_BYTES:
            return (False, "The update download looked incomplete. Please try again later.")
        if "[tool.orcaslicer.plugin]" not in source_text or "class EZPlugOrcaPlugin" not in source_text:
            return (False, "The downloaded update didn't look right, so nothing was changed.")
        if expected_digest:
            actual = hashlib.sha256(raw).hexdigest().lower()
            if actual != expected_digest.strip().lower():
                return (False, "The update couldn't be verified, so your current version was kept safe.")
        try:
            compile(source_text, PLUGIN_FILENAME, "exec")
        except SyntaxError:
            return (False, "The downloaded update had a problem, so your current version was kept safe.")
        return (True, "")

    @staticmethod
    def check_latest(
        repo: str = GITHUB_REPO,
        current_version: str = PLUGIN_VERSION,
        api_url: str | None = None,
        timeout: float = 6.0,
    ) -> dict[str, Any]:
        target_url = api_url or f"https://api.github.com/repos/{repo}/releases/latest"
        try:
            raw = _fetch_bytes(target_url, "application/vnd.github+json", timeout=timeout)
            payload = json.loads(raw.decode("utf-8", errors="replace"))
        except PermissionError:
            return {
                "ok": False,
                "update_available": False,
                "current_version": current_version,
                "latest_version": "",
                "download_url": "",
                "checksum_url": "",
                "release_url": f"https://github.com/{repo}/releases/latest",
                "notes": "",
                "message": "Turn on Full Access in File → Plugins → Permissions to check for updates.",
            }
        except Exception:
            return {
                "ok": False,
                "update_available": False,
                "current_version": current_version,
                "latest_version": "",
                "download_url": "",
                "checksum_url": "",
                "release_url": f"https://github.com/{repo}/releases/latest",
                "notes": "",
                "message": "Couldn't check for updates right now. Please try again later.",
            }

        tag = str(payload.get("tag_name") or "").strip()
        latest = tag.lstrip("vV")
        release_url = str(payload.get("html_url") or f"https://github.com/{repo}/releases/latest")
        notes = str(payload.get("body") or "").strip()

        download_url = ""
        checksum_url = ""
        for asset in payload.get("assets") or []:
            if not isinstance(asset, dict):
                continue
            name = str(asset.get("name") or "")
            url = str(asset.get("browser_download_url") or "")
            if name == PLUGIN_FILENAME and url:
                download_url = url
            elif name == f"{PLUGIN_FILENAME}.sha256" and url:
                checksum_url = url

        if not download_url and tag:
            download_url = f"https://raw.githubusercontent.com/{repo}/{urllib.parse.quote(tag)}/{PLUGIN_FILENAME}"

        available = bool(latest) and is_newer_release(latest, current_version)
        return {
            "ok": True,
            "update_available": available,
            "current_version": current_version,
            "latest_version": latest,
            "download_url": download_url,
            "checksum_url": checksum_url,
            "release_url": release_url,
            "notes": notes,
            "message": f"Version {latest} is ready!" if available else "You're up to date!",
        }

    @classmethod
    def install(cls, update_info: dict[str, Any], target_path: str | None = None, timeout: float = 15.0) -> dict[str, Any]:
        download_url = str(update_info.get("download_url") or "").strip()
        checksum_url = str(update_info.get("checksum_url") or "").strip()
        new_version = str(update_info.get("latest_version") or "").strip()

        if not download_url:
            return {"ok": False, "version": "", "message": "No update file was found for this version."}

        try:
            source_text = _fetch_bytes(download_url, "application/octet-stream", timeout=timeout).decode("utf-8")
            expected = ""
            if checksum_url:
                sha_text = _fetch_bytes(checksum_url, "text/plain", timeout=timeout).decode("utf-8", errors="replace")
                expected = _extract_checksum(sha_text)
                if not expected:
                    return {"ok": False, "version": new_version, "message": "Couldn't verify the update, so nothing was changed."}
        except PermissionError:
            return {
                "ok": False,
                "version": new_version,
                "message": "Turn on Full Access in File → Plugins → Permissions to install updates.",
            }
        except Exception:
            return {
                "ok": False,
                "version": new_version,
                "message": "Couldn't download the update right now. Please try again later.",
            }

        ok, err_msg = cls.verify_source(source_text, expected_digest=expected)
        if not ok:
            return {"ok": False, "version": new_version, "message": err_msg}

        dest = target_path or os.path.abspath(__file__)
        tmp_path = ""
        try:
            folder = os.path.dirname(os.path.abspath(dest)) or "."
            fd, tmp_path = tempfile.mkstemp(prefix=".th3d_ezplug_", suffix=".py", dir=folder)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(source_text)
            os.replace(tmp_path, dest)
            tmp_path = ""
        except PermissionError:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            return {
                "ok": False,
                "version": new_version,
                "message": "OrcaSlicer blocked saving the update. You can download the latest version from GitHub instead.",
            }
        except Exception:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            return {
                "ok": False,
                "version": new_version,
                "message": "Couldn't finish saving the update. Please try again later.",
            }

        return {
            "ok": True,
            "version": new_version,
            "verified": bool(expected),
            "message": f"Updated to version {new_version}! Restart OrcaSlicer when you're ready to use it.",
        }


# ---------------------------------------------------------------------------
# Layer 5: Friendly, Zero-Jargon User Interfaces
# ---------------------------------------------------------------------------

POWER_CARD_HTML = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
  * { box-sizing: border-box; }
  body {
    font-family: var(--orca-font, system-ui, -apple-system, sans-serif);
    margin: 0; padding: 10px;
    color: var(--orca-fg, #e8eaed);
    background: var(--orca-bg, #1c1f24);
    font-size: 13px;
  }
  .card {
    border: 1px solid var(--orca-border, #343a44);
    border-radius: 10px;
    padding: 13px;
  }
  .top {
    display: flex; align-items: center; justify-content: space-between;
    gap: 8px; margin-bottom: 10px;
  }
  .printer {
    font-weight: 700; font-size: 14.5px;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  .watts {
    font-size: 12px; font-weight: 600; color: var(--orca-muted, #9aa4b2);
    white-space: nowrap;
  }
  .status-pill {
    display: inline-flex; align-items: center; gap: 7px;
    padding: 4px 11px; border-radius: 999px;
    font-size: 12px; font-weight: 700; margin-bottom: 11px;
  }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: currentColor; }
  .pill-on { background: rgba(0, 174, 66, 0.2); color: #2ecc71; border: 1px solid #00ae42; }
  .pill-off { background: rgba(140, 150, 165, 0.16); color: #c3cad4; border: 1px solid #6c7685; }
  .pill-wait { background: rgba(0, 180, 216, 0.16); color: #48cae4; border: 1px solid #00b4d8; }
  .pill-none { background: rgba(243, 156, 18, 0.18); color: #f5b041; border: 1px solid #d68910; }
  .notice {
    display: none; border-radius: 7px; padding: 7px 9px;
    font-size: 12px; line-height: 1.35; margin-bottom: 10px;
  }
  .notice.show { display: block; }
  .notice-info { background: rgba(0, 180, 216, 0.14); border: 1px solid #00b4d8; color: #b8ecf8; }
  .notice-warn { background: rgba(243, 156, 18, 0.15); border: 1px solid #d68910; color: #fad7a0; }
  .notice-update {
    background: rgba(0, 174, 66, 0.18); border: 1px solid #00ae42;
    color: var(--orca-fg, #e8eaed); cursor: pointer; font-weight: 600;
  }
  button {
    width: 100%; border-radius: 7px; cursor: pointer;
    font-weight: 600; font-size: 13px; border: 1px solid transparent;
    padding: 9px 12px;
  }
  button:disabled { opacity: 0.5; cursor: not-allowed; }
  button:not(:disabled):hover { filter: brightness(1.07); }
  .btn-on { background: var(--orca-accent, #00ae42); color: var(--orca-accent-fg, #fff); }
  .btn-off { background: #c0392b; color: #fff; }
  .btn-link { background: var(--orca-accent, #00ae42); color: var(--orca-accent-fg, #fff); }
  .row {
    display: flex; gap: 6px; margin-top: 8px;
  }
  .btn-small {
    padding: 6px 8px; font-size: 12px; font-weight: 500;
    background: transparent; color: var(--orca-fg, #e8eaed);
    border-color: var(--orca-border, #454c58);
  }
  .btn-refresh { flex: 0 0 42px; }
  .brand {
    margin-top: 9px; font-size: 10.5px; text-align: center;
    color: var(--orca-muted, #8e97a4);
  }
</style>
</head>
<body>
  <div class="card">
    <div class="top">
      <div class="printer" id="printerName">Printer Power</div>
      <div class="watts" id="wattsText"></div>
    </div>

    <div class="status-pill pill-none" id="statusPill">
      <span class="dot"></span>
      <span id="statusText">Checking...</span>
    </div>

    <div class="notice notice-info" id="wakeBanner"></div>
    <div class="notice notice-warn" id="msgBanner"></div>
    <div class="notice notice-update" id="updateBanner"></div>

    <button type="button" class="btn-link" id="powerBtn" disabled>Checking...</button>

    <div class="row">
      <button type="button" class="btn-small" id="setupBtn">Setup</button>
      <button type="button" class="btn-small btn-refresh" id="refreshBtn" title="Refresh">&#8635;</button>
    </div>
    <div class="brand">EZPlug for OrcaSlicer</div>
  </div>

<script>
  const printerEl = document.getElementById("printerName");
  const wattsEl = document.getElementById("wattsText");
  const pillEl = document.getElementById("statusPill");
  const statusEl = document.getElementById("statusText");
  const wakeEl = document.getElementById("wakeBanner");
  const msgEl = document.getElementById("msgBanner");
  const updateEl = document.getElementById("updateBanner");
  const powerBtn = document.getElementById("powerBtn");
  const setupBtn = document.getElementById("setupBtn");
  const refreshBtn = document.getElementById("refreshBtn");

  let mode = "none";

  function send(payload) {
    if (window.orca && typeof window.orca.postMessage === "function") {
      window.orca.postMessage(payload);
    }
  }

  function showNotice(el, text) {
    if (text) {
      el.textContent = text;
      el.classList.add("show");
    } else {
      el.textContent = "";
      el.classList.remove("show");
    }
  }

  function handleMessage(msg) {
    if (!msg) return;
    if (msg.type === "wake_status") {
      showNotice(wakeEl, msg.text || "");
      return;
    }
    if (msg.type === "update_ready") {
      if (msg.available && msg.version) {
        showNotice(updateEl, "Update ready (v" + msg.version + ") — Click to install");
      } else {
        showNotice(updateEl, "");
      }
      return;
    }

    printerEl.textContent = msg.printer || "My Printer";
    showNotice(wakeEl, msg.wake_text || "");
    showNotice(msgEl, msg.message || "");
    if (msg.update_available && msg.latest_version) {
      showNotice(updateEl, "Update ready (v" + msg.latest_version + ") — Click to install");
    } else {
      showNotice(updateEl, "");
    }

    if (!msg.linked) {
      mode = "none";
      wattsEl.textContent = "";
      pillEl.className = "status-pill pill-none";
      statusEl.textContent = "NOT LINKED";
      powerBtn.className = "btn-link";
      powerBtn.textContent = "Link a Plug";
      powerBtn.disabled = false;
      return;
    }

    const power = String(msg.power || "").toUpperCase();
    wattsEl.textContent = typeof msg.watts === "number" ? Math.round(msg.watts) + " W" : "";

    if (power === "ON") {
      mode = "on";
      pillEl.className = "status-pill pill-on";
      statusEl.textContent = "ON";
      powerBtn.className = "btn-off";
      powerBtn.textContent = "Turn Off";
      powerBtn.disabled = false;
    } else if (power === "OFF") {
      mode = "off";
      pillEl.className = "status-pill pill-off";
      statusEl.textContent = "OFF";
      powerBtn.className = "btn-on";
      powerBtn.textContent = "Turn On";
      powerBtn.disabled = false;
    } else {
      mode = "wait";
      pillEl.className = "status-pill pill-wait";
      statusEl.textContent = power === "LOCKED" ? "NEEDS PASSWORD" : "OFFLINE";
      powerBtn.className = "btn-on";
      powerBtn.textContent = power === "LOCKED" ? "Open Setup" : "Try Turn On";
      powerBtn.disabled = false;
    }
  }

  if (window.orca && typeof window.orca.onMessage === "function") {
    window.orca.onMessage(handleMessage);
  }

  powerBtn.addEventListener("click", () => {
    if (mode === "none" || statusEl.textContent === "NEEDS PASSWORD") {
      send({ action: "open_setup" });
      return;
    }
    powerBtn.disabled = true;
    send({ action: "toggle" });
  });
  setupBtn.addEventListener("click", () => send({ action: "open_setup" }));
  refreshBtn.addEventListener("click", () => send({ action: "refresh" }));
  updateEl.addEventListener("click", () => {
    showNotice(updateEl, "Updating...");
    send({ action: "quick_update" });
  });

  send({ action: "refresh" });
</script>
</body>
</html>
"""

SETUP_WINDOW_HTML = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
  * { box-sizing: border-box; }
  body {
    font-family: var(--orca-font, system-ui, -apple-system, sans-serif);
    margin: 0; padding: 18px;
    color: var(--orca-fg, #e8eaed);
    background: var(--orca-bg, #1c1f24);
    font-size: 13px;
  }
  h2 { margin: 0 0 4px 0; font-size: 18px; }
  h3 { margin: 0 0 6px 0; font-size: 15px; }
  .lead { color: var(--orca-muted, #9aa4b2); font-size: 13px; margin: 0 0 14px 0; line-height: 1.4; }
  .steps { display: flex; gap: 8px; margin-bottom: 14px; }
  .step-dot {
    flex: 1; padding: 6px 8px; border-radius: 6px; text-align: center;
    font-size: 11.5px; font-weight: 600;
    border: 1px solid var(--orca-border, #343a44); color: var(--orca-muted, #9aa4b2);
  }
  .step-dot.active {
    border-color: #00ae42; color: #e8eaed; background: rgba(0, 174, 66, 0.14);
  }
  .card {
    border: 1px solid var(--orca-border, #343a44);
    border-radius: 10px; padding: 14px; margin-bottom: 12px;
  }
  .view { display: none; }
  .view.active { display: block; }
  .btn {
    padding: 9px 14px; border-radius: 7px; font-weight: 600; font-size: 13px;
    cursor: pointer; border: 1px solid transparent;
  }
  .btn:disabled { opacity: 0.5; cursor: not-allowed; }
  .btn:not(:disabled):hover { filter: brightness(1.07); }
  .primary { background: var(--orca-accent, #00ae42); color: var(--orca-accent-fg, #fff); }
  .secondary { background: #2b3038; color: var(--orca-fg, #e8eaed); border-color: var(--orca-border, #454c58); }
  .danger { background: #c0392b; color: #fff; }
  .link-btn {
    background: transparent; border: none; color: #48cae4; padding: 4px 0;
    font-size: 12.5px; cursor: pointer; text-decoration: underline;
  }
  .row { display: flex; gap: 8px; align-items: center; }
  .between { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
  .plug-item {
    display: flex; justify-content: space-between; align-items: center; gap: 10px;
    border: 1px solid var(--orca-border, #343a44); border-radius: 8px;
    padding: 10px 12px; margin-top: 8px;
  }
  .badge {
    display: inline-block; padding: 2px 7px; border-radius: 999px;
    font-size: 10.5px; font-weight: 700; margin-left: 6px;
  }
  .badge-ez { background: rgba(0, 174, 66, 0.22); color: #2ecc71; border: 1px solid #00ae42; }
  .badge-smart { background: rgba(0, 180, 216, 0.18); color: #48cae4; border: 1px solid #00b4d8; }
  .badge-lock { background: rgba(243, 156, 18, 0.2); color: #f5b041; border: 1px solid #d68910; }
  .muted { color: var(--orca-muted, #9aa4b2); font-size: 12px; }
  .field { margin-bottom: 10px; }
  label { display: block; font-size: 12px; font-weight: 600; margin-bottom: 4px; }
  input[type="text"], input[type="number"], input[type="password"], select {
    width: 100%; padding: 8px 9px; border-radius: 6px;
    border: 1px solid var(--orca-border, #454c58);
    background: #14171c; color: var(--orca-fg, #e8eaed); font-size: 13px;
  }
  .check { display: flex; align-items: center; gap: 8px; font-size: 12.5px; margin: 8px 0; font-weight: 400; }
  .alert {
    display: none; border-radius: 7px; padding: 9px 11px; margin-bottom: 12px;
    font-size: 12.5px; line-height: 1.4;
  }
  .alert.show { display: block; }
  .alert.ok { background: rgba(0, 174, 66, 0.16); border: 1px solid #00ae42; color: #b8f0ca; }
  .alert.warn { background: rgba(243, 156, 18, 0.16); border: 1px solid #d68910; color: #fad7a0; }
  .progress { height: 7px; background: #14171c; border-radius: 999px; overflow: hidden; margin-top: 10px; display: none; }
  .progress.show { display: block; }
  .progress > div { height: 100%; width: 0%; background: linear-gradient(90deg, #00ae42, #00b4d8); }
  details { margin-top: 10px; }
  summary { cursor: pointer; font-weight: 600; font-size: 12.5px; color: var(--orca-muted, #9aa4b2); }
  .checklist { margin: 10px 0 0 0; padding-left: 18px; line-height: 1.65; font-size: 13px; }
  .manual-box { display: none; margin-top: 10px; padding-top: 10px; border-top: 1px solid var(--orca-border, #343a44); }
  .manual-box.show { display: block; }
</style>
</head>
<body>
  <div class="between" style="margin-bottom:8px;">
    <h2>EZPlug for OrcaSlicer</h2>
    <span class="muted" id="verText">v1.0.0</span>
  </div>

  <div class="alert" id="alertBox"></div>

  <!-- Guided Step 1: Find My Plugs -->
  <div class="view" id="view-step1">
    <div class="steps">
      <div class="step-dot active">1. Find My Plugs</div>
      <div class="step-dot">2. Pick Your Printer</div>
      <div class="step-dot">3. All Set!</div>
    </div>
    <div class="card">
      <h3>Let's find your smart plug</h3>
      <p class="lead">Make sure your TH3D EZPlug is plugged in and connected to the same Wi-Fi network as this computer.</p>
      <div class="row">
        <button type="button" class="btn primary" id="findBtn">Find My Plugs</button>
        <button type="button" class="btn secondary" id="stopFindBtn" style="display:none;">Stop</button>
        <span class="muted" id="findStatus"></span>
      </div>
      <div class="progress" id="progWrap"><div id="progBar"></div></div>
      <div id="foundList"></div>

      <div style="margin-top:12px;">
        <button type="button" class="link-btn" id="toggleManualBtn">Plug not showing up? Enter address manually</button>
      </div>
      <div class="manual-box" id="manualBox">
        <div class="field">
          <label>Plug address (from your router or plug screen)</label>
          <div class="row">
            <input type="text" id="manualAddr" placeholder="Example: 192.168.1.105" />
            <button type="button" class="btn secondary" id="useManualBtn">Use Plug</button>
          </div>
        </div>
      </div>
    </div>
    <div id="backToMyPlugsWrap" style="display:none;">
      <button type="button" class="btn secondary" id="backToListBtn">Back to My Plugs</button>
    </div>
  </div>

  <!-- Guided Step 2: Pick Your Printer -->
  <div class="view" id="view-step2">
    <div class="steps">
      <div class="step-dot">1. Find My Plugs</div>
      <div class="step-dot active">2. Pick Your Printer</div>
      <div class="step-dot">3. All Set!</div>
    </div>
    <div class="card">
      <h3>Which printer is plugged into <span id="pickedPlugLabel">this plug</span>?</h3>
      <p class="lead">Pick the matching printer from OrcaSlicer so the power button always controls the right one.</p>
      <div class="field">
        <label>Pick Your Printer</label>
        <select id="printerChoice"></select>
      </div>
      <div class="field">
        <label>Friendly plug name (optional)</label>
        <input type="text" id="plugNickname" placeholder="Example: Workbench EZPlug" />
      </div>
      <div class="row" style="margin-top:12px;">
        <button type="button" class="btn secondary" id="step2BackBtn">Back</button>
        <button type="button" class="btn primary" id="linkPlugBtn">Link Plug</button>
      </div>
    </div>
  </div>

  <!-- Guided Step 3: All Set! -->
  <div class="view" id="view-step3">
    <div class="steps">
      <div class="step-dot">1. Find My Plugs</div>
      <div class="step-dot">2. Pick Your Printer</div>
      <div class="step-dot active">3. All Set!</div>
    </div>
    <div class="card">
      <h3>You're all set!</h3>
      <p class="lead" id="doneSummary">Your smart plug is linked and ready to use.</p>
      <div style="font-weight:600; margin-top:8px;">One-time OrcaSlicer checklist:</div>
      <ol class="checklist">
        <li>Open <strong>Preferences → Developer → Experimental Features</strong> and turn on <strong>Use printer agents instead of print hosts</strong>.</li>
        <li>In your printer's connection settings, choose <strong>EZPlug for OrcaSlicer</strong>.</li>
      </ol>
      <div class="row" style="margin-top:14px;">
        <button type="button" class="btn primary" id="finishBtn">Go to My Plugs</button>
      </div>
    </div>
  </div>

  <!-- Returning User View: My Plugs -->
  <div class="view" id="view-list">
    <div class="card">
      <div class="between" style="margin-bottom:6px;">
        <h3 style="margin:0;">My Plugs</h3>
        <button type="button" class="btn primary" id="addAnotherBtn">Find Another Plug</button>
      </div>
      <div id="linkedList"></div>
    </div>

    <div class="card">
      <div class="between">
        <div>
          <h3 style="margin:0;">Updates</h3>
          <div class="muted" id="updateStatus">Check anytime for the latest version from TH3D Studio.</div>
        </div>
        <div class="row">
          <button type="button" class="btn secondary" id="checkUpdBtn">Check for Updates</button>
          <button type="button" class="btn primary" id="installUpdBtn" style="display:none;">Install Update</button>
        </div>
      </div>
    </div>

    <div class="card">
      <details>
        <summary>More Options</summary>
        <div style="margin-top:10px;">
          <label class="check">
            <input type="checkbox" id="optCheckUpdates" checked />
            Check for updates automatically when OrcaSlicer starts
          </label>
          <label class="check">
            <input type="checkbox" id="optAutoUpdate" />
            Download and install updates automatically in the background
          </label>
          <div class="field" style="margin-top:10px;">
            <label>Plug password — username (only if you set one on your plug)</label>
            <input type="text" id="optUser" placeholder="Optional" />
          </div>
          <div class="field">
            <label>Plug password</label>
            <input type="password" id="optPass" placeholder="Optional" />
          </div>
          <div class="field">
            <label>Custom home network range (only if auto-find misses your plug)</label>
            <input type="text" id="optNet" placeholder="Leave blank for automatic" />
          </div>
          <div class="row">
            <div class="field" style="flex:1;">
              <label>Wait time for printer startup (seconds)</label>
              <input type="number" id="optWait" min="15" max="900" value="180" />
            </div>
            <div class="field" style="flex:1;">
              <label>How often to check while starting (seconds)</label>
              <input type="number" id="optInterval" min="2" max="120" value="15" />
            </div>
          </div>
          <button type="button" class="btn secondary" id="saveMoreBtn">Save Options</button>
        </div>
      </details>
    </div>
  </div>

<script>
  let state = {
    version: "1.0.0",
    activePrinter: "",
    printers: [],
    config: { app: {}, links: {} },
    foundPlugs: [],
    pickedPlug: null,
    updateInfo: null,
  };

  function send(payload) {
    if (window.orca && typeof window.orca.postMessage === "function") {
      window.orca.postMessage(payload);
    }
  }

  function showView(name) {
    document.querySelectorAll(".view").forEach((el) => {
      el.classList.toggle("active", el.id === "view-" + name);
    });
    const hasLinks = Object.keys((state.config && state.config.links) || {}).length > 0;
    document.getElementById("backToMyPlugsWrap").style.display = (name === "step1" && hasLinks) ? "block" : "none";
  }

  function showAlert(text, kind) {
    const box = document.getElementById("alertBox");
    if (!text) {
      box.className = "alert";
      box.textContent = "";
      return;
    }
    box.className = "alert show " + (kind || "ok");
    box.textContent = text;
  }

  function populatePrinters() {
    const sel = document.getElementById("printerChoice");
    sel.innerHTML = "";
    const names = Array.isArray(state.printers) ? [...state.printers] : [];
    if (state.activePrinter && !names.includes(state.activePrinter)) {
      names.unshift(state.activePrinter);
    }
    if (names.length === 0) {
      const opt = document.createElement("option");
      opt.value = "My Printer";
      opt.textContent = "My Printer";
      sel.appendChild(opt);
      return;
    }
    for (const name of names) {
      const opt = document.createElement("option");
      opt.value = name;
      opt.textContent = name + (name === state.activePrinter ? " (Current)" : "");
      sel.appendChild(opt);
    }
    if (state.activePrinter) sel.value = state.activePrinter;
  }

  function renderFoundPlugs() {
    const box = document.getElementById("foundList");
    box.innerHTML = "";
    for (const plug of state.foundPlugs) {
      const row = document.createElement("div");
      row.className = "plug-item";

      const info = document.createElement("div");
      const title = document.createElement("strong");
      title.textContent = plug.label || "Smart Plug";
      info.appendChild(title);

      const badge = document.createElement("span");
      if (plug.is_ezplug) {
        badge.className = "badge badge-ez";
        badge.textContent = "TH3D EZPlug";
      } else if (plug.password_needed) {
        badge.className = "badge badge-lock";
        badge.textContent = "Password needed";
      } else {
        badge.className = "badge badge-smart";
        badge.textContent = "Smart Plug";
      }
      info.appendChild(badge);

      const sub = document.createElement("div");
      sub.className = "muted";
      const bits = [plug.power === "LOCKED" ? "Protected" : ("Currently " + (plug.power || "unknown"))];
      if (typeof plug.watts === "number") bits.push(Math.round(plug.watts) + " W");
      sub.textContent = bits.join("  •  ");
      info.appendChild(sub);

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn primary";
      btn.textContent = "Select Plug";
      btn.addEventListener("click", () => {
        state.pickedPlug = plug;
        document.getElementById("pickedPlugLabel").textContent = plug.label || "this plug";
        document.getElementById("plugNickname").value = plug.password_needed ? "" : (plug.label || "");
        populatePrinters();
        showAlert("", "");
        showView("step2");
      });

      row.appendChild(info);
      row.appendChild(btn);
      box.appendChild(row);
    }
  }

  function renderLinkedList() {
    const box = document.getElementById("linkedList");
    box.innerHTML = "";
    const entries = Object.entries((state.config && state.config.links) || {});
    if (entries.length === 0) {
      const p = document.createElement("p");
      p.className = "muted";
      p.textContent = "No plugs linked yet. Click Find Another Plug to get started.";
      box.appendChild(p);
      return;
    }
    for (const [printerName, link] of entries) {
      const row = document.createElement("div");
      row.className = "plug-item";

      const info = document.createElement("div");
      const title = document.createElement("strong");
      title.textContent = printerName;
      info.appendChild(title);
      const sub = document.createElement("div");
      sub.className = "muted";
      sub.textContent = (link.plug_label || "Linked Smart Plug") + (link.outlet > 1 ? "  •  Outlet " + link.outlet : "");
      info.appendChild(sub);

      const actions = document.createElement("div");
      actions.className = "row";

      const toggleAuto = document.createElement("button");
      toggleAuto.type = "button";
      toggleAuto.className = "btn secondary";
      toggleAuto.style.padding = "6px 9px";
      toggleAuto.style.fontSize = "11.5px";
      toggleAuto.textContent = link.start_right_away_when_on ? "Auto-start: On" : "Always Ask";
      toggleAuto.addEventListener("click", () => {
        send({
          action: "toggle_auto_start",
          printer_name: printerName,
          enabled: !link.start_right_away_when_on,
        });
      });

      const removeBtn = document.createElement("button");
      removeBtn.type = "button";
      removeBtn.className = "btn danger";
      removeBtn.style.padding = "6px 9px";
      removeBtn.style.fontSize = "11.5px";
      removeBtn.textContent = "Unlink";
      removeBtn.addEventListener("click", () => {
        send({ action: "unlink_printer", printer_name: printerName });
      });

      actions.appendChild(toggleAuto);
      actions.appendChild(removeBtn);
      row.appendChild(info);
      row.appendChild(actions);
      box.appendChild(row);
    }
  }

  function applyUpdateInfo(info) {
    state.updateInfo = info;
    const status = document.getElementById("updateStatus");
    const installBtn = document.getElementById("installUpdBtn");
    if (!info) return;
    status.textContent = info.message || "You're up to date!";
    installBtn.style.display = (info.ok && info.update_available) ? "inline-block" : "none";
  }

  function onMessage(msg) {
    if (!msg) return;
    if (msg.type === "init") {
      state.version = msg.version || state.version;
      state.activePrinter = msg.active_printer || "";
      state.printers = msg.printers || [];
      state.config = msg.config || { app: {}, links: {} };
      document.getElementById("verText").textContent = "v" + state.version;

      const app = state.config.app || {};
      document.getElementById("optCheckUpdates").checked = app.check_updates !== false;
      document.getElementById("optAutoUpdate").checked = Boolean(app.auto_update);
      document.getElementById("optUser").value = app.plug_username || "";
      document.getElementById("optPass").value = app.plug_password || "";
      document.getElementById("optNet").value = app.custom_network || "";
      document.getElementById("optWait").value = app.wait_timeout_sec || 180;
      document.getElementById("optInterval").value = app.check_interval_sec || 15;

      populatePrinters();
      renderLinkedList();
      if (msg.update_info) applyUpdateInfo(msg.update_info);

      const hasLinks = Object.keys(state.config.links || {}).length > 0;
      showView(msg.start_view || (hasLinks ? "list" : "step1"));
      return;
    }

    if (msg.type === "scan_progress") {
      const wrap = document.getElementById("progWrap");
      const bar = document.getElementById("progBar");
      wrap.classList.add("show");
      const pct = msg.total > 0 ? Math.round((msg.checked / msg.total) * 100) : 0;
      bar.style.width = pct + "%";
      document.getElementById("findStatus").textContent = "Searching your home network... " + pct + "%";
      if (msg.plug) {
        state.foundPlugs.push(msg.plug);
        renderFoundPlugs();
      }
      return;
    }

    if (msg.type === "scan_done") {
      document.getElementById("findBtn").disabled = false;
      document.getElementById("stopFindBtn").style.display = "none";
      document.getElementById("progWrap").classList.remove("show");
      state.foundPlugs = msg.plugs || [];
      renderFoundPlugs();
      if (!msg.ok) {
        document.getElementById("findStatus").textContent = "";
        showAlert(msg.message || "Couldn't finish searching right now.", "warn");
      } else if (state.foundPlugs.length === 0) {
        document.getElementById("findStatus").textContent = "No plugs found yet. Try entering the address manually below.";
      } else {
        document.getElementById("findStatus").textContent = "Found " + state.foundPlugs.length + " plug(s)! Pick one below.";
        showAlert("", "");
      }
      return;
    }

    if (msg.type === "links_updated") {
      state.config = msg.config || state.config;
      renderLinkedList();
      if (msg.go_done) {
        document.getElementById("doneSummary").textContent = msg.message || "Your smart plug is linked and ready.";
        showView("step3");
      } else if (msg.message) {
        showAlert(msg.message, "ok");
      }
      return;
    }

    if (msg.type === "options_saved") {
      state.config = msg.config || state.config;
      showAlert("Your preferences have been saved.", "ok");
      return;
    }

    if (msg.type === "update_info") {
      document.getElementById("checkUpdBtn").disabled = false;
      applyUpdateInfo(msg.info);
      return;
    }

    if (msg.type === "update_result") {
      document.getElementById("installUpdBtn").disabled = false;
      const res = msg.result || {};
      showAlert(res.message || "Done.", res.ok ? "ok" : "warn");
      if (res.ok) {
        document.getElementById("updateStatus").textContent = res.message;
        document.getElementById("installUpdBtn").style.display = "none";
      }
      return;
    }
  }

  if (window.orca && typeof window.orca.onMessage === "function") {
    window.orca.onMessage(onMessage);
  }

  document.getElementById("findBtn").addEventListener("click", () => {
    state.foundPlugs = [];
    renderFoundPlugs();
    showAlert("", "");
    document.getElementById("findBtn").disabled = true;
    document.getElementById("stopFindBtn").style.display = "inline-block";
    document.getElementById("progWrap").classList.add("show");
    document.getElementById("progBar").style.width = "0%";
    document.getElementById("findStatus").textContent = "Starting search...";
    send({ action: "start_scan" });
  });

  document.getElementById("stopFindBtn").addEventListener("click", () => send({ action: "stop_scan" }));

  document.getElementById("toggleManualBtn").addEventListener("click", () => {
    document.getElementById("manualBox").classList.toggle("show");
  });

  document.getElementById("useManualBtn").addEventListener("click", () => {
    const addr = document.getElementById("manualAddr").value.trim();
    if (!addr) {
      showAlert("Please type your plug's address first.", "warn");
      return;
    }
    state.pickedPlug = { address: addr, label: "Smart Plug", is_ezplug: false };
    document.getElementById("pickedPlugLabel").textContent = "this plug";
    document.getElementById("plugNickname").value = "";
    populatePrinters();
    showAlert("", "");
    showView("step2");
  });

  document.getElementById("step2BackBtn").addEventListener("click", () => showView("step1"));
  document.getElementById("backToListBtn").addEventListener("click", () => showView("list"));
  document.getElementById("addAnotherBtn").addEventListener("click", () => {
    state.foundPlugs = [];
    renderFoundPlugs();
    document.getElementById("findStatus").textContent = "";
    showView("step1");
  });
  document.getElementById("finishBtn").addEventListener("click", () => showView("list"));

  document.getElementById("linkPlugBtn").addEventListener("click", () => {
    if (!state.pickedPlug || !state.pickedPlug.address) return;
    const printerName = document.getElementById("printerChoice").value;
    const nickname = document.getElementById("plugNickname").value.trim();
    send({
      action: "link_plug",
      printer_name: printerName,
      plug_address: state.pickedPlug.address,
      plug_label: nickname || state.pickedPlug.label || "Smart Plug",
    });
  });

  document.getElementById("saveMoreBtn").addEventListener("click", () => {
    send({
      action: "save_options",
      app: {
        check_updates: document.getElementById("optCheckUpdates").checked,
        auto_update: document.getElementById("optAutoUpdate").checked,
        plug_username: document.getElementById("optUser").value.trim(),
        plug_password: document.getElementById("optPass").value,
        custom_network: document.getElementById("optNet").value.trim(),
        wait_timeout_sec: parseInt(document.getElementById("optWait").value, 10) || 180,
        check_interval_sec: parseInt(document.getElementById("optInterval").value, 10) || 15,
      },
    });
  });

  document.getElementById("checkUpdBtn").addEventListener("click", () => {
    document.getElementById("checkUpdBtn").disabled = true;
    document.getElementById("updateStatus").textContent = "Checking for updates...";
    send({ action: "check_updates" });
  });

  document.getElementById("installUpdBtn").addEventListener("click", () => {
    document.getElementById("installUpdBtn").disabled = true;
    document.getElementById("updateStatus").textContent = "Installing update...";
    send({ action: "install_update" });
  });

  send({ action: "init" });
</script>
</body>
</html>
"""

CONFIG_FALLBACK_HTML = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
  body {
    font-family: var(--orca-font, system-ui, sans-serif);
    padding: 16px; color: var(--orca-fg, #e8eaed); background: var(--orca-bg, #1c1f24);
    font-size: 13px; line-height: 1.5;
  }
  .card { border: 1px solid var(--orca-border, #343a44); border-radius: 8px; padding: 14px; }
  h3 { margin: 0 0 8px 0; }
  .muted { color: var(--orca-muted, #9aa4b2); }
</style>
</head>
<body>
  <div class="card">
    <h3>EZPlug for OrcaSlicer</h3>
    <p>For the easiest setup, click the <strong>Setup</strong> button on the <strong>Printer Power</strong> card inside the <strong>Prepare</strong> or <strong>Preview</strong> tab.</p>
    <p class="muted">You can find your TH3D EZPlug automatically, link it to your printer, and manage updates right from there.</p>
  </div>
</body>
</html>
"""


def _build_post_upload_html(
    printer_name: str,
    file_label: str,
    woke_seconds: int | None,
    is_print_action: bool,
    show_remember_box: bool,
) -> str:
    esc_printer = html.escape(printer_name or "Your printer")
    esc_file = html.escape(os.path.basename(file_label or "your file"))
    title = "Ready to Print!" if is_print_action else "File Sent!"
    if woke_seconds is not None:
        subtitle = f"{esc_printer} woke up in {woke_seconds} seconds and received {esc_file}."
    else:
        subtitle = f"{esc_file} is now on {esc_printer} and ready to go."

    primary_cls = "btn primary" if is_print_action else "btn secondary"
    screen_cls = "btn secondary" if is_print_action else "btn primary"

    remember_html = (
        '<label class="remember">'
        '<input type="checkbox" id="rememberBox" />'
        "Start right away next time when my printer is already on"
        "</label>"
        if show_remember_box
        else ""
    )

    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
  * {{ box-sizing: border-box; }}
  body {{
    font-family: var(--orca-font, system-ui, -apple-system, sans-serif);
    margin: 0; padding: 18px;
    color: var(--orca-fg, #e8eaed); background: var(--orca-bg, #1c1f24);
  }}
  h3 {{ margin: 0 0 6px 0; font-size: 17px; }}
  p {{ margin: 0 0 14px 0; color: var(--orca-muted, #9aa4b2); font-size: 13px; line-height: 1.45; }}
  .actions {{ display: flex; flex-direction: column; gap: 8px; }}
  .btn {{
    width: 100%; padding: 10px 12px; border-radius: 7px;
    font-size: 13px; font-weight: 600; cursor: pointer; border: 1px solid transparent;
  }}
  .btn:hover {{ filter: brightness(1.07); }}
  .primary {{ background: var(--orca-accent, #00ae42); color: var(--orca-accent-fg, #fff); }}
  .secondary {{ background: #2b3038; color: var(--orca-fg, #e8eaed); border-color: var(--orca-border, #454c58); }}
  .ghost {{ background: transparent; color: var(--orca-muted, #9aa4b2); font-weight: 500; }}
  .remember {{
    display: flex; align-items: center; gap: 8px; margin-top: 12px;
    font-size: 12.5px; color: var(--orca-muted, #b5bcc7); cursor: pointer;
  }}
</style>
</head>
<body>
  <h3>{title}</h3>
  <p>{subtitle}</p>
  <div class="actions">
    <button type="button" class="{primary_cls}" data-choice="start_now">Start Printing Now</button>
    <button type="button" class="{screen_cls}" data-choice="open_screen">Open Printer Screen</button>
    <button type="button" class="btn ghost" data-choice="done">Done (Just Keep File Saved)</button>
  </div>
  {remember_html}
<script>
  document.querySelectorAll("[data-choice]").forEach((btn) => {{
    btn.addEventListener("click", () => {{
      const box = document.getElementById("rememberBox");
      const payload = {{
        choice: btn.getAttribute("data-choice"),
        start_right_away_when_on: box ? Boolean(box.checked) : false,
      }};
      if (window.orca && typeof window.orca.submit === "function") {{
        window.orca.submit(payload);
      }} else if (window.orca && typeof window.orca.postMessage === "function") {{
        window.orca.postMessage(payload);
      }}
    }});
  }});
</script>
</body>
</html>"""


def _build_wake_issue_html(printer_name: str, heading: str, message: str, detail: str = "") -> str:
    esc_printer = html.escape(printer_name or "Your printer")
    esc_head = html.escape(heading)
    esc_msg = html.escape(message)
    details_html = (
        f'<details><summary>Details</summary><div class="detail">{html.escape(detail)}</div></details>'
        if detail
        else ""
    )
    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
  * {{ box-sizing: border-box; }}
  body {{
    font-family: var(--orca-font, system-ui, -apple-system, sans-serif);
    margin: 0; padding: 18px;
    color: var(--orca-fg, #e8eaed); background: var(--orca-bg, #1c1f24);
  }}
  h3 {{ margin: 0 0 8px 0; font-size: 16px; color: #f5b041; }}
  p {{ margin: 0 0 12px 0; font-size: 13px; line-height: 1.45; }}
  .note {{ color: var(--orca-muted, #9aa4b2); font-size: 12.5px; margin-bottom: 14px; }}
  .row {{ display: flex; gap: 8px; }}
  button {{
    flex: 1; padding: 9px 12px; border-radius: 7px; font-weight: 600; font-size: 13px;
    cursor: pointer; border: 1px solid transparent;
  }}
  .primary {{ background: var(--orca-accent, #00ae42); color: var(--orca-accent-fg, #fff); }}
  .secondary {{ background: transparent; color: var(--orca-fg, #e8eaed); border-color: var(--orca-border, #454c58); }}
  details {{ margin-top: 10px; }}
  summary {{ cursor: pointer; font-size: 12px; color: var(--orca-muted, #9aa4b2); }}
  .detail {{
    margin-top: 6px; padding: 8px; border-radius: 6px;
    background: #14171c; border: 1px solid #343a44; font-size: 11.5px; color: #b5bcc7;
  }}
</style>
</head>
<body>
  <h3>{esc_head}</h3>
  <p>{esc_msg}</p>
  <p class="note">Power for <strong>{esc_printer}</strong> has been left <strong>ON</strong> so your printer isn't interrupted.</p>
  <div class="row">
    <button type="button" class="primary" data-choice="retry">Keep Waiting</button>
    <button type="button" class="secondary" data-choice="cancel">Cancel (Leave Power On)</button>
  </div>
  {details_html}
<script>
  document.querySelectorAll("[data-choice]").forEach((btn) => {{
    btn.addEventListener("click", () => {{
      const payload = {{ choice: btn.getAttribute("data-choice") }};
      if (window.orca && typeof window.orca.submit === "function") {{
        window.orca.submit(payload);
      }} else if (window.orca && typeof window.orca.postMessage === "function") {{
        window.orca.postMessage(payload);
      }}
    }});
  }});
</script>
</body>
</html>"""


def _open_modal_and_wait(html_text: str, title: str, width: int = 440, height: int = 290) -> dict[str, Any] | None:
    ui = getattr(orca.host, "ui", None)
    if ui is None or not hasattr(ui, "create_window"):
        return None

    done = threading.Event()
    box: dict[str, Any] = {"result": None}
    holder: dict[str, Any] = {"win": None}

    def finish(data: Any = None) -> None:
        if not done.is_set():
            box["result"] = data if isinstance(data, dict) else None
            done.set()
        w = holder.get("win")
        if w is not None:
            try:
                if w.is_open():
                    w.close()
            except Exception:
                pass

    def on_submit(data: Any) -> None:
        finish(data)

    def on_message(data: Any) -> None:
        if isinstance(data, dict) and data.get("choice"):
            finish(data)

    def on_close() -> None:
        if not done.is_set():
            done.set()

    try:
        holder["win"] = ui.create_window(
            html=html_text,
            title=title,
            width=width,
            height=height,
            on_message=on_message,
            on_close=on_close,
            style=getattr(ui, "WINDOW_MODAL", 1),
            on_submit=on_submit,
        )
    except Exception as exc:
        _debug(f"Modal window failed: {exc}")
        return None

    done.wait(timeout=3600)
    return box["result"]


def _show_toast(level_name: str, text: str, button_label: str = "", on_click: Callable[[], Any] | None = None) -> None:
    try:
        ui = orca.host.ui
        if not hasattr(ui, "push_notification"):
            return
        levels = getattr(ui, "NotificationLevel", None)
        level = getattr(levels, level_name, None) or getattr(levels, "RegularNotificationLevel", None)
        if level is not None:
            ui.push_notification(level, text, hyper_text=button_label, on_click=on_click)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Layer 6: OrcaSlicer Capabilities & Plugin Entry Point
# ---------------------------------------------------------------------------


class EZPlugAgent(_pa.PrinterAgentBase):
    """Connects OrcaSlicer to Klipper/OctoPrint printers with EZPlug wake-up."""

    def __init__(self) -> None:
        super().__init__()
        global _AGENT_REF
        with _RUNTIME_LOCK:
            _AGENT_REF = self
        self.callbacks: dict[str, Any] = {}
        self.selected: str = ""
        self.conn_params: Any = None
        self._stop_telemetry = threading.Event()
        self._telemetry_thread: threading.Thread | None = None

    def get_name(self) -> str:
        return PLUGIN_NAME

    def get_agent_info(self) -> Any:
        return _pa.AgentInfo(
            "th3d_ezplug_agent",
            PLUGIN_NAME,
            PLUGIN_VERSION,
            "Easy TH3D EZPlug power control and automatic wake-up before printing.",
        )

    def has_config_ui(self) -> bool:
        return True

    def get_config_ui(self) -> str:
        return CONFIG_FALLBACK_HTML

    def get_default_config(self) -> dict[str, Any]:
        return SettingsStore.default_data()

    def load_settings(self) -> dict[str, Any]:
        try:
            raw = self.get_config()
        except Exception:
            raw = ""
        return SettingsStore.normalize(raw)

    def save_settings(self, data: dict[str, Any]) -> bool:
        clean = SettingsStore.normalize(data)
        try:
            return bool(self.save_config(json.dumps(clean)))
        except Exception:
            return False

    def get_link(self, printer_name: str) -> dict[str, Any]:
        data = self.load_settings()
        entry = data.get("links", {}).get(printer_name)
        return dict(entry) if isinstance(entry, dict) else {}

    def set_auto_start_pref(self, printer_name: str, enabled: bool) -> None:
        data = self.load_settings()
        if printer_name in data["links"]:
            data["links"][printer_name]["start_right_away_when_on"] = bool(enabled)
            self.save_settings(data)

    def resolve_printer_target(self, printer_name: str, params: Any = None) -> tuple[dict[str, Any], dict[str, Any]]:
        profile = get_printer_profile_info(printer_name)
        host = ""
        port = ""
        use_ssl = False

        if params is not None and getattr(params, "dev_ip", ""):
            host, parsed_port, parsed_ssl = _parse_address_parts(str(params.dev_ip), default_port="")
            use_ssl = bool(parsed_ssl or (self.conn_params and getattr(self.conn_params, "use_ssl", False)))
            port = str((self.conn_params and getattr(self.conn_params, "port", "")) or parsed_port)
        elif self.conn_params is not None and getattr(self.conn_params, "host", ""):
            host, parsed_port, parsed_ssl = _parse_address_parts(str(self.conn_params.host), default_port="")
            port = str(getattr(self.conn_params, "port", "") or parsed_port)
            use_ssl = bool(getattr(self.conn_params, "use_ssl", False) or parsed_ssl)
        elif profile.get("host"):
            host = str(profile["host"])
            port = str(profile.get("port") or "")
            use_ssl = bool(profile.get("use_ssl"))

        api_key = str(profile.get("api_key") or "").strip()
        if not api_key and params is not None:
            pw = str(getattr(params, "password", "") or "").strip()
            if pw and pw != "88888888":
                api_key = pw
        if not api_key and self.conn_params is not None:
            pw = str(getattr(self.conn_params, "password", "") or "").strip()
            if pw and pw != "88888888":
                api_key = pw

        target = {"host": host, "port": port, "use_ssl": use_ssl, "api_key": api_key}
        return target, profile

    # --- Host callbacks ---

    def _register_cb(self, key: str, fn: Any) -> int:
        self.callbacks[key] = fn
        return ERR_SUCCESS

    def set_on_ssdp_msg_fn(self, fn: Any) -> int:
        return self._register_cb("ssdp", fn)

    def set_on_local_connect_fn(self, fn: Any) -> int:
        return self._register_cb("local_connect", fn)

    def set_on_local_message_fn(self, fn: Any) -> int:
        return self._register_cb("local_message", fn)

    def set_on_message_fn(self, fn: Any) -> int:
        return self._register_cb("message", fn)

    def set_on_user_message_fn(self, fn: Any) -> int:
        return self._register_cb("user_message", fn)

    def set_on_printer_connected_fn(self, fn: Any) -> int:
        return self._register_cb("printer_connected", fn)

    def set_on_subscribe_failure_fn(self, fn: Any) -> int:
        return self._register_cb("subscribe_failure", fn)

    def set_server_callback(self, fn: Any) -> int:
        return self._register_cb("server_error", fn)

    def set_queue_on_main_fn(self, fn: Any) -> int:
        return self._register_cb("queue_on_main", fn)

    def _emit(self, key: str, *args: Any) -> None:
        fn = self.callbacks.get(key)
        if fn is None:
            return
        queue_fn = self.callbacks.get("queue_on_main")
        if queue_fn is not None:
            try:
                queue_fn(lambda: fn(*args))
                return
            except Exception:
                pass
        try:
            fn(*args)
        except Exception:
            pass

    # --- Selection & Connection ---

    def start_discovery(self, start: bool, sending: bool) -> bool:
        return True

    def get_user_selected_machine(self) -> str:
        return self.selected

    def set_user_selected_machine(self, dev_id: str) -> int:
        self.selected = dev_id or ""
        return ERR_SUCCESS

    def get_printer_web_url(self, dev_id: str) -> str:
        profile = get_printer_profile_info(get_active_printer_name())
        return _derive_printer_screen_url(profile, conn_params=self.conn_params)

    def connect_printer(self, params: Any) -> int:
        self._stop_device_watch()
        self.conn_params = params
        dev_id = str(getattr(params, "dev_id", "") or "")
        if dev_id:
            self.selected = dev_id

        # Keep powered-off printers selectable so clicking Print wakes them automatically
        self._emit("local_connect", 0, dev_id, "")
        self._emit("local_message", dev_id, json.dumps(build_device_status_payload(online=False)))

        self._stop_telemetry = threading.Event()
        stop_ev = self._stop_telemetry
        self._telemetry_thread = threading.Thread(
            target=self._watch_device,
            args=(dev_id, stop_ev),
            daemon=True,
            name="th3d-ezplug-device",
        )
        self._telemetry_thread.start()
        return ERR_SUCCESS

    def disconnect_printer(self) -> int:
        self._stop_device_watch()
        self.conn_params = None
        return ERR_SUCCESS

    def _stop_device_watch(self) -> None:
        self._stop_telemetry.set()
        thread = self._telemetry_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._telemetry_thread = None

    def _watch_device(self, dev_id: str, stop_ev: threading.Event) -> None:
        while not stop_ev.is_set():
            try:
                target, _ = self.resolve_printer_target(get_active_printer_name())
                if target.get("host"):
                    _, payload = _PRINTER_CLIENT.read_device_telemetry(target, timeout=1.8)
                    self._emit("local_message", dev_id, json.dumps(payload))
            except Exception:
                pass
            stop_ev.wait(DEVICE_REFRESH_SEC)

    def send_message(self, dev_id: str, json_str: str, qos: int, flag: int) -> int:
        return ERR_UNSUPPORTED

    def send_message_to_printer(self, dev_id: str, json_str: str, qos: int, flag: int) -> int:
        return ERR_UNSUPPORTED

    # --- Bind methods ---

    def bind_detect(self, dev_ip: str, sec_link: str, detect: Any) -> int:
        detect.dev_id = dev_ip
        detect.dev_name = get_active_printer_name()
        detect.connect_type = "lan"
        detect.bind_state = "free"
        return ERR_SUCCESS

    def check_cert(self) -> int:
        return ERR_SUCCESS

    def ping_bind(self, ping_code: str) -> int:
        return ERR_SUCCESS

    def bind(self, dev_ip: str, dev_id: str, dev_model: str, sec_link: str, timezone: str, improved: bool, update_fn: Any) -> int:
        return ERR_SUCCESS

    def unbind(self, dev_id: str) -> int:
        return ERR_SUCCESS

    def request_bind_ticket(self) -> tuple[int, str]:
        return (ERR_SUCCESS, "")

    # --- Print Interception ---

    def _report(self, update_fn: Any, stage: int, pct: int, text: str) -> None:
        if update_fn is not None:
            try:
                update_fn(stage, pct, text)
            except Exception:
                pass
        if _PANEL_REF is not None:
            try:
                _PANEL_REF.set_wake_text("" if stage in (STAGE_FINISHED, STAGE_ERROR) else text)
            except Exception:
                pass

    def _sleep_cancelable(self, seconds: float, cancel_fn: Any) -> bool:
        end = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < end:
            if cancel_fn and cancel_fn():
                return True
            time.sleep(min(0.5, max(0.0, end - time.monotonic())))
        return bool(cancel_fn and cancel_fn())

    def _ask_wake_issue(self, printer_name: str, heading: str, message: str, detail: str = "") -> str:
        modal = _build_wake_issue_html(printer_name, heading, message, detail=detail)
        ans = _open_modal_and_wait(modal, title=heading, width=440, height=265)
        if isinstance(ans, dict) and ans.get("choice") in ("retry", "cancel"):
            return str(ans["choice"])
        try:
            choice = orca.host.ui.message(
                f"{message}\n\nPower for {printer_name} has been left ON for safety.\nKeep waiting?",
                title=heading,
                buttons="yes_no",
                icon="warning",
            )
            return "retry" if choice == "yes" else "cancel"
        except Exception:
            return "cancel"

    def _ask_post_upload(
        self,
        printer_name: str,
        file_label: str,
        woke_seconds: int | None,
        is_print_action: bool,
    ) -> tuple[str, bool]:
        show_remember = bool(is_print_action and woke_seconds is None)
        modal = _build_post_upload_html(
            printer_name=printer_name,
            file_label=file_label,
            woke_seconds=woke_seconds,
            is_print_action=is_print_action,
            show_remember_box=show_remember,
        )
        ans = _open_modal_and_wait(
            modal,
            title="EZPlug — Ready to Print!" if is_print_action else "EZPlug — File Sent!",
            width=440,
            height=305 if show_remember else 270,
        )
        if isinstance(ans, dict) and ans.get("choice") in ("start_now", "open_screen", "done"):
            return str(ans["choice"]), bool(ans.get("start_right_away_when_on"))

        try:
            choice = orca.host.ui.message(
                f"Your file is ready on {printer_name}.\n\nStart printing now? (Choose No to open the printer screen.)",
                title="Ready to Print!",
                buttons="yes_no",
                icon="question",
            )
            return ("start_now" if choice == "yes" else "open_screen"), False
        except Exception:
            return ("open_screen", False)

    def _wait_until_ready(
        self,
        printer_name: str,
        target: dict[str, Any],
        wait_timeout_sec: int,
        check_interval_sec: int,
        update_fn: Any,
        cancel_fn: Any,
    ) -> tuple[str, int]:
        started_at = time.monotonic()
        while True:
            deadline = time.monotonic() + wait_timeout_sec
            while True:
                if cancel_fn and cancel_fn():
                    return ("canceled", int(time.monotonic() - started_at))

                reachable, ready, has_error, detail, backend = _PRINTER_CLIENT.check_ready(target, timeout=2.5)
                if backend == "permission_denied":
                    self._report(update_fn, STAGE_ERROR, ERR_GENERIC, _PERMISSION_HELP)
                    return ("failed", int(time.monotonic() - started_at))
                if reachable and ready:
                    return ("ready", int(round(time.monotonic() - started_at)))

                if reachable and has_error:
                    choice = self._ask_wake_issue(
                        printer_name=printer_name,
                        heading="Printer Needs Attention",
                        message=f"{printer_name} turned on, but reported an issue while starting up.",
                        detail=detail,
                    )
                    if choice == "retry":
                        break
                    return ("failed", int(time.monotonic() - started_at))

                if time.monotonic() >= deadline:
                    choice = self._ask_wake_issue(
                        printer_name=printer_name,
                        heading="Still Waiting for Your Printer",
                        message=f"{printer_name} is taking longer than expected to finish starting up.",
                        detail=detail,
                    )
                    if choice == "retry":
                        break
                    return ("failed", int(time.monotonic() - started_at))

                remaining = max(0, int(round(deadline - time.monotonic())))
                pct = min(65, max(12, int(((wait_timeout_sec - remaining) / max(1, wait_timeout_sec)) * 53) + 12))
                self._report(update_fn, STAGE_WAITING, pct, f"Waiting for {printer_name} to start up...")

                slice_sec = min(float(check_interval_sec), max(0.5, deadline - time.monotonic()))
                if self._sleep_cancelable(slice_sec, cancel_fn):
                    return ("canceled", int(time.monotonic() - started_at))

    def _handle_job(self, params: Any, update_fn: Any, cancel_fn: Any, is_print_action: bool) -> int:
        if getattr(params, "project_name", "") == "verify_job":
            return ERR_SUCCESS

        printer_name = get_active_printer_name()
        settings = self.load_settings()
        app_cfg = settings.get("app", SettingsStore.default_app())
        link = settings.get("links", {}).get(printer_name, {})

        wait_timeout = _clamp_int(link.get("wait_timeout_sec"), int(app_cfg["wait_timeout_sec"]), 15, 900)
        check_interval = _clamp_int(link.get("check_interval_sec"), int(app_cfg["check_interval_sec"]), 2, 120)
        auto_start_when_on = _to_bool(link.get("start_right_away_when_on"), False)

        target, _ = self.resolve_printer_target(printer_name, params=params)
        if not target.get("host"):
            self._report(update_fn, STAGE_ERROR, ERR_GENERIC, f"No printer connection is set up for {printer_name} yet.")
            return ERR_GENERIC

        # Step 1: See if printer is already awake & ready
        self._report(update_fn, STAGE_CREATE, 5, f"Checking {printer_name}...")
        reachable, ready, has_error, detail, backend = _PRINTER_CLIENT.check_ready(target, timeout=2.5)
        if backend == "permission_denied":
            self._report(update_fn, STAGE_ERROR, ERR_GENERIC, _PERMISSION_HELP)
            return ERR_GENERIC

        was_already_on = bool(reachable and ready)
        woke_seconds: int | None = None

        # Step 2: Turn on linked plug if offline & wait safely
        if not was_already_on:
            plug_address = str(link.get("plug_address") or "").strip()
            if not plug_address:
                self._report(
                    update_fn,
                    STAGE_ERROR,
                    ERR_GENERIC,
                    f"{printer_name} looks turned off, and no smart plug is linked yet. Click Setup on the Printer Power card.",
                )
                return ERR_GENERIC

            if cancel_fn and cancel_fn():
                return ERR_CANCELED

            try:
                status = SmartPlugClient.get_status(link, timeout=3.0)
                if status.get("power") != "ON":
                    self._report(update_fn, STAGE_WAITING, 8, f"Turning on {printer_name}...")
                    SmartPlugClient.set_power(link, turn_on=True, timeout=3.0)
                    _show_toast("RegularNotificationLevel", f"Turning on {printer_name} — waiting for it to start up...")
                    if _PANEL_REF is not None:
                        _PANEL_REF.request_refresh(delay=1.5)
            except PermissionError:
                self._report(update_fn, STAGE_ERROR, ERR_GENERIC, _PERMISSION_HELP)
                return ERR_GENERIC
            except PlugAuthNeededError:
                self._report(update_fn, STAGE_ERROR, ERR_GENERIC, "Your smart plug needs a password. Add it under Setup → More Options.")
                return ERR_GENERIC
            except Exception:
                self._report(update_fn, STAGE_ERROR, ERR_GENERIC, f"Couldn't reach the smart plug for {printer_name}. Make sure it's plugged in and on Wi-Fi.")
                return ERR_GENERIC

            outcome, elapsed = self._wait_until_ready(
                printer_name=printer_name,
                target=target,
                wait_timeout_sec=wait_timeout,
                check_interval_sec=check_interval,
                update_fn=update_fn,
                cancel_fn=cancel_fn,
            )
            if outcome == "canceled":
                self._report(update_fn, STAGE_ERROR, ERR_CANCELED, "Cancelled. Your printer power was left on.")
                return ERR_CANCELED
            if outcome != "ready":
                self._report(update_fn, STAGE_ERROR, ERR_TIMEOUT, f"{printer_name} wasn't ready yet. Power was left on.")
                return ERR_TIMEOUT
            woke_seconds = elapsed

        if cancel_fn and cancel_fn():
            return ERR_CANCELED

        # Step 3: Send print file (never auto-start during upload)
        local_path = str(getattr(params, "filename", "") or "")
        if not local_path or not os.path.exists(local_path):
            self._report(update_fn, STAGE_ERROR, ERR_FILE_NOT_FOUND, "Couldn't find the print file to send.")
            return ERR_FILE_NOT_FOUND

        desired_name = (
            str(getattr(params, "dst_file", "") or "")
            or str(getattr(params, "task_name", "") or "")
            or str(getattr(params, "project_name", "") or "")
            or os.path.basename(local_path)
        )
        folder = str(getattr(params, "ftp_folder", "") or "")
        plate_index = _clamp_int(getattr(params, "plate_index", 1), 1, 1, 999)

        self._report(update_fn, STAGE_UPLOAD, 70, f"Sending your file to {printer_name}...")
        ok, saved_path, err_text = _PRINTER_CLIENT.upload_gcode(
            target=target,
            local_path=local_path,
            desired_name=desired_name,
            plate_index=plate_index,
            folder=folder,
        )
        if not ok:
            self._report(update_fn, STAGE_ERROR, ERR_UPLOAD_FAILED, err_text or "Couldn't send the file to your printer.")
            return ERR_UPLOAD_FAILED

        # Step 4: Ask what to do next (unless user opted to start right away when already on)
        if is_print_action and was_already_on and auto_start_when_on:
            choice = "start_now"
        else:
            self._report(update_fn, STAGE_WAIT_PRINTER, 95, "File sent — waiting for your choice...")
            choice, remember = self._ask_post_upload(
                printer_name=printer_name,
                file_label=saved_path,
                woke_seconds=woke_seconds,
                is_print_action=is_print_action,
            )
            if remember:
                self.set_auto_start_pref(printer_name, True)

        if choice == "start_now":
            self._report(update_fn, STAGE_SENDING, 98, f"Starting print on {printer_name}...")
            started, start_err = _PRINTER_CLIENT.start_print(target, saved_path)
            if not started:
                self._report(update_fn, STAGE_ERROR, ERR_GENERIC, start_err)
                return ERR_GENERIC
            self._report(update_fn, STAGE_FINISHED, 100, "Print started!")
            _show_toast("PrintInfoShortNotificationLevel", f"Started printing on {printer_name}!")
            return ERR_SUCCESS

        if choice == "open_screen":
            self._report(update_fn, STAGE_FINISHED, 100, "File sent — opening your printer screen.")
            return ERR_SUCCESS

        self._report(update_fn, STAGE_FINISHED, 100, "File saved on your printer.")
        return ERR_SUCCESS

    def start_send_gcode_to_sdcard(self, params: Any, update_fn: Any, cancel_fn: Any, wait_fn: Any) -> int:
        return self._handle_job(params, update_fn, cancel_fn, is_print_action=False)

    def start_local_print(self, params: Any, update_fn: Any, cancel_fn: Any) -> int:
        return self._handle_job(params, update_fn, cancel_fn, is_print_action=True)

    def start_print(self, params: Any, update_fn: Any, cancel_fn: Any, wait_fn: Any) -> int:
        return self._handle_job(params, update_fn, cancel_fn, is_print_action=True)

    def start_local_print_with_record(self, params: Any, update_fn: Any, cancel_fn: Any, wait_fn: Any) -> int:
        return self._handle_job(params, update_fn, cancel_fn, is_print_action=True)

    def start_sdcard_print(self, params: Any, update_fn: Any, cancel_fn: Any) -> int:
        return ERR_UNSUPPORTED


class EZPlugPowerPanel(orca.script.ScriptPluginCapabilityBase):
    """Compact Prepare/Preview power card and guided setup controller."""

    def __init__(self) -> None:
        super().__init__()
        global _PANEL_REF
        with _RUNTIME_LOCK:
            _PANEL_REF = self
        self.panel: Any = None
        self.setup_win: Any = None
        self._stop_ev = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._scan_cancel: threading.Event | None = None
        self._update_info: dict[str, Any] | None = None
        self._wake_text: str = ""

    def get_name(self) -> str:
        return "EZPlug Power Card"

    def on_load(self) -> None:
        self._stop_ev = threading.Event()
        self._open_card()
        self._start_refresh_loop()
        self._background_update_check()

    def on_unload(self) -> None:
        self._stop_ev.set()
        if self._scan_cancel is not None:
            self._scan_cancel.set()
        for win in (self.setup_win, self.panel):
            if win is not None:
                try:
                    if win.is_open():
                        win.close()
                except Exception:
                    pass
        self.setup_win = None
        self.panel = None

    def execute(self) -> Any:
        self._open_card()
        self.request_refresh()
        return orca.ExecutionResult.success("EZPlug Power Card opened.")

    def on_lifecycle_event(self, event: Any, ctx: Any) -> None:
        preset_evt = getattr(orca.LifecycleEvent, "PresetSelected", None)
        device_evt = getattr(orca.LifecycleEvent, "DeviceSelected", None)
        if event in (preset_evt, device_evt):
            self.request_refresh()

    def set_wake_text(self, text: str) -> None:
        self._wake_text = text or ""
        if self.panel is not None and self.panel.is_open():
            try:
                self.panel.post({"type": "wake_status", "text": self._wake_text})
            except Exception:
                pass

    def request_refresh(self, delay: float = 0.0) -> None:
        def _worker() -> None:
            if delay > 0 and self._stop_ev.wait(delay):
                return
            self._push_card()

        threading.Thread(target=_worker, daemon=True, name="th3d-ezplug-refresh").start()

    def _start_refresh_loop(self) -> None:
        if self._poll_thread is not None and self._poll_thread.is_alive():
            return

        def _loop() -> None:
            while not self._stop_ev.is_set():
                if self.panel is not None and self.panel.is_open():
                    self._push_card()
                self._stop_ev.wait(PANEL_REFRESH_SEC)

        self._poll_thread = threading.Thread(target=_loop, daemon=True, name="th3d-ezplug-poll")
        self._poll_thread.start()

    def _background_update_check(self) -> None:
        def _worker() -> None:
            data = _AGENT_REF.load_settings() if _AGENT_REF else SettingsStore.default_data()
            app = data.get("app", SettingsStore.default_app())
            if not app.get("check_updates", True):
                return
            info = ReleaseUpdater.check_latest()
            self._update_info = info
            if info.get("ok") and info.get("update_available"):
                if self.panel is not None and self.panel.is_open():
                    try:
                        self.panel.post({
                            "type": "update_ready",
                            "available": True,
                            "version": info.get("latest_version", ""),
                        })
                    except Exception:
                        pass
                if app.get("auto_update", False):
                    res = ReleaseUpdater.install(info)
                    if res.get("ok"):
                        _show_toast("PrintInfoNotificationLevel", res["message"])

        threading.Thread(target=_worker, daemon=True, name="th3d-ezplug-upd").start()

    def _open_card(self) -> None:
        try:
            if self.panel is None or not self.panel.is_open():
                self.panel = orca.host.ui.create_dock_panel(
                    html=POWER_CARD_HTML,
                    title="Printer Power",
                    width=245,
                    height=205,
                    on_message=self._on_card_message,
                    dock="right",
                )
            else:
                self.panel.show()
        except Exception as exc:
            _debug(f"Could not open power card: {exc}")

    def _open_setup(self) -> None:
        try:
            if self.setup_win is None or not self.setup_win.is_open():
                self.setup_win = orca.host.ui.create_window(
                    html=SETUP_WINDOW_HTML,
                    title="EZPlug for OrcaSlicer — Setup",
                    width=560,
                    height=520,
                    on_message=self._on_setup_message,
                    on_close=self._on_setup_close,
                    style=getattr(orca.host.ui, "WINDOW_MODELESS", 0),
                )
            else:
                self._send_setup_init()
        except Exception as exc:
            _debug(f"Could not open setup window: {exc}")

    def _on_setup_close(self) -> None:
        if self._scan_cancel is not None:
            self._scan_cancel.set()
        self.setup_win = None

    def _send_setup_init(self) -> None:
        if self.setup_win is None or not self.setup_win.is_open():
            return
        data = _AGENT_REF.load_settings() if _AGENT_REF else SettingsStore.default_data()
        self.setup_win.post({
            "type": "init",
            "version": PLUGIN_VERSION,
            "active_printer": get_active_printer_name(),
            "printers": list_orca_printers(),
            "config": data,
            "update_info": self._update_info,
        })

    def _on_card_message(self, data: Any) -> None:
        if not isinstance(data, dict):
            return
        action = str(data.get("action") or "refresh")
        if action == "open_setup":
            self._open_setup()
            return
        if action == "toggle":
            threading.Thread(target=self._handle_toggle, daemon=True, name="th3d-ezplug-toggle").start()
            return
        if action == "quick_update":
            threading.Thread(target=self._handle_quick_update, daemon=True, name="th3d-ezplug-qupd").start()
            return
        self.request_refresh()

    def _handle_quick_update(self) -> None:
        info = self._update_info or ReleaseUpdater.check_latest()
        self._update_info = info
        if not info.get("ok") or not info.get("update_available"):
            self._push_card(message=info.get("message") or "You're up to date!")
            return
        res = ReleaseUpdater.install(info)
        if res.get("ok"):
            self._update_info = {**info, "update_available": False}
            _show_toast("PrintInfoNotificationLevel", res["message"])
        self._push_card(message=res.get("message") or "")

    def _handle_toggle(self) -> None:
        agent = _AGENT_REF
        if agent is None:
            return
        printer_name = get_active_printer_name()
        link = agent.get_link(printer_name)
        if not link.get("plug_address"):
            self._push_card()
            return

        try:
            current = SmartPlugClient.get_status(link, timeout=3.0)
            is_on = current.get("power") == "ON"
        except PermissionError:
            self._push_card(message=_PERMISSION_HELP)
            return
        except PlugAuthNeededError:
            self._push_card(message="This plug needs a password. Add it in Setup → More Options.")
            return
        except Exception:
            self._push_card(message="Couldn't reach your smart plug. Check that it's plugged in and on Wi-Fi.")
            return

        if is_on:
            target, _ = agent.resolve_printer_target(printer_name)
            safety = _PRINTER_CLIENT.check_safety(target, timeout=1.8) if target.get("host") else {"reachable": False}
            prompt = build_power_off_prompt_text(printer_name, safety)
            try:
                answer = orca.host.ui.message(
                    prompt,
                    title=f"Turn off {printer_name}?",
                    buttons="yes_no",
                    icon="warning",
                )
            except Exception:
                answer = "no"
            if answer != "yes":
                self._push_card()
                return
            try:
                SmartPlugClient.set_power(link, turn_on=False, timeout=3.0)
            except Exception:
                self._push_card(message="Couldn't turn off your smart plug right now.")
                return
        else:
            try:
                SmartPlugClient.set_power(link, turn_on=True, timeout=3.0)
            except Exception:
                self._push_card(message="Couldn't turn on your smart plug right now.")
                return

        self._push_card()

    def _push_card(self, message: str = "") -> None:
        if self.panel is None or not self.panel.is_open():
            return
        printer_name = get_active_printer_name()
        link = _AGENT_REF.get_link(printer_name) if _AGENT_REF else {}
        upd_avail = bool(self._update_info and self._update_info.get("update_available"))
        upd_ver = str(self._update_info.get("latest_version") or "") if upd_avail else ""

        if not link.get("plug_address"):
            try:
                self.panel.post({
                    "type": "status",
                    "printer": printer_name,
                    "linked": False,
                    "wake_text": self._wake_text,
                    "message": message,
                    "update_available": upd_avail,
                    "latest_version": upd_ver,
                })
            except Exception:
                pass
            return

        watts: float | None = None
        note = message
        try:
            details = SmartPlugClient.get_status(link, timeout=3.0)
            power = details.get("power", "UNKNOWN")
            watts = details.get("watts")
        except PermissionError:
            power = "OFFLINE"
            note = note or _PERMISSION_HELP
        except PlugAuthNeededError:
            power = "LOCKED"
            note = note or "Add your plug password in Setup → More Options."
        except Exception:
            power = "OFFLINE"

        try:
            self.panel.post({
                "type": "status",
                "printer": printer_name,
                "linked": True,
                "power": power,
                "watts": watts,
                "wake_text": self._wake_text,
                "message": note,
                "update_available": upd_avail,
                "latest_version": upd_ver,
            })
        except Exception:
            pass

    def _on_setup_message(self, data: Any) -> None:
        if not isinstance(data, dict):
            return
        action = str(data.get("action") or "")
        agent = _AGENT_REF

        if action == "init":
            self._send_setup_init()
            return

        if action == "stop_scan":
            if self._scan_cancel is not None:
                self._scan_cancel.set()
            return

        if action == "start_scan":
            if self._scan_cancel is not None:
                self._scan_cancel.set()
            cancel_ev = threading.Event()
            self._scan_cancel = cancel_ev
            app = agent.load_settings().get("app", SettingsStore.default_app()) if agent else SettingsStore.default_app()

            def _scan_worker() -> None:
                def _on_prog(checked: int, total: int, plug: dict[str, Any] | None) -> None:
                    if self.setup_win is not None and self.setup_win.is_open():
                        if plug is not None or checked == total or checked % 12 == 0:
                            try:
                                self.setup_win.post({
                                    "type": "scan_progress",
                                    "checked": checked,
                                    "total": total,
                                    "plug": plug,
                                })
                            except Exception:
                                pass

                result = PlugFinder.scan(
                    custom_network=str(app.get("custom_network") or ""),
                    username=str(app.get("plug_username") or ""),
                    password=str(app.get("plug_password") or ""),
                    on_progress=_on_prog,
                    cancel_event=cancel_ev,
                )
                if self.setup_win is not None and self.setup_win.is_open():
                    try:
                        self.setup_win.post({"type": "scan_done", **result})
                    except Exception:
                        pass

            threading.Thread(target=_scan_worker, daemon=True, name="th3d-ezplug-scan").start()
            return

        if action == "link_plug" and agent is not None:
            printer_name = str(data.get("printer_name") or "").strip()
            plug_address = str(data.get("plug_address") or "").strip()
            plug_label = str(data.get("plug_label") or "").strip()
            if not printer_name or not plug_address:
                return
            cfg = agent.load_settings()
            app = cfg.get("app", SettingsStore.default_app())
            cfg["links"][printer_name] = SettingsStore.normalize_link(
                {
                    "plug_address": plug_address,
                    "plug_label": plug_label,
                    "plug_username": app.get("plug_username", ""),
                    "plug_password": app.get("plug_password", ""),
                    "wait_timeout_sec": app.get("wait_timeout_sec", DEFAULT_WAIT_TIMEOUT_SEC),
                    "check_interval_sec": app.get("check_interval_sec", DEFAULT_CHECK_INTERVAL_SEC),
                },
                app,
            )
            agent.save_settings(cfg)
            if self.setup_win is not None and self.setup_win.is_open():
                self.setup_win.post({
                    "type": "links_updated",
                    "config": cfg,
                    "go_done": True,
                    "message": f"{printer_name} is now linked to {plug_label or 'your smart plug'}!",
                })
            self.request_refresh()
            return

        if action == "unlink_printer" and agent is not None:
            printer_name = str(data.get("printer_name") or "").strip()
            cfg = agent.load_settings()
            if printer_name in cfg.get("links", {}):
                del cfg["links"][printer_name]
                agent.save_settings(cfg)
                if self.setup_win is not None and self.setup_win.is_open():
                    self.setup_win.post({
                        "type": "links_updated",
                        "config": cfg,
                        "go_done": False,
                        "message": f"Unlinked {printer_name}.",
                    })
                self.request_refresh()
            return

        if action == "toggle_auto_start" and agent is not None:
            printer_name = str(data.get("printer_name") or "").strip()
            agent.set_auto_start_pref(printer_name, bool(data.get("enabled")))
            cfg = agent.load_settings()
            if self.setup_win is not None and self.setup_win.is_open():
                self.setup_win.post({
                    "type": "links_updated",
                    "config": cfg,
                    "go_done": False,
                })
            return

        if action == "save_options" and agent is not None:
            raw_app = data.get("app") if isinstance(data.get("app"), dict) else {}
            cfg = agent.load_settings()
            cfg["app"].update({
                "check_updates": _to_bool(raw_app.get("check_updates"), True),
                "auto_update": _to_bool(raw_app.get("auto_update"), False),
                "plug_username": str(raw_app.get("plug_username") or "").strip(),
                "plug_password": str(raw_app.get("plug_password") or ""),
                "custom_network": str(raw_app.get("custom_network") or "").strip(),
                "wait_timeout_sec": _clamp_int(raw_app.get("wait_timeout_sec"), DEFAULT_WAIT_TIMEOUT_SEC, 15, 900),
                "check_interval_sec": _clamp_int(raw_app.get("check_interval_sec"), DEFAULT_CHECK_INTERVAL_SEC, 2, 120),
            })
            # Also apply updated password / timing defaults to existing links
            for link in cfg.get("links", {}).values():
                if cfg["app"]["plug_username"] or cfg["app"]["plug_password"]:
                    link["plug_username"] = cfg["app"]["plug_username"]
                    link["plug_password"] = cfg["app"]["plug_password"]
                link["wait_timeout_sec"] = cfg["app"]["wait_timeout_sec"]
                link["check_interval_sec"] = cfg["app"]["check_interval_sec"]
            agent.save_settings(cfg)
            if self.setup_win is not None and self.setup_win.is_open():
                self.setup_win.post({"type": "options_saved", "config": cfg})
            self.request_refresh()
            return

        if action == "check_updates":
            def _check_worker() -> None:
                info = ReleaseUpdater.check_latest()
                self._update_info = info
                if self.setup_win is not None and self.setup_win.is_open():
                    try:
                        self.setup_win.post({"type": "update_info", "info": info})
                    except Exception:
                        pass
                self.request_refresh()

            threading.Thread(target=_check_worker, daemon=True, name="th3d-ezplug-chk").start()
            return

        if action == "install_update":
            def _install_worker() -> None:
                info = self._update_info or ReleaseUpdater.check_latest()
                self._update_info = info
                res = ReleaseUpdater.install(info) if info.get("update_available") else {
                    "ok": False,
                    "version": "",
                    "message": info.get("message") or "You're already up to date!",
                }
                if res.get("ok"):
                    self._update_info = {**info, "update_available": False}
                if self.setup_win is not None and self.setup_win.is_open():
                    try:
                        self.setup_win.post({"type": "update_result", "result": res})
                    except Exception:
                        pass
                self.request_refresh()

            threading.Thread(target=_install_worker, daemon=True, name="th3d-ezplug-inst").start()
            return


@orca.plugin
class EZPlugOrcaPlugin(orca.base):
    def register_capabilities(self) -> None:
        rw_paths: list[str] = []
        try:
            this_file = os.path.abspath(__file__)
            if this_file and os.path.isfile(this_file):
                rw_paths.append(this_file)
        except Exception:
            pass

        r_paths: list[str] = []
        try:
            tmp = tempfile.gettempdir()
            if tmp:
                r_paths.append(os.path.join(tmp, "*"))
        except Exception:
            pass

        github_hosts = [
            "https://api.github.com",
            "https://raw.githubusercontent.com",
            "https://github.com",
            "https://objects.githubusercontent.com",
        ]

        try:
            orca.request_permissions(
                threading=True,
                network=github_hosts,
                fs_read=r_paths,
                fs_readwrite=rw_paths,
            )
        except (TypeError, ValueError):
            try:
                orca.request_permissions(threading=True)
            except Exception:
                pass

        orca.register_capability(EZPlugAgent)
        orca.register_capability(EZPlugPowerPanel)
