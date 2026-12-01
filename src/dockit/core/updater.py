"""In-app updates, optional component installer, and passwordless peripheral profile sync.

Pure Python (stdlib only, zero Qt imports) so every parser, checksum verifier,
and installer workflow is unit-testable without network or root privileges.

Security invariants:
  - HTTPS downloads are restricted to GitHub official hosts (`ALLOWED_HOSTS`).
  - App release packages MUST pass SHA-256 verification against `SHA256SUMS.txt`
    before invoking `pkexec`.
  - System package installation only accepts IDs from the static allowlist
    `COMPONENTS` (never arbitrary package strings).
  - Peripheral JSON profiles are validated with `periph_battery.parse_profile_dict`
    before being written to `~/.config/dockit/peripherals/`.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import i18n, periph_battery

REPO = "aktirf/dockit-panel"
# Use /releases instead of /releases/latest so beta prereleases (0.x.x) are discovered too.
RELEASE_API_URL = f"https://api.github.com/repos/{REPO}/releases?per_page=5"
PROFILES_API_URL = f"https://api.github.com/repos/{REPO}/contents/data/peripherals"
USER_AGENT = "DOCKIT-Updater/1.0 (+https://github.com/aktirf/dockit-panel)"

ALLOWED_HOSTS = frozenset({
    "api.github.com",
    "github.com",
    "raw.githubusercontent.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
})

MAX_PROFILE_BYTES = 64 * 1024
MAX_PACKAGE_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class ReleaseInfo:
    tag: str
    version: str
    html_url: str
    notes: str = ""
    arch_pkg_url: str = ""
    arch_pkg_name: str = ""
    wheel_url: str = ""
    wheel_name: str = ""
    checksums_url: str = ""
    published_at: str = ""


@dataclass(frozen=True)
class ComponentSpec:
    id: str
    name_key: str
    desc_key: str
    packages_arch: tuple[str, ...]
    packages_apt: tuple[str, ...] = ()
    packages_dnf: tuple[str, ...] = ()
    check: Callable[[], bool] = lambda: False


def _has_hidapi() -> bool:
    return importlib.util.find_spec("hid") is not None


COMPONENTS: tuple[ComponentSpec, ...] = (
    ComponentSpec(
        id="hidapi",
        name_key="comp_hidapi_name",
        desc_key="comp_hidapi_desc",
        packages_arch=("python-hidapi",),
        packages_apt=("python3-hid",),
        packages_dnf=("python3-hidapi",),
        check=_has_hidapi,
    ),
    ComponentSpec(
        id="headsetcontrol",
        name_key="comp_headsetcontrol_name",
        desc_key="comp_headsetcontrol_desc",
        packages_arch=("headsetcontrol",),
        packages_apt=(),
        packages_dnf=(),
        check=lambda: shutil.which("headsetcontrol") is not None,
    ),
    ComponentSpec(
        id="swayidle",
        name_key="comp_swayidle_name",
        desc_key="comp_swayidle_desc",
        packages_arch=("swayidle",),
        packages_apt=("swayidle",),
        packages_dnf=("swayidle",),
        check=lambda: shutil.which("swayidle") is not None,
    ),
    ComponentSpec(
        id="lm_sensors",
        name_key="comp_sensors_name",
        desc_key="comp_sensors_desc",
        packages_arch=("lm_sensors",),
        packages_apt=("lm-sensors",),
        packages_dnf=("lm_sensors",),
        check=lambda: shutil.which("sensors") is not None,
    ),
    ComponentSpec(
        id="libnotify",
        name_key="comp_notify_name",
        desc_key="comp_notify_desc",
        packages_arch=("libnotify",),
        packages_apt=("libnotify-bin",),
        packages_dnf=("libnotify",),
        check=lambda: shutil.which("notify-send") is not None,
    ),
    ComponentSpec(
        id="upower",
        name_key="comp_upower_name",
        desc_key="comp_upower_desc",
        packages_arch=("upower",),
        packages_apt=("upower",),
        packages_dnf=("upower",),
        check=lambda: shutil.which("upower") is not None,
    ),
)

_COMPONENT_MAP = {c.id: c for c in COMPONENTS}


# ---------- URL validation & HTTP helpers ----------

def is_allowed_url(url: str) -> bool:
    """Only allow HTTPS URLs hosted on official GitHub domains."""
    if not url:
        return False
    parsed = urllib.parse.urlparse(url)
    return parsed.scheme == "https" and (parsed.hostname or "").lower() in ALLOWED_HOSTS


def fetch_bytes(url: str, *, timeout: float = 15.0, max_bytes: int = MAX_PACKAGE_BYTES) -> bytes:
    """Download bytes from an allowlisted GitHub HTTPS URL."""
    if not is_allowed_url(url):
        raise ValueError(f"Disallowed download URL: {url}")
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        final_url = resp.geturl()
        if final_url and not is_allowed_url(final_url):
            raise ValueError(f"Disallowed redirect target: {final_url}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError("Downloaded file exceeds size limit")
            chunks.append(chunk)
        return b"".join(chunks)


def fetch_json(url: str, *, timeout: float = 10.0) -> Any:
    raw = fetch_bytes(url, timeout=timeout, max_bytes=2 * 1024 * 1024)
    return json.loads(raw.decode("utf-8"))


# ---------- Version & GitHub release parsing ----------

def parse_version(raw: str) -> tuple[int, ...]:
    """Parse version string like 'v0.15.0' or '0.14.3-beta1' into numeric tuple."""
    cleaned = raw.strip().lstrip("vV")
    nums = [int(n) for n in re.findall(r"\d+", cleaned.split("-", 1)[0])]
    return tuple(nums) if nums else (0,)


def is_newer(latest: str, current: str) -> bool:
    """Return True if `latest` is strictly greater than `current`."""
    a = list(parse_version(latest))
    b = list(parse_version(current))
    size = max(len(a), len(b))
    a.extend([0] * (size - len(a)))
    b.extend([0] * (size - len(b)))
    return tuple(a) > tuple(b)


def parse_release_json(data: Any) -> ReleaseInfo | None:
    """Parse GitHub `/releases` (list, picking first non-draft) or single release dict."""
    if isinstance(data, list):
        picked = next(
            (item for item in data if isinstance(item, dict) and not item.get("draft")),
            None,
        )
        data = picked
    if not isinstance(data, dict):
        return None
    tag = str(data.get("tag_name") or "").strip()
    if not tag:
        return None
    version = tag.lstrip("vV")
    html_url = str(data.get("html_url") or f"https://github.com/{REPO}/releases/tag/{tag}").strip()
    notes = str(data.get("body") or "").strip()
    published = str(data.get("published_at") or "").strip()

    arch_pkg_url = ""
    arch_pkg_name = ""
    wheel_url = ""
    wheel_name = ""
    checksums_url = ""

    for asset in data.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip()
        dl = str(asset.get("browser_download_url") or "").strip()
        if not name or not is_allowed_url(dl):
            continue
        lower = name.lower()
        if lower.endswith(".pkg.tar.zst") and not arch_pkg_url:
            arch_pkg_url = dl
            arch_pkg_name = name
        elif lower.endswith(".whl") and not wheel_url:
            wheel_url = dl
            wheel_name = name
        elif name == "SHA256SUMS.txt":
            checksums_url = dl

    return ReleaseInfo(
        tag=tag,
        version=version,
        html_url=html_url,
        notes=notes,
        arch_pkg_url=arch_pkg_url,
        arch_pkg_name=arch_pkg_name,
        wheel_url=wheel_url,
        wheel_name=wheel_name,
        checksums_url=checksums_url,
        published_at=published,
    )


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse `sha256sum` output (`<64-hex>  <filename>`) into `{filename: hex}`."""
    sums: dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r"^\s*([0-9a-fA-F]{64})\s+\*?(.+?)\s*$", line)
        if m:
            digest = m.group(1).lower()
            fname = Path(m.group(2)).name
            sums[fname] = digest
    return sums


def verify_sha256(path: Path, expected_hex: str) -> bool:
    """Verify SHA-256 digest of `path` using constant-time comparison."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return hmac.compare_digest(h.hexdigest().lower(), expected_hex.strip().lower())


def check_latest_release(
    current_version: str,
    *,
    fetcher: Callable[[str], Any] | None = None,
) -> tuple[ReleaseInfo | None, dict[str, Any]]:
    """Query GitHub latest release without raising; returns `(ReleaseInfo | None, state_dict)`."""
    get_json = fetcher or fetch_json
    try:
        data = get_json(RELEASE_API_URL)
        info = parse_release_json(data)
    except (OSError, ValueError, urllib.error.URLError) as exc:
        return None, {
            "available": False,
            "current": current_version,
            "latest": "",
            "tag": "",
            "url": f"https://github.com/{REPO}/releases",
            "notes": "",
            "canAutoInstall": False,
            "error": str(exc),
        }

    if info is None:
        return None, {
            "available": False,
            "current": current_version,
            "latest": "",
            "tag": "",
            "url": f"https://github.com/{REPO}/releases",
            "notes": "",
            "canAutoInstall": False,
            "error": "invalid_release_payload",
        }

    mode = detect_install_mode()
    can_auto = bool(
        info.checksums_url
        and (
            (mode == "pacman" and info.arch_pkg_url)
            or (mode == "opt_venv" and info.wheel_url)
        )
    )
    return info, {
        "available": is_newer(info.version, current_version),
        "current": current_version,
        "latest": info.version,
        "tag": info.tag,
        "url": info.html_url,
        "notes": info.notes,
        "canAutoInstall": can_auto,
        "error": "",
    }


# ---------- App update download, verification & install ----------

def detect_install_mode() -> str:
    """Detect how DOCKIT is installed on this machine: 'opt_venv', 'pacman', or 'unknown'."""
    if Path("/opt/dockit/venv/bin/pip").is_file():
        return "opt_venv"
    if shutil.which("pacman") is not None:
        try:
            proc = subprocess.run(["pacman", "-Q", "dockit-panel"], capture_output=True, timeout=3)
            if proc.returncode == 0:
                return "pacman"
        except (OSError, subprocess.TimeoutExpired):
            pass
    return "unknown"


def install_release(
    release: ReleaseInfo,
    *,
    install_mode: str | None = None,
    downloader: Callable[[str], bytes] | None = None,
    runner: Callable[[list[str]], subprocess.CompletedProcess] | None = None,
    lang: str = "ru",
) -> tuple[bool, str]:
    """Download release artifact + SHA256SUMS.txt, verify hash, and install via pkexec."""
    mode = install_mode or detect_install_mode()
    if mode not in ("pacman", "opt_venv"):
        return False, i18n.tr("updater_manual_hint", lang)
    if shutil.which("pkexec") is None and runner is None:
        return False, i18n.tr("toast_install_unavail", lang)
    if not release.checksums_url:
        return False, i18n.tr("updater_no_checksum", lang)

    if mode == "pacman":
        asset_url, asset_name = release.arch_pkg_url, release.arch_pkg_name
    else:
        asset_url, asset_name = release.wheel_url, release.wheel_name
    if not asset_url or not asset_name:
        return False, i18n.tr("updater_no_asset", lang)

    dl = downloader or fetch_bytes
    run_cmd = runner or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=300))

    tmp_dir = Path(tempfile.mkdtemp(prefix="dockit-update-"))
    try:
        sums_raw = dl(release.checksums_url).decode("utf-8", errors="replace")
        sums = parse_sha256sums(sums_raw)
        expected = sums.get(asset_name)
        if not expected:
            return False, i18n.tr("updater_no_checksum", lang)

        safe_name = Path(asset_name).name
        pkg_path = tmp_dir / safe_name
        pkg_path.write_bytes(dl(asset_url))

        if not verify_sha256(pkg_path, expected):
            return False, i18n.tr("updater_bad_checksum", lang)

        if mode == "pacman":
            cmd = ["pkexec", "pacman", "-U", "--noconfirm", str(pkg_path)]
        else:
            cmd = [
                "pkexec", "sh", "-c",
                '/opt/dockit/venv/bin/pip install --quiet --no-deps --force-reinstall "$1" '
                '&& systemctl restart dockit.service',
                "_",
                str(pkg_path),
            ]
        proc = run_cmd(cmd)
        if proc.returncode != 0:
            return False, i18n.tr("updater_install_err", lang)
        return True, i18n.tr("updater_install_ok", lang, ver=release.version)
    except (OSError, ValueError, urllib.error.URLError, subprocess.TimeoutExpired) as exc:
        return False, i18n.tr("updater_download_err", lang, err=str(exc))
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------- System components (1-click install) ----------

def detect_package_manager() -> str | None:
    for mgr in ("pacman", "apt-get", "dnf"):
        if shutil.which(mgr) is not None:
            return mgr
    return None


def _packages_for_mgr(spec: ComponentSpec, pkg_mgr: str | None) -> tuple[str, ...]:
    if pkg_mgr == "pacman":
        return spec.packages_arch
    if pkg_mgr == "apt-get":
        return spec.packages_apt
    if pkg_mgr == "dnf":
        return spec.packages_dnf
    return ()


def list_components(lang: str = "ru", *, pkg_mgr: str | None = None) -> list[dict[str, Any]]:
    """Return status of all optional/recommended DOCKIT components."""
    mgr = detect_package_manager() if pkg_mgr is None else pkg_mgr
    has_pkexec = shutil.which("pkexec") is not None
    out: list[dict[str, Any]] = []
    for spec in COMPONENTS:
        pkgs = _packages_for_mgr(spec, mgr)
        installed = False
        try:
            installed = bool(spec.check())
        except Exception:
            installed = False
        out.append({
            "id": spec.id,
            "name": i18n.tr(spec.name_key, lang),
            "desc": i18n.tr(spec.desc_key, lang),
            "installed": installed,
            "packages": " ".join(pkgs),
            "canInstall": bool(not installed and pkgs and has_pkexec),
        })
    return out


def install_components(
    component_ids: list[str],
    *,
    pkg_mgr: str | None = None,
    runner: Callable[[list[str]], subprocess.CompletedProcess] | None = None,
    lang: str = "ru",
) -> tuple[bool, str]:
    """Install one or more allowlisted missing components via `pkexec`."""
    mgr = detect_package_manager() if pkg_mgr is None else pkg_mgr
    if mgr is None or (shutil.which("pkexec") is None and runner is None):
        return False, i18n.tr("toast_install_unavail", lang)

    pkgs: list[str] = []
    for cid in component_ids:
        spec = _COMPONENT_MAP.get(cid)
        if spec is None:
            continue
        for p in _packages_for_mgr(spec, mgr):
            if p not in pkgs:
                pkgs.append(p)
    if not pkgs:
        return False, i18n.tr("updater_nothing_to_install", lang)

    if mgr == "pacman":
        cmd = ["pkexec", "pacman", "-S", "--needed", "--noconfirm", *pkgs]
    elif mgr == "apt-get":
        cmd = ["pkexec", "apt-get", "install", "-y", *pkgs]
    else:
        cmd = ["pkexec", "dnf", "install", "-y", *pkgs]

    run_cmd = runner or (lambda c: subprocess.run(c, capture_output=True, text=True, timeout=600))
    try:
        proc = run_cmd(cmd)
    except (OSError, subprocess.TimeoutExpired):
        return False, i18n.tr("toast_install_err", lang)
    pkgs_str = ", ".join(pkgs)
    if proc.returncode == 0:
        return True, i18n.tr("toast_install_done", lang, pkgs=pkgs_str)
    return False, i18n.tr("toast_install_err", lang)


# ---------- Passwordless peripheral JSON profiles sync ----------

def user_profiles_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(xdg) / "dockit" / "peripherals"


def sync_peripheral_profiles(
    *,
    target_dir: Path | None = None,
    json_fetcher: Callable[[str], Any] | None = None,
    bytes_fetcher: Callable[[str], bytes] | None = None,
) -> dict[str, Any]:
    """Download & validate `data/peripherals/*.json` from GitHub into `~/.config/dockit/peripherals/`.

    Runs completely in user-space without `sudo` or password dialogs.
    """
    get_json = json_fetcher or fetch_json
    get_bytes = bytes_fetcher or (lambda u: fetch_bytes(u, timeout=10.0, max_bytes=MAX_PROFILE_BYTES))
    dest = user_profiles_dir() if target_dir is None else Path(target_dir)

    try:
        entries = get_json(PROFILES_API_URL)
        if not isinstance(entries, list):
            return {"ok": False, "updated": 0, "total": 0, "names": [], "error": "invalid_listing"}

        dest.mkdir(parents=True, exist_ok=True)
        updated = 0
        names: list[str] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            fname = str(entry.get("name") or "").strip()
            dl_url = str(entry.get("download_url") or "").strip()
            if not fname.endswith(".json") or "/" in fname or "\\" in fname or fname.startswith("."):
                continue
            if not is_allowed_url(dl_url):
                continue
            raw = get_bytes(dl_url)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            prof = periph_battery.parse_profile_dict(parsed, fallback_id=Path(fname).stem)
            if prof is None:
                continue
            out_path = dest / fname
            old_bytes = out_path.read_bytes() if out_path.is_file() else b""
            if old_bytes != raw:
                tmp_file = dest / f".{fname}.tmp"
                tmp_file.write_bytes(raw)
                tmp_file.replace(out_path)
                updated += 1
            names.append(prof.name)

        total = len(periph_battery.load_profiles())
        return {"ok": True, "updated": updated, "total": total, "names": names, "error": ""}
    except (OSError, ValueError, urllib.error.URLError) as exc:
        return {"ok": False, "updated": 0, "total": len(periph_battery.load_profiles()), "names": [], "error": str(exc)}
