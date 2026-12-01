import hashlib
import subprocess
from pathlib import Path

from dockit.core import updater


def test_version_parsing_and_comparison():
    assert updater.is_newer("v0.15.0", "0.14.3") is True
    assert updater.is_newer("0.14.10", "0.14.3") is True
    assert updater.is_newer("v0.14.3", "0.14.3") is False
    assert updater.is_newer("0.14.2", "0.14.3") is False


def test_url_allowlist_blocks_untrusted_hosts_and_http():
    assert updater.is_allowed_url("https://api.github.com/repos/aktirf/dockit-panel/releases/latest") is True
    assert updater.is_allowed_url("https://github.com/aktirf/dockit-panel/releases/download/v0.15.0/a.whl") is True
    assert updater.is_allowed_url("https://raw.githubusercontent.com/aktirf/dockit-panel/main/data/peripherals/x.json") is True
    assert updater.is_allowed_url("http://github.com/aktirf/dockit-panel") is False
    assert updater.is_allowed_url("https://evil.example.com/dockit.pkg.tar.zst") is False


def test_parse_release_and_sha256_verification(tmp_path: Path):
    payload = {
        "tag_name": "v0.15.0",
        "html_url": "https://github.com/aktirf/dockit-panel/releases/tag/v0.15.0",
        "body": "Peripheral battery monitor & updater",
        "assets": [
            {
                "name": "dockit-panel-0.15.0-1-any.pkg.tar.zst",
                "browser_download_url": "https://github.com/aktirf/dockit-panel/releases/download/v0.15.0/dockit-panel-0.15.0-1-any.pkg.tar.zst",
            },
            {
                "name": "dockit_panel-0.15.0-py3-none-any.whl",
                "browser_download_url": "https://github.com/aktirf/dockit-panel/releases/download/v0.15.0/dockit_panel-0.15.0-py3-none-any.whl",
            },
            {
                "name": "SHA256SUMS.txt",
                "browser_download_url": "https://github.com/aktirf/dockit-panel/releases/download/v0.15.0/SHA256SUMS.txt",
            },
        ],
    }
    info, state = updater.check_latest_release("0.14.3", fetcher=lambda _u: payload)
    assert info is not None
    assert state["available"] is True and state["latest"] == "0.15.0"

    wheel_bytes = b"fake-wheel-binary-content"
    good_hash = hashlib.sha256(wheel_bytes).hexdigest()
    sums_bytes = f"{good_hash}  dockit_panel-0.15.0-py3-none-any.whl\n".encode("utf-8")

    # 1. Valid SHA-256 installs cleanly via opt_venv
    ran_cmds: list[list[str]] = []

    def fake_runner(cmd: list[str]):
        ran_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def fake_dl(url: str) -> bytes:
        return sums_bytes if url.endswith("SHA256SUMS.txt") else wheel_bytes

    ok, msg = updater.install_release(info, install_mode="opt_venv", downloader=fake_dl, runner=fake_runner, lang="en")
    assert ok is True and "0.15.0" in msg
    assert ran_cmds and ran_cmds[0][0] == "pkexec"

    # 2. Tampered file MUST be rejected before invoking pkexec
    ran_cmds.clear()

    def bad_dl(url: str) -> bytes:
        return sums_bytes if url.endswith("SHA256SUMS.txt") else b"CORRUPTED"

    ok2, msg2 = updater.install_release(info, install_mode="opt_venv", downloader=bad_dl, runner=fake_runner, lang="en")
    assert ok2 is False and "SHA-256" in msg2
    assert ran_cmds == []


def test_install_components_uses_strict_allowlist():
    ran: list[list[str]] = []

    def fake_runner(cmd: list[str]):
        ran.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    # Unknown / injected package names are ignored; only allowlisted components run
    ok, _ = updater.install_components(
        ["hidapi", "headsetcontrol", "evil; rm -rf /"],
        pkg_mgr="pacman",
        runner=fake_runner,
        lang="en",
    )
    assert ok is True
    assert ran == [["pkexec", "pacman", "-S", "--needed", "--noconfirm", "python-hidapi", "headsetcontrol"]]

    # Purely unknown component ID returns False without running pkexec
    ran.clear()
    ok2, _ = updater.install_components(["not-a-component"], pkg_mgr="pacman", runner=fake_runner, lang="en")
    assert ok2 is False and ran == []


def test_sync_peripheral_profiles_validates_bundle_without_root(tmp_path: Path):
    bundle_bytes = (
        b'{"version":1,"protocols":[{"protocol_id":"demo","category":"mouse","protocol":'
        b'{"mode":"get_feature_report","report_id":2,"battery_byte":1},"devices":'
        b'[{"id":"demo-mouse","name":"Demo Mouse","vid":"0x1234","pids":{"dongle":["0x5678"]}}]}]}'
    )
    calls: list[str] = []

    def fake_bytes(url: str) -> bytes:
        calls.append(url)
        return bundle_bytes

    res = updater.sync_peripheral_profiles(target_dir=tmp_path, bytes_fetcher=fake_bytes)
    assert res["ok"] is True
    assert res["updated"] == 1
    assert res["names"] == ["Demo Mouse"]
    assert len(calls) == 1  # single HTTP request!
    assert (tmp_path / "bundle.json").is_file()

    # Second sync with identical bytes reports updated == 0
    res2 = updater.sync_peripheral_profiles(target_dir=tmp_path, bytes_fetcher=fake_bytes)
    assert res2["ok"] is True and res2["updated"] == 0

    # Disallowed host and corrupted JSON are rejected safely
    bad_host = updater.sync_peripheral_profiles(
        target_dir=tmp_path, bundle_url="https://evil.example.com/bundle.json", bytes_fetcher=fake_bytes
    )
    assert bad_host["ok"] is False and bad_host["error"] == "disallowed_url"

    bad_json = updater.sync_peripheral_profiles(target_dir=tmp_path, bytes_fetcher=lambda _u: b"{broken")
    assert bad_json["ok"] is False


def test_parse_release_list_skips_drafts_and_accepts_beta_prereleases():
    releases = [
        {"tag_name": "v0.16.0", "draft": True, "prerelease": True, "assets": []},
        {"tag_name": "v0.15.0", "draft": False, "prerelease": True, "assets": []},
        {"tag_name": "v0.14.3", "draft": False, "prerelease": True, "assets": []},
    ]
    info, state = updater.check_latest_release("0.14.3", fetcher=lambda _u: releases)
    assert info is not None and info.tag == "v0.15.0"
    assert state["available"] is True and state["latest"] == "0.15.0"


def test_has_hidapi_invalidates_import_caches_on_miss(monkeypatch):
    calls = {"spec": 0, "invalidate": 0}

    def fake_find_spec(name: str):
        assert name == "hid"
        calls["spec"] += 1
        return None if calls["spec"] == 1 else object()

    def fake_invalidate():
        calls["invalidate"] += 1

    monkeypatch.setattr(updater.importlib.util, "find_spec", fake_find_spec)
    monkeypatch.setattr(updater.importlib, "invalidate_caches", fake_invalidate)
    assert updater._has_hidapi() is True
    assert calls["invalidate"] == 1
    assert calls["spec"] == 2


