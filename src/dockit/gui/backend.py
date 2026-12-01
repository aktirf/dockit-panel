"""Qt side: runs scans in a worker thread and passes actions to the service.

The window never blocks: every slow thing (scan, polkit password dialog)
runs in a thread and reports back through signals.
"""

from __future__ import annotations

import datetime
import json
import os
import shutil
import subprocess
import threading
import time
from collections import deque

from PySide6.QtCore import Property, QObject, QRunnable, QThreadPool, QTimer, Signal, Slot

from ..core import audio, gpu_amd, hardware, i18n, kbd_backlight, periph_battery, processes, profiles, session_state, sysfs, updater
from ..core import idle
from ..core import bluetooth, gpu_power, tuning
from ..core.cpu import CpuMonitor
from ..core.scanner import display_name, format_report, scan
from ..daemon import client
from ..daemon.actions import PROFILE
from ..modules.battery import ac_online
from . import viewmodel


class _PeriphPollTask(QRunnable):
    """Lightweight QThreadPool task that polls peripheral batteries without blocking Qt UI."""

    def __init__(self, fn) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self._fn = fn

    def run(self) -> None:
        self._fn()


class Backend(QObject):
    stateChanged = Signal()
    toastChanged = Signal()
    settingsChanged = Signal()
    langChanged = Signal()
    trayChanged = Signal()
    welcomeChanged = Signal()
    profileCreated = Signal(str)
    logChanged = Signal()
    periphBatteriesChanged = Signal()
    lowBatteryAlert = Signal(str, str)
    updaterChanged = Signal()
    _snapshot = Signal(object)   # worker thread -> main thread
    _finished = Signal(str)
    _logLoaded = Signal()
    _periphSnapshot = Signal(object, object, object)
    _updaterDone = Signal(object, str, bool)

    PERIPH_POLL_VISIBLE_MS = 10_000
    PERIPH_POLL_TRAY_MS = 30_000
    PERIPH_INTERVAL_CHOICES = (5, 10, 30, 60)

    def __init__(self) -> None:
        super().__init__()
        self._state = viewmodel.empty()
        self._toast = ""
        self._cpu = CpuMonitor()
        self._cpu_name = self._cpu.name()
        self._cpu_hist: deque = deque(maxlen=100)
        self._gpu_hist: deque = deque(maxlen=100)
        self._ssd_hist: deque = deque(maxlen=100)
        self._max_temp: dict[str, float] = {}
        self._journal: deque = deque(maxlen=30)
        self._warn_at = 0.0
        self._tray_available = False
        self._top = processes.TopCpu()
        self._bat_hist = self._load_bat_hist()
        self._bat_at = 0.0
        self._scenario = profiles.load_scenario()
        self._idle = idle.IdleWatcher()
        self._auto_last: str | None = None
        self._busy = False
        self._closing = False
        self._refresh_queued = False
        self._last_mode: str | None = None
        self._window_visible = True
        self._toggle_busy: set[str] = set()
        self._periph_at = -999.0
        self._periph_cache: tuple[list, object] = ([], None)
        self._pending_bright: tuple[float, int] | None = None
        self._pending_vol: tuple[float, int] | None = None
        self._pending_kbd: tuple[float, dict] | None = None
        self._pending_limit: tuple[float, int] | None = None
        self._pending_mode: tuple[float, str] | None = None
        self._kbd_saved = self._load_kbd_saved()
        self._hist_at = 0.0
        self._periph_monitor = periph_battery.PeripheralMonitor()
        self._bt_cache: list[dict] = []
        self._pbat_cache: list[dict] = []
        self._periph_bat_busy = False
        self._periph_poll_queued = False
        self._latest_release = None
        self._updater_busy = False
        self._updater_state: dict = {}
        self._snapshot.connect(self._apply)
        self._finished.connect(self._done)
        self._logLoaded.connect(self.logChanged)
        self._periphSnapshot.connect(self._apply_periph_batteries)
        self._updaterDone.connect(self._apply_updater)
        self._timer = QTimer(self)
        self._settings = self._load_settings()
        self._updater_state = self._initial_updater_state()
        self._welcome_open = not self._settings.get("onboarded", False)
        self._welcome_step = 0
        self._last_scan = None
        self._timer.setInterval(self._settings["interval"] * 1000)
        self._timer.timeout.connect(self.refresh)
        self._timer.start()
        self._mode_timer = QTimer(self)
        self._mode_timer.setInterval(1000)
        self._mode_timer.timeout.connect(self._watch_mode)
        self._mode_timer.start()
        # Adaptive peripheral battery timer (configurable when visible, >=30s in tray)
        self._periph_bat_timer = QTimer(self)
        self._periph_bat_timer.setInterval(self._periph_timer_ms())
        self._periph_bat_timer.timeout.connect(self._poll_peripheral_batteries)
        self._periph_bat_timer.start()
        self._poll_peripheral_batteries()
        QTimer.singleShot(5000, self._check_updates_silent)
        self.refresh()
        if session_state.has_saved():
            self._restore_session_on_start()

    def _safe_emit(self, sig, *args) -> None:
        if self._closing:
            return
        try:
            sig.emit(*args)
        except RuntimeError:
            pass

    def _mode_name(self, mode: str, lang: str | None = None) -> str:
        code = self._lang() if lang is None else lang
        for m in viewmodel.modes_for_lang(code, has_dynamic=True):
            if m["id"] == mode:
                return m["name"]
        return mode

    @staticmethod
    def _effective_mode(raw_mode: str | None, epp: str | None) -> str | None:
        if tuning.is_dynamic_epp(epp):
            return "dynamic"
        return raw_mode

    def _watch_mode(self) -> None:
        """Lightweight 1s sysfs check so external mode changes (serpantinum/KDE/Fn) appear promptly even at 10s interval."""
        if self._closing or not self._window_visible or self._busy or self._last_mode is None:
            return
        cur = self._effective_mode(sysfs.read_text(PROFILE), tuning.read_epp())
        if cur is not None and cur != self._last_mode:
            self._tuning_at = 0
            self.refresh()

    def _restore_session_on_start(self) -> None:
        """Quietly re-apply saved refresh rate, power mode, and keyboard RGB on login/startup."""
        include_pr = self._scenario != "auto"

        def target():
            def quiet_ask(payload: dict):
                res, _ = client.ask(dict(payload, interactive=False))
                return res

            try:
                applied = session_state.restore(quiet_ask, include_power_and_refresh=include_pr)
            except Exception:
                return
            if applied:
                self._tuning_at = 0
                self._display_at = 0
                self._safe_emit(self._finished, "")

        threading.Thread(target=target, daemon=True).start()

    # ---- what the window reads ----
    @Property("QVariantMap", notify=stateChanged)
    def state(self):
        return self._state

    @Property(str, notify=toastChanged)
    def toast(self):
        return self._toast

    def _say(self, text: str) -> None:
        self._toast = text
        self.toastChanged.emit()

    @Slot(str)
    def say(self, text: str) -> None:
        self._say(text)

    @Slot()
    def clearToast(self) -> None:
        if self._toast:
            self._toast = ""
            self.toastChanged.emit()

    # ---- settings (saved in ~/.config/dockit/settings.json) ----
    ACCENTS = {
        "blue": "#5AB0FF",
        "mint": "#4CC38A",
        "purple": "#A78BFA",
        "amber": "#F5B942",
        "coral": "#FF7A7A",
    }
    DEFAULTS = {
        "interval": 3, "periph_interval": 10, "warn_temp": 90, "notify": True, "tray": False,
        "accent": "blue", "compact_nav": False, "lang": "auto", "onboarded": False,
        "has_dynamic_cpu": False,
    }

    @staticmethod
    def _settings_path() -> str:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
        return os.path.join(base, "dockit", "settings.json")

    @staticmethod
    def _autostart_path() -> str:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
        return os.path.join(base, "autostart", "dockit.desktop")

    @staticmethod
    def _kbd_path() -> str:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
        return os.path.join(base, "dockit", "kbd_backlight.json")

    def _load_kbd_saved(self) -> dict:
        data = {"on": True, "brightness": 100, "color": "#5AB0FF", "autonomous": False}
        try:
            with open(self._kbd_path(), encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded.get("on"), bool):
                data["on"] = loaded["on"]
            if isinstance(loaded.get("autonomous"), bool):
                data["autonomous"] = loaded["autonomous"]
            b = loaded.get("brightness")
            if isinstance(b, int) and not isinstance(b, bool) and 0 <= b <= 100:
                data["brightness"] = b
            c = loaded.get("color")
            if isinstance(c, str):
                data["color"] = kbd_backlight.normalize_hex_color(c)
        except (OSError, ValueError, AttributeError):
            pass
        return data

    def _save_kbd_saved(self) -> None:
        try:
            os.makedirs(os.path.dirname(self._kbd_path()), exist_ok=True)
            with open(self._kbd_path(), "w", encoding="utf-8") as f:
                json.dump(self._kbd_saved, f)
        except OSError:
            pass

    def _load_settings(self) -> dict:
        data = dict(self.DEFAULTS)
        try:
            with open(self._settings_path(), encoding="utf-8") as f:
                loaded = json.load(f)
            if loaded.get("interval") in (1, 3, 5, 10):
                data["interval"] = loaded["interval"]
            if loaded.get("periph_interval") in self.PERIPH_INTERVAL_CHOICES:
                data["periph_interval"] = loaded["periph_interval"]
            if loaded.get("warn_temp") in (0, 80, 85, 90, 95):
                data["warn_temp"] = loaded["warn_temp"]
            if loaded.get("accent") in self.ACCENTS:
                data["accent"] = loaded["accent"]
            if loaded.get("lang") in ("auto", *i18n.SUPPORTED):
                data["lang"] = loaded["lang"]
            for key in ("notify", "tray", "compact_nav", "onboarded", "has_dynamic_cpu"):
                if isinstance(loaded.get(key), bool):
                    data[key] = loaded[key]
        except (OSError, ValueError, AttributeError):
            pass
        return data

    def _save_settings(self) -> None:
        try:
            os.makedirs(os.path.dirname(self._settings_path()), exist_ok=True)
            with open(self._settings_path(), "w", encoding="utf-8") as f:
                json.dump(self._settings, f)
        except OSError:
            self._say(i18n.tr("toast_settings_save_err", self._lang()))
        self._state = dict(self._state, settings=self._settings_view())
        self.settingsChanged.emit()
        self.stateChanged.emit()

    def _settings_view(self) -> dict:
        view = dict(self._settings)
        view["autostart"] = os.path.exists(self._autostart_path())
        view["trayAvailable"] = self._tray_available
        view["notifyAvailable"] = shutil.which("notify-send") is not None
        return view

    @Property(int, notify=settingsChanged)
    def interval(self) -> int:
        return self._settings["interval"]

    @Property(int, notify=settingsChanged)
    def periphInterval(self) -> int:
        return int(self._settings.get("periph_interval", 10))

    @Property(bool, notify=trayChanged)
    def trayActive(self) -> bool:
        return self._tray_available and self._settings["tray"]

    @Property(bool, notify=welcomeChanged)
    def welcomeOpen(self) -> bool:
        return self._welcome_open

    @Property(int, notify=welcomeChanged)
    def welcomeStep(self) -> int:
        return self._welcome_step

    @Slot()
    def completeOnboarding(self) -> None:
        self._settings["onboarded"] = True
        self._welcome_open = False
        self._save_settings()
        self.welcomeChanged.emit()

    @Slot()
    def openWelcome(self) -> None:
        self._welcome_step = 1
        self._welcome_open = True
        self.welcomeChanged.emit()
        self.refresh()

    def _lang(self) -> str:
        return i18n.resolve_lang(self._settings.get("lang"))

    @Property(str, notify=langChanged)
    def lang(self) -> str:
        return self._lang()

    @Property("QVariantMap", notify=langChanged)
    def t(self) -> dict:
        return i18n.catalog(self._lang())

    @Slot(str)
    def setLang(self, value: str) -> None:
        if value not in ("auto", *i18n.SUPPORTED):
            return
        self._settings["lang"] = value
        self._save_settings()
        self.langChanged.emit()
        self.periphBatteriesChanged.emit()
        self._refresh_updater_labels()
        self._sync_profiles_now()
        self.refresh()

    @Property(str, notify=settingsChanged)
    def accentColor(self) -> str:
        return self.ACCENTS.get(self._settings.get("accent", "blue"), "#5AB0FF")

    @Property(str, constant=True)
    def version(self) -> str:
        from .. import __version__
        return __version__

    def set_tray_available(self, value: bool) -> None:
        self._tray_available = value
        self.trayChanged.emit()

    def _periph_timer_ms(self) -> int:
        base = int(self._settings.get("periph_interval", 10))
        secs = base if self._window_visible else max(30, base)
        return secs * 1000

    def _sync_timer_interval(self) -> None:
        base = self._settings["interval"]
        # When hidden in tray, slow down polling so DOCKIT saves battery while still running auto rules.
        secs = base if self._window_visible else max(10, base)
        self._timer.setInterval(secs * 1000)
        self._periph_bat_timer.setInterval(self._periph_timer_ms())

    def setWindowVisible(self, visible: bool) -> None:
        visible = bool(visible)
        if visible == self._window_visible:
            return
        self._window_visible = visible
        self._sync_timer_interval()
        if visible:
            self.refresh()
            self._poll_peripheral_batteries()

    @Slot(int)
    def setInterval(self, seconds: int) -> None:
        if seconds not in (1, 3, 5, 10):
            return
        self._settings["interval"] = seconds
        self._sync_timer_interval()
        self._save_settings()
        self.refresh()

    @Slot(int)
    def setPeriphInterval(self, seconds: int) -> None:
        if seconds not in self.PERIPH_INTERVAL_CHOICES:
            return
        self._settings["periph_interval"] = seconds
        self._sync_timer_interval()
        self._save_settings()
        self._poll_peripheral_batteries()

    @Slot(int)
    def setWarnTemp(self, value: int) -> None:
        if value in (0, 80, 85, 90, 95):
            self._settings["warn_temp"] = value
            self._save_settings()
            self.refresh()

    @Slot(bool)
    def setNotify(self, value: bool) -> None:
        self._settings["notify"] = bool(value)
        self._save_settings()
        self.refresh()

    @Slot(str)
    def setAccent(self, accent: str) -> None:
        if accent not in self.ACCENTS:
            return
        self._settings["accent"] = accent
        self._save_settings()
        self.refresh()

    @Slot(bool)
    def setCompactNav(self, value: bool) -> None:
        self._settings["compact_nav"] = bool(value)
        self._save_settings()
        self.refresh()

    def _write_autostart(self) -> None:
        path = self._autostart_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        cmd = "dockit gui --minimized" if self._settings.get("tray") else "dockit gui"
        with open(path, "w", encoding="utf-8") as f:
            f.write(
                f"[Desktop Entry]\nType=Application\nName=DOCKIT\nExec={cmd}\n"
                "Icon=dockit\nX-GNOME-Autostart-enabled=true\n"
            )

    @Slot(bool)
    def setTray(self, value: bool) -> None:
        self._settings["tray"] = bool(value)
        self._save_settings()
        if os.path.exists(self._autostart_path()):
            try:
                self._write_autostart()
            except OSError:
                pass
        self.trayChanged.emit()
        self.refresh()

    @Slot(bool)
    def setAutostart(self, value: bool) -> None:
        path = self._autostart_path()
        lang = self._lang()
        try:
            if value:
                self._write_autostart()
                self._say(i18n.tr("toast_autostart_on", lang))
            elif os.path.exists(path):
                os.remove(path)
                self._say(i18n.tr("toast_autostart_off", lang))
        except OSError:
            self._say(i18n.tr("toast_autostart_err", lang))
        self.settingsChanged.emit()
        self.refresh()

    @Property("QVariantList", notify=periphBatteriesChanged)
    def peripheralBatteries(self) -> list:
        return viewmodel.periph_batteries_view(self._pbat_cache, self._lang())

    @Slot()
    def refreshPeripherals(self) -> None:
        """Manually trigger an immediate async peripheral battery poll."""
        if self._closing:
            return
        if self._periph_bat_busy:
            self._periph_poll_queued = True
            return
        self._poll_peripheral_batteries()

    def _poll_peripheral_batteries(self) -> None:
        """Poll all 3 peripheral battery tiers asynchronously in QThreadPool (10s visible / 30s tray)."""
        if self._closing or self._periph_bat_busy:
            return
        self._periph_bat_busy = True

        def work() -> None:
            bt_enriched: list[dict] = []
            raw_bats: list[dict] = []
            alerts: list[dict] = []
            try:
                raw_bt = bluetooth.connected_devices()
                bt_list = [
                    {
                        "name": d["name"],
                        "battery": -1 if d["battery"] is None else d["battery"],
                        "icon": d.get("icon", ""),
                        "mac": d.get("mac", ""),
                    }
                    for d in raw_bt
                ]
                raw_bats, alerts = self._periph_monitor.poll(bluetooth_devices=bt_list)
                bt_enriched = [
                    {"name": d["name"], "battery": d["battery"]}
                    for d in periph_battery.enrich_bluetooth(bt_list, raw_bats)
                ]
            except Exception:
                pass
            self._safe_emit(self._periphSnapshot, bt_enriched, raw_bats, alerts)

        QThreadPool.globalInstance().start(_PeriphPollTask(work))

    @Slot(object, object, object)
    def _apply_periph_batteries(self, bt_enriched, raw_bats, alerts) -> None:
        self._periph_bat_busy = False
        if self._closing:
            return
        self._bt_cache = list(bt_enriched or [])
        self._pbat_cache = list(raw_bats or [])
        lang = self._lang()
        view_list = viewmodel.periph_batteries_view(self._pbat_cache, lang)
        self._state = dict(
            self._state,
            bluetooth=list(self._bt_cache),
            periphBatteries=view_list,
        )
        self.periphBatteriesChanged.emit()
        self.stateChanged.emit()

        for dev in alerts or []:
            name = str(dev.get("name") or "")
            pct = dev.get("percent", 0)
            title = i18n.tr("notify_periph_low_title", lang)
            body = i18n.tr("notify_periph_low_body", lang, name=name, pct=pct)
            self._log(body)
            if self._settings.get("notify", True):
                if shutil.which("notify-send") is not None:
                    self._notify(title, body)
                else:
                    self._safe_emit(self.lowBatteryAlert, title, body)
        if self._periph_poll_queued:
            self._periph_poll_queued = False
            self._poll_peripheral_batteries()

    def _bluetooth_and_periph_batteries(self, lang: str) -> tuple[list, list]:
        return list(self._bt_cache), viewmodel.periph_batteries_view(self._pbat_cache, lang)

    # ---- in-app updates, components, and passwordless peripheral profile sync ----
    def _initial_updater_state(self) -> dict:
        lang = self._lang()
        comps = updater.list_components(lang)
        missing = [c for c in comps if c["canInstall"]]
        return {
            "checking": False,
            "installing": False,
            "syncingProfiles": False,
            "available": False,
            "current": self.version,
            "latest": "",
            "tag": "",
            "url": f"https://github.com/{updater.REPO}/releases",
            "notes": "",
            "canAutoInstall": False,
            "checked": False,
            "error": "",
            "components": comps,
            "missingCount": len(missing),
            "profilesCount": len(periph_battery.load_profiles()),
            "restartNeeded": False,
        }

    def _refresh_updater_labels(self) -> None:
        comps = updater.list_components(self._lang())
        missing = [c for c in comps if c["canInstall"]]
        self._updater_state = dict(
            self._updater_state,
            components=comps,
            missingCount=len(missing),
            profilesCount=len(periph_battery.load_profiles()),
        )
        self.updaterChanged.emit()

    @Property("QVariantMap", notify=updaterChanged)
    def updaterState(self) -> dict:
        return self._updater_state

    @Slot(object, str, bool)
    def _apply_updater(self, patch, toast_msg: str, repoll_periph: bool) -> None:
        self._updater_busy = False
        if self._closing:
            return
        if isinstance(patch, dict):
            self._updater_state = dict(self._updater_state, **patch)
            self.updaterChanged.emit()
        if toast_msg:
            self._say(toast_msg)
        if repoll_periph:
            self._poll_peripheral_batteries()
            self.refresh()

    def _check_updates_silent(self) -> None:
        if not self._closing and not self._updater_busy:
            self._run_update_check(silent=True)

    @Slot()
    def checkUpdates(self) -> None:
        if self._updater_busy:
            return
        self._run_update_check(silent=False)

    def _run_update_check(self, *, silent: bool) -> None:
        self._updater_busy = True
        self._updater_state = dict(self._updater_state, checking=True, error="")
        self.updaterChanged.emit()
        lang = self._lang()
        cur_ver = self.version

        def work() -> None:
            info, data = updater.check_latest_release(cur_ver)
            if info is not None:
                self._latest_release = info
            comps = updater.list_components(lang)
            missing = [c for c in comps if c["canInstall"]]
            patch = dict(
                data,
                checking=False,
                checked=not bool(data.get("error")),
                components=comps,
                missingCount=len(missing),
                profilesCount=len(periph_battery.load_profiles()),
            )
            toast = ""
            if not silent:
                if data.get("error"):
                    toast = i18n.tr("updater_check_err", lang)
                elif data.get("available"):
                    toast = i18n.tr("updater_found_toast", lang, ver=data.get("latest", ""))
                else:
                    toast = i18n.tr("updater_up_to_date_toast", lang, ver=cur_ver)
            self._safe_emit(self._updaterDone, patch, toast, False)

        QThreadPool.globalInstance().start(_PeriphPollTask(work))

    @Slot()
    def installAppUpdate(self) -> None:
        if self._updater_busy or self._latest_release is None:
            return
        self._updater_busy = True
        self._updater_state = dict(self._updater_state, installing=True)
        self.updaterChanged.emit()
        lang = self._lang()
        rel = self._latest_release
        self._say(i18n.tr("updater_downloading_toast", lang, ver=rel.version))

        def work() -> None:
            ok, msg = updater.install_release(rel, lang=lang)
            patch = {"installing": False}
            if ok:
                patch["available"] = False
                patch["restartNeeded"] = True
            self._safe_emit(self._updaterDone, patch, msg, False)

        QThreadPool.globalInstance().start(_PeriphPollTask(work))

    @Slot(str)
    def installComponent(self, comp_id: str) -> None:
        if self._updater_busy:
            return
        lang = self._lang()
        comps = updater.list_components(lang)
        if comp_id == "all":
            ids = [c["id"] for c in comps if c["canInstall"]]
        else:
            ids = [comp_id]
        if not ids:
            self._say(i18n.tr("updater_nothing_to_install", lang))
            return

        self._updater_busy = True
        self._updater_state = dict(self._updater_state, installing=True)
        self.updaterChanged.emit()
        self._say(i18n.tr("toast_install_started", lang))

        def work() -> None:
            ok, msg = updater.install_components(ids, lang=lang)
            new_comps = updater.list_components(lang)
            missing = [c for c in new_comps if c["canInstall"]]
            patch = {
                "installing": False,
                "components": new_comps,
                "missingCount": len(missing),
            }
            self._safe_emit(self._updaterDone, patch, msg, ok)

        QThreadPool.globalInstance().start(_PeriphPollTask(work))

    @Slot()
    def syncPeripheralProfiles(self) -> None:
        if self._updater_busy:
            return
        self._updater_busy = True
        self._updater_state = dict(self._updater_state, syncingProfiles=True)
        self.updaterChanged.emit()
        lang = self._lang()

        def work() -> None:
            res = updater.sync_peripheral_profiles()
            patch = {
                "syncingProfiles": False,
                "profilesCount": int(res.get("total", 0)),
            }
            if not res.get("ok"):
                toast = i18n.tr("updater_profiles_err", lang)
            elif res.get("updated", 0) > 0:
                toast = i18n.tr("updater_profiles_updated", lang, n=res["updated"])
            else:
                toast = i18n.tr("updater_profiles_latest", lang, total=res.get("total", 0))
            self._safe_emit(self._updaterDone, patch, toast, bool(res.get("ok")))

        QThreadPool.globalInstance().start(_PeriphPollTask(work))

    @Slot()
    def openReleasePage(self) -> None:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        url = str(self._updater_state.get("url") or f"https://github.com/{updater.REPO}/releases")
        if updater.is_allowed_url(url):
            QDesktopServices.openUrl(QUrl(url))

    @Property(str, notify=logChanged)
    def logText(self) -> str:
        return getattr(self, "_log_text", "")

    @Slot()
    def loadLog(self) -> None:
        lang = self._lang()

        def target():
            try:
                proc = subprocess.run(["journalctl", "-u", "dockit", "-n", "40", "--no-pager"],
                                      capture_output=True, text=True, timeout=8)
                text = proc.stdout.strip() or proc.stderr.strip() or i18n.tr("log_empty", lang)
            except (OSError, subprocess.TimeoutExpired):
                text = i18n.tr("log_read_err", lang)
            self._log_text = text
            self._safe_emit(self._logLoaded)

        threading.Thread(target=target, daemon=True).start()

    @Slot()
    def copyLog(self) -> None:
        from PySide6.QtGui import QGuiApplication
        lang = self._lang()
        text = getattr(self, "_log_text", "")
        if not text:
            self._say(i18n.tr("toast_log_load_first", lang))
            return
        QGuiApplication.clipboard().setText(text)
        self._say(i18n.tr("toast_log_copied", lang))

    @Slot(str)
    def installFix(self, feature_id: str) -> None:
        lang = self._lang()
        packages = viewmodel.FIX_PACKAGES.get(feature_id)
        if not packages or shutil.which("pkexec") is None or shutil.which("pacman") is None:
            self._say(i18n.tr("toast_install_unavail", lang))
            return

        pkgs_str = ", ".join(packages)

        def work() -> str:
            proc = subprocess.run(["pkexec", "pacman", "-S", "--needed", "--noconfirm", *packages],
                                  capture_output=True, text=True, timeout=900)
            if proc.returncode == 0:
                return i18n.tr("toast_install_done", lang, pkgs=pkgs_str)
            return i18n.tr("toast_install_err", lang)

        self._say(i18n.tr("toast_install_started", lang, pkgs=pkgs_str))
        self._run(work)

    @Slot(str, str)
    def setAudio(self, kind: str, description: str) -> None:
        if kind not in ("output", "input"):
            return
        lang = self._lang()

        def work() -> str:
            try:
                device = audio.set_default(kind, description, lang=lang)
            except audio.AudioError as exc:
                return str(exc)
            key = "toast_audio_out" if kind == "output" else "toast_audio_in"
            return i18n.tr(key, lang, name=device.description)

        self._run(work)

    @Slot(int)
    def setVolume(self, percent: int) -> None:
        percent = max(0, min(150, int(percent)))
        self._pending_vol = (time.monotonic() + 2.0, percent)
        audio_state = dict(self._state.get("audio") or {})
        audio_state["outputVolume"] = percent
        self._state = dict(self._state, audio=audio_state)
        self.stateChanged.emit()
        lang = self._lang()

        def work() -> str:
            try:
                audio.set_volume("output", percent, lang=lang)
            except audio.AudioError as exc:
                self._pending_vol = None
                return str(exc)
            return i18n.tr("toast_volume", lang, pct=percent)

        self._run(work)

    @Slot()
    def toggleMuteOutput(self) -> None:
        cur_muted = bool((self._state.get("audio") or {}).get("outputMuted", False))
        audio_state = dict(self._state.get("audio") or {})
        audio_state["outputMuted"] = not cur_muted
        self._state = dict(self._state, audio=audio_state)
        self.stateChanged.emit()
        lang = self._lang()

        def work() -> str:
            try:
                audio.set_mute("output", not cur_muted, lang=lang)
            except audio.AudioError as exc:
                return str(exc)
            return i18n.tr("toast_muted" if not cur_muted else "toast_unmuted", lang)

        self._run(work)

    def _tuning(self) -> dict:
        now = time.monotonic()
        if now - getattr(self, "_tuning_at", 0) > 10 or not hasattr(self, "_tuning_cache"):
            self._tuning_at = now
            driver = tuning.cpu_driver()
            all_epp = tuning.epp_choices()
            if "dynamic" in all_epp:
                self._ever_saw_dynamic = True
                if not self._settings.get("has_dynamic_cpu"):
                    self._settings["has_dynamic_cpu"] = True
                    try:
                        os.makedirs(os.path.dirname(self._settings_path()), exist_ok=True)
                        with open(self._settings_path(), "w", encoding="utf-8") as f:
                            json.dump(self._settings, f)
                    except OSError:
                        pass
            remembered_dyn = bool(self._settings.get("has_dynamic_cpu")) and driver == "amd-pstate-epp"
            has_dynamic = ("dynamic" in all_epp) or bool(getattr(self, "_ever_saw_dynamic", False)) or remembered_dyn
            data = {
                "boost": tuning.read_boost(),
                "epp": tuning.read_epp(),
                "eppChoices": [c for c in all_epp if c != "dynamic"],
                "hasDynamic": has_dynamic,
                "driver": driver,
            }
            if now - getattr(self, "_gpu_lim_at", -999) > 60 and not gpu_power.gpu_asleep():
                # nvidia-smi would wake a sleeping card: keep the old value meanwhile
                self._gpu_lim_at = now
                self._gpu_lim = tuning.gpu_power_limits()
            data["gpuLimit"] = getattr(self, "_gpu_lim", None)
            self._tuning_cache = data
        return dict(self._tuning_cache)

    @staticmethod
    def _bat_path() -> str:
        base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
        return os.path.join(base, "dockit", "battery.json")

    def _load_bat_hist(self) -> list:
        try:
            with open(self._bat_path(), encoding="utf-8") as f:
                data = json.load(f)
            cutoff = time.time() - 24 * 3600
            return [[t, p] for t, p in data if isinstance(t, (int, float)) and isinstance(p, int) and t >= cutoff]
        except (OSError, ValueError, TypeError):
            return []

    def _battery_history(self, percent) -> list:
        """Charge level every 5 minutes for the last 24 hours (kept in ~/.local/state/dockit)."""
        now = time.time()
        if percent is not None and now - self._bat_at >= 300:
            self._bat_at = now
            self._bat_hist = [e for e in self._bat_hist if e[0] >= now - 24 * 3600] + [[now, int(percent)]]
            try:
                os.makedirs(os.path.dirname(self._bat_path()), exist_ok=True)
                with open(self._bat_path(), "w", encoding="utf-8") as f:
                    json.dump(self._bat_hist, f)
            except OSError:
                pass
        return [p for _, p in self._bat_hist]

    @Slot(bool)
    def setBoost(self, value: bool) -> None:
        val = bool(value)
        t = dict(self._state.get("tuning") or {})
        t["boost"] = val
        self._state = dict(self._state, tuning=t)
        self.stateChanged.emit()
        lang = self._lang()

        def work() -> str:
            result, error = client.ask({"action": "set_boost", "value": val}, lang=lang)
            self._tuning_at = 0
            return i18n.tr("toast_boost_on" if val else "toast_boost_off", lang) if result is not None else error

        self._run(work)

    @Slot(str)
    def setEpp(self, value: str) -> None:
        t = dict(self._state.get("tuning") or {})
        t["epp"] = value
        self._state = dict(self._state, tuning=t)
        self.stateChanged.emit()
        lang = self._lang()

        def work() -> str:
            result, error = client.ask({"action": "set_epp", "value": value}, lang=lang)
            self._tuning_at = 0
            epp_key = f"epp_{value}"
            label = i18n.tr(epp_key, lang)
            if label == epp_key:
                label = value
            return i18n.tr("toast_epp", lang, val=label) if result is not None else error

        self._run(work)

    @Slot(int)
    def setGpuLimit(self, watts: int) -> None:
        lang = self._lang()

        def work() -> str:
            result, error = client.ask({"action": "set_gpu_power_limit", "value": watts}, lang=lang)
            self._tuning_at = 0
            self._gpu_lim_at = -999
            return i18n.tr("toast_gpu_limit", lang, watts=watts) if result is not None else error

        self._run(work)

    @Slot(int)
    def setBatteryLimit(self, percent: int) -> None:
        percent = max(50, min(100, int(percent)))
        self._pending_limit = (time.monotonic() + 2.0, percent)
        lim = dict(self._state.get("limit") or {})
        lim["value"] = percent
        lim["statusText"] = f"{percent} %"
        if lim.get("kind") == "conservation":
            lim["conservation"] = percent < 100
        self._state = dict(self._state, limit=lim)
        self.stateChanged.emit()
        lang = self._lang()

        def work() -> str:
            result, error = client.ask({"action": "set_battery_limit", "value": percent}, lang=lang)
            if result is None:
                self._pending_limit = None
                return error
            if result.get("kind") == "conservation":
                key = "toast_battery_limit_cons_on" if result.get("conservation") else "toast_battery_limit_cons_off"
                return i18n.tr(key, lang)
            return i18n.tr("toast_battery_limit", lang, pct=result.get("value", percent))

        self._run(work)

    def _display(self) -> dict:
        from ..core import display
        now = time.monotonic()
        if now - getattr(self, "_display_at", 0) > 10 or not hasattr(self, "_display_cache"):
            self._display_at = now
            info = display.refresh_info()
            self._display_cache = {"brightness": display.brightness_percent(),
                                   "refresh": info["current"], "rates": info["rates"]}
        return dict(self._display_cache)

    # ---- notifications, journal, cooling ----
    def _log(self, text: str) -> None:
        self._journal.append({"time": datetime.datetime.now().strftime("%H:%M"), "text": text})

    def _notify(self, title: str, body: str) -> None:
        if not self._settings["notify"] or shutil.which("notify-send") is None:
            return
        try:
            subprocess.Popen(["notify-send", "-a", "DOCKIT", "-i", "dockit", title, body],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass

    def _cooling(self, cpu: dict, cpu_temp, gpu_temp, ssd_temp, gpu_throttled: bool) -> dict:
        warn = self._settings["warn_temp"]
        max_mhz = self._cpu.max_frequency_mhz()
        freq = cpu.get("freq_mhz")
        load = cpu.get("load_pct") or 0
        cpu_throttled = bool(cpu_temp is not None and (
            cpu_temp >= 95 or (cpu_temp >= 85 and load >= 80 and max_mhz and freq and freq < 0.7 * max_mhz)))
        hottest = max([t for t in (cpu_temp, gpu_temp) if t is not None], default=None)
        hot = bool(warn and hottest is not None and hottest >= warn)
        now = time.monotonic()
        if hot and now - self._warn_at > 300:
            self._warn_at = now
            lang = self._lang()
            self._log(i18n.tr("journal_overheat", lang, t=f"{hottest:.0f}"))
            self._notify(
                i18n.tr("notify_overheat_title", lang),
                i18n.tr("notify_overheat_body", lang, t=f"{hottest:.0f}"),
            )

        def part(key, now_value, hist, throttled=False):
            return {"has": now_value is not None,
                    "now": f"{now_value:.0f}" if now_value is not None else "—",
                    "max": f"{self._max_temp[key]:.0f}" if key in self._max_temp else "—",
                    "values": list(hist), "throttled": throttled}

        return {"cpu": part("cpu", cpu_temp, self._cpu_hist, cpu_throttled),
                "gpu": part("gpu", gpu_temp, self._gpu_hist, gpu_throttled),
                "ssd": part("ssd", ssd_temp, self._ssd_hist),
                "warn": warn, "hot": hot}

    def _build_report_text(self, markdown: bool = True) -> str:
        lang = self._lang()
        if self._last_scan is not None:
            return format_report(self._last_scan, lang=lang, markdown=markdown)
        fix_lbl = i18n.tr("report_fix", lang)
        st = self._state
        lines = [f"DOCKIT {self.version}", ", ".join(f"{k}: {v}" for k, v in st.get("system", {}).items()), ""]
        for f in st.get("features", []):
            lines.append(f"[{f['statusText']}] {f['name']}: {f['detail']}")
            if f.get("hint"):
                lines.append(f"    {fix_lbl}: {f['hint']}")
        return "\n".join(lines)

    @Slot()
    def copyReport(self) -> None:
        from PySide6.QtGui import QGuiApplication
        lang = self._lang()
        QGuiApplication.clipboard().setText(self._build_report_text(markdown=True))
        self._say(i18n.tr("report_copied", lang))

    @Slot(str)
    def openIssue(self, kind: str = "device") -> None:
        from urllib.parse import urlencode
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices, QGuiApplication

        lang = self._lang()
        QGuiApplication.clipboard().setText(self._build_report_text(markdown=True))
        sys_info = self._state.get("system") or {}
        model = display_name(sys_info) if sys_info else ""
        if kind == "bug":
            params = {"template": "bug_report.md", "title": "[Bug] "}
        else:
            title = f"[Device] {model}".strip() if model else "[Device] "
            params = {"template": "device_report.md", "title": title}
        url = "https://github.com/aktirf/dockit-panel/issues/new?" + urlencode(params)
        QDesktopServices.openUrl(QUrl(url))
        self._say(i18n.tr("toast_report_github_opened", lang))

    @Slot()
    def shutdown(self) -> None:
        self._closing = True
        self._timer.stop()
        self._mode_timer.stop()
        self._periph_bat_timer.stop()
        self._idle.stop()

    @Slot(str, result=str)
    def describeProgram(self, name: str) -> str:
        return processes.describe(name, lang=self._lang())

    @Slot(str, result=str)
    def describeToggle(self, what: str) -> str:
        key = {
            "camera": "tip_toggle_camera",
            "mic": "tip_toggle_mic",
            "wifi": "tip_toggle_wifi",
            "bluetooth": "tip_toggle_bluetooth",
        }.get(what, "")
        return i18n.tr(key, self._lang()) if key else ""

    # ---- scanning ----
    @Slot()
    def refresh(self) -> None:
        if self._busy:
            self._refresh_queued = True
            return
        self._busy = True
        threading.Thread(target=self._collect, daemon=True).start()

    def _collect(self) -> None:
        try:
            now = time.monotonic()
            need_periph = (now - self._periph_at >= 20) or not self._periph_cache[0]
            result = scan(peripherals=need_periph)
            if need_periph:
                self._periph_at = now
                self._periph_cache = (result.peripherals, result.laptop)
            else:
                result.peripherals, result.laptop = self._periph_cache
            self._last_scan = result
            raw_mode = sysfs.read_text(PROFILE)
            cur_epp = tuning.read_epp()
            mode = self._effective_mode(raw_mode, cur_epp)
            if mode != self._last_mode:
                self._last_mode = mode
                self._tuning_at = 0
            cpu = self._cpu.sample()
            sensors = next((i for i in result.items if i.id == "sensors"), None)
            temp = viewmodel.cpu_temperature(sensors.state if sensors else None)
            min_gap = max(0.8, self._settings["interval"] - 0.3)
            fresh = now - self._hist_at >= min_gap
            if fresh:
                self._hist_at = now
            if temp is not None and fresh:
                self._cpu_hist.append(temp)
            gpu_item = next((i for i in result.items if i.id == "gpu_nvidia"), None)
            amd_gpu = None
            if gpu_item is None or not gpu_item.state:
                amd_gpu = gpu_amd.summary()
            gpu_temp = (
                gpu_item.state.get("temp_c") if (gpu_item and gpu_item.state)
                else (amd_gpu.get("temp_c") if amd_gpu else None)
            )
            if fresh and gpu_temp is not None:
                self._gpu_hist.append(gpu_temp)
            ssd_temp = viewmodel.chip_temps(sensors.state if sensors else None).get("SSD (NVMe)")
            if fresh and ssd_temp is not None:
                self._ssd_hist.append(ssd_temp)
            for key, value in (("cpu", temp), ("gpu", gpu_temp), ("ssd", ssd_temp)):
                if value is not None:
                    self._max_temp[key] = max(self._max_temp.get(key, value), value)
            cooling = self._cooling(cpu, temp, gpu_temp, ssd_temp,
                                    bool(gpu_item and gpu_item.state and gpu_item.state.get("throttled")))
            audio_item = next((i for i in result.items if i.id == "audio"), None)
            audio_devices = audio_item.state if audio_item and isinstance(audio_item.state, list) else []
            muted = next((d["muted"] for d in audio_devices if d.get("kind") == "input" and d.get("default")), None)
            lang = self._lang()
            available, rules = profiles.load()
            scenarios = [{"id": p.id, "name": viewmodel.profile_display_name(p, lang)} for p in available.values()]
            scenarios.append({"id": "auto", "name": i18n.tr("scenario_auto", lang)})
            note = ""
            if self._scenario == "auto":
                self._idle.set_minutes([r.idle for r in rules if r.idle])
                running = profiles.running_processes()
                matched = profiles.match_rule(rules, running, ac_online(), self._idle.reached(), temp)
                reason = ""
                if matched is not None:
                    wanted = matched.profile
                    reason = profiles.explain(matched, running, lang=lang)
                else:
                    fallback = profiles.load_fallback()
                    wanted = fallback if fallback in available else None
                    reason = i18n.tr("reason_no_rule", lang)
                if wanted and wanted != self._auto_last:
                    first = self._auto_last is None
                    self._auto_last = wanted
                    pname = viewmodel.profile_display_name(available[wanted], lang)
                    note = self._apply_profile(available[wanted], interactive=False, lang=lang)
                    self._log(i18n.tr("journal_auto", lang, name=pname, reason=reason))
                    if not first:
                        self._notify("DOCKIT", i18n.tr("notify_auto_body", lang, name=pname, reason=reason))
            else:
                self._idle.stop()
            tuning_data = self._tuning()
            disp_data = self._display()
            mode = self._effective_mode(raw_mode, tuning_data.get("epp"))
            self._last_mode = mode
            state = viewmodel.build(
                result, mode, cpu, self._cpu_name, self._cpu_hist, self._gpu_hist,
                muted, scenarios, self._scenario, lang=lang, kbd_saved=dict(self._kbd_saved),
                has_dynamic=bool(tuning_data.get("hasDynamic")), amd_gpu=amd_gpu,
            )
            bt_list, pbat_list = self._bluetooth_and_periph_batteries(lang)
            state["bluetooth"] = bt_list
            state["periphBatteries"] = pbat_list
            state["display"] = disp_data
            if fresh:
                self._top_cache = self._top.sample()
            state["top"] = getattr(self, "_top_cache", [])
            state["tuning"] = tuning_data
            state["batteryHistory"] = self._battery_history(state["battery"].get("percent"))
            state["cooling"] = cooling
            state["journal"] = list(reversed(self._journal))[:6]
            state["settings"] = self._settings_view()
            state["profiles"] = viewmodel.profile_cards(available, rules, lang=lang)
            state["apps"] = processes.user_programs()
            idle_ok = idle.available()
            state["idleAvailable"] = idle_ok
            state["welcome"] = hardware.build_welcome(
                result, self._cpu_name, tuning_data, disp_data, idle_ok, lang=lang, amd_gpu=amd_gpu,
            )
            fb = profiles.load_fallback()
            state["fallback"] = fb if fb in available else ""
            def_out = next((d for d in audio_devices if d.get("kind") == "output" and d.get("default")), None)
            def_in = next((d for d in audio_devices if d.get("kind") == "input" and d.get("default")), None)
            state["audio"] = {
                "outputs": [d["description"] for d in audio_devices if d.get("kind") == "output"],
                "inputs": [d["description"] for d in audio_devices if d.get("kind") == "input"],
                "outputDefault": def_out["description"] if def_out else "",
                "inputDefault": def_in["description"] if def_in else "",
                "outputVolume": def_out["volume"] if (def_out and def_out.get("volume") is not None) else -1,
                "outputMuted": bool(def_out.get("muted")) if def_out else False,
            }
            self._safe_emit(self._snapshot, state)
            if note:
                self._safe_emit(self._finished, note)
        except Exception:  # the window must stay alive whatever happens
            self._safe_emit(self._snapshot, None)

    @Slot(object)
    def _apply(self, state) -> None:
        self._busy = False
        if state is not None:
            now = time.monotonic()
            # Ignore stale brightness/volume from an in-flight scan started before a slider release.
            if self._pending_bright is not None:
                until, target = self._pending_bright
                disp = state.get("display") or {}
                cur = disp.get("brightness")
                if now >= until or (cur is not None and abs(int(cur) - target) <= 1):
                    self._pending_bright = None
                elif cur is not None:
                    state["display"] = dict(disp, brightness=target)
            if self._pending_vol is not None:
                until, target = self._pending_vol
                aud = state.get("audio") or {}
                cur = aud.get("outputVolume")
                if now >= until or (cur is not None and cur >= 0 and abs(int(cur) - target) <= 1):
                    self._pending_vol = None
                elif cur is not None and cur >= 0:
                    state["audio"] = dict(aud, outputVolume=target)
            if self._pending_kbd is not None:
                until, target = self._pending_kbd
                kbd = state.get("kbdBacklight") or {}
                if now >= until:
                    self._pending_kbd = None
                elif kbd.get("available"):
                    state["kbdBacklight"] = dict(kbd, **target)
            if self._pending_limit is not None:
                until, target = self._pending_limit
                lim = state.get("limit") or {}
                cur = lim.get("value")
                if now >= until or (cur is not None and int(cur) == target):
                    self._pending_limit = None
                elif lim.get("available"):
                    updated = dict(lim, value=target, statusText=f"{target} %")
                    if updated.get("kind") == "conservation":
                        updated["conservation"] = target < 100
                    state["limit"] = updated
            if self._pending_mode is not None:
                until, target = self._pending_mode
                cur = state.get("currentMode")
                if now >= until or cur == target:
                    self._pending_mode = None
                else:
                    state["currentMode"] = target
            # Keep the freshest async peripheral battery & Bluetooth snapshot rather than
            # overwriting it with an older cache captured when `_collect()` started.
            state["bluetooth"] = list(self._bt_cache)
            state["periphBatteries"] = viewmodel.periph_batteries_view(self._pbat_cache, self._lang())
            self._state = state
            self.stateChanged.emit()
        if self._refresh_queued:
            self._refresh_queued = False
            self.refresh()

    @Slot(str)
    def _done(self, message: str) -> None:
        if message:
            self._say(message)
        self.refresh()

    # ---- actions (all in threads) ----
    def _run(self, work) -> None:
        lang = self._lang()

        def target():
            try:
                message = work()
            except Exception:
                message = i18n.tr("toast_action_failed", lang)
            self._safe_emit(self._finished, message)

        threading.Thread(target=target, daemon=True).start()

    def _apply_profile(self, profile: profiles.Profile, interactive: bool = True, lang: str | None = None) -> str:
        """interactive=False (automatic switching) never pops up a password dialog."""
        code = self._lang() if lang is None else lang
        pname = viewmodel.profile_display_name(profile, code)
        errors: list[str] = []

        def ask(payload: dict):
            if not interactive:
                payload = dict(payload, interactive=False)
            result, error = client.ask(payload, lang=code)
            if result is None:
                errors.append(error)
            return result

        profiles.apply(profile, ask, errors=errors, lang=code)
        if profile.power:
            time.sleep(0.08)
        self._tuning_at = 0
        self._display_at = 0
        if interactive:
            updates: dict = {}
            if profile.power:
                updates["power"] = profile.power
            if profile.refresh:
                updates["refresh"] = int(profile.refresh)
            if updates:
                session_state.save(updates)
        if errors:
            return i18n.tr("toast_profile_err", code, name=pname, err=errors[0])
        return i18n.tr("toast_profile_on", code, name=pname)

    @Slot(str)
    def setMode(self, mode: str) -> None:
        if mode not in (*profiles.POWER_VALUES, "dynamic"):
            return
        self._pending_mode = (time.monotonic() + 2.0, mode)
        self._state = dict(self._state, currentMode=mode)
        self.stateChanged.emit()
        lang = self._lang()
        label = self._mode_name(mode, lang)

        def work() -> str:
            result, error = client.ask({"action": "set_power_profile", "value": mode}, lang=lang)
            if result is not None:
                session_state.save({"power": mode})
                time.sleep(0.08)  # let kernel amd_pstate update EPP choices before refresh
                self._tuning_at = 0
                self._log(i18n.tr("journal_mode", lang, mode=label))
            else:
                self._pending_mode = None
            return i18n.tr("toast_mode_set", lang, mode=label) if result is not None else error

        self._run(work)

    @Slot(str)
    def setScenario(self, scenario: str) -> None:
        self._scenario = scenario
        profiles.save_scenario(scenario)
        self._auto_last = None
        self._state = dict(self._state, scenario=scenario)
        self.stateChanged.emit()
        lang = self._lang()
        if scenario == "auto":
            self._say(i18n.tr("toast_auto_on", lang))
            self.refresh()
            return
        available, _ = profiles.load()
        profile = available.get(scenario)
        if profile is None:
            return
        pname = viewmodel.profile_display_name(profile, lang)
        self._log(i18n.tr("journal_manual", lang, name=pname))
        self._run(lambda: self._apply_profile(profile, lang=lang))

    def _sync_profiles_now(self) -> None:
        """Immediately reflect profile/rule/language edits in the UI without waiting for the next scan."""
        lang = self._lang()
        available, rules = profiles.load()
        scenarios = [{"id": p.id, "name": viewmodel.profile_display_name(p, lang)} for p in available.values()]
        scenarios.append({"id": "auto", "name": i18n.tr("scenario_auto", lang)})
        fb = profiles.load_fallback()
        has_dyn = bool((self._state.get("tuning") or {}).get("hasDynamic"))
        self._state = dict(
            self._state,
            modes=viewmodel.modes_for_lang(lang, has_dynamic=has_dyn),
            profiles=viewmodel.profile_cards(available, rules, lang=lang),
            scenarios=scenarios,
            fallback=fb if fb in available else "",
        )
        self.stateChanged.emit()

    @Slot(str, str, str, str, str, int, int)
    def saveProfile(self, pid: str, power: str, camera: str, output: str, mic: str,
                    brightness: int, refresh: int) -> None:
        available, _ = profiles.load()
        if pid not in available:
            return
        lang = self._lang()
        try:
            profiles.save_profile(pid, power, camera, output, mic, brightness=brightness, refresh=refresh)
        except (ValueError, OSError):
            self._say(i18n.tr("toast_profile_save_err", lang))
            return
        self._sync_profiles_now()
        pname = viewmodel.profile_display_name(available[pid], lang)
        if self._scenario == pid:
            self._say(i18n.tr("toast_profile_saved_dirty", lang, name=pname))
        else:
            self._say(i18n.tr("toast_profile_saved", lang, name=pname))
        self.refresh()

    @Slot(str)
    def createProfile(self, name: str) -> None:
        lang = self._lang()
        try:
            pid = profiles.create_profile(name)
        except (ValueError, OSError):
            self._say(i18n.tr("toast_profile_create_err", lang))
            return
        self._sync_profiles_now()
        self._say(i18n.tr("toast_profile_created", lang, name=name.strip()))
        self.profileCreated.emit(pid)
        self.refresh()

    @Slot(str)
    def deleteProfile(self, pid: str) -> None:
        lang = self._lang()
        try:
            profiles.delete_profile(pid)
        except (ValueError, OSError):
            self._say(i18n.tr("toast_profile_delete_err", lang))
            return
        if self._scenario == pid:
            self.setScenario("auto")
        self._sync_profiles_now()
        self._say(i18n.tr("toast_profile_deleted", lang))
        self.refresh()

    @Slot(int)
    def setBrightness(self, percent: int) -> None:
        percent = max(1, min(100, int(percent)))
        self._pending_bright = (time.monotonic() + 2.0, percent)
        disp = dict(self._state.get("display") or {})
        disp["brightness"] = percent
        self._display_cache = dict(getattr(self, "_display_cache", disp), brightness=percent)
        self._state = dict(self._state, display=disp)
        self.stateChanged.emit()
        lang = self._lang()

        def work() -> str:
            from ..core import display
            if display.set_brightness_user(percent) is None:  # logind, no password
                self._display_at = 0
                return i18n.tr("toast_brightness", lang, pct=percent)
            result, error = client.ask({"action": "set_brightness", "value": percent}, lang=lang)
            self._display_at = 0
            if result is None:
                self._pending_bright = None
                return error
            return i18n.tr("toast_brightness", lang, pct=percent)

        self._run(work)

    @Slot(int)
    def setRefresh(self, hz: int) -> None:
        hz = int(hz)
        disp = dict(self._state.get("display") or {})
        disp["refresh"] = hz
        self._display_cache = dict(getattr(self, "_display_cache", disp), refresh=hz)
        self._state = dict(self._state, display=disp)
        self.stateChanged.emit()
        lang = self._lang()

        def work() -> str:
            from ..core import display
            err = display.set_refresh(hz, lang=lang)
            self._display_at = 0
            if err is None:
                session_state.save({"refresh": hz})
            return err or i18n.tr("toast_refresh", lang, hz=hz)

        self._run(work)

    @Slot(bool, int, str, bool)
    def setKbdBacklight(self, on: bool, brightness: int, color: str, autonomous: bool) -> None:
        brightness = max(0, min(100, int(brightness)))
        try:
            norm_color = kbd_backlight.normalize_hex_color(color)
        except ValueError:
            norm_color = self._kbd_saved.get("color", "#5AB0FF")
        payload = {
            "on": bool(on),
            "brightness": brightness,
            "color": norm_color,
            "autonomous": bool(autonomous),
        }
        self._pending_kbd = (time.monotonic() + 2.0, dict(payload))
        kbd = dict(self._state.get("kbdBacklight") or {})
        kbd.update(payload)
        self._state = dict(self._state, kbdBacklight=kbd)
        self.stateChanged.emit()

        lang = self._lang()

        def work() -> str:
            result, error = client.ask({"action": "set_kbd_backlight", "value": payload}, lang=lang)
            if result is None:
                self._pending_kbd = None
                return error
            self._kbd_saved = dict(payload)
            self._save_kbd_saved()
            session_state.save({"kbd_backlight": payload})
            if result.get("autonomous"):
                return i18n.tr("kbd_toast_auto", lang)
            if not result.get("on"):
                return i18n.tr("kbd_toast_off", lang)
            if result.get("rgb"):
                return i18n.tr("kbd_toast_rgb", lang, color=result.get("color", norm_color), pct=result.get("brightness", brightness))
            return i18n.tr("kbd_toast_led", lang, pct=result.get("brightness", brightness))

        self._run(work)

    @Slot(str, str, str, int, int, str)
    def saveRule(self, pid: str, programs: str, when: str, idle_minutes: int, temp: int, hours: str) -> None:
        available, _ = profiles.load()
        if pid not in available:
            return
        lang = self._lang()
        hours = hours.strip()
        if not profiles.valid_hours(hours):
            self._say(i18n.tr("toast_bad_hours", lang))
            return
        names = [n for n in programs.split(",") if n.strip()]
        try:
            profiles.save_rule(pid, names, when, idle_minutes, temp=temp, hours=hours)
        except (ValueError, OSError):
            self._say(i18n.tr("toast_rule_save_err", lang))
            return
        self._auto_last = None
        self._sync_profiles_now()
        self._say(i18n.tr("toast_rule_saved", lang))
        self.refresh()

    @Slot(str)
    def saveFallback(self, value: str) -> None:
        lang = self._lang()
        try:
            profiles.save_fallback(value)
        except (ValueError, OSError):
            self._say(i18n.tr("toast_save_err", lang))
            return
        self._auto_last = None
        self._sync_profiles_now()
        self._say(i18n.tr("toast_saved", lang))
        self.refresh()

    @Slot(str)
    def toggle(self, what: str) -> None:
        if what in self._toggle_busy:
            return
        items = {t["id"]: t for t in self._state.get("toggles", [])}
        item = items.get(what)
        if item is None or not item.get("can"):
            return
        self._toggle_busy.add(what)
        lang = self._lang()
        if what == "camera":
            def work() -> str:
                result, error = client.ask({"action": "set_camera", "value": not item["on"]}, lang=lang)
                if result is None:
                    return error
                return i18n.tr("toast_cam_on" if not item["on"] else "toast_cam_off", lang)
        elif what == "mic":
            def work() -> str:
                try:
                    audio.set_mute("input", item["on"], lang=lang)  # on = sound is on, so the switch mutes it
                except audio.AudioError as exc:
                    return str(exc)
                return i18n.tr("toast_mic_off" if item["on"] else "toast_mic_on", lang)
        elif what in ("wifi", "bluetooth"):
            def work() -> str:
                turn_on = not item["on"]
                word = "on" if turn_on else "off"
                if what == "bluetooth" and turn_on and shutil.which("rfkill"):
                    # Best-effort unblock in case Bluetooth was soft-blocked via rfkill.
                    try:
                        subprocess.run(["rfkill", "unblock", "bluetooth"], capture_output=True, timeout=5)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                command = (["nmcli", "radio", "wifi", word] if what == "wifi"
                           else ["bluetoothctl", "power", word])
                try:
                    done = subprocess.run(command, capture_output=True, timeout=15)
                except (OSError, subprocess.TimeoutExpired):
                    return i18n.tr("toast_toggle_err", lang)
                name = "Wi-Fi" if what == "wifi" else "Bluetooth"
                if done.returncode != 0:
                    return i18n.tr("toast_toggle_named_err", lang, name=name)
                return i18n.tr("toast_toggle_on" if turn_on else "toast_toggle_off", lang, name=name)
        else:
            self._toggle_busy.discard(what)
            return

        def guarded() -> str:
            try:
                return work()
            finally:
                self._toggle_busy.discard(what)

        self._run(guarded)
