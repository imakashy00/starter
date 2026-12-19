"""Download the pinned htmx build into app/static/vendor/ and verify it.

Run from the repository root when upgrading htmx:  python3 scripts/vendor_frontend.py
To upgrade: change VERSION and SRI (from https://htmx.org or the npm package's
published integrity hash), then run this script and test the app.
"""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path
from urllib.request import urlopen

VERSION = "4.0.2"
SRI = "6NzMyCdh08UZ4b4M17SJJKQLdDijx4z2IqqKLKD0Q/PzCFQLpFuk3konY0WgqbTy"
ROOT = Path(__file__).resolve().parents[1] / "app/static/vendor"
FILES = {
    "htmx4.min.js": f"https://cdn.jsdelivr.net/npm/htmx.org@{VERSION}/dist/htmx.min.js",
    "HTMX-LICENSE": f"https://cdn.jsdelivr.net/npm/htmx.org@{VERSION}/LICENSE",
}


def main() -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    for name, url in FILES.items():
        with urlopen(url, timeout=60) as response:
            data = response.read(2_000_000)
        if name.endswith(".js"):
            actual = base64.b64encode(hashlib.sha384(data).digest()).decode()
            if actual != SRI:
                raise SystemExit(f"{name}: integrity mismatch, refusing to write")
        (ROOT / name).write_bytes(data)
        print(f"wrote {name} ({len(data)} bytes)")


if __name__ == "__main__":
    main()
