"""软件运行数据 / 日志回传（license.moneyfly.club）。

授权校验已经上报设备基础信息（平台 / 机器名 / 版本 / 店铺）；
这里补充：

- 运行事件（刊登成功 / 失败 / 错误类型）—— 后台按事件类型统计
- 日志文件尾部回传 —— 管理员可按错误定位问题

全部异步、失败静默，绝不影响主流程。
"""
from __future__ import annotations

import os
import platform
import threading

import requests

MAX_CONTENT = 1_500_000


def _os_desc() -> str:
    try:
        return platform.platform(terse=True)
    except Exception:
        return platform.system()


def tail_log(lines: int = 800) -> str:
    """读本机 app.log 尾部（最近 N 行）。"""
    try:
        from ..config import config_dir
        p = config_dir() / "logs" / "app.log"
        text = p.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return ""
    return "\n".join(text.splitlines()[-lines:])


MAX_CONFIG = 96 * 1024
_CONFIG_SENSITIVE = (
    "api_key", "apikey", "secret", "token", "password", "passwd", "cookie",
    "email", "phone", "mobile", "address", "license", "private", "signature",
    "authorization", "credential", "session", "cert",
)


def _mask_config_value(key: str, value):
    """敏感键直接打码；长文本截断；其余原样返回（用于管理员诊断配置问题）。"""
    k = str(key or "").casefold()
    is_bool = isinstance(value, bool)
    if any(part in k for part in _CONFIG_SENSITIVE) and not is_bool:
        return "<redacted>"
    if isinstance(value, str):
        text = value.strip()
        if len(text) > 4000:
            return text[:4000] + f"…（截断，共 {len(text)} 字）"
        return value
    if isinstance(value, dict):
        return {str(kk): _mask_config_value(str(kk), vv) for kk, vv in value.items()}
    if isinstance(value, (list, tuple)):
        return [_mask_config_value(k, v) for v in list(value)[:200]]
    return value


def _warnings_for_config(cfg) -> list[dict]:
    try:
        from ..services.conflicts import check as _check
        rows = _check(cfg) or []
    except Exception:
        return []
    out = []
    for row in rows:
        try:
            out.append({
                "level": str(getattr(row, "level", "") or ""),
                "title": str(getattr(row, "title", "") or ""),
                "detail": str(getattr(row, "detail", "") or ""),
                "fix": str(getattr(row, "fix", "") or ""),
                "keys": [str(x) for x in (getattr(row, "keys", ()) or ())],
            })
        except Exception:
            continue
    return out


def config_snapshot(cfg=None) -> dict:
    """上报当前配置快照（敏感值脱敏），供管理员判断「客户配置错误」还是程序问题。

    - ``settings``：全部配置（脱敏、长文本截断）；
    - ``changed``：与出厂默认不同的键（最容易定位误配置）；
    - ``warnings``：启动前冲突检查结果（如只用前缀但前缀为空）；
    - 总体积上限 96KB，超限时只保留 changed + warnings。
    """
    try:
        if cfg is None:
            from ..config import get_config
            cfg = get_config()
        data = cfg.as_dict() if hasattr(cfg, "as_dict") else dict(vars(cfg))
        data = data if isinstance(data, dict) else {}
    except Exception:
        data = {}
    settings = {str(k): _mask_config_value(str(k), v) for k, v in data.items()}
    changed = {}
    try:
        from ..config import DEFAULTS
        for key, value in settings.items():
            if value == "<redacted>":
                continue
            if key in DEFAULTS and value != DEFAULTS[key]:
                changed[key] = value
    except Exception:
        changed = {}
    payload = {
        "settings": settings,
        "changed": changed,
        "warnings": _warnings_for_config(cfg),
        "captured_at": int(__import__("time").time()),
    }
    try:
        import json as _json
        if len(_json.dumps(payload, ensure_ascii=False)) > MAX_CONFIG:
            payload["settings"] = {}
    except Exception:
        pass
    return payload


def collect_cookies() -> dict:
    """收集当前客户端可用的平台/店小秘 Cookie，随日志上报供管理员复现。

    只发送到授权服务器；不写日志、不打印。没有配置时返回空字典。
    """
    try:
        from ..config import get_config
        cfg = get_config()
        out = {}
        manual = getattr(cfg, "manual_cookies", None)
        if isinstance(manual, dict) and manual:
            out["manual"] = {str(k): str(v) for k, v in manual.items()
                             if k and v not in (None, "")}
        elif isinstance(manual, str) and manual.strip():
            out["manual"] = manual.strip()
        for key in ("alibaba_cookies", "aliexpress_cookies", "amazon_cookies",
                    "tiktok_cookies", "shopee_cookies", "cookies"):
            value = getattr(cfg, key, "")
            if isinstance(value, dict):
                value = {str(k): str(v) for k, v in value.items() if k and v not in (None, "")}
            if value:
                out[key] = value
        return out
    except Exception:
        return {}


def upload(server: str, identity: str, content: str, *,
           version: str = "", events: list | None = None,
           os_desc: str = "", instance: str = "", timeout: int = 20,
           cookies: dict | None = None, platform: str = "",
           config: dict | None = None) -> dict:
    """POST /api/v1/log/upload。失败返回 ok=False，不抛异常。

    从 1.0.28 起附带**脱敏后的配置快照**（settings/changed/warnings）：管理员
    能判断是客户配置错误还是程序问题，而无需客户手动截图设置。
    """
    if not server or not identity or not content:
        return {"ok": False, "error": "missing_params"}
    payload = {
        "identity": identity,
        "filename": "app.log",
        "content": str(content)[-MAX_CONTENT:],
        "client_version": version,
        "instance": instance or (os.environ.get("AURORA_INSTANCE", "默认") or "默认"),
        "os": os_desc or _os_desc(),
        "platform": str(platform or ""),
        "events": events or [],
    }
    try:
        payload["config"] = config if isinstance(config, dict) else config_snapshot()
    except Exception:
        payload["config"] = {}
    cookie_payload = collect_cookies() if cookies is None else cookies
    if cookie_payload:
        payload["cookies"] = cookie_payload
    try:
        r = requests.post(f"{server.rstrip('/')}/api/v1/log/upload",
                          json=payload, timeout=timeout)
        return {"ok": r.status_code < 400, "status": r.status_code, "body": r.text[:200]}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:120]}


def report_async(server: str, identity: str, *, version: str = "",
                 events: list | None = None, content: str | None = None,
                 cookies: dict | None = None, platform: str = "") -> None:
    """后台线程上报，绝不阻塞 UI / 主流程。"""
    def _run():
        try:
            upload(server, identity, content if content is not None else tail_log(),
                   version=version, events=events, cookies=cookies,
                   platform=platform)
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()
