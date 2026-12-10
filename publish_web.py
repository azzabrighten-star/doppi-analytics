"""
Encrypt analytics/data/latest.json into a static AES-256-GCM bundle (data.enc)
for safe hosting on GitHub Pages, plus encrypted cloud_state.enc (CTR CSV + competitors)
and push_to_cloud() so PC changes sync to your 24/7 Phone dashboard automatically.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
LATEST_FILE = DATA_DIR / "latest.json"
STUDIO_CSV_FILE = DATA_DIR / "studio_csv.json"
COMPETITORS_FILE = DATA_DIR / "competitors.json"
WEB_DIR = BASE_DIR / "web"
CLOUD_REPO_DIR = BASE_DIR / "cloud-repo"
DEFAULT_PIN = "doppi2026"


def _derive_key(passcode: str, salt: bytes, iterations: int = 100_000) -> bytes:
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=iterations)
    return kdf.derive(passcode.encode("utf-8"))


def encrypt_bytes(raw_bytes: bytes, passcode: str) -> dict:
    salt = os.urandom(16)
    iv = os.urandom(12)
    key = _derive_key(passcode, salt)
    ct = AESGCM(key).encrypt(iv, raw_bytes, None)
    return {
        "v": 1,
        "iter": 100_000,
        "salt": base64.b64encode(salt).decode("ascii"),
        "iv": base64.b64encode(iv).decode("ascii"),
        "ct": base64.b64encode(ct).decode("ascii"),
    }


def decrypt_bytes(enc_obj: dict, passcode: str) -> bytes:
    salt = base64.b64decode(enc_obj["salt"])
    iv = base64.b64decode(enc_obj["iv"])
    ct = base64.b64decode(enc_obj["ct"])
    key = _derive_key(passcode, salt, int(enc_obj.get("iter", 100_000)))
    return AESGCM(key).decrypt(iv, ct, None)


def restore_cloud_state(state_file: Path, passcode: str) -> None:
    """Restore encrypted studio_csv.json and competitors.json inside GitHub Actions before sync."""
    if not state_file.exists():
        return
    try:
        enc = json.loads(state_file.read_text(encoding="utf-8"))
        state = json.loads(decrypt_bytes(enc, passcode).decode("utf-8"))
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if state.get("studio_csv"):
            STUDIO_CSV_FILE.write_text(json.dumps(state["studio_csv"], indent=2), encoding="utf-8")
        if state.get("competitors"):
            COMPETITORS_FILE.write_text(json.dumps(state["competitors"], indent=2), encoding="utf-8")
        print("Restored encrypted cloud state (CTR CSV + competitors).")
    except Exception as e:
        print(f"[warn] Could not restore cloud state: {e}", file=sys.stderr)


def save_cloud_state(state_file: Path, passcode: str) -> None:
    state = {}
    if STUDIO_CSV_FILE.exists():
        state["studio_csv"] = json.loads(STUDIO_CSV_FILE.read_text(encoding="utf-8"))
    if COMPETITORS_FILE.exists():
        state["competitors"] = json.loads(COMPETITORS_FILE.read_text(encoding="utf-8"))
    if state:
        enc = encrypt_bytes(json.dumps(state).encode("utf-8"), passcode)
        state_file.write_text(json.dumps(enc), encoding="utf-8")


def publish(out_dir: Path, passcode: str) -> None:
    if not LATEST_FILE.exists():
        raise FileNotFoundError(f"Missing {LATEST_FILE}. Run sync.py first.")
    out_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(WEB_DIR / "index.html", out_dir / "index.html")
    shutil.copy2(WEB_DIR / "manifest.json", out_dir / "manifest.json")

    raw = LATEST_FILE.read_bytes()
    enc = encrypt_bytes(raw, passcode)
    (out_dir / "data.enc").write_text(json.dumps(enc), encoding="utf-8")
    print(f"Published encrypted dashboard -> {out_dir} ({len(raw):,} bytes encrypted)")


def push_to_cloud(passcode: str | None = None) -> dict:
    """Copy latest code + encrypted data & state into cloud-repo and push to GitHub Pages."""
    pin = passcode or os.environ.get("DASHBOARD_PIN", DEFAULT_PIN)
    if not (CLOUD_REPO_DIR / ".git").exists():
        return {"pushed": False, "reason": "cloud-repo not initialized"}

    def run_git(*args: str):
        return subprocess.run(
            ["git", *args],
            cwd=str(CLOUD_REPO_DIR),
            capture_output=True,
            text=True,
            timeout=30,
        )

    # Sync with remote BEFORE writing generated files so data.enc can never have merge conflicts
    run_git("fetch", "origin")
    run_git("reset", "--hard", "origin/main")

    shutil.copy2(BASE_DIR / "sync.py", CLOUD_REPO_DIR / "sync.py")
    shutil.copy2(BASE_DIR / "publish_web.py", CLOUD_REPO_DIR / "publish_web.py")
    (CLOUD_REPO_DIR / "web").mkdir(parents=True, exist_ok=True)
    shutil.copy2(WEB_DIR / "index.html", CLOUD_REPO_DIR / "web" / "index.html")
    shutil.copy2(WEB_DIR / "manifest.json", CLOUD_REPO_DIR / "web" / "manifest.json")

    publish(CLOUD_REPO_DIR / "docs", pin)
    save_cloud_state(CLOUD_REPO_DIR / "cloud_state.enc", pin)

    run_git("add", "docs/data.enc", "docs/index.html", "docs/manifest.json", "sync.py", "publish_web.py", "web/index.html", "web/manifest.json")
    if (CLOUD_REPO_DIR / "cloud_state.enc").exists():
        run_git("add", "cloud_state.enc")

    diff = run_git("diff", "--cached", "--quiet")
    if diff.returncode == 0:
        return {"pushed": True, "changed": False}

    run_git("commit", "-m", "chore: sync from PC dashboard")
    p = run_git("push")
    if p.returncode != 0:
        return {"pushed": False, "error": p.stderr.strip()}
    return {"pushed": True, "changed": True}


if __name__ == "__main__":
    pin = os.environ.get("DASHBOARD_PIN", DEFAULT_PIN)
    if "--restore-state" in sys.argv:
        restore_cloud_state(BASE_DIR / "cloud_state.enc", pin)
    elif "--push" in sys.argv:
        print(json.dumps(push_to_cloud(pin)))
    else:
        target = Path(sys.argv[1]) if len(sys.argv) > 1 else (BASE_DIR / "dist")
        publish(target, pin)
