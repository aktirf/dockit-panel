from pathlib import Path

from dockit.core import periph_battery as pb
from dockit.gui import viewmodel as vm


SAMPLE_UPOWER = """
Device: /org/freedesktop/UPower/devices/line_power_ACAD
  native-path:          ACAD
  power supply:         yes
  online:               yes

Device: /org/freedesktop/UPower/devices/battery_BAT1
  native-path:          BAT1
  vendor:               COSMX40
  model:                GAD-640
  power supply:         yes
  present:              yes
  state:                fully-charged
  percentage:           96%

Device: /org/freedesktop/UPower/devices/mouse_hidpp_battery_0
  native-path:          hidpp_battery_0
  vendor:               Logitech
  model:                G PRO X SUPERLIGHT
  serial:               aa-bb-cc-dd
  power supply:         no
  present:              yes
  mouse
    state:              discharging
    percentage:         78%
    icon-name:          'battery-good-symbolic'

Device: /org/freedesktop/UPower/devices/headset_dev_AA_BB_CC_DD_EE_FF
  native-path:          /org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF
  model:                EPOS H3PRO Hybrid
  serial:               AA:BB:CC:DD:EE:FF
  power supply:         no
  present:              yes
  headset
    state:              charging
    percentage:         62%
    icon-name:          'audio-headset-symbolic'

Device: /org/freedesktop/UPower/devices/keyboard_absent
  native-path:          hidpp_battery_1
  model:                Offline Keyboard
  power supply:         no
  present:              no
  keyboard
    percentage:         50%

Device: /org/freedesktop/UPower/devices/DisplayDevice
  power supply:         yes
  state:                fully-charged
  percentage:           96%
"""


def test_parse_upower_filters_laptop_and_keeps_peripherals():
    items = pb.parse_upower(SAMPLE_UPOWER)
    assert len(items) == 2
    mouse, headset = items

    assert mouse.name == "Logitech G PRO X SUPERLIGHT"
    assert mouse.percent == 78
    assert mouse.status == "discharging"
    assert mouse.kind == "mouse"
    assert mouse.source == "upower"

    assert headset.name == "EPOS H3PRO Hybrid"
    assert headset.percent == 62
    assert headset.status == "charging"
    assert headset.kind == "headset"
    assert headset.key == "aabbccddeeff"


def test_read_sysfs_batteries(tmp_path: Path):
    # Laptop main battery (must be skipped)
    bat = tmp_path / "BAT1"
    bat.mkdir()
    (bat / "type").write_text("Battery\n")
    (bat / "capacity").write_text("95\n")

    # USB-C UCSI port (scope=Device, type=USB -> must be skipped)
    ucsi = tmp_path / "ucsi-source-psy-USBC000:001"
    ucsi.mkdir()
    (ucsi / "type").write_text("USB\n")
    (ucsi / "scope").write_text("Device\n")

    # Wireless mouse (HID++)
    mouse = tmp_path / "hidpp_battery_0"
    mouse.mkdir()
    (mouse / "type").write_text("Battery\n")
    (mouse / "scope").write_text("Device\n")
    (mouse / "manufacturer").write_text("Logitech\n")
    (mouse / "model_name").write_text("MX Master 3S\n")
    (mouse / "serial_number").write_text("aa-bb-cc-dd\n")
    (mouse / "capacity").write_text("85\n")
    (mouse / "status").write_text("Discharging\n")

    # Coarse-level-only device (no capacity file)
    kbd = tmp_path / "hidpp_battery_1"
    kbd.mkdir()
    (kbd / "type").write_text("Battery\n")
    (kbd / "scope").write_text("Device\n")
    (kbd / "model_name").write_text("Logitech Wireless Keyboard\n")
    (kbd / "capacity_level").write_text("High\n")
    (kbd / "status").write_text("Unknown\n")

    items = pb.read_sysfs_batteries(str(tmp_path))
    assert len(items) == 2
    assert items[0].name == "Logitech MX Master 3S"
    assert items[0].percent == 85
    assert items[0].kind == "mouse"
    assert items[1].name == "Logitech Wireless Keyboard"
    assert items[1].percent is None
    assert items[1].level == "High"
    assert items[1].kind == "keyboard"


def test_parse_headsetcontrol_json_and_legacy():
    js = """{
      "devices": [
        {"device": "SteelSeries Arctis Nova 7", "battery": {"status": "BATTERY_AVAILABLE", "level": 74}},
        {"device": "Corsair HS80", "battery": {"status": "BATTERY_CHARGING", "level": 90}},
        {"device": "Offline Headset", "battery": {"status": "BATTERY_UNAVAILABLE", "level": -1}}
      ]
    }"""
    items = pb.parse_headsetcontrol(js)
    assert len(items) == 2
    assert items[0].name == "SteelSeries Arctis Nova 7" and items[0].percent == 74 and items[0].status == "discharging"
    assert items[1].name == "Corsair HS80" and items[1].percent == 90 and items[1].status == "charging"

    legacy = "Found HyperX Cloud II Wireless!\nBattery: 65%\n"
    legacy_items = pb.parse_headsetcontrol(legacy)
    assert len(legacy_items) == 1
    assert legacy_items[0].name == "HyperX Cloud II Wireless" and legacy_items[0].percent == 65

    assert pb.parse_headsetcontrol("Found Headset!\nBattery: Unavailable\n") == []


def test_merge_deduplicates_across_sources_and_enriches_bluetooth():
    upower_items = pb.parse_upower(SAMPLE_UPOWER)
    sysfs_dup = [
        pb.PeripheralBattery(
            name="G PRO X SUPERLIGHT",
            percent=78,
            status="unknown",
            kind="mouse",
            source="sysfs",
            key="aabbccdd",
        )
    ]
    bt_raw = [
        {"name": "EPOS H3PRO Hybrid", "battery": -1, "icon": "audio-headset"},
        {"name": "Sony WH-1000XM5", "battery": 45, "icon": "audio-headphones"},
    ]

    merged = pb.merge_batteries(upower_items, sysfs_dup, bluetooth_devices=bt_raw)
    names = [m["name"] for m in merged]
    assert len(merged) == 3
    assert "Logitech G PRO X SUPERLIGHT" in names
    assert "EPOS H3PRO Hybrid" in names
    assert "Sony WH-1000XM5" in names

    epos = next(m for m in merged if m["name"] == "EPOS H3PRO Hybrid")
    assert epos["percent"] == 62 and epos["status"] == "charging"

    enriched = pb.enrich_bluetooth(bt_raw, merged)
    assert enriched[0]["battery"] == 62
    assert enriched[1]["battery"] == 45


def test_viewmodel_periph_batteries_view_localized():
    raw = [
        {"name": "EPOS H3PRO Hybrid", "percent": 62, "status": "charging", "kind": "headset", "source": "upower", "level": ""},
        {"name": "Logitech MX Master", "percent": 80, "status": "discharging", "kind": "mouse", "source": "sysfs", "level": ""},
    ]
    ru = vm.periph_batteries_view(raw, "ru")
    en = vm.periph_batteries_view(raw, "en")
    uk = vm.periph_batteries_view(raw, "uk")

    assert ru[0]["charging"] is True and ru[0]["statusText"] == "Заряжается" and ru[0]["source"] == "UPower"
    assert en[0]["statusText"] == "Charging" and en[1]["source"] == "HID / sysfs"
    assert uk[0]["statusText"] == "Заряджається"


def test_sysfs_transport_detection_bluetooth_dongle_usb(tmp_path: Path):
    # Bluetooth gamepad
    bt = tmp_path / "ps-controller-battery-aa:bb:cc:dd:ee:ff"
    bt.mkdir()
    (bt / "type").write_text("Battery\n")
    (bt / "scope").write_text("Device\n")
    (bt / "model_name").write_text("DualSense Wireless Controller\n")
    (bt / "capacity").write_text("60\n")
    (bt / "status").write_text("Discharging\n")

    # 2.4 GHz dongle mouse
    dongle = tmp_path / "hidpp_battery_0"
    dongle.mkdir()
    (dongle / "type").write_text("Battery\n")
    (dongle / "scope").write_text("Device\n")
    (dongle / "model_name").write_text("G Pro Wireless\n")
    (dongle / "capacity").write_text("82\n")
    (dongle / "status").write_text("Discharging\n")

    # Wired USB keyboard
    usb = tmp_path / "hid-1234-battery"
    usb.mkdir()
    (usb / "type").write_text("Battery\n")
    (usb / "scope").write_text("Device\n")
    (usb / "model_name").write_text("Keychron K8\n")
    (usb / "capacity").write_text("100\n")
    (usb / "status").write_text("Full\n")

    items = {d.name: d for d in pb.read_sysfs_batteries(str(tmp_path))}
    assert items["DualSense Wireless Controller"].transport == "bluetooth"
    assert items["DualSense Wireless Controller"].category == "gamepad"
    assert items["G Pro Wireless"].transport == "dongle"
    assert items["G Pro Wireless"].category == "mouse"
    assert items["Keychron K8"].transport == "usb"
    assert items["Keychron K8"].category == "keyboard"


def test_load_bundled_hator_profile_and_parse_reports():
    repo_profiles_dir = Path(__file__).resolve().parents[1] / "data/peripherals"
    profiles = pb.load_profiles([repo_profiles_dir])
    hator = next(p for p in profiles if p.id == "hator-stellar-wireless")
    assert hator.vid == 0x379A
    assert 0x3608 in hator.dongle_pids and 0x3607 in hator.dongle_pids
    assert 0x3609 in hator.usb_pids
    assert hator.category == "mouse"

    # Active discharging report (report_id=8, battery_byte=6 -> 74%, charging_byte=7 -> 0)
    rep_active = [8, 4, 0, 0, 0, 0, 74, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
    assert pb.parse_hid_report(hator, rep_active) == (74, "discharging")

    # Charging report
    rep_chg = [8, 4, 0, 0, 0, 0, 88, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0]
    assert pb.parse_hid_report(hator, rep_chg) == (88, "charging")

    # Sleeping radio report (battery_byte == 0, not charging)
    rep_sleep = [8, 4, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
    assert pb.parse_hid_report(hator, rep_sleep) == (0, "sleeping")

    # Scaled 0..10 feature report profile
    scaled = pb.parse_profile_dict({
        "id": "demo-scaled",
        "name": "Demo Mouse",
        "category": "mouse",
        "vid": "0x1234",
        "pids": {"dongle": ["0x5678"]},
        "protocol": {
            "mode": "get_feature_report",
            "report_id": 2,
            "battery_byte": 1,
            "battery_min": 0,
            "battery_max": 10,
            "charging_byte": 2,
            "charging_mask": 1,
        },
    })
    assert scaled is not None
    assert pb.parse_hid_report(scaled, [2, 7, 0]) == (70, "discharging")
    assert pb.parse_hid_report(scaled, [2, 10, 1]) == (100, "full")


def test_hid_polling_mock_and_permission_error_handling():
    hator = next(
        p for p in pb.load_profiles([Path(__file__).resolve().parents[1] / "data/peripherals"])
        if p.id == "hator-stellar-wireless"
    )

    class FakeHandle:
        def __init__(self, path, responses):
            self.path = path
            self.responses = responses
            self.closed = False

        def open_path(self, path):
            if path == b"/dev/hidraw_denied":
                raise PermissionError("Permission denied")
            self.path = path

        def write(self, data):
            return len(data)

        def read(self, length, timeout_ms=0):
            return self.responses.get(self.path, [])

        def close(self):
            self.closed = True

    class FakeHidModule:
        def __init__(self, entries, responses):
            self._entries = entries
            self._responses = responses

        def enumerate(self):
            return self._entries

        def device(self):
            return FakeHandle(b"", self._responses)

    # 1. PermissionError must be handled cleanly without raising
    denied_hid = FakeHidModule(
        [{"vendor_id": 0x379A, "product_id": 0x3608, "usage_page": 0xFF02, "path": b"/dev/hidraw_denied"}],
        {},
    )
    assert pb.read_hid_batteries(profiles=[hator], hid_module=denied_hid) == []

    # 2. Both 2.4G dongle (sleeping/0) and wired USB cable (charging 64%) present -> dedup picks USB charging!
    dual_hid = FakeHidModule(
        [
            {"vendor_id": 0x379A, "product_id": 0x3608, "usage_page": 0xFF02, "path": b"/dev/hidraw_dongle"},
            {"vendor_id": 0x379A, "product_id": 0x3609, "usage_page": 0xFF02, "path": b"/dev/hidraw_usb"},
        ],
        {
            b"/dev/hidraw_dongle": [8, 4, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
            b"/dev/hidraw_usb": [8, 4, 0, 0, 0, 0, 64, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0],
        },
    )
    raw = pb.read_hid_batteries(profiles=[hator], hid_module=dual_hid)
    assert len(raw) == 2
    monitor = pb.PeripheralMonitor()
    devices, alerts = monitor.process(raw)
    assert len(devices) == 1
    assert devices[0]["id"] == "hator-stellar-wireless"
    assert devices[0]["percent"] == 64
    assert devices[0]["status"] == "charging"
    assert devices[0]["transport"] == "usb"
    assert alerts == []


def test_sleep_cache_preserves_last_valid_percent():
    monitor = pb.PeripheralMonitor()

    # Poll 1: Mouse awake on 2.4 GHz dongle at 76%
    awake = [pb.PeripheralDevice(
        id="hator-stellar-wireless", name="HATOR Stellar Wireless", percent=76,
        status="discharging", category="mouse", transport="dongle", source="hidraw",
        profile_id="hator-stellar-wireless",
    )]
    devs1, alerts1 = monitor.process(awake)
    assert len(devs1) == 1 and devs1[0]["percent"] == 76 and devs1[0]["status"] == "discharging"
    assert alerts1 == []

    # Poll 2: Mouse goes to sleep -> dongle returns 0 / sleeping -> must keep 76% + status "sleeping"
    asleep = [pb.PeripheralDevice(
        id="hator-stellar-wireless", name="HATOR Stellar Wireless", percent=0,
        status="sleeping", category="mouse", transport="dongle", source="hidraw",
        profile_id="hator-stellar-wireless",
    )]
    devs2, alerts2 = monitor.process(asleep)
    assert len(devs2) == 1
    assert devs2[0]["percent"] == 76
    assert devs2[0]["status"] == "sleeping"
    assert alerts2 == []


def test_low_battery_hysteresis_and_reconnect_reset():
    monitor = pb.PeripheralMonitor(low_threshold=15, reset_threshold=20)

    def make_mouse(pct: int, status: str = "discharging"):
        return [pb.PeripheralDevice(
            id="mouse1", name="HATOR Stellar Wireless", percent=pct,
            status=status, category="mouse", transport="dongle", source="hidraw",
        )]

    # Above threshold -> no alert
    _, alerts = monitor.process(make_mouse(16))
    assert alerts == []

    # Drops below 15% -> fires ONCE
    _, alerts = monitor.process(make_mouse(14))
    assert len(alerts) == 1 and alerts[0]["percent"] == 14

    # Still low or fluctuates to 18% (not > 20%) -> NO duplicate spam
    assert monitor.process(make_mouse(12))[1] == []
    assert monitor.process(make_mouse(18))[1] == []
    assert monitor.process(make_mouse(13))[1] == []

    # Charges above 20% -> resets hysteresis
    assert monitor.process(make_mouse(25, status="charging"))[1] == []
    # Next discharge below 15% -> alerts again
    _, alerts = monitor.process(make_mouse(11))
    assert len(alerts) == 1 and alerts[0]["percent"] == 11

    # Unplugging and reconnecting also resets hysteresis
    assert monitor.process([])[1] == []
    _, alerts = monitor.process(make_mouse(10))
    assert len(alerts) == 1 and alerts[0]["percent"] == 10


def test_tray_tooltip_includes_peripherals_and_hides_when_empty():
    from dockit.gui import tray

    modes = {"balanced": "Баланс"}
    base_state = {"currentMode": "balanced", "cpu": {"temp": "48"}, "gpu": {"asleep": True}}

    # No peripherals -> clean single line, no empty header
    tip_empty = tray.format_tooltip(dict(base_state, periphBatteries=[]), modes, lang="ru")
    assert "\n" not in tip_empty
    assert "DOCKIT · Баланс · CPU 48 °C · GPU спит" == tip_empty

    # With peripherals -> compact lines underneath with transport & icons
    periphs = vm.periph_batteries_view([
        {"id": "m1", "name": "HATOR Stellar Wireless", "percent": 76, "status": "sleeping",
         "category": "mouse", "transport": "dongle", "source": "hidraw"},
        {"id": "h1", "name": "EPOS H3PRO Hybrid", "percent": 62, "status": "charging",
         "category": "headset", "transport": "usb", "source": "headsetcontrol"},
    ], lang="ru")
    tip_full = tray.format_tooltip(dict(base_state, periphBatteries=periphs), modes, lang="ru")
    lines = tip_full.splitlines()
    assert len(lines) == 3
    assert "HATOR Stellar Wireless: 76% 💤 (2.4G)" == lines[1]
    assert "EPOS H3PRO Hybrid: 62% ⚡ (USB)" == lines[2]

    # Full rich tooltip: dynamic mode + laptop battery + active scenario + peripheral devices
    all_modes = {m["id"]: m["name"] for m in vm.modes_for_lang("ru", has_dynamic=True)}
    rich_state = {
        "currentMode": "dynamic",
        "cpu": {"temp": "52"},
        "gpu": {"asleep": True},
        "battery": {"percent": 94, "source": "От сети", "left": ""},
        "scenario": "games",
        "scenarios": [{"id": "games", "name": "Игры"}, {"id": "auto", "name": "Авто"}],
        "periphBatteries": periphs,
    }
    rich_lines = tray.format_tooltip(rich_state, all_modes, lang="ru").splitlines()
    assert rich_lines == [
        f"DOCKIT · {all_modes['dynamic']} · CPU 52 °C · GPU спит",
        "Батарея: 94% (От сети) · Игры",
        "HATOR Stellar Wireless: 76% 💤 (2.4G)",
        "EPOS H3PRO Hybrid: 62% ⚡ (USB)",
    ]


def test_probe_hid_with_and_without_hidapi(tmp_path: Path):
    # Without hidapi: falls back to /sys/class/hidraw uevent listing
    hr = tmp_path / "hidraw0"
    (hr / "device").mkdir(parents=True)
    (hr / "device" / "uevent").write_text("HID_ID=0003:0000379A:00003608\nHID_NAME=Compx STELLAR WIRELESS\n")
    out_sysfs = pb.probe_hid(hid_module=None, sysfs_hidraw=str(tmp_path))
    assert "379a:3608" in out_sysfs and "STELLAR WIRELESS" in out_sysfs

    # With mock hidapi: prints usage_page + Feature Report hex + PermissionError hint
    class MockDev:
        def open_path(self, path):
            if path == b"/dev/hidraw1":
                raise PermissionError("denied")
            self._p = path

        def get_feature_report(self, rid, length):
            return [rid, 0x4B, 0x01] if rid == 0x08 else []

        def close(self):
            pass

    class MockHid:
        def enumerate(self):
            return [
                {"vendor_id": 0x379A, "product_id": 0x3608, "usage_page": 0xFF02, "usage": 0x0001,
                 "interface_number": 1, "product_string": "STELLAR WIRELESS", "path": b"/dev/hidraw0"},
                {"vendor_id": 0x1395, "product_id": 0x0101, "usage_page": 0xFF00, "usage": 0x0001,
                 "interface_number": 3, "product_string": "EPOS H3PRO", "path": b"/dev/hidraw1"},
            ]

        def device(self):
            return MockDev()

    out_hid = pb.probe_hid(hid_module=MockHid())
    assert "379a:3608" in out_hid and "usage_page=0xff02" in out_hid
    assert "Feature 0x08 (3B): 08 4b 01" in out_hid
    assert "60-dockit-peripherals.rules" in out_hid


def test_epos_h3pro_hybrid_profile_usb_and_dongle():
    repo_profiles_dir = Path(__file__).resolve().parents[1] / "data/peripherals"
    profiles = pb.load_profiles([repo_profiles_dir])
    epos = next(p for p in profiles if p.id == "epos-h3pro-hybrid")
    assert epos.vid == 0x1395
    assert 0x0101 in epos.usb_pids and 0x0303 in epos.dongle_pids
    assert epos.request_length == 107

    # Exact captured reply from EPOS H3PRO over USB cable at 100%
    rep_usb_100 = [1, 0xEB, 0xFE, 1, 0, 4, 0, 0, 0, 6, 0, 0xF8, 0, 0x12, 0, 0x03, 0, 100, 0] + [0] * 88
    assert pb.parse_hid_report(epos, rep_usb_100, transport="usb") == (100, "full")

    # USB cable charging at 60%
    rep_usb_60 = list(rep_usb_100)
    rep_usb_60[17] = 60
    assert pb.parse_hid_report(epos, rep_usb_60, transport="usb") == (60, "charging")

    # 2.4 GHz dongle discharging at 80%
    rep_dongle_80 = list(rep_usb_100)
    rep_dongle_80[7] = 4
    rep_dongle_80[17] = 80
    assert pb.parse_hid_report(epos, rep_dongle_80, transport="dongle") == (80, "discharging")

    # Unrelated notification packet (type 0x0110) must be ignored
    rep_notif = list(rep_usb_100)
    rep_notif[5] = 0x10
    assert pb.parse_hid_report(epos, rep_notif, transport="usb") is None


def test_protocol_grouped_schema_and_bundle_in_sync():
    import json

    periph_dir = Path(__file__).resolve().parents[1] / "data/peripherals"
    bundle_path = periph_dir / "bundle.json"
    assert bundle_path.is_file()
    committed = json.loads(bundle_path.read_text(encoding="utf-8"))
    rebuilt = pb.build_bundle(periph_dir)
    assert committed == rebuilt, "data/peripherals/bundle.json is out of sync with protocol files"

    # Multi-device protocol group inherits shared protocol & allows per-device override
    multi = pb.parse_profiles_data({
        "protocol_id": "compx-test",
        "category": "mouse",
        "usage_page": "0xff02",
        "protocol": {"mode": "write_read", "report_id": 8, "battery_byte": 6},
        "devices": [
            {"id": "mouse-a", "name": "Mouse A", "vid": "0x379a", "pids": {"dongle": ["0x3608"]}},
            {"id": "mouse-b", "name": "Mouse B", "vid": "0x379a", "pids": {"dongle": ["0x3610"]}, "protocol": {"battery_byte": 5}},
        ],
    })
    assert len(multi) == 2
    assert multi[0].id == "mouse-a" and multi[0].battery_byte == 6 and multi[0].category == "mouse"
    assert multi[1].id == "mouse-b" and multi[1].battery_byte == 5



