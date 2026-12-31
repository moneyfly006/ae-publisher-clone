"""OpenAI 兼容 API 客户端：文本 / 图片。"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Iterable

import requests


# ---- 轻量缓存：模型/价格几分钟内复用，避免每次切页面都打网络 ----
_CACHE: dict = {}
_CACHE_LOCK = __import__("threading").Lock()
_CACHE_TTL = 300.0


def _cache_get(key: str):
    with _CACHE_LOCK:
        item = _CACHE.get(key)
    if not item:
        return None
    ts, value = item
    if __import__("time").time() - ts > _CACHE_TTL:
        return None
    return value


def _cache_put(key: str, value) -> None:
    with _CACHE_LOCK:
        _CACHE[key] = (__import__("time").time(), value)


def _pe(stage, action="", detail="", level="INFO", model="", cost=0.0, elapsed=0.0, product=""):
    """懒加载进度上报（避免与 services 包循环导入）。"""
    try:
        from .services.progress import emit as _emit
        _emit(stage, action, detail, level, model, cost, elapsed, product)
    except Exception:
        pass


class ApiError(RuntimeError):
    def __init__(self, message: str, status: int = 0, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body


_BALANCE_RE = __import__("re").compile(r"[¥￥]\s*([0-9]+(?:\.[0-9]+)?)\s*remaining")
# new-api 对 unlimited_quota 的 Key 在 /v1/dashboard/billing/subscription 里
# 固定返回这个“无限额度”占位值，不是真实余额。若直接减用量会显示成
# 接近一亿元的假余额（生产日志 2026-12-31）。
_UNLIMITED_BILLING_LIMIT = 100_000_000.0


def parse_balance(ex_or_msg) -> float | None:
    """从 'Not enough quota ... ¥0.075036 remaining' 里解析剩余余额。"""
    m = _BALANCE_RE.search(str(ex_or_msg))
    try:
        return float(m.group(1)) if m else None
    except Exception:
        return None


def classify_api_error(ex: Exception) -> str:
    """把 API 异常归成三类，供启动前预检决定是否阻断。

    - "auth"  : Key 无效/无权限 —— 一定跑不通，必须阻断
    - "quota" : 额度不足/限流   —— 一定跑不通，必须阻断
    - "other" : 网络抖动/服务端 5xx —— 可能瞬时，只告警不阻断
    """
    status = int(getattr(ex, "status", 0) or 0)
    msg = str(ex)
    low = msg.lower()
    if status in (401, 403) or "invalid token" in low or "unauthorized" in low:
        return "auth"
    if status in (402, 429) or "quota" in low or "额度" in msg or "balance" in low:
        return "quota"
    return "other"


def _image_item_url(item: dict) -> str:
    """兼容 /images 返回 url 或 b64_json（部分 gpt-image 渠道只返回 base64）。"""
    if not isinstance(item, dict):
        return ""
    url = str(item.get("url") or item.get("image_url") or "").strip()
    if url:
        return url
    raw = item.get("b64_json") or item.get("b64") or item.get("image_base64") or ""
    if not raw:
        return ""
    try:
        import base64
        import tempfile
        from pathlib import Path as _P
        text = str(raw)
        if text.startswith("data:"):
            text = text.split(",", 1)[-1]
        data = base64.b64decode(text)
        p = _P(tempfile.mkdtemp()) / "image-result.png"
        p.write_bytes(data)
        from .services.hosting import upload as _host_upload
        out = str(_host_upload(p) or "").strip()
        try:
            p.unlink(missing_ok=True)
        except Exception:
            pass
        return out
    except Exception:
        return ""


class ApiClient:
    def __init__(self, base: str, key: str, timeout: int = 180, session: requests.Session | None = None,
                 proxy: str = ""):
        self.base = base.rstrip("/")
        self.key = key.strip()
        try:
            self.timeout = float(timeout)
        except Exception:
            self.timeout = 180.0
        self.session = session or requests.Session()
        if proxy:
            self.session.proxies.update({"http": proxy, "https": proxy})
        # 模型不可用时的自动回退（主模型 -> 备用模型）
        self.fallback: dict[str, str] = {
            "qwen-image-3.0": "qwen-image-2.1-turbo",
            "qwen-image-2.1-turbo": "qwen-image-2.1-turbo",
            "z-image-turbo": "z-image-turbo",
            "deepseek-reasoner": "deepseek-chat",
            "deepseek-chat": "qwen-plus",
            "qwen3-vl-plus": "qwen-plus",
        }

    # ---------- 基础 ----------
    def _headers(self, extra: dict | None = None) -> dict:
        # Key 为空时不要发 "Bearer " 出去：服务端只会回 "Invalid token"，
        # 用户看不出是「没填 Key」还是「Key 过期」。这里直接给可操作的错误。
        if not self.key:
            raise ApiError("未配置 API Key：请在「设置 → API 配置」填写后再运行", 401, "")
        h = {"Authorization": f"Bearer {self.key}"}
        if extra:
            h.update(extra)
        return h

    def _url(self, path: str) -> str:
        return f"{self.base}{path if path.startswith('/') else '/' + path}"

    def models(self, force: bool = False) -> list[str]:
        key = f"models:{self.base}:{self.key[:8]}"
        cached = None if force else _cache_get(key)
        if cached is not None:
            return list(cached)
        r = self.session.get(self._url("/v1/models"), headers=self._headers(), timeout=30)
        if r.status_code >= 400:
            # 带上服务端原文，否则只剩 "获取模型失败: 401"，看不出是 Key 无效还是权限问题
            raise ApiError(f"获取模型失败({r.status_code}): {self._extract_error(r)}",
                           r.status_code, r.text[:300])
        out = [m.get("id", "") for m in r.json().get("data", [])]
        _cache_put(key, out)
        return out

    # ---------- 账务 ----------
    def billing_subscription(self) -> dict:
        r = self.session.get(self._url("/v1/dashboard/billing/subscription"),
                             headers=self._headers(), timeout=30)
        return r.json() if r.ok else {}

    def billing_usage(self, start: str = "2024-01-01", end: str = "2030-12-31") -> dict:
        r = self.session.get(self._url("/v1/dashboard/billing/usage"),
                             headers=self._headers(),
                             params={"start_date": start, "end_date": end}, timeout=30)
        return r.json() if r.ok else {}

    def balance(self) -> dict:
        sub = self.billing_subscription()
        use = self.billing_usage()
        for label, payload in (("额度", sub), ("用量", use)):
            if not isinstance(payload, dict) or not payload:
                raise ApiError(f"读取余额{label}接口失败：接口不可用或返回为空", 0, "")
            error = payload.get("error")
            if isinstance(error, dict) and error.get("message"):
                raise ApiError(f"读取余额{label}接口失败：{str(error.get('message'))[:120]}",
                               0, "")
        try:
            limit = float(sub["hard_limit_usd"])
            total_usage = float(use["total_usage"])
        except (KeyError, TypeError, ValueError) as ex:
            raise ApiError("余额接口返回格式不支持：缺少 hard_limit_usd / total_usage",
                           0, "") from ex
        if limit < 0 or total_usage < 0:
            raise ApiError("余额接口返回了负数，无法计算余额", 0, "")
        used = total_usage / 100.0
        if limit >= _UNLIMITED_BILLING_LIMIT - 0.01:
            # 哨兵值只代表“该 Token 不限额度”，不能减去用量当作账户余额。
            return {"limit": limit, "used": used, "remain": None,
                    "unlimited": True}
        return {"limit": limit, "used": used, "remain": max(0.0, limit - used),
                "unlimited": False}

    # ---------- 文本 ----------
    # 文本请求重试：AI 网关偶发 timeout/429/5xx；默认重试 2 次（指数退避）。
    RETRIES = 2
    RETRY_STATUS = (429, 500, 502, 503, 504, 520, 521, 522, 524)
    RETRY_EXCEPTIONS = (requests.exceptions.Timeout,
                        requests.exceptions.ConnectionError,
                        requests.exceptions.ChunkedEncodingError,
                        requests.exceptions.SSLError)

    def _retry_count(self) -> int:
        try:
            raw = str(os.environ.get("AURORA_AI_RETRIES", "") or "").strip()
            if raw:
                return max(0, min(5, int(raw)))
        except Exception:
            pass
        return max(0, int(getattr(self, "RETRIES", 2) or 0))

    def chat(self, model: str, messages: list[dict], temperature: float = 0.6, max_tokens: int = 2048) -> str:
        payload = {"model": model, "messages": messages,
                   "temperature": temperature, "max_tokens": max_tokens}
        attempts = self._retry_count()
        last_error: Exception | None = None
        for attempt in range(attempts + 1):
            try:
                r = self.session.post(
                    self._url("/v1/chat/completions"),
                    headers=self._headers({"Content-Type": "application/json"}),
                    data=json.dumps(payload).encode(),
                    timeout=self.timeout,
                )
            except self.RETRY_EXCEPTIONS as ex:  # 超时/连接中断：退避后重试
                last_error = ex
                if attempt < attempts:
                    time.sleep(min(4.0, 0.8 * (attempt + 1)))
                    continue
                raise ApiError(
                    "AI 请求失败（网络超时/连接异常，已重试 "
                    f"{attempt} 次）：{str(ex)[:120]}", 0, "") from ex
            if r.status_code >= 400:
                msg = self._extract_error(r)
                last_error = ApiError(msg, r.status_code, r.text[:500])
                if r.status_code in self.RETRY_STATUS and attempt < attempts:
                    time.sleep(min(4.0, 0.8 * (attempt + 1)))
                    continue
                raise last_error
            try:
                data = r.json()
            except Exception as ex:  # noqa: BLE001
                raise ApiError(f"AI 响应不是 JSON：{str(ex)[:80]}",
                               r.status_code, r.text[:300]) from ex
            return (data.get("choices") or [{}])[0].get("message", {}).get("content", "")
        raise ApiError(str(last_error or "AI 请求失败"))

    def pricing(self, force: bool = False) -> list[dict]:
        """公开价格表（无需鉴权，缓存 5 分钟）。"""
        key = f"pricing:{self.base}"
        cached = None if force else _cache_get(key)
        if cached is not None:
            return list(cached)
        try:
            r = self.session.get(self._url("/api/pricing"), timeout=20)
            data = (r.json() or {}).get("data") or []
            out = []
            for m in data:
                name = m.get("model_name") or ""
                if not name:
                    continue
                per_call = float(m.get("model_price") or 0)
                ratio = float(m.get("model_ratio") or 0)
                out.append({"model": name, "per_call": per_call, "ratio": ratio})
            _cache_put(key, out)
            return out
        except Exception:
            return []

    # ---------- 图片 ----------
    def images_edit(self, model: str, prompt: str, images: Iterable[Path | bytes],
                    size: str = "1024x1024", allow_fallback: bool = True) -> str:
        files = []
        _h = __import__("hashlib").sha256()
        _h.update(str(model).encode())
        _h.update(b"|")
        _h.update(str(prompt).encode())
        _h.update(b"|")
        _h.update(str(size).encode())
        for i, img in enumerate(images):
            if isinstance(img, Path):
                content = img.read_bytes()
                name = img.name
            else:
                content, name = img, f"image_{i}.png"
            _h.update(__import__("hashlib").sha256(content).digest())
            files.append(("image", (name, content, "image/png")))
        data = {"model": model, "prompt": prompt, "size": size, "n": "1"}
        # 幂等键：同一张图 + 同一提示词的重试会命中网关缓存，不会重复扣费
        _ih = __import__("hashlib").sha256()
        _ih.update(str(self.key or "")[:32].encode())
        _ih.update(_h.digest())
        headers = dict(self._headers())
        headers["Idempotency-Key"] = "ae-" + _ih.hexdigest()[:48]
        _t0 = __import__("time").time()
        r = self.session.post(
            self._url("/v1/images/edits"),
            headers=headers,
            data=data,
            files=files,
            timeout=self.timeout,
        )
        _pe("API", "POST /v1/images/edits", f"HTTP {r.status_code} · {len(files)} 张图",
            "OK" if r.status_code < 400 else "ERROR", model, 0.0,
            __import__("time").time() - _t0)
        if r.status_code >= 400:
            msg = self._extract_error(r)
            alt = self._fallback_for(model, "image") if allow_fallback else None
            if alt and self._is_model_missing(msg):
                data["model"] = alt
                r2 = self.session.post(self._url("/v1/images/edits"), headers=self._headers(),
                                       data=data, files=files, timeout=self.timeout)
                if r2.status_code < 400:
                    arr2 = r2.json().get("data") or []
                    if arr2:
                        return _image_item_url(arr2[0])
            raise ApiError(msg, r.status_code, r.text[:500])
        arr = r.json().get("data") or []
        if not arr:
            raise ApiError("图片接口未返回结果", r.status_code, r.text[:300])
        out = _image_item_url(arr[0])
        if not out:
            raise ApiError("图片接口返回成功，但没有 url/b64_json 图片数据",
                           r.status_code, r.text[:300])
        return out

    def _idem_key(self, *parts: str) -> str:
        """稳定的幂等键：同一请求重试/重跑命中网关缓存，不重复扣费。"""
        import hashlib as _hl
        h = _hl.sha256()
        h.update(str(self.key or "")[:32].encode())
        for part in parts:
            h.update(b"|")
            h.update(str(part).encode())
        return "ae-" + h.hexdigest()[:48]

    def images_generate(self, model: str, prompt: str, size: str = "1024x1024", n: int = 1,
                        allow_fallback: bool = True) -> str:
        payload = {"model": model, "prompt": prompt, "size": size, "n": max(1, int(n))}
        _t0 = __import__("time").time()
        r = self.session.post(
            self._url("/v1/images/generations"),
            headers=self._headers({"Content-Type": "application/json",
                                   "Idempotency-Key": self._idem_key(
                                       "gen", model, prompt, size, str(n))}),
            data=json.dumps(payload).encode(),
            timeout=self.timeout,
        )
        _pe("API", "POST /v1/images/generations", f"HTTP {r.status_code} · n={n}",
            "OK" if r.status_code < 400 else "ERROR", model, 0.0,
            __import__("time").time() - _t0)
        if r.status_code >= 400:
            msg = self._extract_error(r)
            alt = self._fallback_for(model, "image") if allow_fallback else None
            if alt and self._is_model_missing(msg):
                payload["model"] = alt
                r2 = self.session.post(self._url("/v1/images/generations"),
                                       headers=self._headers({"Content-Type": "application/json"}),
                                       data=json.dumps(payload).encode(), timeout=self.timeout)
                if r2.status_code < 400:
                    arr2 = r2.json().get("data") or []
                    if arr2:
                        return _image_item_url(arr2[0])
            raise ApiError(msg, r.status_code, r.text[:500])
        arr = r.json().get("data") or []
        if not arr:
            raise ApiError("图片接口未返回结果", r.status_code, r.text[:300])
        out = _image_item_url(arr[0])
        if not out:
            raise ApiError("图片接口返回成功，但没有 url/b64_json 图片数据",
                           r.status_code, r.text[:300])
        return out

    @staticmethod
    def _is_model_missing(msg: str) -> bool:
        low = (msg or "").lower()
        return any(k in low for k in ("model_not_found", "no available channel", "model not found",
                                      "does not exist", "无可用渠道", "模型不存在", "invalid model"))

    def _fallback_for(self, model: str, kind: str = "image") -> str | None:
        alt = self.fallback.get(model)
        if not alt or alt == model:
            alt = "qwen-image-2.1-turbo" if kind == "image" else "qwen-plus"
        return alt if alt != model else None

    @staticmethod
    def _extract_error(r: requests.Response) -> str:
        try:
            j = r.json()
            err = j.get("error")
            if isinstance(err, dict):
                return err.get("message") or str(err)
            if isinstance(err, str):
                return err
            return j.get("message") or f"HTTP {r.status_code}"
        except Exception:
            return f"HTTP {r.status_code}"
