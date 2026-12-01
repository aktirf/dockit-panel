"""Universal peripheral battery monitoring (read-only, zero required dependencies).

Three-tier collection pipeline with graceful fallback:
  1. Linux sysfs (/sys/class/power_supply/* with scope == "Device") + UPower
     fallback for BlueZ/HOGP devices (zero external runtime dependencies).
  2. Optional `headsetcontrol` CLI (`headsetcontrol -o json`, 2s timeout) for
     2.4 GHz dongle / USB gaming headsets (including EPOS H3PRO Hybrid).
  3. Optional direct `/dev/hidraw*` polling via `hidapi` driven by external
     JSON protocol profiles in `data/peripherals/*.json` (and user overrides in
     `~/.config/dockit/peripherals/*.json`).

Stateful `PeripheralMonitor` adds:
  - Profile/serial/name deduplication (e.g. 2.4 GHz dongle + wired USB cable
    of the same mouse merged into one card, preferring active/charging).
  - Sleep caching: when a wireless device sleeps and reports 0% or read error,
    the last valid percentage is preserved and status becomes "sleeping".
  - Low-battery alert hysteresis: fires once when discharging below 15%,
    resets only after charging above 20% or disconnecting/reconnecting.

Every parser and state machine is pure Python (no Qt imports) for unit testing.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from . import sysfs

POWER_SUPPLY = "/sys/class/power_supply"
HIDRAW_CLASS = "/sys/class/hidraw"
LOW_BATTERY_THRESHOLD = 15
LOW_BATTERY_RESET = 20

# Normalized status strings: "charging", "discharging", "full", "sleeping", "unknown"
_STATUS_MAP = {
    "charging": "charging",
    "pending-charge": "charging",
    "discharging": "discharging",
    "pending-discharge": "discharging",
    "full": "full",
    "fully-charged": "full",
    "not charging": "full",
    "empty": "discharging",
    "sleeping": "sleeping",
    "unknown": "unknown",
}

_LAPTOP_BAT_RE = re.compile(r"^(BAT\d*|BATT|CMB\d*|AC\d*|ACAD|ADP\d*|ucsi-source-psy.*)$", re.I)
_MAC_RE = re.compile(r"([0-9a-fA-F]{2}[:_-]){5}[0-9a-fA-F]{2}")

# UPower device paths that represent peripherals rather than laptop main batteries
_UPOWER_PERIPH_PREFIXES = (
    "mouse_",
    "keyboard_",
    "gaming_input_",
    "headset_",
    "headphones_",
    "speakers_",
    "audio_device_",
    "tablet_",
    "media_player_",
    "pen_",
    "touchpad_",
    "bluetooth_generic_",
)


@dataclass(frozen=True)
class PeripheralDevice:
    """Unified peripheral battery model across sysfs, UPower, headsetcontrol, and hidraw."""

    name: str
    percent: int | None          # 0..100, or None if only coarse level is known
    status: str = "unknown"      # discharging | charging | full | sleeping | unknown
    category: str = "device"     # mouse | headset | keyboard | gamepad | tablet | device
    transport: str = "usb"       # bluetooth | dongle | usb
    source: str = "sysfs"        # sysfs | upower | headsetcontrol | hidraw | bluetooth
    id: str = ""                 # stable identifier for dedup, caching, and alerts
    profile_id: str = ""         # JSON profile id for multi-PID dedup (dongle + cable)
    key: str = ""                # native path / serial / MAC for deduplication
    level: str = ""              # optional coarse level (High/Normal/Low) when percent is None

    def __init__(
        self,
        name: str,
        percent: int | None,
        status: str = "unknown",
        category: str | None = None,
        transport: str = "usb",
        source: str = "sysfs",
        id: str = "",
        profile_id: str = "",
        key: str = "",
        level: str = "",
        kind: str | None = None,
    ) -> None:
        cat = category if category is not None else (kind if kind is not None else "device")
        dev_id = id or profile_id or key or _norm_key(name)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "percent", percent)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "category", cat)
        object.__setattr__(self, "transport", transport)
        object.__setattr__(self, "source", source)
        object.__setattr__(self, "id", dev_id)
        object.__setattr__(self, "profile_id", profile_id)
        object.__setattr__(self, "key", key)
        object.__setattr__(self, "level", level)

    @property
    def kind(self) -> str:
        """Backward-compatible alias for `category`."""
        return self.category


# Backward-compatible alias used by older callers and tests
PeripheralBattery = PeripheralDevice


@dataclass(frozen=True)
class HidProfile:
    """External JSON protocol description for querying battery over /dev/hidraw*."""

    id: str
    name: str
    category: str
    vid: int
    dongle_pids: tuple[int, ...] = ()
    usb_pids: tuple[int, ...] = ()
    usage_pages: tuple[int, ...] = ()
    mode: str = "get_feature_report"     # "get_feature_report" | "write_read"
    report_id: int = 0
    request: tuple[int, ...] = ()
    dongle_request: tuple[int, ...] = ()
    request_length: int = 0
    read_length: int = 64
    timeout_ms: int = 250
    response_report_id: int | None = None
    response_match: tuple[tuple[int, int], ...] = ()
    battery_byte: int = 1
    battery_min: int = 0
    battery_max: int = 100
    charging_byte: int | None = None
    charging_mask: int = 1
    charging_value: int | None = None
    charging_on_usb: bool = False
    sleeping_values: tuple[int, ...] = (0,)
    notes: str = ""

    def transport_for_pid(self, pid: int) -> str | None:
        if pid in self.usb_pids:
            return "usb"
        if pid in self.dongle_pids:
            return "dongle"
        return None


def _norm_status(raw: str) -> str:
    return _STATUS_MAP.get(raw.strip().lower(), "unknown")


def _norm_key(text: str) -> str:
    """Normalize a serial or MAC address for deduplication across sources."""
    m = _MAC_RE.search(text)
    if m:
        return re.sub(r"[:_-]", "", m.group(0)).lower()
    cleaned = re.sub(r"[^a-z0-9]+", "", text.lower())
    return cleaned


def _parse_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        s = value.strip()
        return int(s, 16) if s.lower().startswith("0x") else int(s)
    return default


def _guess_kind(name: str, hint: str = "") -> str:
    blob = f"{name} {hint}".lower()
    if any(w in blob for w in ("mouse", "mice", "trackball", "mx master", "g pro", "deathadder", "viper", "stellar")):
        return "mouse"
    if any(w in blob for w in ("keyboard", "kbd", "keychron")):
        return "keyboard"
    if any(w in blob for w in ("headset", "headphone", "earbud", "airpod", "buds", "epos", "arctis", "cloud", "audio")):
        return "headset"
    if any(w in blob for w in (
        "gamepad", "controller", "dualsense", "dualshock", "xbox",
        "joy-con", "pro controller", "gaming-input", "gaming_input", "ps-controller",
    )):
        return "gamepad"
    if any(w in blob for w in ("tablet", "wacom", "pen", "stylus", "touchpad")):
        return "tablet"
    return "device"


def _guess_transport(entry_name: str, path_hint: str = "", name: str = "") -> str:
    blob = f"{entry_name} {path_hint} {name}".lower()
    if any(tok in blob for tok in ("bluez", "bluetooth", "/hci", "bt_", "hogp")) or _MAC_RE.search(entry_name):
        return "bluetooth"
    if any(tok in blob for tok in ("hidpp", "2.4g", "dongle", "receiver", "wireless", "lightspeed", "slipstream")):
        return "dongle"
    return "usb"


def _clean_name(vendor: str, model: str, fallback: str) -> str:
    v = vendor.strip()
    m = model.strip()
    if m and v and not m.lower().startswith(v.lower()):
        return f"{v} {m}"
    return m or v or fallback


# ---------- 1. /sys/class/power_supply (scope=Device) ----------

def read_sysfs_batteries(base: str = POWER_SUPPLY) -> list[PeripheralDevice]:
    """Read peripheral batteries from /sys/class/power_supply (scope=Device)."""
    root = Path(base)
    try:
        entries = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError:
        return []

    found: list[PeripheralDevice] = []
    for entry in entries:
        if _LAPTOP_BAT_RE.match(entry.name):
            continue
        ps_type = (sysfs.read_text(entry / "type") or "").strip()
        scope = (sysfs.read_text(entry / "scope") or "").strip()
        if ps_type != "Battery" or scope != "Device":
            continue

        cap_raw = sysfs.read_text(entry / "capacity")
        percent: int | None = None
        if cap_raw is not None:
            try:
                percent = max(0, min(100, int(float(cap_raw))))
            except ValueError:
                percent = None
        level = (sysfs.read_text(entry / "capacity_level") or "").strip()
        if percent is None and not level:
            continue

        model = sysfs.read_text(entry / "model_name") or ""
        vendor = sysfs.read_text(entry / "manufacturer") or ""
        serial = sysfs.read_text(entry / "serial_number") or ""
        status = _norm_status(sysfs.read_text(entry / "status") or "")
        name = _clean_name(vendor, model, entry.name)
        key = _norm_key(serial) or _norm_key(entry.name)

        path_hint = ""
        try:
            dev_link = entry / "device"
            if dev_link.exists():
                path_hint = str(dev_link.resolve())
        except OSError:
            pass
        uevent = sysfs.read_text(entry / "uevent") or ""
        transport = _guess_transport(entry.name, f"{path_hint} {uevent}", name)

        found.append(
            PeripheralDevice(
                id=key or _norm_key(name),
                name=name,
                percent=percent,
                status=status,
                category=_guess_kind(name, entry.name),
                transport=transport,
                source="sysfs",
                key=key,
                level=level,
            )
        )
    return found


# ---------- 1b. UPower (`upower -d`) ----------

def parse_upower(text: str) -> list[PeripheralDevice]:
    """Parse `upower -d` output and return non-system peripheral batteries."""
    if not text.strip():
        return []

    blocks = re.split(r"(?m)^Device:\s+", text)
    found: list[PeripheralDevice] = []
    for block in blocks[1:]:
        lines = block.splitlines()
        if not lines:
            continue
        dev_path = lines[0].strip()
        dev_base = dev_path.rsplit("/", 1)[-1]
        if dev_base == "DisplayDevice" or dev_base.startswith("line_power_"):
            continue

        fields: dict[str, str] = {}
        section = ""
        for line in lines[1:]:
            stripped = line.strip()
            if not stripped:
                continue
            if not line.startswith("    ") and ":" not in stripped:
                section = stripped.lower()
                continue
            if ":" in stripped:
                k, v = stripped.split(":", 1)
                fields[k.strip().lower()] = v.strip()

        power_supply = fields.get("power supply", "").lower()
        is_periph_prefix = dev_base.startswith(_UPOWER_PERIPH_PREFIXES)
        if power_supply == "yes" and not is_periph_prefix:
            continue
        if fields.get("present", "yes").lower() == "no":
            continue

        pct_raw = fields.get("percentage", "")
        pct_match = re.search(r"(\d+(?:\.\d+)?)\s*%", pct_raw)
        percent: int | None = None
        if pct_match:
            percent = max(0, min(100, round(float(pct_match.group(1)))))
        level = fields.get("battery-level", "")
        if level.lower() in ("", "none", "unknown"):
            level = ""
        if percent is None and not level:
            continue

        native = fields.get("native-path", "")
        if _LAPTOP_BAT_RE.match(native) and not is_periph_prefix:
            continue

        vendor = fields.get("vendor", "")
        model = fields.get("model", "")
        serial = fields.get("serial", "")
        icon = fields.get("icon-name", "")
        name = _clean_name(vendor, model, native or dev_base)
        status = _norm_status(fields.get("state", ""))
        category = _guess_kind(name, f"{dev_base} {section} {icon}")
        key = _norm_key(serial) or _norm_key(native) or _norm_key(dev_base)
        transport = _guess_transport(dev_base, native, name)
        found.append(
            PeripheralDevice(
                id=key or _norm_key(name),
                name=name,
                percent=percent,
                status=status,
                category=category,
                transport=transport,
                source="upower",
                key=key,
                level=level,
            )
        )
    return found


def read_upower_batteries() -> list[PeripheralDevice]:
    if shutil.which("upower") is None:
        return []
    try:
        proc = subprocess.run(["upower", "-d"], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    return parse_upower(proc.stdout)


# ---------- 2. Optional `headsetcontrol` ----------

def parse_headsetcontrol(text: str, *, include_unavailable: bool = False) -> list[PeripheralDevice]:
    """Parse `headsetcontrol -o json` (v3+) or legacy `headsetcontrol -b` output."""
    stripped = text.strip()
    if not stripped:
        return []

    if stripped.startswith("{") or stripped.startswith("["):
        try:
            data = json.loads(stripped)
        except ValueError:
            return []
        devices = data.get("devices", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
        found: list[PeripheralDevice] = []
        for dev in devices:
            if not isinstance(dev, dict):
                continue
            bat = dev.get("battery") or {}
            if not isinstance(bat, dict):
                continue
            name = str(dev.get("device") or dev.get("product") or "USB Headset").strip()
            raw_status = str(bat.get("status", "")).upper()
            if "UNAVAILABLE" in raw_status or "ERROR" in raw_status:
                if include_unavailable and name:
                    found.append(
                        PeripheralDevice(
                            id=_norm_key(name),
                            name=name,
                            percent=0,
                            status="sleeping",
                            category="headset",
                            transport="dongle",
                            source="headsetcontrol",
                            key=_norm_key(name),
                        )
                    )
                continue
            lvl = bat.get("level")
            percent = max(0, min(100, int(lvl))) if isinstance(lvl, (int, float)) and lvl >= 0 else None
            if percent is None:
                continue
            if "CHARGING" in raw_status:
                status = "full" if percent >= 100 else "charging"
            else:
                status = "discharging"
            transport = "usb" if status in ("charging", "full") and "wired" in name.lower() else "dongle"
            found.append(
                PeripheralDevice(
                    id=_norm_key(name),
                    name=name,
                    percent=percent,
                    status=status,
                    category="headset",
                    transport=transport,
                    source="headsetcontrol",
                    key=_norm_key(name),
                )
            )
        return found

    # Legacy plain text output: "Found <Name>!\nBattery: 75%" or "Battery: Charging"
    name_match = re.search(r"^Found\s+(.+?)!?\s*$", stripped, re.M)
    bat_match = re.search(r"Battery:\s*(.+)$", stripped, re.M | re.I)
    if not bat_match:
        return []
    val = bat_match.group(1).strip()
    if "unavailable" in val.lower() or "error" in val.lower():
        return []
    pct_m = re.search(r"(\d+)\s*%", val)
    percent = max(0, min(100, int(pct_m.group(1)))) if pct_m else None
    status = "charging" if "charging" in val.lower() else "discharging"
    if percent is None and status != "charging":
        return []
    name = name_match.group(1).strip() if name_match else "USB Headset"
    return [
        PeripheralDevice(
            id=_norm_key(name),
            name=name,
            percent=percent,
            status=status,
            category="headset",
            transport="dongle",
            source="headsetcontrol",
            key=_norm_key(name),
        )
    ]


def read_headsetcontrol_batteries(
    timeout: float = 2.0,
    *,
    include_unavailable: bool = False,
) -> list[PeripheralDevice]:
    """Run `headsetcontrol -o json` (with 2s timeout) if installed; quietly return [] otherwise."""
    if shutil.which("headsetcontrol") is None:
        return []
    for args in (
        ["headsetcontrol", "-o", "json"],
        ["headsetcontrol", "-b", "-o", "json"],
        ["headsetcontrol", "-b"],
    ):
        try:
            proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired):
            return []
        if proc.returncode == 0 and proc.stdout.strip():
            parsed = parse_headsetcontrol(proc.stdout, include_unavailable=include_unavailable)
            if parsed:
                return parsed
    return []


# ---------- 3. Direct /dev/hidraw* via JSON profiles (`hidapi`) ----------

def profile_dirs() -> list[Path]:
    """Candidate directories containing peripheral HID JSON profiles (lowest to highest priority)."""
    dirs: list[Path] = []
    # Repo checkout (src/dockit/core/periph_battery.py -> repo/data/peripherals)
    repo_dir = Path(__file__).resolve().parents[3] / "data" / "peripherals"
    if repo_dir.is_dir():
        dirs.append(repo_dir)
    # System-installed profiles
    sys_dir = Path("/usr/share/dockit/peripherals")
    if sys_dir.is_dir():
        dirs.append(sys_dir)
    # User overrides (~/.config/dockit/peripherals)
    xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    user_dir = Path(xdg) / "dockit" / "peripherals"
    if user_dir.is_dir():
        dirs.append(user_dir)
    return dirs


def parse_profile_dict(raw: dict[str, Any], fallback_id: str = "") -> HidProfile | None:
    """Parse a JSON profile dictionary into a `HidProfile`, returning None if invalid."""
    if not isinstance(raw, dict):
        return None
    try:
        vid = _parse_int(raw["vid"])
    except (KeyError, ValueError, TypeError):
        return None

    pids_raw = raw.get("pids") or {}
    dongle_pids: list[int] = []
    usb_pids: list[int] = []
    if isinstance(pids_raw, dict):
        for p in pids_raw.get("dongle") or []:
            try:
                dongle_pids.append(_parse_int(p))
            except (ValueError, TypeError):
                pass
        for p in pids_raw.get("usb") or []:
            try:
                usb_pids.append(_parse_int(p))
            except (ValueError, TypeError):
                pass
    elif isinstance(pids_raw, list):
        for p in pids_raw:
            try:
                dongle_pids.append(_parse_int(p))
            except (ValueError, TypeError):
                pass
    if not dongle_pids and not usb_pids:
        return None

    up_raw = raw.get("usage_page")
    usage_pages: list[int] = []
    if isinstance(up_raw, list):
        for u in up_raw:
            try:
                usage_pages.append(_parse_int(u))
            except (ValueError, TypeError):
                pass
    elif up_raw is not None:
        try:
            usage_pages.append(_parse_int(up_raw))
        except (ValueError, TypeError):
            pass

    proto = raw.get("protocol") if isinstance(raw.get("protocol"), dict) else raw
    mode = str(proto.get("mode", "get_feature_report")).strip().lower()
    if mode not in ("get_feature_report", "write_read"):
        mode = "get_feature_report"

    req_raw = proto.get("request") or []
    request = tuple(_parse_int(b) & 0xFF for b in req_raw) if isinstance(req_raw, list) else ()
    dreq_raw = proto.get("dongle_request") or []
    dongle_request = tuple(_parse_int(b) & 0xFF for b in dreq_raw) if isinstance(dreq_raw, list) else ()
    req_len = max(0, _parse_int(proto.get("request_length", 0), 0))
    rmatch_raw = proto.get("response_match") or {}
    response_match: list[tuple[int, int]] = []
    if isinstance(rmatch_raw, dict):
        for k, v in rmatch_raw.items():
            try:
                response_match.append((_parse_int(k), _parse_int(v) & 0xFF))
            except (ValueError, TypeError):
                pass
    sleep_raw = proto.get("sleeping_values", [0])
    sleeping_values = tuple(_parse_int(v) for v in sleep_raw) if isinstance(sleep_raw, list) else (0,)

    charging_byte = proto.get("charging_byte")
    charging_val = proto.get("charging_value")
    resp_rid = proto.get("response_report_id")

    prof_id = str(raw.get("id") or fallback_id or _norm_key(str(raw.get("name") or f"{vid:04x}"))).strip()
    name = str(raw.get("name") or prof_id).strip()
    category = str(raw.get("category") or _guess_kind(name)).strip().lower()

    return HidProfile(
        id=prof_id,
        name=name,
        category=category,
        vid=vid,
        dongle_pids=tuple(dongle_pids),
        usb_pids=tuple(usb_pids),
        usage_pages=tuple(usage_pages),
        mode=mode,
        report_id=_parse_int(proto.get("report_id", 0)),
        request=request,
        dongle_request=dongle_request,
        request_length=req_len,
        read_length=max(2, _parse_int(proto.get("read_length", 64), 64)),
        timeout_ms=max(20, _parse_int(proto.get("timeout_ms", 250), 250)),
        response_report_id=_parse_int(resp_rid) if resp_rid is not None else None,
        response_match=tuple(response_match),
        battery_byte=_parse_int(proto.get("battery_byte", 1), 1),
        battery_min=_parse_int(proto.get("battery_min", 0), 0),
        battery_max=_parse_int(proto.get("battery_max", 100), 100),
        charging_byte=_parse_int(charging_byte) if charging_byte is not None else None,
        charging_mask=_parse_int(proto.get("charging_mask", 1), 1),
        charging_value=_parse_int(charging_val) if charging_val is not None else None,
        charging_on_usb=bool(proto.get("charging_on_usb", False)),
        sleeping_values=sleeping_values,
        notes=str(raw.get("notes") or ""),
    )


def parse_profiles_data(data: Any, fallback_id: str = "") -> list[HidProfile]:
    """Parse any supported JSON profile container into a list of `HidProfile`s.

    Supported shapes:
      1. Bundle: `{"version": 1, "protocols": [...]}` (or `"profiles": [...]`)
      2. Protocol group (1 file = 1 protocol + N devices):
         `{"protocol_id": "...", "usage_page": ..., "protocol": {...}, "devices": [...]}`
      3. Single-device object (legacy / user override)
      4. List of any of the above
    """
    if isinstance(data, list):
        out: list[HidProfile] = []
        for entry in data:
            out.extend(parse_profiles_data(entry, fallback_id=fallback_id))
        return out

    if not isinstance(data, dict):
        return []

    # 1. Bundle wrapper
    for container_key in ("protocols", "profiles"):
        nested = data.get(container_key)
        if isinstance(nested, list):
            return parse_profiles_data(nested, fallback_id=fallback_id)

    # 2. Protocol-grouped schema: shared `protocol` / `usage_page` / `category` + `devices` list
    devices = data.get("devices")
    if isinstance(devices, list):
        base_proto = data.get("protocol") if isinstance(data.get("protocol"), dict) else {}
        out: list[HidProfile] = []
        for dev in devices:
            if not isinstance(dev, dict):
                continue
            merged = dict(dev)
            if "usage_page" not in merged and "usage_page" in data:
                merged["usage_page"] = data["usage_page"]
            if "category" not in merged and "category" in data:
                merged["category"] = data["category"]
            if "notes" not in merged and "notes" in data:
                merged["notes"] = data["notes"]
            dev_proto = dev.get("protocol") if isinstance(dev.get("protocol"), dict) else {}
            merged["protocol"] = {**base_proto, **dev_proto}
            prof = parse_profile_dict(merged, fallback_id=fallback_id)
            if prof is not None:
                out.append(prof)
        return out

    # 3. Single-device profile
    single = parse_profile_dict(data, fallback_id=fallback_id)
    return [single] if single is not None else []


def build_bundle(source_dir: Path) -> dict[str, Any]:
    """Combine all protocol `*.json` files in `source_dir` (except `bundle.json`) into one bundle dict."""
    protocols: list[Any] = []
    for fp in sorted(Path(source_dir).glob("*.json")):
        if fp.name == "bundle.json":
            continue
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if parse_profiles_data(data, fallback_id=fp.stem):
            protocols.append(data)
    return {"version": 1, "protocols": protocols}


def load_profiles(dirs: list[Path] | None = None) -> list[HidProfile]:
    """Load JSON peripheral HID profiles; later directories and individual files override `bundle.json`."""
    by_id: dict[str, HidProfile] = {}
    for directory in (profile_dirs() if dirs is None else dirs):
        try:
            files = sorted(
                Path(directory).glob("*.json"),
                key=lambda p: (0 if p.name == "bundle.json" else 1, p.name),
            )
        except OSError:
            continue
        for fp in files:
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            for prof in parse_profiles_data(data, fallback_id=fp.stem):
                by_id[prof.id] = prof
    return list(by_id.values())


def _matches_response(profile: HidProfile, buf: list[int]) -> bool:
    if not buf:
        return False
    if profile.response_report_id is not None and buf[0] != profile.response_report_id:
        return False
    for idx, expected in profile.response_match:
        if idx < 0 or idx >= len(buf) or buf[idx] != expected:
            return False
    return True


def parse_hid_report(
    profile: HidProfile,
    report: list[int] | bytes | bytearray,
    *,
    transport: str = "dongle",
) -> tuple[int, str] | None:
    """Decode raw HID report bytes according to `profile` into `(percent, status)`.

    Returns `None` if the report does not match `response_report_id`/`response_match` or is too short.
    Returns `(0, "sleeping")` when the raw value indicates a sleeping radio module.
    """
    if not report:
        return None
    buf = list(report)
    if not _matches_response(profile, buf):
        return None
    if profile.battery_byte < 0 or profile.battery_byte >= len(buf):
        return None

    raw_val = buf[profile.battery_byte]
    charging = False
    if profile.charging_byte is not None and 0 <= profile.charging_byte < len(buf):
        cbyte = buf[profile.charging_byte]
        if profile.charging_value is not None:
            charging = (cbyte == profile.charging_value)
        else:
            charging = bool(cbyte & profile.charging_mask)
    elif profile.charging_on_usb and transport == "usb":
        charging = True

    if not charging and raw_val in profile.sleeping_values:
        return (0, "sleeping")

    span = profile.battery_max - profile.battery_min
    if span <= 0:
        percent = max(0, min(100, int(raw_val)))
    else:
        clamped = max(profile.battery_min, min(profile.battery_max, raw_val))
        percent = round((clamped - profile.battery_min) * 100 / span)
        percent = max(0, min(100, int(percent)))

    if charging:
        status = "full" if percent >= 100 else "charging"
    else:
        status = "discharging"
    return (percent, status)


def _import_hid():
    try:
        import hid  # type: ignore[import-not-found]
        return hid
    except ImportError:
        return None


def _open_hid_handle(hid_mod, dev_info: dict):
    """Open a hidapi handle across both cython-hidapi (`hid.device`) and pyhidapi (`hid.Device`)."""
    path = dev_info.get("path")
    if hasattr(hid_mod, "device"):
        handle = hid_mod.device()
        if path is not None and hasattr(handle, "open_path"):
            handle.open_path(path)
        else:
            handle.open(dev_info["vendor_id"], dev_info["product_id"])
        return handle
    if hasattr(hid_mod, "Device"):
        if path is not None:
            return hid_mod.Device(path=path)
        return hid_mod.Device(vid=dev_info["vendor_id"], pid=dev_info["product_id"])
    raise OSError("Unsupported hid module API")


def _query_hid_device(handle, profile: HidProfile, transport: str = "dongle") -> list[int] | None:
    if profile.mode == "get_feature_report":
        data = handle.get_feature_report(profile.report_id, profile.read_length)
        return list(data) if data else None
    # write_read mode
    seq = profile.dongle_request if (transport == "dongle" and profile.dongle_request) else profile.request
    payload = bytearray(seq) if seq else bytearray([profile.report_id])
    if profile.request_length > len(payload):
        payload.extend(b"\x00" * (profile.request_length - len(payload)))
    handle.write(bytes(payload))
    # Try up to 4 reads in case unrelated input/notification reports are queued first
    for _ in range(4):
        try:
            data = handle.read(profile.read_length, profile.timeout_ms)
        except TypeError:
            data = handle.read(profile.read_length)
        if not data:
            return None
        buf = list(data)
        if _matches_response(profile, buf):
            return buf
    return None


def read_hid_batteries(
    profiles: list[HidProfile] | None = None,
    hid_module: Any = None,
) -> list[PeripheralDevice]:
    """Query matching `/dev/hidraw*` devices using optional `hidapi` and JSON profiles."""
    hid_mod = hid_module if hid_module is not None else _import_hid()
    if hid_mod is None:
        return []

    profs = load_profiles() if profiles is None else profiles
    if not profs:
        return []

    try:
        enumerated = list(hid_mod.enumerate())
    except Exception:
        return []

    results: list[PeripheralDevice] = []
    # Match each profile against enumerated interfaces; try every matching interface until one responds
    for prof in profs:
        by_transport: dict[str, list[dict]] = {}
        for info in enumerated:
            vid = int(info.get("vendor_id", 0))
            pid = int(info.get("product_id", 0))
            if vid != prof.vid:
                continue
            transport = prof.transport_for_pid(pid)
            if transport is None:
                continue
            up = int(info.get("usage_page", 0))
            if prof.usage_pages and up and up not in prof.usage_pages:
                continue
            by_transport.setdefault(transport, []).append(info)

        for transport, infos in by_transport.items():
            matched_dev: PeripheralDevice | None = None
            any_opened = False
            for info in infos:
                handle = None
                try:
                    handle = _open_hid_handle(hid_mod, info)
                    any_opened = True
                    raw = _query_hid_device(handle, prof, transport=transport)
                    if raw:
                        decoded = parse_hid_report(prof, raw, transport=transport)
                        if decoded is not None:
                            pct, status = decoded
                            matched_dev = PeripheralDevice(
                                id=prof.id,
                                name=prof.name,
                                percent=pct,
                                status=status,
                                category=prof.category,
                                transport=transport,
                                source="hidraw",
                                profile_id=prof.id,
                                key=prof.id,
                            )
                            break
                except (PermissionError, OSError, ValueError):
                    continue
                finally:
                    if handle is not None:
                        try:
                            handle.close()
                        except Exception:
                            pass

            if matched_dev is not None:
                results.append(matched_dev)
            elif any_opened:
                # Dongle/device was present and opened, but returned empty/timeout (sleeping radio)
                results.append(
                    PeripheralDevice(
                        id=prof.id,
                        name=prof.name,
                        percent=0,
                        status="sleeping",
                        category=prof.category,
                        transport=transport,
                        source="hidraw",
                        profile_id=prof.id,
                        key=prof.id,
                    )
                )
    return results


# ---------- Diagnostic CLI: `--probe-hid` ----------

def _probe_sysfs_hidraw(base: str = HIDRAW_CLASS) -> list[dict[str, str]]:
    root = Path(base)
    try:
        entries = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError:
        return []
    out: list[dict[str, str]] = []
    for entry in entries:
        uevent = sysfs.read_text(entry / "device" / "uevent") or ""
        fields: dict[str, str] = {}
        for line in uevent.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                fields[k.strip()] = v.strip()
        hid_id = fields.get("HID_ID", "")
        vid, pid = "????", "????"
        parts = hid_id.split(":")
        if len(parts) == 3:
            vid = parts[1][-4:].lower()
            pid = parts[2][-4:].lower()
        out.append({
            "node": f"/dev/{entry.name}",
            "vid_pid": f"{vid}:{pid}",
            "name": fields.get("HID_NAME", entry.name),
            "phys": fields.get("HID_PHYS", ""),
        })
    return out


def probe_hid(
    hid_module: Any = None,
    sysfs_hidraw: str = HIDRAW_CLASS,
    report_ids: tuple[int, ...] = (0x01, 0x02, 0x04, 0x06, 0x07, 0x08, 0x10),
) -> str:
    """Inspect available hidraw devices, usage pages, and readable Feature Reports."""
    hid_mod = hid_module if hid_module is not None else _import_hid()
    lines: list[str] = ["DOCKIT HID Probe", ""]

    if hid_mod is None:
        lines.append("hidapi не установлен (опционально: sudo pacman -S python-hidapi  или  pip install hidapi).")
        lines.append("Список /dev/hidraw* из sysfs:")
        rows = _probe_sysfs_hidraw(sysfs_hidraw)
        if not rows:
            lines.append("  (устройства hidraw не найдены)")
        for r in rows:
            lines.append(f"  {r['node']:<14} {r['vid_pid']}  {r['name']}  {r['phys']}".rstrip())
        return "\n".join(lines)

    try:
        infos = list(hid_mod.enumerate())
    except Exception as exc:
        return f"DOCKIT HID Probe\nОшибка hid.enumerate(): {exc}"

    if not infos:
        lines.append("Устройства HID не найдены.")
        return "\n".join(lines)

    perm_denied = False
    for info in infos:
        vid = int(info.get("vendor_id", 0))
        pid = int(info.get("product_id", 0))
        up = int(info.get("usage_page", 0))
        usage = int(info.get("usage", 0))
        iface = info.get("interface_number", -1)
        path = info.get("path", b"")
        path_str = path.decode("utf-8", errors="replace") if isinstance(path, bytes) else str(path)
        prod = str(info.get("product_string") or "").strip()
        mfg = str(info.get("manufacturer_string") or "").strip()
        title = _clean_name(mfg, prod, path_str or f"{vid:04x}:{pid:04x}")
        lines.append(
            f"{vid:04x}:{pid:04x}  iface={iface}  usage_page=0x{up:04x}  usage=0x{usage:04x}  {title}  [{path_str}]"
        )

        handle = None
        try:
            handle = _open_hid_handle(hid_mod, info)
            got_any = False
            for rid in report_ids:
                try:
                    data = handle.get_feature_report(rid, 65)
                except OSError:
                    continue
                if data:
                    got_any = True
                    hex_bytes = " ".join(f"{b:02x}" for b in list(data)[:24])
                    lines.append(f"    Feature 0x{rid:02x} ({len(data)}B): {hex_bytes}")
            if not got_any:
                lines.append("    (нет доступных Feature Reports из стандартного списка)")
        except PermissionError:
            perm_denied = True
            lines.append("    [PermissionError] нет прав на чтение (установите 60-dockit-peripherals.rules)")
        except OSError as exc:
            msg = str(exc)
            if "permission" in msg.lower() or "unable to open" in msg.lower():
                perm_denied = True
                lines.append(f"    [PermissionError] {msg} (установите 60-dockit-peripherals.rules)")
            else:
                lines.append(f"    [open error] {msg}")
        finally:
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    pass

    if perm_denied:
        lines.append("")
        lines.append("Подсказка: установите правило udev data/udev/60-dockit-peripherals.rules в /usr/lib/udev/rules.d/ "
                     "и выполните: sudo udevadm control --reload-rules && sudo udevadm trigger --subsystem-match=hidraw")
    return "\n".join(lines)


# ---------- Merging, deduplication, sleep cache, and low-battery hysteresis ----------

_TRANSPORT_PRIORITY = {"usb": 3, "dongle": 2, "bluetooth": 1}


def _merge_score(dev: PeripheralDevice) -> tuple:
    """Ranking key when deduplicating two readings of the same physical device."""
    is_active = dev.status != "sleeping"
    is_charging = dev.status in ("charging", "full")
    has_pct = dev.percent is not None and not (dev.status == "sleeping" and dev.percent == 0)
    rich_status = dev.status not in ("unknown", "sleeping")
    return (
        is_active,
        is_charging,
        has_pct,
        _TRANSPORT_PRIORITY.get(dev.transport, 0),
        rich_status,
        len(dev.name),
    )


def _same_device(a: PeripheralDevice, b: PeripheralDevice) -> bool:
    if a.profile_id and b.profile_id and a.profile_id == b.profile_id:
        return True
    if a.key and b.key and a.key == b.key:
        return True
    na, nb = _norm_key(a.name), _norm_key(b.name)
    return bool(na and na == nb)


def _to_dict(b: PeripheralDevice) -> dict:
    return {
        "id": b.id or b.profile_id or b.key or _norm_key(b.name),
        "name": b.name,
        "percent": -1 if b.percent is None else b.percent,
        "status": b.status,
        "category": b.category,
        "kind": b.category,        # backward-compatible alias
        "transport": b.transport,
        "source": b.source,
        "level": b.level,
    }


def merge_devices(
    *lists: list[PeripheralDevice],
    bluetooth_devices: list[dict] | None = None,
) -> list[PeripheralDevice]:
    """Deduplicate peripheral devices across all sources, preferring active/charging interfaces."""
    items: list[PeripheralDevice] = []
    for lst in lists:
        items.extend(lst)
    for bt in bluetooth_devices or []:
        pct = bt.get("battery")
        if pct is None or (isinstance(pct, int) and pct < 0):
            continue
        name = str(bt.get("name") or "").strip()
        if not name:
            continue
        key = _norm_key(str(bt.get("mac") or bt.get("address") or name))
        items.append(
            PeripheralDevice(
                id=key or _norm_key(name),
                name=name,
                percent=max(0, min(100, int(pct))),
                status="discharging",
                category=_guess_kind(name, str(bt.get("icon") or "")),
                transport="bluetooth",
                source="bluetooth",
                key=key,
            )
        )

    merged: list[PeripheralDevice] = []
    for item in items:
        dup_idx = None
        for idx, existing in enumerate(merged):
            if _same_device(item, existing):
                dup_idx = idx
                break
        if dup_idx is None:
            merged.append(item)
            continue

        old = merged[dup_idx]
        winner, loser = (item, old) if _merge_score(item) > _merge_score(old) else (old, item)
        best_pct = winner.percent
        if (best_pct is None or (winner.status == "sleeping" and best_pct == 0)) and (
            loser.percent is not None and not (loser.status == "sleeping" and loser.percent == 0)
        ):
            best_pct = loser.percent
        best_status = winner.status if winner.status != "unknown" else loser.status
        merged[dup_idx] = PeripheralDevice(
            id=winner.profile_id or loser.profile_id or winner.id or loser.id,
            name=winner.name if len(winner.name) >= len(loser.name) else loser.name,
            percent=best_pct,
            status=best_status,
            category=winner.category if winner.category != "device" else loser.category,
            transport=winner.transport,
            source=winner.source,
            profile_id=winner.profile_id or loser.profile_id,
            key=winner.key or loser.key,
            level=winner.level or loser.level,
        )
    return merged


def merge_batteries(
    *lists: list[PeripheralDevice],
    bluetooth_devices: list[dict] | None = None,
) -> list[dict]:
    """Deduplicate peripheral batteries across all sources and return UI-ready dicts."""
    return [_to_dict(b) for b in merge_devices(*lists, bluetooth_devices=bluetooth_devices)]


class PeripheralMonitor:
    """Stateful collector with deduplication, sleep caching, and low-battery hysteresis."""

    def __init__(
        self,
        *,
        low_threshold: int = LOW_BATTERY_THRESHOLD,
        reset_threshold: int = LOW_BATTERY_RESET,
        profile_directories: list[Path] | None = None,
    ) -> None:
        self.low_threshold = low_threshold
        self.reset_threshold = reset_threshold
        self._profile_dirs = profile_directories
        self._last_valid: dict[str, int] = {}
        self._notified_low: set[str] = set()
        self._devices: list[dict] = []

    @property
    def devices(self) -> list[dict]:
        """Latest cached snapshot of peripheral devices (instant read, zero I/O)."""
        return list(self._devices)

    def process(
        self,
        *lists: list[PeripheralDevice],
        bluetooth_devices: list[dict] | None = None,
    ) -> tuple[list[dict], list[dict]]:
        """Merge raw tier readings, apply sleep cache, and compute low-battery alerts.

        Returns `(devices, alerts)` where `alerts` contains only devices that newly
        crossed below `low_threshold` in this poll cycle.
        """
        merged = merge_devices(*lists, bluetooth_devices=bluetooth_devices)
        resolved: list[PeripheralDevice] = []
        active_ids: set[str] = set()

        for dev in merged:
            dev_id = dev.id or _norm_key(dev.name)
            is_sleeping_reading = (
                dev.status == "sleeping"
                or (dev.percent == 0 and dev.status != "charging")
            )
            if is_sleeping_reading:
                cached = self._last_valid.get(dev_id)
                if cached is not None:
                    dev = replace(dev, id=dev_id, percent=cached, status="sleeping")
                else:
                    # Sleeping dongle / unavailable headset with no prior valid reading:
                    # skip rather than showing a misleading 0%.
                    continue
            elif dev.percent is not None and dev.percent > 0:
                self._last_valid[dev_id] = dev.percent
                dev = replace(dev, id=dev_id)
            else:
                dev = replace(dev, id=dev_id)

            active_ids.add(dev_id)
            resolved.append(dev)

        # Reset low-battery tracking for unplugged devices so reconnecting notifies fresh
        disconnected = set(self._notified_low) - active_ids
        self._notified_low.difference_update(disconnected)

        alerts: list[dict] = []
        dicts: list[dict] = []
        for dev in resolved:
            d = _to_dict(dev)
            dicts.append(d)
            pct = dev.percent
            if pct is None:
                continue
            if dev.status == "discharging" and pct < self.low_threshold:
                if dev.id not in self._notified_low:
                    self._notified_low.add(dev.id)
                    alerts.append(d)
            elif pct > self.reset_threshold or dev.status == "full":
                self._notified_low.discard(dev.id)

        self._devices = dicts
        return list(dicts), alerts

    def poll(
        self,
        *,
        bluetooth_devices: list[dict] | None = None,
        power_supply_base: str = POWER_SUPPLY,
        hid_module: Any = None,
    ) -> tuple[list[dict], list[dict]]:
        """Execute all 3 tiers (sysfs+UPower, headsetcontrol, hidapi) and update state."""
        profiles = load_profiles(self._profile_dirs)
        tier1_sysfs = read_sysfs_batteries(power_supply_base)
        tier1_upower = read_upower_batteries()
        tier2_headset = read_headsetcontrol_batteries(timeout=2.0, include_unavailable=True)
        tier3_hid = read_hid_batteries(profiles=profiles, hid_module=hid_module)
        return self.process(
            tier1_upower,
            tier1_sysfs,
            tier2_headset,
            tier3_hid,
            bluetooth_devices=bluetooth_devices,
        )


def enrich_bluetooth(bt_devices: list[dict], batteries: list[dict]) -> list[dict]:
    """Fill missing Bluetooth battery percentages using UPower/sysfs readings matched by name."""
    by_name = {_norm_key(b["name"]): b["percent"] for b in batteries if b.get("percent", -1) >= 0}
    out = []
    for d in bt_devices:
        item = dict(d)
        if item.get("battery", -1) < 0:
            found = by_name.get(_norm_key(str(item.get("name") or "")))
            if found is not None:
                item["battery"] = found
        out.append(item)
    return out


def collect(
    bluetooth_devices: list[dict] | None = None,
    power_supply_base: str = POWER_SUPPLY,
    hid_module: Any = None,
) -> list[dict]:
    """Stateless one-shot read and merge of peripheral batteries across all 3 tiers."""
    profiles = load_profiles()
    return merge_batteries(
        read_upower_batteries(),
        read_sysfs_batteries(power_supply_base),
        read_headsetcontrol_batteries(timeout=2.0),
        read_hid_batteries(profiles=profiles, hid_module=hid_module),
        bluetooth_devices=bluetooth_devices,
    )
