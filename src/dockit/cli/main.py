"""Command line: `dockit scan` and `dockit report`."""

from __future__ import annotations

import argparse
import json
import sys

from .. import __version__
from ..core.scanner import display_name, format_report, scan
from ..core.status import LABELS_RU, Status
from ..peripherals.scan import KIND_RU

ICONS = {
    Status.OK: "OK ",
    Status.NEEDS_SETUP: "SET",
    Status.NEEDS_ROOT: "ROOT",
    Status.UNAVAILABLE: "NO ",
}


def cmd_scan(args: argparse.Namespace) -> int:
    result = scan()
    if args.json:
        payload = {
            "system": result.system,
            "items": [
                {
                    "id": i.id,
                    "name": i.name,
                    "source": i.source,
                    "status": i.status.value,
                    "detail": i.detail,
                    "state": i.state,
                    "hint": i.hint,
                }
                for i in result.items
            ],
            "laptop_in_database": bool(result.laptop),
            "peripherals": [
                {
                    "usb_id": p.usb_id,
                    "name": p.name,
                    "kind": p.kind,
                    "known": p.known,
                    "status": p.status,
                    "features": p.features,
                }
                for p in result.peripherals
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print(f"{display_name(result.system)}  |  {result.system['distro']}  |  {result.system['kernel']}")
    print()
    for item in result.items:
        print(f"[{ICONS[item.status]}] {item.name}: {LABELS_RU[item.status]}")
        print(f"       {item.detail}")
        if item.hint:
            print(f"       Как исправить: {item.hint}")

    if result.peripherals:
        print()
        print("Устройства USB:")
        for p in result.peripherals:
            kind = KIND_RU.get(p.kind, KIND_RU["unknown"])
            mark = "" if p.known else "  (нет в базе устройств)"
            print(f"  {p.usb_id}  {kind:<11} {p.name}{mark}")
    print()
    print("Ваш ноутбук в базе: " + ("да (" + result.laptop.status + ")" if result.laptop else "нет"))
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    print(format_report(scan(), lang=getattr(args, "lang", None), markdown=bool(getattr(args, "markdown", False))))
    return 0


def _ask_service(payload: dict) -> dict | None:
    """Send a request to the service. Print a clear message and return None on failure."""
    from ..daemon.client import DaemonUnavailable, request

    try:
        response = request(payload)
    except DaemonUnavailable:
        print("Служба DOCKIT не запущена. Установите её: sudo scripts/install-dev.sh")
        return None
    if not response.get("ok"):
        print("Отказано: " + str(response.get("error", "неизвестная ошибка")))
        return None
    return response.get("result", {})


def cmd_daemon(args: argparse.Namespace) -> int:
    import os

    from ..daemon import server
    from ..daemon.protocol import SOCKET_PATH

    if os.geteuid() != 0:
        print("Служба должна работать от root (её запускает systemd). "
              "Для обычной установки используйте scripts/install-dev.sh.")
        return 1
    server.run(args.socket or SOCKET_PATH)
    return 0


def cmd_profile(args: argparse.Namespace) -> int:
    from ..daemon.actions import CHOICES, PROFILE
    from ..core import sysfs

    if args.value is None:
        current = sysfs.read_text(PROFILE)
        if current is None:
            print("Режимы мощности не поддерживаются на этой модели.")
            return 1
        print(f"Сейчас: {current}")
        print("Доступно: " + (sysfs.read_text(CHOICES) or "?"))
        return 0
    result = _ask_service({"action": "set_power_profile", "value": args.value})
    if result is None:
        return 1
    print(f"Режим мощности: {result.get('profile')}")
    return 0


def cmd_camera(args: argparse.Namespace) -> int:
    from ..daemon.actions import camera_state

    if args.state == "status":
        cams = camera_state()["cameras"]
        if not cams:
            print("Камера не найдена среди известных устройств.")
            return 1
        for c in cams:
            print(f"{c['usb_id']}  {'включена' if c['enabled'] else 'выключена'}")
        return 0
    result = _ask_service({"action": "set_camera", "value": args.state == "on"})
    if result is None:
        return 1
    for c in result.get("cameras", []):
        print(f"{c['usb_id']}  {'включена' if c['enabled'] else 'выключена'}")
    return 0


def cmd_mode(args: argparse.Namespace) -> int:
    from ..core import profiles as pf

    available, rules = pf.load()
    if args.name is None:
        from ..core import sysfs
        from ..daemon.actions import PROFILE

        print("Профили:")
        for p in available.values():
            extra = []
            if p.power:
                extra.append(f"мощность {p.power}")
            if p.camera is not None:
                extra.append("камера " + ("вкл" if p.camera else "выкл"))
            if p.output:
                extra.append(f"звук «{p.output}»")
            if p.input:
                extra.append(f"микрофон «{p.input}»")
            print(f"  {p.id:<8} {p.name:<8} {', '.join(extra)}")
        print(f"Сейчас режим мощности: {sysfs.read_text(PROFILE) or '?'}")
        return 0
    if args.name == "next":
        picked = pf.next_profile_id(available, pf.load_scenario())
        if picked is None:
            print("Профили не найдены.")
            return 1
        profile = available[picked]
        pf.save_scenario(picked)
        print(f"Профиль: {profile.name}")
        for line in pf.apply(profile, _ask_service):
            print("  " + line)
        import shutil
        import subprocess
        if shutil.which("notify-send"):
            try:
                subprocess.Popen(
                    ["notify-send", "-a", "DOCKIT", "-i", "dockit",
                     f"DOCKIT: {profile.name}", "Профиль переключён"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except OSError:
                pass
        return 0
    profile = available.get(args.name)
    if profile is None:
        print("Нет такого профиля. Список: dockit mode")
        return 1
    pf.save_scenario(profile.id)
    for line in pf.apply(profile, _ask_service):
        print(line)
    return 0


def cmd_auto(args: argparse.Namespace) -> int:
    import time

    from ..core import profiles as pf
    from ..core.idle import IdleWatcher
    from ..gui.viewmodel import cpu_temperature
    from ..modules.battery import ac_online
    from ..modules.sensors import Sensors

    watcher = IdleWatcher()
    current = None
    try:
        while True:
            available, rules = pf.load()  # re-read so edits to the file take effect
            watcher.set_minutes([r.idle for r in rules if r.idle])
            temp = cpu_temperature(Sensors().get_state())
            wanted = pf.choose(rules, pf.running_processes(), ac_online(), watcher.reached(), temp)
            if wanted is None:
                fallback = pf.load_fallback()
                wanted = fallback if fallback in available else None
            if wanted and wanted != current:
                print(f"Профиль: {available[wanted].name}", flush=True)
                # runs in the background: never pop up a password dialog
                quiet = lambda payload: _ask_service(dict(payload, interactive=False))  # noqa: E731
                for line in pf.apply(available[wanted], quiet):
                    print("  " + line, flush=True)
                current = wanted
            if args.once:
                return 0
            time.sleep(max(2, args.interval))
    finally:
        watcher.stop()


def cmd_gpu(args: argparse.Namespace) -> int:
    """Read-only, never starts nvidia-smi (that would wake the card)."""
    from ..core import gpu_amd, gpu_power
    from ..gui.viewmodel import gpu_sleep_view

    info = gpu_power.summary()
    if info is None:
        amd = gpu_amd.summary()
        if amd is None:
            print("Дискретная видеокарта (NVIDIA или AMD) не найдена.")
            return 0
        temp = f"{amd['temp_c']} °C" if amd.get("temp_c") is not None else "—"
        util = f"{amd['util_pct']} %" if amd.get("util_pct") is not None else "—"
        pwr = f"{amd['power_w']} Вт" if amd.get("power_w") is not None else "—"
        clk = f"{amd['clock_mhz']} МГц" if amd.get("clock_mhz") is not None else "—"
        print(f"Видеокарта AMD: {amd['name']}")
        print(f"  Загрузка: {util}  |  Температура: {temp}  |  Частота: {clk}  |  Мощность: {pwr}")
        return 0
    view = gpu_sleep_view({"sleep": info})
    print(f"Видеокарта: {view['sleepText']} (runtime_status={info['runtime']}, control={info['control']})")
    print(view["sleepTip"])
    if info["users"]:
        print("Программы с открытой видеокартой:")
        for u in info["users"]:
            mark = "держит карту" if u["card"] else "только служебные файлы"
            print(f"  {u['pid']:>7}  {u['name']:<20} {mark}")
    return 0


def cmd_audio(args: argparse.Namespace) -> int:
    from ..core import audio

    try:
        if args.action == "status":
            for d in audio.list_devices():
                mark = "*" if d.default else " "
                kind = "вывод " if d.kind == "output" else "микрофон"
                vol = f"{d.volume}%" if d.volume is not None else "?"
                muted = "  (выключен)" if d.muted else ""
                print(f" {mark} {kind:<8} {d.description}  громкость {vol}{muted}")
            return 0
        if args.action in ("output", "input"):
            if not args.value:
                print(f"Укажите часть названия, например: dockit audio {args.action} epos")
                return 1
            device = audio.set_default(args.action, args.value)
            print(f"Выбрано: {device.description}")
            return 0
        if args.action == "mic":
            if args.value not in ("mute", "unmute"):
                print("Укажите: dockit audio mic mute  или  dockit audio mic unmute")
                return 1
            audio.set_mute("input", args.value == "mute")
            print("Микрофон выключен" if args.value == "mute" else "Микрофон включён")
            return 0
        if args.action == "volume":
            if not args.value or not args.value.isdigit():
                print("Укажите число от 0 до 150, например: dockit audio volume 50")
                return 1
            audio.set_volume("output", int(args.value))
            print(f"Громкость: {args.value}%")
            return 0
    except audio.AudioError as exc:
        print(str(exc))
        return 1
    return 1


def cmd_backlight(args: argparse.Namespace) -> int:
    from ..core import kbd_backlight

    devices = kbd_backlight.discover()
    if args.action == "status" and args.color is None and args.brightness is None:
        if not devices:
            print("Подсветка клавиатуры не найдена (нет HID LampArray и нет /sys/class/leds/*kbd_backlight*).")
            return 1
        for d in devices:
            kind = "HID LampArray (RGB)" if d["backend"] == "lamparray" else "LED"
            extra = f", яркость {d['brightness']}%" if d["brightness"] is not None else ""
            print(f"  {d['name']}  [{kind}{extra}]")
        return 0

    if args.action == "auto":
        payload = {"on": True, "brightness": 100, "color": "#5AB0FF", "autonomous": True}
    elif args.action == "off":
        payload = {"on": False, "brightness": 0, "color": "#000000", "autonomous": False}
    else:
        color = args.color or "#5AB0FF"
        brightness = 100 if args.brightness is None else args.brightness
        payload = {"on": brightness > 0, "brightness": brightness, "color": color, "autonomous": False}

    result = _ask_service({"action": "set_kbd_backlight", "value": payload})
    if result is None:
        return 1
    if result.get("autonomous"):
        print(f"Подсветка ({result.get('device', '')}): встроенный режим клавиатуры.")
    elif not result.get("on"):
        print(f"Подсветка ({result.get('device', '')}): выключена.")
    elif result.get("rgb"):
        print(f"Подсветка ({result.get('device', '')}): {result.get('color')} · {result.get('brightness')}%")
    else:
        print(f"Подсветка ({result.get('device', '')}): {result.get('brightness')}%")
    return 0


def cmd_battery_limit(args: argparse.Namespace) -> int:
    from ..core import battery_limit as bl

    info = bl.discover()
    if args.value in (None, "status"):
        if info is None:
            print("Ядро не показывает лимит заряда батареи для этой модели.")
            return 1
        if info["kind"] == "conservation":
            st = "включён (≈80 %)" if info.get("conservation") else "выключен (100 %)"
            print(f"Режим сбережения Lenovo: {st}")
        else:
            print(f"Лимит заряда: {info['value']} %")
        return 0
    if args.value == "on":
        target = 80
    elif args.value == "off":
        target = 100
    else:
        try:
            target = int(args.value)
        except ValueError:
            print("Укажите число от 50 до 100 (или on / off / status).")
            return 1
    result = _ask_service({"action": "set_battery_limit", "value": target})
    if result is None:
        return 1
    if result.get("kind") == "conservation":
        st = "включён (≈80 %)" if result.get("conservation") else "выключен (100 %)"
        print(f"Режим сбережения батареи: {st}")
    else:
        print(f"Лимит заряда: {result.get('value')} %")
    return 0


def cmd_restore(_: argparse.Namespace) -> int:
    from ..core import session_state

    quiet = lambda payload: _ask_service(dict(payload, interactive=False))  # noqa: E731
    applied = session_state.restore(quiet)
    if applied:
        print("Восстановлено: " + ", ".join(applied))
    else:
        print("Нечего восстанавливать.")
    return 0


def cmd_peripherals(args: argparse.Namespace) -> int:
    from ..core import bluetooth, periph_battery

    if getattr(args, "probe_hid", False):
        print(periph_battery.probe_hid())
        return 0

    raw_bt = bluetooth.connected_devices()
    bt_list = [{"name": d["name"], "battery": -1 if d["battery"] is None else d["battery"],
                "icon": d.get("icon", "")} for d in raw_bt]
    devices = periph_battery.collect(bluetooth_devices=bt_list)
    if not devices:
        print("Батареи периферии не найдены. Для диагностики 2.4 ГГц USB-донглов запустите: dockit --probe-hid")
        return 0
    for d in devices:
        pct = f"{d['percent']}%" if d.get("percent", -1) >= 0 else (d.get("level") or "?")
        tr = str(d.get("transport", "usb")).upper()
        if tr == "DONGLE":
            tr = "2.4G"
        elif tr == "BLUETOOTH":
            tr = "BT"
        print(f"  {d['name']:<32} {pct:>4}  [{tr:<4}]  {d.get('status', '')} ({d.get('source', '')})")
    return 0


def cmd_gui(args: argparse.Namespace) -> int:
    from ..gui.app import run

    return run(minimized=bool(getattr(args, "minimized", False)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="dockit",
        description="DOCKIT: shows which laptop features work on this machine.",
    )
    parser.add_argument("--version", action="version", version=f"dockit {__version__}")
    parser.add_argument(
        "--probe-hid",
        action="store_true",
        help="inspect /dev/hidraw* devices, usage pages, and Feature Reports for peripheral profiles",
    )
    sub = parser.add_subparsers(dest="command", required=False)

    p_scan = sub.add_parser("scan", help="check which features are available")
    p_scan.add_argument("--json", action="store_true", help="machine-readable output")
    p_scan.set_defaults(func=cmd_scan)

    p_report = sub.add_parser("report", help="print a detailed report for a GitHub issue")
    p_report.add_argument("--lang", default="auto", choices=["auto", "ru", "en", "uk"],
                          help="report language (default: system locale)")
    p_report.add_argument("--markdown", action="store_true",
                          help="format as GitHub Markdown with collapsible sections")
    p_report.set_defaults(func=cmd_report)

    p_daemon = sub.add_parser("daemon", help="run the root service (started by systemd)")
    p_daemon.add_argument("--socket", help="socket path, for tests")
    p_daemon.set_defaults(func=cmd_daemon)

    p_profile = sub.add_parser("profile", help="show or change the performance mode")
    p_profile.add_argument("value", nargs="?", help="low-power, balanced or performance")
    p_profile.set_defaults(func=cmd_profile)

    p_camera = sub.add_parser("camera", help="camera status, on or off")
    p_camera.add_argument("state", choices=["status", "on", "off"])
    p_camera.set_defaults(func=cmd_camera)

    p_mode = sub.add_parser("mode", help="list profiles, switch to one, or cycle with `next`")
    p_mode.add_argument("name", nargs="?", help="profile id (games, work, night) or `next`")
    p_mode.set_defaults(func=cmd_mode)

    p_auto = sub.add_parser("auto", help="switch profiles automatically by the rules")
    p_auto.add_argument("--once", action="store_true", help="check once and exit")
    p_auto.add_argument("--interval", type=int, default=5, help="seconds between checks")
    p_auto.set_defaults(func=cmd_auto)

    p_audio = sub.add_parser("audio", help="sound: status, output, input, mic, volume")
    p_audio.add_argument("action", nargs="?", default="status",
                         choices=["status", "output", "input", "mic", "volume"])
    p_audio.add_argument("value", nargs="?")
    p_audio.set_defaults(func=cmd_audio)

    p_gpu = sub.add_parser("gpu", help="is the NVIDIA card asleep and which programs keep it awake")
    p_gpu.set_defaults(func=cmd_gpu)

    p_bl = sub.add_parser("backlight", help="keyboard backlight: status, on, off, auto, or --color / --brightness")
    p_bl.add_argument("action", nargs="?", default="status", choices=["status", "on", "off", "auto", "set"])
    p_bl.add_argument("--color", help="RGB color in #RRGGBB format (e.g. #5AB0FF)")
    p_bl.add_argument("--brightness", type=int, help="brightness 0..100")
    p_bl.set_defaults(func=cmd_backlight)

    p_blim = sub.add_parser("battery-limit", help="show or set battery charge limit (50..100, on, off, status)")
    p_blim.add_argument("value", nargs="?", default="status", help="percentage (50..100), on, off, or status")
    p_blim.set_defaults(func=cmd_battery_limit)

    p_restore = sub.add_parser("restore", help="quietly restore saved refresh rate, power mode, and keyboard RGB")
    p_restore.set_defaults(func=cmd_restore)

    p_periph = sub.add_parser("peripherals", help="show peripheral batteries or probe hidraw devices")
    p_periph.add_argument("--probe-hid", action="store_true",
                          help="inspect /dev/hidraw* devices, usage pages, and Feature Reports")
    p_periph.set_defaults(func=cmd_peripherals)

    p_gui = sub.add_parser("gui", help="open the window")
    p_gui.add_argument("--minimized", action="store_true",
                       help="start hidden in the system tray if tray is enabled")
    p_gui.set_defaults(func=cmd_gui)

    args = parser.parse_args(argv)
    if getattr(args, "probe_hid", False) and not getattr(args, "command", None):
        return cmd_peripherals(args)
    if not getattr(args, "command", None):
        parser.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
