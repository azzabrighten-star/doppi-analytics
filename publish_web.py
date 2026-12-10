"""
Encrypt analytics/data/latest.json into a static AES-256-GCM bundle (data.enc)
for safe hosting on GitHub Pages so only someone with the passcode can view it.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import sys
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

BASE_DIR = Path(__file__).resolve().parent
LATEST_FILE = BASE_DIR / "data" / "latest.json"
WEB_DIR = BASE_DIR / "web"


def encrypt_json_payload(raw_bytes: bytes, passcode: str) -> dict:
    salt = os.urandom(16)
    iv = os.urandom(12)
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=100_000,
    )
    key = kdf.derive(passcode.encode("utf-8"))
    ct = AESGCM(key).encrypt(iv, raw_bytes, None)
    return {
        "v": 1,
        "iter": 100_000,
        "salt": base64.b64encode(salt).decode("ascii"),
        "iv": base64.b64encode(iv).decode("ascii"),
        "ct": base64.b64encode(ct).decode("ascii"),
    }


def publish(out_dir: Path, passcode: str) -> None:
    if not LATEST_FILE.exists():
        raise FileNotFoundError(f"Missing {LATEST_FILE}. Run sync.py first.")
    out_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(WEB_DIR / "index.html", out_dir / "index.html")
    shutil.copy2(WEB_DIR / "manifest.json", out_dir / "manifest.json")

    raw = LATEST_FILE.read_bytes()
    enc = encrypt_json_payload(raw, passcode)
    (out_dir / "data.enc").write_text(json.dumps(enc), encoding="utf-8")
    print(f"Published encrypted dashboard -> {out_dir} ({len(raw):,} bytes encrypted)")


if __name__ == "__main__":
    pin = os.environ.get("DASHBOARD_PIN", "doppi2026")
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else (BASE_DIR / "dist")
    publish(target, pin)
