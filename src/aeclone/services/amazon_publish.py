"""Amazon 刊登保存收口（真实写入的唯一入口）。

安全边界（docs §7）
------------------
- ``AURORA_NO_SAVE`` / ``AURORA_TEST`` 存在 → 直接拒绝（RuntimeError）；
- ``core.guard.require(cfg)`` 授权校验（``AURORA_SKIP_LICENSE=1`` 放行，测试用）；
- 保存前校验 issues 非空且 ``allow_invalid=False`` → 拒绝（ValueError）；
- 真正写只有 ``AmazonClient.save_product``（ZIP: amazonSave.txt + multipart file/op）。

UI 与 ``amazon_pipeline.run_amazon_product(dry_run=False)`` 都必须走这里。
"""
from __future__ import annotations

import os

from ..integrations.amazon import AmazonClient, AmazonError

OP_SAVE = "1"           # 保存（采集箱内保存/编辑）
OP_PUBLISH = "2"        # 保存并发布（v1 不测）
OP_MOVE_PENDING = "3"   # 保存并移入待发布
OP_HANDLED = (OP_SAVE, OP_MOVE_PENDING, OP_PUBLISH)


def _cfg_value(cfg, key: str, default=None):
    """cfg 可能是 AppConfig、dict 或 None（测试/脚本）。"""
    if cfg is None:
        return default
    if isinstance(cfg, dict):
        return cfg.get(key, default)
    return getattr(cfg, key, default)


def _normalize_cookies(raw) -> dict:
    """Cookie 可能是「a=1; b=2」字符串、带 Cookie: 前缀的整行或 dict，统一成 dict。"""
    from ..integrations.cookie_parse import normalize_cookie
    return normalize_cookie(raw)


def _browser_cookies() -> dict:
    """本机浏览器兜底（已登录的店小秘/Chrome）。"""
    try:
        from ..integrations.chrome_cookies import read_cookies
        ck = read_cookies("chrome", "dianxiaomi.com") or {}
        if ck:
            return {str(k): str(v) for k, v in ck.items()}
    except Exception:
        pass
    try:
        from ..integrations.browser_cookies import read_best
        src = read_best("dianxiaomi.com")
        if src.ok and src.cookies:
            return {str(k): str(v) for k, v in src.cookies.items()}
    except Exception:
        pass
    return {}


def make_client(cfg) -> AmazonClient:
    """Cookie 顺序：cfg.amazon_cookies → cfg.manual_cookies → 本机浏览器。"""
    raw = _normalize_cookies(_cfg_value(cfg, "amazon_cookies", "") or "")
    if not raw:
        raw = _normalize_cookies(_cfg_value(cfg, "manual_cookies", None) or {})
    if not raw:
        raw = _browser_cookies()
    if not raw:
        raise RuntimeError(
            "没有 Amazon/店小秘 Cookie：请在「Amazon 刊登」粘贴 Cookie，"
            "或在「店铺与登录」读取/粘贴店小秘 Cookie")
    return AmazonClient(raw)


def _forced_preview() -> bool:
    """验收/测试模式（AURORA_NO_SAVE / AURORA_TEST）禁止真实写入。"""
    return bool(os.environ.get("AURORA_NO_SAVE") or os.environ.get("AURORA_TEST"))


def _require_license(cfg) -> None:
    """真实保存前的核心层授权校验（AURORA_SKIP_LICENSE=1 由 guard 内部放行）。"""
    from ..core.guard import require as _require
    _require(cfg)



# ---------------- 类目失效自动修复 ----------------
_CATEGORY_STALE_HINTS = (
    "分类结构有更新", "重新选择分类", "类目路径不存在", "分类不存在",
    "类目已失效", "category path", "categoryPath", "类目结构",
)


def _category_keywords(title: str, limit: int = 3) -> list[str]:
    import re as _re
    words = _re.findall(r"[A-Za-z][A-Za-z0-9\-]{2,}", str(title or ""))
    stop = {
        "the", "and", "for", "with", "your", "our", "new", "set", "pack", "inch",
        "inches", "pcs", "piece", "pieces", "outdoor", "indoor", "custom",
        "customized", "large", "small", "mini", "high", "quality", "product",
        "products", "item", "items", "home", "garden", "amazon", "prime",
        "free", "shipping", "hot", "sale", "best", "good", "easy",
    }
    out: list[str] = []
    for w in words:
        if w.lower() not in stop and w not in out:
            out.append(w)
    return out[:limit]


def _node_title_score(node: dict, title_l: str) -> int:
    """类目名/类目路径与标题的匹配分：按命中单词长度加权。

    真实搜索接口按单关键词返回大量无关末级类目（搜 "Gas" 会先返回 Gas Caps），
    只看 categoryName 会把标题误配到「Backpack Handbags」。这里：
    - 类目名命中权重 ×2（必须命中类目名，否则 0 分）；
    - 类目路径（Patio, Lawn & Garden/Sprayers & Accessories 等）命中权重 ×1；
    - 整个类目名出现在标题里额外 +6；只命中 gas 这类 3 字母泛词直接 0 分。
    """
    import re as _re
    name = str(node.get("categoryName") or node.get("chineseName") or "").lower()
    path = str(node.get("nodePath") or node.get("path") or "").lower()

    def _tokens(text: str) -> set[str]:
        return {t for t in _re.findall(r"[a-z][a-z0-9\-]{2,}", text)}

    def _hit(tokens: set[str]) -> set[str]:
        return {t for t in tokens
                if _re.search(r"(?<![a-z0-9])" + _re.escape(t) + r"s?(?![a-z0-9])", title_l)}

    name_toks = _tokens(name)
    matched_name = _hit(name_toks)
    if not matched_name:
        return 0
    matched_path = _hit(_tokens(path) - name_toks)
    score = 2 * sum(len(t) for t in matched_name) + sum(len(t) for t in matched_path)
    plain = _re.sub(r"[^a-z0-9 ]+", " ", name).strip()
    if plain and plain in title_l:
        score += 6
    if max(len(t) for t in matched_name) < 4 and score < 10:
        return 0
    return score


def recover_category(client, site_code: str, title: str) -> dict:
    """按标题关键词搜索 Amazon 末级类目，返回最匹配节点（best-effort）。"""
    from ..integrations.amazon import is_leaf_category
    site = str(site_code or "").strip()
    if not site:
        return {}
    kws = _category_keywords(title)
    # 关键词按长度从长到短（越具体越优先），再补组合词
    ordered = sorted(kws, key=len, reverse=True)
    queries = list(ordered)
    queries += [" ".join(ordered[i:i + 2]) for i in range(max(0, len(ordered) - 1))]
    title_l = str(title or "").lower()
    best: dict = {}
    best_score = 0
    for q in queries:
        try:
            rows = client.search_categories(site, q) or []
        except Exception:
            continue
        for node in rows:
            if not isinstance(node, dict) or not is_leaf_category(node):
                continue
            sc = _node_title_score(node, title_l)
            if sc > best_score:
                best, best_score = node, sc
        if best_score >= 12:      # 已经很具体，不再继续搜
            break
    return best


def recover_category_by_id(client, site_code: str, category_id: str,
                           path: str = "") -> dict:
    """按原类目 id 找平台最新的 nodePath（Amazon 重组类目后路径会变）。

    比按标题猜类目可靠：只要原 categoryId 还存在于搜索结果里，就用它的新
    nodePath 重建 categoryBrowsePath，避免把「Sprayers」猜成「Backpack Handbags」。
    """
    import re as _re
    from ..integrations.amazon import is_leaf_category
    cid = str(category_id or "").strip()
    site = str(site_code or "").strip()
    if not cid or not site:
        return {}
    labels: list[str] = []
    for seg in reversed(str(path or "").split("/")):
        seg = _re.sub(r"\([^)]*\)", "", str(seg)).strip()
        if seg and seg not in labels:
            labels.append(seg)
    for label in labels:
        try:
            rows = client.search_categories(site, label) or []
        except Exception:
            continue
        for node in rows:
            if not isinstance(node, dict):
                continue
            if str(node.get("categoryId") or node.get("id") or "") != cid:
                continue
            if is_leaf_category(node):
                return node
    return {}


def _category_payload_from_node(payload: dict, node: dict) -> dict | None:
    from ..integrations.amazon import category_node_path
    try:
        path = category_node_path(node) or ""
        cid = str(node.get("categoryId") or node.get("id") or "").strip()
        if not path or not cid:
            return None
        out = dict(payload)
        out["categoryId"] = cid
        out["categoryBrowsePath"] = path
        if out.get("fullCid") and not str(out["fullCid"]).startswith(cid):
            out["fullCid"] = cid
        return out
    except Exception:
        return None


def repair_category_payload(client, payload: dict) -> dict | None:
    """保存报「分类结构更新/重新选择分类」后，重新解析类目并返回新 payload。"""
    try:
        from .amazon_prompts import site_meta
        mp = str(payload.get("marketPlaceId") or "")
        site_code = str((site_meta(mp) or {}).get("code") or "")
        if not site_code:
            return None
        title = str(payload.get("title") or "")
        # 先按原 categoryId 找最新 nodePath；只有没 id 时才按标题搜索兜底。
        node = recover_category_by_id(
            client, site_code, str(payload.get("categoryId") or ""),
            str(payload.get("categoryBrowsePath") or ""))
        if not node and not str(payload.get("categoryId") or "").strip():
            node = recover_category(client, site_code, title)
        if not node:
            return None
        return _category_payload_from_node(payload, node)
    except Exception:
        return None



def save_to_amazon(product_id, cfg, overrides=None, allow_invalid=False,
                   op=OP_SAVE, client=None, before_submit=None) -> dict:
    """执行 Amazon 保存；返回 ``{"result","issues","warnings","payload","product_id"}``。

    这是所有真实写入的唯一收口：预演/验收环境、授权不通过、校验 issues 都会在这里拦住。

    ``client`` 非空时**必须使用传入的客户端**（测试/脚本注入桩），不得再调 ``make_client``；
    这样 pipeline 把步骤①创建的 client 传下来后，不会再新建真实客户端。
    """
    if _forced_preview():
        raise RuntimeError("当前是预演/验收模式（AURORA_NO_SAVE/AURORA_TEST），已拒绝真实保存")
    _require_license(cfg)
    pid = str(product_id or "").strip()
    if not pid:
        raise ValueError("缺少 product_id")
    op = str(op or OP_SAVE)
    if op not in OP_HANDLED:
        raise ValueError(f"未知操作 op={op}（v1 仅支持 1/2/3）")

    c = client if client is not None else make_client(cfg)
    # 延迟 import：避免 amazon_pipeline ↔ amazon_publish 模块级循环依赖
    from .amazon_pipeline import prepare_save
    detail, payload, issues, warnings = prepare_save(pid, cfg, overrides, client=c, op=op)
    if issues and not allow_invalid:
        raise ValueError("保存前校验未通过：" + "；".join(issues))
    from .image_preflight import preflight_field
    _img_errors = preflight_field(payload, "mainImage", ";", client=c)
    if _img_errors:
        raise ValueError("；".join(_img_errors))
    if before_submit:
        before_submit()
    try:
        result = c.save_product(payload, op=op)
    except AmazonError as exc:
        # 类目结构被平台更新（实测「您选择的分类结构有更新或者该分类下还有子分类，
        # 请重新选择分类!」）：按标题重新搜索末级类目，自动重试一次保存。
        _msg = str(exc)
        if any(h in _msg for h in _CATEGORY_STALE_HINTS):
            repaired = repair_category_payload(c, payload)
            if repaired is not None:
                payload = repaired
                try:
                    result = c.save_product(payload, op=op)
                except AmazonError:
                    raise
                warnings.append("保存时类目结构已更新，已自动换用有效类目并重试成功")
            else:
                raise
        else:
            raise
    except Exception as exc:  # noqa: BLE001
        raise AmazonError(f"保存失败：{str(exc)[:200]}") from exc
    # Amazon 的 add.json 在 op=3 时只保存、不会真正移动状态；必须调用独立接口。
    if op == OP_MOVE_PENDING and hasattr(c, "move_to_pending"):
        try:
            moved = c.move_to_pending(str(payload.get("id") or pid),
                                      str(payload.get("shopId") or ""))
        except Exception as exc:  # noqa: BLE001
            raise AmazonError(f"保存成功但移入待发布失败：{str(exc)[:250]}") from exc
        if isinstance(moved, dict) and moved.get("code") not in (None, 0, "0"):
            raise AmazonError("移入待发布失败：" + str(moved.get("msg") or moved)[:250])
    return {
        "result": result,
        "issues": list(issues),
        "warnings": list(warnings),
        "payload": payload,
        "product_id": str(payload.get("id") or pid),
        "op": op,
    }


__all__ = [
    "OP_SAVE", "OP_PUBLISH", "OP_MOVE_PENDING", "OP_HANDLED",
    "make_client", "save_to_amazon", "AmazonClient", "AmazonError",
]
