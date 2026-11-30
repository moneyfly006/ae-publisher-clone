"""直接读取 Chromium 系浏览器 Cookie（无第三方依赖，除 pycryptodome）。"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from hashlib import pbkdf2_hmac
from pathlib import Path

from Crypto.Cipher import AES

SALT = b"saltysalt"
IV = b" " * 16


def _profiles(root: Path) -> list[Path]:
    out = []
    if (root / "Default").exists():
        out.append(root / "Default")
    for p in sorted(root.glob("Profile *")):
        out.append(p)
    return out


def _cookie_dbs(root: Path) -> list[Path]:
    dbs = []
    for prof in _profiles(root):
        for name in ("Cookies", os.path.join("Network", "Cookies")):
            p = prof / name
            if p.exists():
                dbs.append(p)
    legacy = root / "Cookies"
    if legacy.exists():
        dbs.append(legacy)
    return dbs


def _mac_key() -> bytes:
    try:
        pw = subprocess.check_output(
            ["security", "find-generic-password", "-w", "-s", "Chrome Safe Storage", "-a", "Chrome"],
            stderr=subprocess.DEVNULL).strip()
    except Exception:
        pw = b"peanuts"
    return pbkdf2_hmac("sha1", pw, SALT, 1003, 16)


def _win_key() -> bytes:
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def blob(data: bytes) -> DATA_BLOB:
        buf = ctypes.create_string_buffer(data, len(data))
        return DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))

    local = Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "User Data" / "Local State"
    try:
        raw = json.loads(local.read_text(encoding="utf-8"))["os_crypt"]["encrypted_key"]
        import base64
        enc = base64.b64decode(raw)[5:]
        crypt32 = ctypes.windll.crypt32
        out = DATA_BLOB()
        if not crypt32.CryptUnprotectData(ctypes.byref(blob(enc)), None, None, None, None, 0, ctypes.byref(out)):
            return b""
        return ctypes.string_at(out.pbData, out.cbData)
    except Exception:
        return b""


def _decrypt(value: bytes, key: bytes) -> str:
    try:
        if value[:3] in (b"v10", b"v11"):
            data = value[3:]
            if sys.platform == "win32" and key:
                try:
                    from Crypto.Cipher import AES as _A
                    nonce, ct = data[3:15], data[15:]
                    cipher = _A.new(key, _A.MODE_GCM, nonce=nonce)
                    return cipher.decrypt(ct)[:-16].decode("utf-8", "ignore")
                except Exception:
                    pass
            cipher = AES.new(key, AES.MODE_CBC, IV)
            dec = cipher.decrypt(data)
            pad = dec[-1] if dec else 0
            if 0 < pad <= 16:
                dec = dec[:-pad]
            if len(dec) > 32:
                dec = dec[32:]
            return dec.decode("utf-8", "ignore")
        return value.decode("utf-8", "ignore")
    except Exception:
        return ""


def read_cookies(browser: str = "chrome", domain: str = "dianxiaomi.com") -> dict:
    home = Path.home()
    if sys.platform == "darwin":
        roots = {
            "chrome": home / "Library/Application Support/Google/Chrome",
            "edge": home / "Library/Application Support/Microsoft Edge",
            "brave": home / "Library/Application Support/BraveSoftware/Brave-Browser",
        }
        key = _mac_key()
    elif sys.platform == "win32":
        loc = Path(os.environ.get("LOCALAPPDATA", ""))
        roots = {
            "chrome": loc / "Google/Chrome/User Data",
            "edge": loc / "Microsoft/Edge/User Data",
        }
        key = _win_key()
    else:
        roots = {"chrome": home / ".config/google-chrome"}
        key = pbkdf2_hmac("sha1", b"peanuts", SALT, 1003, 16)

    root = roots.get(browser)
    if not root or not root.exists():
        return {}

    def _query_db(path: Path):
        # 只读 + immutable：Chrome 正在运行时也能读，不会触发 Windows 文件锁。
        con = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True, timeout=3)
        try:
            return con.execute(
                "select host_key, name, encrypted_value, value from cookies where host_key like ?",
                (f"%{domain}%",)).fetchall()
        finally:
            try:
                con.close()
            except Exception:
                pass

    out: dict[str, str] = {}
    last_error: Exception | None = None
    tried = False
    for db in _cookie_dbs(root):
        tried = True
        rows = None
        try:
            rows = _query_db(db)
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            # Windows 上 Chrome 运行时 Cookies 文件常被独占；复制到临时目录再读。
            tmp = Path(tempfile.mkdtemp()) / "cookies.db"
            for attempt in range(3):
                try:
                    shutil.copy2(db, tmp)
                    rows = _query_db(tmp)
                    break
                except Exception as exc2:  # noqa: BLE001
                    last_error = exc2
                    if attempt < 2:
                        try:
                            import time as _t
                            _t.sleep(0.3 * (attempt + 1))
                        except Exception:
                            pass
            if rows is None:
                continue
        decrypted_any = False
        for host, name, enc, plain in rows:
            if plain:
                out[name] = plain
                decrypted_any = True
                continue
            val = _decrypt(bytes(enc or b""), key)
            if val:
                out[name] = val
                decrypted_any = True
        if out:
            break
        if rows and not decrypted_any:
            last_error = RuntimeError(
                "读到 Cookie 记录但无法解密（Chrome 可能启用了新版 App-Bound 加密）")
    if not out and tried:
        if isinstance(last_error, PermissionError):
            raise PermissionError(
                f"读取 {browser} Cookie 失败（文件权限不足）：{last_error}；"
                "请关闭浏览器后重试，或在软件里手动粘贴 Cookie")
        if last_error is not None:
            raise RuntimeError(
                f"读取 {browser} Cookie 失败：{last_error}；"
                "请在软件里手动粘贴 Cookie，或先用浏览器登录店小秘后再读取")
        raise RuntimeError(
            f"读取 {browser} Cookie 为空（浏览器未登录或 Cookie 已清理）；"
            "请先用浏览器登录店小秘，或在软件里手动粘贴 Cookie")
    return out
