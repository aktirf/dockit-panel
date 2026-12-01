# Peripheral HID Battery Profiles

Profiles are grouped **by HID protocol** (1 file per controller/protocol + a `devices` list), so adding a new mouse or headset that shares an existing controller (such as Compx CX52850 or EPOS GAIA) only takes a few lines inside the existing file.

- `compx.json` — Compx wireless gaming mouse protocol (`HATOR Stellar Wireless`, etc.)
- `epos-gaia.json` — EPOS GAIA headset protocol (`EPOS H3PRO Hybrid`, etc.)
- `bundle.json` — Combined single-file bundle downloaded in one request by DOCKIT's **Update profiles** button (zero GitHub API rate-limit issues).

After editing or adding a protocol file, regenerate `bundle.json` with:

```bash
PYTHONPATH=src python3 -c "import json; from pathlib import Path; from dockit.core import periph_battery as pb; Path('data/peripherals/bundle.json').write_text(json.dumps(pb.build_bundle(Path('data/peripherals')), indent=2, ensure_ascii=False) + '\n', encoding='utf-8')"
```
