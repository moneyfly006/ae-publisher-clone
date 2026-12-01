"""add.json 保存接口的直接 API 保存（绕开 DOM 模拟）。

逆向成果（docs/ADD-JSON-REVERSE-NOTES.md）：
- 传输：multipart/form-data，字段 `file` = ZIP 压缩包，内含 `smtEditSave.txt`
  （内容 = JSON.stringify(payload)）。
- payload：60 个扁平键，本质是 edit.json 商品对象的"提交形态"。
- 属性格式：系统属性 {attrNameId, attrValueId}；自定义属性 {attrName, attrValue}。
"""
from __future__ import annotations

import json
from copy import deepcopy

# 保存动作 → op 值（逆向自 add.js 按钮 onClick）：
#   保存 L(1)=1 / 立即发布 key=2 / 保存并移入待发布 L(3)=3 / 更新=4 / 定时发布 key=5
OP_MAP = {"save_only": 1, "publish": 2, "save_to_waiting": 3}


# 系统属性：从模板产品合并到目标时必须带 attrNameId/attrValueId（不能只靠名字）
SYSTEM_ATTR_NAMES = {
    "Brand Name": "品牌",
    "Origin": "产地",
    "Charge Status": "是否带电",
    "High-concerned chemical": "高关注化学品",
    # 与平台字段规范一致：type / model / condition 也是站点系统属性，
    # 自定义属性里出现同名（含同义词）要删除，否则与系统属性重复导致保存失败
    "Type": "类型",
    "Model Number": "型号",
    "Condition": "成色",
    "Certification": "认证",
    # 店小秘把部分类目属性按英文名做重名检查（报 catProperty:Product Attr），
    # 采集属性里的 "Weight" 会撞上系统属性 "Product Attr" 的英文名。
    "Weight": "重量",
    "Product Attr": "产品属性",
    "Product Attribute": "产品属性",
}

# payload 里与 edit.json 一一对应的字段
_DIRECT_KEYS = [
    "shopId", "categoryId", "subject", "sourceUrl", "groupId", "groupIds",
    "imageURLs", "extraImages", "marketImg1", "marketImg2",
    "productMinPrice", "productMaxPrice", "aeopAeProductSKUs",
    "cspVideoId", "videoUrl", "aeopAEMultimedia", "installVideoId", "productManual",
    "bulkOrder", "bulkDiscount", "dropshipDiscount", "productUnit", "packageType", "lotNum",
    "originalBox", "cargoPrice",
    "deliveryTime", "wsValidNum", "reduceStrategy", "ladderPriceListJson",
    "aeopNationalQuoteConfiguration", "sizeChartIdListJson", "sizechartId",
    "detail", "mobileDetail", "grossWeight", "packageLength", "packageWidth",
    "packageHeight", "baseUnit", "addUnit", "addWeight", "isPackSell",
    "specialProductTypeList", "freightTemplateId", "promiseTemplateId",
    "shippingTempateName", "freightTemplateIsAi", "hsCode",
    "aeopQualificationStructList", "manufactureId", "msrEuId", "msrTrId",
    "submitEuQualification", "taxType", "productType", "nationalPriceMode",
]


def _props_of(product: dict) -> list[dict]:
    """把 edit.json 的 aeopAeProductPropertys（可能是 JSON 字符串）转成 list。"""
    raw = product.get("aeopAeProductPropertys") or "[]"
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return []
    return raw if isinstance(raw, list) else []


# 属性名归一化 + 同义词：用来判断「自定义属性」是否和「系统属性」重复
_ATTR_SYNONYMS = {
    "place of origin": "origin",
    "country of origin": "origin",
    "origin place": "origin",
    "brand": "brand name",
    "brands": "brand name",
    "gross weight": "weight",
    "item weight": "weight",
    "product weight": "weight",
    "net weight": "weight",
    "package weight": "weight",
    "weight kg": "weight",
    "product type": "type",
    "item type": "type",
    "product name": "name",
    "model number": "model",
    "warranty duration": "warranty",
}
_ATTR_PREFIX = ("product ", "item ", "custom ", "the ")
# 店小秘返回的属性经常只有 id 没有名字，这里补上常见系统属性名，
# 否则「自定义属性重名」判断会失效、系统属性也不会被提交
_TPL_ATTR_NAMES = {
    "2": "Brand Name",
    "219": "Origin",
    "400074001": "Charge Status",
    "400000603": "High-concerned chemical",
}


def _norm_attr_name(name: str) -> str:
    """属性名归一化：小写、去标点/单位、去复数、去前缀、同义词归并。"""
    import re as _re
    t = str(name or "").strip().lower()
    t = _re.sub(r"[^a-z0-9 ]+", " ", t)
    t = _re.sub(r"\s+", " ", t).strip()
    for pre in _ATTR_PREFIX:
        if t.startswith(pre):
            t = t[len(pre):]
    # 去掉结尾的 (kg)/(mm) 之类
    t = _re.sub(r"\s*\([^)]*\)\s*$", "", t).strip()
    if t.endswith("s") and not t.endswith("ss"):
        t = t[:-1]
    return _ATTR_SYNONYMS.get(t, t)


def relaxed_payload(payload: dict, level: int, template: dict | None = None) -> dict:
    """在「保存失败！」(店小秘的笼统错误) 时，逐级放宽 payload。

    店小秘对属性/SKU 维度与类目不匹配时只回一句「保存失败！」，
    所以失败后依次尝试更保守的结构：
      level=1：属性只保留模板的系统属性 + 纯自定义属性；SKU id 清空
      level=2：属性只保留模板的系统属性；SKU 属性也清空
    """
    import copy as _copy
    import json as _json
    q = _copy.deepcopy(payload)

    # 模板里的有效系统属性
    tpl_sys = []
    if template is not None:
        raw = template.get("aeopAeProductPropertys")
        try:
            arr = _json.loads(raw) if isinstance(raw, str) else (raw or [])
        except Exception:
            arr = []
        for a in arr:
            if not isinstance(a, dict):
                continue
            nid, vid = a.get("attrNameId"), a.get("attrValueId")
            if nid in (None, "", "-1", 0) or vid in (None, "", "None", "null", "-1", 0):
                continue
            tpl_sys.append({"attrNameId": str(nid), "attrValueId": str(vid)})

    # 属性
    try:
        cur = _json.loads(q.get("aeopAeProductPropertys") or "[]")
    except Exception:
        cur = []
    if level >= 2:
        q["aeopAeProductPropertys"] = _json.dumps(tpl_sys, ensure_ascii=False)
    else:
        kept = []
        for a in cur:
            if not isinstance(a, dict):
                continue
            if "attrNameId" in a:            # 系统属性：只保留模板里有的
                if any(str(a.get("attrNameId")) == x["attrNameId"] and
                       str(a.get("attrValueId")) == x["attrValueId"] for x in tpl_sys):
                    kept.append(a)
            elif "attrName" in a:            # 纯自定义属性
                kept.append(a)
        for x in tpl_sys:
            if not any(str(a.get("attrNameId")) == x["attrNameId"] for a in kept):
                kept.insert(0, x)
        q["aeopAeProductPropertys"] = _json.dumps(kept, ensure_ascii=False)

    # SKU：清空 id（避免引用旧类目的 SKU 维度），level=2 连属性一起清
    try:
        sk = _json.loads(q.get("aeopAeProductSKUs") or "[]")
    except Exception:
        sk = []
    for s2 in sk:
        if not isinstance(s2, dict):
            continue
        s2["id"] = ""
        if level >= 2:
            s2["aeopSKUProperty"] = []
    q["aeopAeProductSKUs"] = _json.dumps(sk, ensure_ascii=False)
    return q

def mobile_detail_ok(md) -> bool:
    """判断已有 mobileDetail 是否可用。

    历史 bug 会把详情里的 CSS 当成正文塞进去（content 里出现 `#xx .yy{...}`），
    这种必须重生成，否则保存/发布会失败。
    """
    if md in (None, ""):
        return False
    try:
        d = json.loads(md) if isinstance(md, str) else md
    except Exception:
        return False
    mods = (d or {}).get("moduleList")
    if not isinstance(mods, list) or not mods:
        return False
    for m in mods:
        if not isinstance(m, dict):
            return False
        if m.get("type") == "text":
            for t in (m.get("texts") or []):
                c = str((t or {}).get("content") or "")
                # 典型的 CSS 片段特征
                if ("{" in c and "}" in c) or "magic-" in c or "#detail_decorate" in c:
                    return False
    return True


def _valid_attr_id(v) -> bool:
    """属性 id 是否「真的有效」。

    店小秘里 -1 / None / "None" / "null" / 0 都表示「没有这个 id」，
    当成系统属性提交会报 null#attr_value_id。
    """
    if v is None:
        return False
    s = str(v).strip().lower()
    return s not in ("", "none", "null", "-1", "0")


def _drop_names(cfg) -> set[str]:
    """用户配置的「强制删除自定义属性」名单（逗号/空格分隔，归一化）。"""
    raw = str(getattr(cfg, "custom_attr_drop", "") or "")
    parts = [x for x in __import__("re").split(r"[,，;；\s]+", raw) if x]
    return {_norm_attr_name(x) for x in parts if _norm_attr_name(x)}


_ATTR_SPECIAL_MAP = {
    "㎡": "m2", "m²": "m2", "≤": "<=", "≥": ">=", "‰": "%%", "±": "+/-",
    "℃": "C", "℉": "F", "Μ": "M", "Ω": "ohm", "µ": "u", "é": "e",
    "×": "x", "÷": "/", "—": "-", "–": "-", "“": '"', "”": '"',
}


def sanitize_attr_value(value) -> str:
    """自定义属性值只允许平台接受的英文字母/数字/常见符号（实测 isv.7011012）。

    平台错误：「【产品属性-自定义属性】中不允许使用特殊字符，请用英文字母和数字 ㎡≤≥‰±℃℉ΜΩé」。
    常见单位先做语义替换（㎡→m2、≤→<=），其余非 ASCII 字符删除并压缩空白。
    """
    import re as _re
    s = str(value if value is not None else "")
    # NBSP/零宽字符平台同样不接受（实测 Local Service\xa0Location）
    s = s.replace("\xa0", " ").replace("\u200b", "").replace("\u200c", "").replace("\u200d", "")
    for _a, _b in _ATTR_SPECIAL_MAP.items():
        s = s.replace(_a, _b)
    s = _re.sub(r"[^A-Za-z0-9 .,:;/()\[\]{}#%+\-_*&@!?='\"<>]", "", s)
    return _re.sub(r"\s{2,}", " ", s).strip()


def to_submit_props(product: dict, template: dict | None = None,
                    custom_attributes: list | None = None,
                    drop_names: set[str] | None = None) -> list[dict]:
    """生成保存用的属性数组。

    - 系统属性（attrNameId/attrValueId 都有效）→ {attrNameId, attrValueId}
    - 其余（含 attrNameId = -1 的自定义属性）→ {attrName, attrValue}
    - 自动删除：自定义属性里与系统属性重名的项
    - 自动过滤：id 为 -1/None/"None"/null 的脏属性
    """
    def _bad_value(v: str) -> bool:
        return str(v or "").strip().upper() in ("", "NONE", "NULL")

    # 模板里的「真系统属性」：id 有效才算
    system_names: set[str] = {_norm_attr_name(k) for k in SYSTEM_ATTR_NAMES}
    template_system: dict[str, dict] = {}
    if template is not None:
        for a in _props_of(template):
            nid = a.get("attrNameId")
            vid = a.get("attrValueId")
            if not (_valid_attr_id(nid) and _valid_attr_id(vid)):
                continue
            _nm = str(a.get("attrName") or "").strip() or _TPL_ATTR_NAMES.get(str(nid), "")
            _key = _norm_attr_name(_nm) if _nm else f"id:{nid}"
            template_system[_key] = a
            if _nm:
                system_names.add(_key)

    out: list[dict] = []
    seen_system: set[str] = set()
    seen_system_ids: set[str] = set()    # 系统属性按 attrNameId 去重（平台按 id 判重）
    seen_custom: set[str] = set()        # 自定义属性名（归一化）→ 同名去重
    have_names: set[str] = set()

    # 预扫目标自己的系统属性（有效 id）：把名字（含 id→名称兜底）加入 system_names，
    # 这样后面处理自定义属性时，凡与目标系统属性重名（含同义词）都会被删除。
    # 否则自定义 "Type" / "Model Number" 等会和系统属性重复，导致保存失败。
    for a in _props_of(product):
        _nid = a.get("attrNameId")
        _vid = a.get("attrValueId")
        if not (_valid_attr_id(_nid) and _valid_attr_id(_vid)):
            continue
        _nm = str(a.get("attrName") or "").strip() or _TPL_ATTR_NAMES.get(str(_nid), "")
        if _nm:
            system_names.add(_norm_attr_name(_nm))

    # 目标自己的属性
    for a in _props_of(product):
        name = str(a.get("attrName") or "").strip()
        name_id = a.get("attrNameId")
        value_id = a.get("attrValueId")
        value = str(a.get("attrValue") or "").strip()

        # ① id 都有效 → 系统属性（即使没有 attrName 也按 id 提交，不再丢弃）
        if _valid_attr_id(name_id) and _valid_attr_id(value_id):
            _nm = name or _TPL_ATTR_NAMES.get(str(name_id), "")
            _key = _norm_attr_name(_nm) if _nm else f"id:{name_id}"
            _idk = str(name_id)
            # 同一个 attrNameId 只能出现一次：平台报 7010040
            # "Property value is duplicated"（Certification[348] 重复出现就是这么来的）
            if _key not in seen_system and _idk not in seen_system_ids:
                out.append({"attrNameId": str(name_id), "attrValueId": str(value_id)})
                seen_system.add(_key)
                seen_system_ids.add(_idk)
            if name:
                have_names.add(name)
            continue
        # ② 无有效 id → 自定义属性（名字叫 "None"/空 的丢弃）
        if _bad_value(name) or _bad_value(value):
            continue
        _ck = _norm_attr_name(name)
        if drop_names and _ck in drop_names:
            continue                      # 用户指定的「强制删除」名单
        if _ck in system_names:
            continue                      # 与系统属性重名（含同义词）→ 删除
        if _ck in seen_custom:
            continue                      # 两个自定义属性同名 → 只保留第一个（CHK_CUSTOM_PROP_NAME）
        seen_custom.add(_ck)
        out.append({"attrName": name, "attrValue": sanitize_attr_value(value)})
        have_names.add(name)

    # 模板系统属性：目标缺的才补（只补 id 有效的）
    for ln, a in template_system.items():
        _tid = str(a.get("attrNameId"))
        if ln in seen_system or _tid in seen_system_ids:
            continue
        out.insert(0, {"attrNameId": _tid, "attrValueId": str(a.get("attrValueId"))})
        seen_system.add(ln)
        seen_system_ids.add(_tid)

    # 用户手动追加的自定义属性
    for c in (custom_attributes or []):
        if isinstance(c, str) and "=" in c:
            _n, _v = c.split("=", 1)
            _n, _v = _n.strip(), _v.strip()
            _ck = _norm_attr_name(_n) if _n else ""
            if (_n and _v and _ck and _ck not in seen_custom
                    and not (drop_names and _ck in drop_names)
                    and _ck not in system_names and _n not in have_names):
                out.append({"attrName": _n, "attrValue": sanitize_attr_value(_v)})
                have_names.add(_n)
                seen_custom.add(_ck)
    return out


def validate_sku_combinations(skus: list[dict]) -> None:
    """Reject duplicate variant specifications without silently deleting saleable rows."""
    seen = {}
    for index, sku in enumerate(skus):
        properties = sku.get("aeopSKUProperty") or []
        combination = tuple(sorted(tuple(str(prop.get(key) or "") for key in
            ("skuPropertyId", "propertyValueId", "propertyValueDefinitionName", "parentPropertyId",
             "parentValueId", "plug_parent_property_id", "plug_parent_value_id"))
            for prop in properties if isinstance(prop, dict)))
        if not combination:
            continue
        code = str(sku.get("skuCode") or sku.get("original_sku") or sku.get("sku") or index + 1)
        if combination in seen:
            raise ValueError(f"SKU {seen[combination]} 与 {code} 的规格属性组合重复；请恢复各SKU真实规格，本次未合并或删除变种")
        seen[combination] = code


def merge_skus(product: dict, template: dict | None) -> list[dict]:
    """把目标 SKU 缺失的字段（originalBox/logisticAttrList/specialProductTypeList）
    从模板 SKU 补上。"""
    raw = product.get("aeopAeProductSKUs")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = []
    skus = raw if isinstance(raw, list) else []
    tpl_skus = None
    if template is not None:
        tr = template.get("aeopAeProductSKUs")
        if isinstance(tr, str):
            try:
                tr = json.loads(tr)
            except Exception:
                tr = []
        tpl_skus = (tr or [])[0] if isinstance(tr, list) and tr else None

    out = []
    # 选了模板商品后，物流/运费模板以模板为准；
    # 但模板商品与目标商品不在同一店铺时，模板的运费模板 id 在目标店铺无效，不能套用。
    _prod_shop = str((product or {}).get("shopId") or "").strip()
    _tpl_shop = str((template or {}).get("shopId") or "").strip() if template else ""
    _cross_shop = bool(_prod_shop and _tpl_shop and _prod_shop != _tpl_shop)
    _tpl_freight = "" if _cross_shop else str((template or {}).get("freightTemplateId") or "").strip() if template else ""
    if not _tpl_freight and tpl_skus and not _cross_shop:
        _tpl_freight = str(tpl_skus.get("freightTemplateId") or "").strip()
    _prod_freight = _tpl_freight or str((product or {}).get("freightTemplateId") or "").strip()
    if not _prod_freight and template is not None and not _cross_shop:
        _prod_freight = str((template or {}).get("freightTemplateId") or "").strip()
    for sku in skus:
        s = deepcopy(sku)
        # 脏值过滤：采集数据里常见 "<none>" 字符串，店小秘会把它当成无效 SKU id，
        # 报 isv.13CHK_SKU_FREIGHT_TEMPLATE_NULL（"Please edit SKU's product information"）
        for k in ("id", "skuId", "productId"):
            v = str(s.get(k) or "").strip()
            if v.lower() in ("<none>", "none", "null", "undefined"):
                s.pop(k, None)
        if tpl_skus:
            for k in ("originalBox", "logisticAttrList", "specialProductTypeList"):
                if s.get(k) in (None, "", []) and tpl_skus.get(k) not in (None, "", []):
                    s[k] = deepcopy(tpl_skus[k])
        # SKU 级运费模板：选了模板时强制沿用模板；否则商品级 → 模板商品级 → 模板 SKU 级。
        # 缺了平台就报 CHK_SKU_FREIGHT_TEMPLATE_NULL（采集商品常见的坑）。
        if _tpl_freight:
            s["freightTemplateId"] = _tpl_freight
        elif not str(s.get("freightTemplateId") or "").strip():
            _f = _prod_freight
            if not _f and tpl_skus:
                _f = str(tpl_skus.get("freightTemplateId") or "").strip()
            if _f:
                s["freightTemplateId"] = _f
        out.append(s)

    # SKU id 修复：采集数据的 id 常是 "<none>"，店小秘不认（报
    # CHK_SKU_FREIGHT_TEMPLATE_NULL / "Please edit SKU's product information"）。
    # 用模板 SKU 的有效 id 按顺序补上（实测 code:0 Successful）。
    tpl_ids = []
    tr2 = None
    if template is not None:
        tr2 = template.get("aeopAeProductSKUs")
        if isinstance(tr2, str):
            try:
                tr2 = json.loads(tr2)
            except Exception:
                tr2 = []
    # 平台强制 Voltage/Plug Type 变种：模板有 plug 属性而商品没有时，沿用模板属性
    if tpl_skus:
        _tp = tpl_skus.get("aeopSKUProperty")
        _has_plug_tpl = isinstance(_tp, list) and any(
            isinstance(x, dict) and (x.get("plug_parent_property_id") or x.get("parentPropertyId"))
            for x in _tp)
        if _has_plug_tpl:
            for _s in out:
                _p0 = [x for x in (_s.get("aeopSKUProperty") or []) if isinstance(x, dict)]
                _has = any((x.get("plug_parent_property_id") or x.get("parentPropertyId"))
                           for x in _p0)
                if not _has:
                    _std_target = any(x.get("skuPropertyId") for x in _p0)
                    if not _std_target:
                        # 非标准（没有 skuPropertyId）：沿用旧行为，整组用模板标准变种
                        _s["aeopSKUProperty"] = [dict(x) for x in _tp if isinstance(x, dict)]
                        continue
                    # 标准型号属性 + 缺 plug：只补模板的 plug/Voltage，保留商品型号；
                    # 整组替换会让所有 SKU 变成同一组合，触发「规格属性重复」。
                    _seen_keys = {(str(x.get("skuPropertyId")), str(x.get("propertyValueId")),
                                   str(x.get("parentPropertyId") or x.get("plug_parent_property_id")))
                                  for x in _p0}
                    _extra = []
                    for _x in _tp:
                        if not isinstance(_x, dict):
                            continue
                        if not (_x.get("plug_parent_property_id") or _x.get("parentPropertyId")):
                            continue
                        _k = (str(_x.get("skuPropertyId")), str(_x.get("propertyValueId")),
                              str(_x.get("parentPropertyId") or _x.get("plug_parent_property_id")))
                        if _k not in _seen_keys:
                            _seen_keys.add(_k); _extra.append(dict(_x))
                    if _extra:
                        _s["aeopSKUProperty"] = _p0 + _extra

    validate_sku_combinations(out)

    for _t in (tr2 or []) if isinstance(tr2, list) else []:
        vid = str((_t or {}).get("id") or "").strip()
        if vid and vid.lower() not in ("<none>", "none", "null", "undefined"):
            tpl_ids.append(vid)
    for i, s in enumerate(out):
        if not str(s.get("id") or "").strip() and tpl_ids:
            s["id"] = tpl_ids[i % len(tpl_ids)] if i < len(tpl_ids) else tpl_ids[0]

    # 商品没有 SKU（采集草稿常见）时，用模板首个 SKU 当骨架，否则站点会报
    # 「是否原箱不能为空」「请完善填写 SKU 编码」。
    if not out:
        _base = deepcopy(tpl_skus) if tpl_skus else {}
        _base.setdefault("skuCode", "SKU-1")
        _base.setdefault("skuPrice", str(_base.get("skuPrice") or "0"))
        _base.setdefault("ipmSkuStock", str(_base.get("ipmSkuStock") or "999"))
        _base.setdefault("originalBox", "1")
        out = [_base]

    # 补齐站点必填：是否原箱 / SKU 编码 / 货值
    for s in out:
        if s.get("originalBox") in (None, ""):
            s["originalBox"] = "1"
        if not str(s.get("skuCode") or "").strip():
            s["skuCode"] = str(s.get("sku") or "SKU-1")
    return out


def _sanitize_payload(p: dict, cfg=None, action: str = "save_only") -> None:
    """平台硬性校验的兜底清理（采集数据常见脏值）。"""
    import re as _rs

    def _clean_attr(v: str) -> str:
        s = str(v or "")
        s = _rs.sub(r"[^A-Za-z0-9\s\-_/&().,%+]", " ", s)
        return _rs.sub(r"\s{2,}", " ", s).strip()

    # 标题：去重复词 + 去配置里的高风险词 + 截断
    try:
        t = str(p.get("subject") or "").strip()
        if t:
            seen, out = set(), []
            for w in t.split():
                k = w.lower().strip(",.|-|")
                if k and k in seen and len(k) > 1:
                    continue
                seen.add(k)
                out.append(w)
            t = " ".join(out)
            words = str(getattr(cfg, "title_high_risk_words", "") or "")
            for bad in [x.strip() for x in _rs.split(r"[,，;；\s]+", words) if x.strip()]:
                t = _rs.sub(r"\b" + _rs.escape(bad) + r"\b", " ", t, flags=_rs.I)
            p["subject"] = _rs.sub(r"\s{2,}", " ", t).strip()[:128]
    except Exception:
        pass

    # 重量/尺寸：必须是数字，且不超平台上限
    def _num(v):
        m = _rs.search(r"\d+(?:\.\d+)?", str(v if v is not None else ""))
        return float(m.group()) if m else None

    for k, lo, hi in (("grossWeight", 0.01, 100), ("packageLength", 1, 100),
                      ("packageWidth", 1, 100), ("packageHeight", 1, 100)):
        if p.get(k) in (None, ""):
            continue
        n = _num(p.get(k))
        if n is None:
            p[k] = ""
        else:
            p[k] = f"{min(max(n, lo), hi):g}"

    # SKU 重量/尺寸同样处理
    try:
        sk = json.loads(p.get("aeopAeProductSKUs") or "[]")
        for s2 in sk if isinstance(sk, list) else []:
            for k, lo, hi in (("packageWeight", 0.01, 100), ("packageLength", 1, 100),
                              ("packageWidth", 1, 100), ("packageHeight", 1, 100)):
                if s2.get(k) in (None, ""):
                    continue
                n = _num(s2.get(k))
                s2[k] = "" if n is None else f"{min(max(n, lo), hi):g}"
        p["aeopAeProductSKUs"] = json.dumps(sk, ensure_ascii=False)
    except Exception:
        pass

    # 自定义属性：平台只允许英文字母/数字和少量特殊字符（不允许空格）。
    # 系统属性有 attrNameId/attrValueId，保持原名；自定义属性去掉非法字符。
    try:
        props = json.loads(p.get("aeopAeProductPropertys") or "[]")
        kept_props = []
        for a in props if isinstance(props, list) else []:
            if not isinstance(a, dict):
                continue
            if a.get("attrNameId") or a.get("attrValueId"):
                kept_props.append(a)
                continue
            # 保留单词间空格（客户要求）；只删除平台不允许的特殊字符，并压缩连续空格。
            name = _rs.sub(r"[^A-Za-z0-9 ㎡≤≥‰±℃℉ΜΩé]", "", str(a.get("attrName") or ""))
            value = _rs.sub(r"[^A-Za-z0-9 ㎡≤≥‰±℃℉ΜΩé]", "", str(a.get("attrValue") or ""))
            name = _rs.sub(r"\s{2,}", " ", name).strip()
            value = _rs.sub(r"\s{2,}", " ", value).strip()
            if not name:
                continue
            a["attrName"] = name
            if value:
                a["attrValue"] = value
            kept_props.append(a)
        p["aeopAeProductPropertys"] = json.dumps(kept_props, ensure_ascii=False)
    except Exception:
        pass

    # 区域调价方式：非合法枚举就置空（让平台用默认）
    _npm = str(p.get("nationalPriceMode") or "").strip()
    if _npm not in ("0", "1", "2", "3"):
        _quote = str(p.get("aeopNationalQuoteConfiguration") or "").strip()
        if action == "publish" and _quote and _quote not in ("", "null", "None"):
            # 平台实测 isv.7CHK_BASIC_ONEOF：有区域调价配置但调价方式为空/非法会被拒。
            # 自动修复：清空不合法的区域调价配置，商品按无区域调价发布；
            # 不再让整件商品因历史脏值永远发不出去。
            p["aeopNationalQuoteConfiguration"] = ""
            p["nationalPriceMode"] = ""
        p["nationalPriceMode"] = ""

    # PC 详情为空：用标题 + 主图拼一个，避免「PC端为空」
    if not str(p.get("detail") or "").strip():
        title = str(p.get("subject") or "").strip()
        imgs = [u for u in str(p.get("imageURLs") or "").split(";") if u][:6]
        p["detail"] = ("<p>" + title + "</p>" if title else "") + "".join(
            f'<p><img src="{u}" /></p>' for u in imgs)


def build_save_payload(product: dict, template: dict | None = None,
                       op: int = 1, action: str = "save_only",
                       overrides: dict | None = None,
                       custom_attributes: list | None = None,
                       cargo_price: str | None = None,
                       cfg=None) -> dict:
    """从 edit.json 商品对象构建 add.json 的 payload。

    product / template 都是 edit.json 返回的 `data.product`。
    overrides: AI 产物覆盖（subject / detail / imageURLs / aeopAeProductSKUs …），
              最后套用，覆盖从 edit.json 直接拷来的值。
    """
    p: dict = {}
    for k in _DIRECT_KEYS:
        p[k] = product.get(k)

    # 缺失的必填字段从模板补
    # 自动识别类目：勾选后优先用商品自带 categoryId（采集时就已分好类），
    # 没有才回退模板。否则模板类目会强行覆盖商品原本正确的类目。
    if cfg is None:
        try:
            from ..config import get_config
            cfg = get_config()
        except Exception:
            cfg = None
    _auto_cat = bool(getattr(cfg, "auto_detect_category", True)) if cfg is not None else True
    # 记住商品原类目：自动识别关闭且模板不可用时用它兜底，避免无谓中止保存。
    _orig_cat = str(p.get("categoryId") or product.get("categoryId") or "").strip()
    # 类目优先级：关键词映射 → 商品自带 → 模板兜底
    _kw_cat = ""
    _forecast_cat = ""
    if _auto_cat:
        try:
            from .category_map import match as _cat_match
            _kw_cat = _cat_match(str(product.get("subject") or product.get("title") or ""))
        except Exception:
            _kw_cat = ""
        if not _kw_cat:
            try:
                # 店小秘采集数据常带平台预测类目 forecastCategoryId；
                # 商品没有 categoryId 时用它，比模板类目更贴近商品本身。
                from .smt_attributes import suggest_category_id
                _forecast_cat = str(suggest_category_id(product) or "").strip()
            except Exception:
                _forecast_cat = ""
    if _kw_cat:
        p["categoryId"] = _kw_cat
    elif _auto_cat and str(p.get("categoryId") or "").strip() not in ("", "0"):
        p["categoryId"] = str(p.get("categoryId") or "").strip()   # 保留商品自带类目（去空格）
    elif _auto_cat and _forecast_cat:
        p["categoryId"] = _forecast_cat   # 平台预测类目（不是模板类目）
    else:
        p.pop("categoryId", None)  # 让下面的模板补齐逻辑接管
    # 模板商品已选：商品级运费模板强制跟模板，而不是保留目标商品旧模板。
    # 但模板商品可能属于另一个店铺；跨店铺模板 id 在目标店铺不存在，不能套用。
    _prod_shop = str(p.get("shopId") or product.get("shopId") or "").strip()
    _tpl_shop = str((template or {}).get("shopId") or "").strip() if template else ""
    _cross_shop = bool(_prod_shop and _tpl_shop and _prod_shop != _tpl_shop)
    _tpl_freight = "" if _cross_shop else str((template or {}).get("freightTemplateId") or "").strip() if template else ""
    if not _tpl_freight and template and not _cross_shop:
        try:
            _ts = template.get("aeopAeProductSKUs")
            if isinstance(_ts, str):
                _ts = json.loads(_ts)
            if isinstance(_ts, list) and _ts:
                _tpl_freight = str((_ts[0] or {}).get("freightTemplateId") or "").strip()
        except Exception:
            _tpl_freight = ""
    if _tpl_freight:
        p["freightTemplateId"] = _tpl_freight
    for k in ("categoryId", "productType", "taxType", "sizechartId",
              "grossWeight", "packageLength", "packageWidth", "packageHeight",
              "productManual", "freightTemplateId", "promiseTemplateId",
              "productUnit", "reduceStrategy", "manufactureId", "msrEuId",
              "msrTrId", "shippingTempateName", "wsValidNum",
              "hsCode", "ladderPriceListJson", "sizeChartIdListJson",
              "deliveryTime", "bulkOrder", "bulkDiscount",
              "aeopQualificationStructList", "specialProductTypeList"):
        if _cross_shop and k in ("freightTemplateId", "shippingTempateName", "promiseTemplateId"):
            continue
        if not p.get(k) and template is not None and template.get(k) not in (None, "", 0, "0"):
            p[k] = template.get(k)

    _sku_list = merge_skus(product, template)
    _sku_list_all = _sku_list
    p["aeopAeProductSKUs"] = json.dumps(_sku_list, ensure_ascii=False)
    # 站点要求商品级「是否原箱」不能为空；取第一个 SKU 的值（与店小秘前端一致）
    if p.get("originalBox") in (None, ""):
        try:
            p["originalBox"] = str((_sku_list_all[0] or {}).get("originalBox") or "1")
        except Exception:
            p["originalBox"] = "1"

    p["aeopAeProductPropertys"] = json.dumps(
        to_submit_props(product, template, custom_attributes=custom_attributes,
                        drop_names=_drop_names(cfg)),
        ensure_ascii=False)
    p["motorAfid"] = ""
    p["motorIds"] = ""
    p["newAfid"] = ""
    # 服务模板：店铺的 Service Template for New Sellers 的 templateId 就是 "0"
    # （promiseList 接口返回 templateId="0"），None 会被后端判"服务模板不能为空"
    if p.get("promiseTemplateId") in (None, ""):
        p["promiseTemplateId"] = "0"

    # 货值（站点必填）：优先用传入值，其次沿用商品原值，最后默认 50
    if not str(p.get("cargoPrice") or "").strip():
        p["cargoPrice"] = str(cargo_price or "50").strip() or "50"
    _cv = str(p["cargoPrice"]).strip()
    # 每个 SKU 也必须带货值（站点校验按 SKU 走）
    for _s in _sku_list_all:
        if not str(_s.get("cargoPrice") or "").strip():
            _s["cargoPrice"] = _cv
    # ★ 价格兜底：商品级与 SKU 级价格都不能为空，否则编辑器会显示「价格缺失」，
    # 发布也会被平台拒绝。SKU 缺价用商品价补；商品价缺用第一个有效 SKU 价补。
    try:
        _valid_prices = []
        for _s in _sku_list_all:
            try:
                _v = float(str(_s.get("skuPrice") or "0").strip() or 0)
            except Exception:
                _v = 0.0
            if _v > 0:
                _valid_prices.append(str(_s.get("skuPrice")).strip())
        _first_price = _valid_prices[0] if _valid_prices else ""
        if not str(p.get("productMinPrice") or "").strip() and _first_price:
            p["productMinPrice"] = _first_price
        if not str(p.get("productMaxPrice") or "").strip():
            p["productMaxPrice"] = str(p.get("productMinPrice") or _first_price or "")
        _fill_price = str(p.get("productMinPrice") or _first_price or "").strip()
        for _s in _sku_list_all:
            if not str(_s.get("skuPrice") or "").strip() and _fill_price:
                _s["skuPrice"] = _fill_price
    except Exception:
        pass
    p["aeopAeProductSKUs"] = json.dumps(_sku_list_all, ensure_ascii=False)

    # 无线端描述：为空或被 CSS 污染 → 从 PC 详情重新生成
    _detail_raw = str(p.get("detail") or "")
    if "<table" in _detail_raw.lower():
        # 旧 mobileDetail 可能已把表格压成一行；有表格时强制重建。
        p["mobileDetail"] = build_mobile_detail(_detail_raw)
    elif not mobile_detail_ok(p.get("mobileDetail")):
        p["mobileDetail"] = build_mobile_detail(_detail_raw)

    # ★ 数据安全：类目 ID 为空时保存会把商品类目清掉（历史事故）。
    # 先尝试用商品原类目兜底（自动识别关闭/模板无类目时），仍为空才拒绝。
    if p.get("categoryId") in (None, "", 0, "0"):
        if _orig_cat and _orig_cat not in ("0", "-1"):
            p["categoryId"] = _orig_cat
        else:
            _hints: list[str] = []
            if not _auto_cat:
                _hints.append("「自动识别类目」已关闭")
            try:
                _tpl_cat = str((template or {}).get("categoryId") or "").strip()
            except Exception:
                _tpl_cat = ""
            if not _tpl_cat:
                _hints.append("所选模板商品没有可用类目（模板可能不属于当前店铺或已删除）")
            _tip = ("；" + "；".join(_hints)) if _hints else ""
            raise ValueError(
                "商品缺少类目 ID（categoryId 为空）" + _tip + "。"
                "为避免清空类目/属性，本次保存已中止。"
                "请开启「自动识别类目」/重新选择当前店铺的同类目模板，或在店小秘给商品选好类目。")

    p["showQualificationModal"] = False
    p["op"] = OP_MAP.get(action, op)
    p["id"] = product.get("id") or ""
    p["dxmScheduleTimeStr"] = ""
    if overrides:
        p.update(overrides)
        # overrides 可能整体重建了 SKU：再按模板补一次站点必填，防止
        # 「物流属性不能为空 / 货值不能为空 / 是否原箱不能为空」这类整单失败
        try:
            _sk = json.loads(p.get("aeopAeProductSKUs") or "[]")
            _t0 = None
            if template is not None:
                _tt = template.get("aeopAeProductSKUs")
                if isinstance(_tt, str):
                    _tt = json.loads(_tt)
                _t0 = (_tt or [])[0] if isinstance(_tt, list) and _tt else None
            if isinstance(_sk, list):
                _cv2 = str(p.get("cargoPrice") or "50")
                for _s in _sk:
                    if not str(_s.get("cargoPrice") or "").strip():
                        _s["cargoPrice"] = _cv2
                    if _t0:
                        for _k in ("logisticAttrList", "specialProductTypeList", "originalBox"):
                            if _s.get(_k) in (None, "", []) and _t0.get(_k) not in (None, "", []):
                                _s[_k] = _t0[_k]
                p["aeopAeProductSKUs"] = json.dumps(_sk, ensure_ascii=False)
        except Exception:
            pass
    try:
        if overrides and "detail" in overrides and "mobileDetail" not in overrides:
            p["mobileDetail"] = build_mobile_detail(p.get("detail") or "")
        _sanitize_payload(p, cfg, action=action)
        if not mobile_detail_ok(p.get("mobileDetail")):
            p["mobileDetail"] = build_mobile_detail(p.get("detail") or "")
    except ValueError:
        raise
    except Exception:
        pass
    return p


# ---------------- 无线端（手机）描述 ----------------
# 店小秘/速卖通的 mobileDetail 是结构化 JSON：
#   {"moduleList":[{"type":"text","texts":[{...}]},{"type":"image","images":[{...}]}], "version": ...}
# 商品缺这个字段时，发布会报「请补充无线端描述后重新发布」。
_TEXT_STYLE = {"fontSize": 13, "color": "#434649", "fontWeight": "normal", "align": "left"}


def _table_to_mobile_text(table_html: str) -> str:
    """把 PC 表格转成移动端可读的竖排文本，避免所有单元格黏成一行。"""
    import html as _html
    import re as _re

    out = []
    for row_html in _re.findall(r"<tr\b[^>]*>(.*?)</tr>", str(table_html or ""), _re.I | _re.S):
        cells = []
        for cell in _re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>",
                                row_html, _re.I | _re.S):
            txt = _re.sub(r"<br\s*/?>", " ", cell, flags=_re.I)
            txt = _re.sub(r"<[^>]+>", " ", txt)
            txt = _html.unescape(txt)
            txt = _re.sub(r"\s+", " ", txt).strip()
            cells.append(txt)
        if not any(cells):
            continue
        # 两列表格常见于“参数/值”，用冒号更适合手机阅读；多列保留 | 分隔。
        if len(cells) == 2:
            out.append(f"{cells[0]}：{cells[1]}")
        else:
            out.append(" | ".join(c for c in cells if c))
    return "\n".join(out)


def _split_table_tokens(text: str):
    import re as _re
    return _re.split(r"(__AURORA_TABLE_\d+__)", text)


def build_mobile_detail(detail_html: str, max_images: int = 20) -> str:
    """把 PC 端详情 HTML 转成无线端 moduleList JSON。

    - 文字段 → text 模块（去掉标签、压缩空白）
    - 连续图片 → 合并成一个 image 模块（与店小秘一致）
    """
    import re as _re

    html = str(detail_html or "")
    # ★ 必须先去掉 <style>/<script>/注释：详情 HTML 开头常有大量 CSS，
    # 不去掉会把 CSS 文本当成正文塞进无线端描述（会导致发布/保存失败）
    html = _re.sub(r"<style[^>]*>.*?</style>", "", html, flags=_re.I | _re.S)
    html = _re.sub(r"<script[^>]*>.*?</script>", "", html, flags=_re.I | _re.S)
    html = _re.sub(r"<!--.*?-->", "", html, flags=_re.S)
    modules: list[dict] = []
    _tables = []

    def _protect_table(m):
        _tables.append(_table_to_mobile_text(m.group(0)))
        return f"\n__AURORA_TABLE_{len(_tables) - 1}__\n"

    html = _re.sub(r"<table\b[^>]*>.*?</table>", _protect_table, html,
                   flags=_re.I | _re.S)
    if not html.strip():
        modules.append({"type": "text", "texts": [{"class": "body",
                                                   "content": "", "style": dict(_TEXT_STYLE)}]})
        return json.dumps({"moduleList": modules, "version": "2.0.0"}, ensure_ascii=False)

    # 按 <img ...> 切分
    parts = _re.split(r"(<img[^>]*>)", html, flags=_re.I)
    pending_imgs: list[dict] = []
    img_total = 0

    def _flush_imgs():
        nonlocal pending_imgs
        if pending_imgs:
            modules.append({"type": "image", "images": pending_imgs[:max_images]})
            pending_imgs = []

    for part in parts:
        if not part:
            continue
        if _re.match(r"<img", part, _re.I):
            m = _re.search(r'src=["\']([^"\']+)["\']', part, _re.I)
            if m:
                _u = m.group(1).strip()
                if _u.startswith("//"):
                    _u = "https:" + _u        # 协议相对地址
            else:
                _u = ""
            if _u.startswith("http"):
                # 店小秘规则：无线端不支持 GIF；总数最多 50 张
                if _u.lower().split("?")[0].endswith(".gif"):
                    continue
                if img_total < 50:
                    pending_imgs.append({"url": _u,
                                         "style": {"height": "500", "width": "800", "hasMargin": True}})
                    img_total += 1
            continue
        # 文字：去标签 → 压缩空白。table 已替换成占位符，按占位符拆开，
        # 表格内容单独作为 text 模块，避免表格所有单元格黏成一行。
        txt = _re.sub(r"<br\s*/?>", "\n", part, flags=_re.I)
        txt = _re.sub(r"</p>", "\n", txt, flags=_re.I)
        txt = _re.sub(r"<[^>]+>", "", txt)
        txt = _re.sub(r"[ \t]+", " ", txt)
        txt = _re.sub(r"\n{3,}", "\n\n", txt).strip()
        if not txt:
            continue
        for segment in _split_table_tokens(txt):
            if not segment:
                continue
            is_table = segment.startswith("__AURORA_TABLE_") and segment.endswith("__")
            if is_table:
                try:
                    idx = int(segment[len("__AURORA_TABLE_"):-2])
                    seg_txt = _tables[idx]
                except Exception:
                    seg_txt = ""
            else:
                seg_txt = segment
            seg_txt = seg_txt.strip()
            if not seg_txt:
                continue
            _flush_imgs()
            # 单个 text 模块上限 4000 字符，长表格按段落切开。
            for start in range(0, len(seg_txt), 4000):
                modules.append({"type": "text",
                                "texts": [{"class": "body",
                                           "content": seg_txt[start:start + 4000],
                                           "style": dict(_TEXT_STYLE)}]})
    _flush_imgs()

    if not modules:
        modules.append({"type": "text", "texts": [{"class": "body", "content": "",
                                                   "style": dict(_TEXT_STYLE)}]})
    return json.dumps({"moduleList": modules, "version": "2.0.0"}, ensure_ascii=False)


def match_processed_skus(source: list[dict], processed: list[dict]) -> list[dict | None]:
    """按商品内 SKU 身份匹配，不用行号把名称或图片写到另一条变种。"""
    if not processed:
        return [None] * len(source)
    def clean(value):
        value = str(value or "").strip()
        return "" if value.lower() in ("<none>", "none", "null", "undefined") else value
    matched, used = [], set()
    for row in source:
        sid, name = clean(row.get("id") or row.get("skuId")), clean(row.get("skuCode") or row.get("sku"))
        candidates = [i for i, item in enumerate(processed)
                      if sid and sid == clean(item.get("_source_id") or item.get("id") or item.get("skuId"))]
        # 平台 id 有时是属性组合而非行ID，多条商品SKU可能共享同一个值。
        # 只在原始编码能在该ID集合中唯一定位时缩小匹配，仍禁止按行号写回。
        if len(candidates) > 1 and name:
            candidates = [i for i in candidates if name in {
                clean(processed[i].get(k)) for k in ("original_sku", "skuCode", "sku", "name")}]
        if not candidates and name:
            candidates = [i for i, item in enumerate(processed)
                          if name in {clean(item.get(k)) for k in
                                      ("original_sku", "skuCode", "sku", "name")}]
        if not candidates and len(source) == len(processed) == 1:
            candidates = [0]
        if len(candidates) > 1 or (candidates and candidates[0] in used):
            raise ValueError("SKU 身份不唯一，已停止写回，避免修改错误的变种")
        if candidates:
            used.add(candidates[0])
            matched.append(processed[candidates[0]])
        else:
            matched.append(None)
    if len(used) != len(processed):
        raise ValueError("处理后的 SKU 无法匹配原商品，请重新读取商品后重试")
    return matched


def build_ai_overrides(product_edit: dict, p: dict, cfg, images: list[str] | None = None,
                       ship: tuple | None = None, template: dict | None = None) -> dict:
    """把 AI 产物（标题/描述/SKU/图片）转成 payload 的 overrides。

    product_edit: 目标商品的 edit.json product（有原始 aeopAeProductSKUs 结构）
    p: Publisher 处理后的商品（title_en / detail_html / skus / price_result / images）
    """
    import json as _j

    overrides: dict = {}

    # 标题
    if p.get("title_en"):
        overrides["subject"] = p["title_en"]

    # 详情（PC 端 HTML）+ 同步生成无线端描述
    if p.get("detail_html") and getattr(cfg, "write_detail_html_to_product", True):
        overrides["detail"] = p["detail_html"]
        overrides["mobileDetail"] = build_mobile_detail(p["detail_html"])
    elif p.get("detail_local_images_html") and getattr(cfg, "write_detail_html_to_product", True):
        # 没开 AI 详情时：把本地详情图追加到商品原有详情上
        _base = "" if getattr(cfg, "delete_detail_text", False) else str(product_edit.get("detail") or "")
        _pos = str(getattr(cfg, "detail_local_image_position", "tail") or "tail").lower()
        _mh = p["detail_local_images_html"]
        overrides["detail"] = (_mh + _base) if _pos == "head" else (_base + _mh)

    # 主图（公网 URL 分号连接）
    # 海关监管属性版本过期（CHK_GLOBAL_PROPERTY_VERSION_ERROR）：用模板里当前有效的
    # hsCode 覆盖商品上那份旧 schema 的值；模板也没有就清空，让平台按类目当前版本重算。
    try:
        if p.get("hs_code_override") is not None:
            overrides["hsCode"] = str(p.get("hs_code_override") or "")
    except Exception:
        pass
    if images and getattr(cfg, "write_main_images_to_product", True):
        overrides["imageURLs"] = ";".join(images)

    # SKU：在原 SKU 结构上套用 AI 名称 + 价格 + 库存
    # 必须走 merge_skus，它负责：过滤 "<none>" 脏 id、补 SKU 级 freightTemplateId。
    # 直接用 product_edit["aeopAeProductSKUs"] 会把脏值带回去，导致
    # isv.13CHK_SKU_FREIGHT_TEMPLATE_NULL。
    try:
        # 传真实模板，merge_skus 才能用模板 SKU 的有效 id 修复脏 id（"<none>"）
        skus = merge_skus(product_edit, template or {})
    except ValueError:
        raise
    except Exception:
        raw_skus = product_edit.get("aeopAeProductSKUs")
        if isinstance(raw_skus, str):
            try:
                raw_skus = _j.loads(raw_skus)
            except Exception:
                raw_skus = []
        skus = raw_skus if isinstance(raw_skus, list) else []
    ai_skus = p.get("skus") or []
    matched_skus = match_processed_skus(skus, ai_skus)
    # 平台选项定义：否=0，是=1；商品级与每条 SKU 需保持一致。
    original_box = getattr(cfg, "original_box", None)
    if isinstance(original_box, bool):
        value = "1" if original_box else "0"
        overrides["originalBox"] = value
        for row in skus:
            row["originalBox"] = value
    if p.get("_sku_limit_applied"):
        selected = [(row, ai) for row, ai in zip(skus, matched_skus) if ai is not None]
        if not selected:
            raise ValueError("SKU 上限裁剪后没有可验证的变种，已停止写回")
        skus = [row for row, ai in selected]
        matched_skus = [ai for row, ai in selected]

    # 模板首个 SKU：变种主题 / 物流属性 / 原箱等站点必填项都从它沿用
    _tpl_sku0 = None
    if template:
        _tr = template.get("aeopAeProductSKUs")
        if isinstance(_tr, str):
            try:
                _tr = _j.loads(_tr)
            except Exception:
                _tr = []
        _tpl_sku0 = (_tr or [])[0] if isinstance(_tr, list) and _tr else None

    # ★ 变种主题（平台新规）：平台要求变种里必须有 Voltage/plug type 主题，
    # 否则报 isv.7CHK_PLUG_SALE_PROP_REQUIRED_CHECK: Voltage/plug type required。
    # 两种情况都要沿用模板的变种：
    #   ① 非标准格式（如 [{"Model Number": "..."}]，没有 skuPropertyId）
    #   ② 格式标准、但缺少 plug 变种（无 plug_parent_property_id / parentPropertyId）
    #      —— 线上真实案例：单变种 Model Number(skuPropertyId=200007763) 照样失败
    if _tpl_sku0:
        _tpl_props = _tpl_sku0.get("aeopSKUProperty")
        if isinstance(_tpl_props, list) and _tpl_props:
            _tpl_has_plug = any(
                isinstance(x, dict) and (x.get("plug_parent_property_id") or x.get("parentPropertyId"))
                for x in _tpl_props)
            for sku in skus:
                _p0 = sku.get("aeopSKUProperty")
                _std = isinstance(_p0, list) and any(
                    isinstance(x, dict) and "skuPropertyId" in x for x in _p0)
                _has_plug = isinstance(_p0, list) and any(
                    isinstance(x, dict) and (x.get("plug_parent_property_id") or x.get("parentPropertyId"))
                    for x in _p0)
                if _std and _tpl_has_plug and not _has_plug:
                    # 已有标准型号属性：只追加模板的 plug/Voltage 属性，保留型号差异。
                    _seen_keys = {(str(x.get("skuPropertyId")), str(x.get("propertyValueId")),
                                   str(x.get("parentPropertyId") or x.get("plug_parent_property_id")))
                                  for x in _p0 if isinstance(x, dict)}
                    _extra = []
                    for _x in _tpl_props:
                        if not isinstance(_x, dict):
                            continue
                        if not (_x.get("plug_parent_property_id") or _x.get("parentPropertyId")):
                            continue
                        _k = (str(_x.get("skuPropertyId")), str(_x.get("propertyValueId")),
                              str(_x.get("parentPropertyId") or _x.get("plug_parent_property_id")))
                        if _k not in _seen_keys:
                            _seen_keys.add(_k); _extra.append(dict(_x))
                    if _extra:
                        sku["aeopSKUProperty"] = [dict(x) for x in _p0 if isinstance(x, dict)] + _extra
                elif not _std:
                    sku["aeopSKUProperty"] = [dict(x) for x in _tpl_props if isinstance(x, dict)]

    price = None
    try:
        pr = p.get("price_result")
        price = float(getattr(pr, "final", 0) or 0)
    except Exception:
        price = 0

    if p.get("_preserve_existing_prices"):
        # Revalidate the freshly fetched target; never reuse a stale snapshot's prices.
        from .price_recovery import existing_sku_prices
        existing_sku_prices(skus)
        price = 0

    # 速卖通零售价上限 999999（超过会报 isv.13CHK_BASIC_MAXVALUE）
    _MAX_RETAIL = 999999.0
    if price and price > _MAX_RETAIL:
        price = _MAX_RETAIL

    stock_value = getattr(cfg, "stock_quantity", "")
    stock = str(stock_value if stock_value is not None else "").strip()
    for i, sku in enumerate(skus):
        # SKU 名称（AI）
        ai = matched_skus[i]
        if ai is not None and getattr(cfg, "write_sku_codes_to_product", True):
            name = (ai.get("optimized_name") or ai.get("name") or ai.get("sku") or "").strip()
            if name:
                sku["skuCode"] = name[:20]
        # 价格（开关 write_price_to_product）
        if price > 0 and getattr(cfg, "write_price_to_product", True):
            sku["skuPrice"] = f"{price:.2f}"
        # 库存
        if stock:
            sku["ipmSkuStock"] = stock
        # SKU 图（AI 编辑后）
        if ai is not None:
            img = ai.get("processed_image") or ai.get("image")
            if img:
                prop = (sku.get("aeopSKUProperty") or [{}])
                if prop and isinstance(prop, list):
                    prop[0]["imageUrlList"] = str(img)
                    sku["aeopSKUProperty"] = prop
                sku["mobileModelSkuImage"] = str(img)

    # ★ 价格上限：不管本次是否重算价格，继承来的 skuPrice 也可能超过 999999
    # （速卖通报 isv.13CHK_BASIC_MAXVALUE: Retail price can't exceed 999999）
    _MAX_RETAIL_SKU = 999999.0
    for _s in skus:
        try:
            _v = float(str(_s.get("skuPrice") or "0"))
        except Exception:
            continue
        if _v > _MAX_RETAIL_SKU:
            _s["skuPrice"] = f"{_MAX_RETAIL_SKU:.2f}"

    # ★ 关键：这些 SKU 会覆盖 build_save_payload 里 merge_skus 的结果，
    # 所以必须把站点必填字段补齐，否则依次会报
    # 「是否原箱不能为空」「请完善填写 SKU 编码」「货值不能为空」「物流属性不能为空」
    _cv_sku = str(getattr(cfg, "declared_value", "") or "").strip() or "50"
    for _s in skus:
        if _s.get("originalBox") in (None, "", []):
            _s["originalBox"] = "1"
        if not str(_s.get("skuCode") or "").strip():
            _s["skuCode"] = str(_s.get("sku") or "SKU-1")
        # 货值：站点按 SKU 逐个校验，缺一个就整单「货值不能为空」
        if not str(_s.get("cargoPrice") or "").strip():
            _s["cargoPrice"] = _cv_sku
        # 物流属性 / 特殊品类 / 原箱：缺就沿用模板 SKU，否则「物流属性不能为空」
        if _tpl_sku0:
            for _k in ("logisticAttrList", "specialProductTypeList", "originalBox"):
                if _s.get(_k) in (None, "", []) and _tpl_sku0.get(_k) not in (None, "", []):
                    _s[_k] = _tpl_sku0[_k]
    if skus and (price > 0 or stock or ai_skus or isinstance(original_box, bool)):
        overrides["aeopAeProductSKUs"] = _j.dumps(skus, ensure_ascii=False)

    # 价格同步：改 skuPrice 后 productMinPrice/MaxPrice 要一致
    if price > 0 and getattr(cfg, "write_price_to_product", True):
        overrides["productMinPrice"] = f"{price:.2f}"
        overrides["productMaxPrice"] = f"{price:.2f}"
    elif skus:
        # 没重算价格时，min/max 从 SKU 价格推导（速卖通要求三者一致）
        _vals = []
        for _s in skus:
            try:
                _vals.append(float(str(_s.get("skuPrice") or "0")))
            except Exception:
                continue
        _vals = [v for v in _vals if v > 0]
        if _vals:
            overrides["productMinPrice"] = f"{min(_vals):.2f}"
            overrides["productMaxPrice"] = f"{max(_vals):.2f}"

    # 批发（店小秘风格：购买 N 件减免 X% + 一件代发折扣）
    if getattr(cfg, "wholesale_enable", False):
        try:
            _bo = int(float(str(getattr(cfg, "bulk_order", "2") or "2")))
        except Exception:
            _bo = 0
        try:
            _bd = int(float(str(getattr(cfg, "bulk_discount", "15") or "15")))
        except Exception:
            _bd = 0
        try:
            _dd = int(float(str(getattr(cfg, "dropship_discount", "0") or "0")))
        except Exception:
            _dd = 0
        if 2 <= _bo <= 100000:
            overrides["bulkOrder"] = _bo
        if 1 <= _bd <= 99:
            overrides["bulkDiscount"] = _bd
        if 0 <= _dd <= 99:
            overrides["dropshipDiscount"] = _dd

    # 区域调价：aeopNationalQuoteConfiguration = {configurationType, configurationData}
    if getattr(cfg, "regional_quote_enable", False):
        _rq = getattr(cfg, "regional_quotes", "[]")
        if isinstance(_rq, str):
            try:
                _rq = json.loads(_rq)
            except Exception:
                _rq = []
        rows = []
        for r in (_rq if isinstance(_rq, list) else []):
            if not isinstance(r, dict):
                continue
            c = str(r.get("country") or "").strip().upper()
            try:
                _pv = float(r.get("price") or 0)
            except Exception:
                continue
            if c and _pv > 0:
                rows.append({"shiptoCountry": c, "absoluteQuoteMap": {"": _pv}})
        if rows:
            overrides["aeopNationalQuoteConfiguration"] = json.dumps({
                "configurationType": "ABSOLUTE",
                "configurationData": json.dumps(rows, ensure_ascii=False),
            }, ensure_ascii=False)

    # 货值（站点必填，报错「货值不能为空」）：取设置里的申报货值，默认 50
    try:
        _dv = str(getattr(cfg, "declared_value", "") or "").strip()
        if not _dv:
            _dv = "50"
        overrides["cargoPrice"] = _dv
    except Exception:
        overrides["cargoPrice"] = "50"

    # 明确「不要视频」：清空商品原有视频
    if p.get("clear_video"):
        overrides["videoUrl"] = ""
        overrides["cspVideoId"] = ""
    # 采集/模板视频：只有 URL，没有 cspVideoId
    elif p.get("video_url") and not p.get("csp_video_id"):
        overrides["videoUrl"] = str(p["video_url"])
    # 主图视频：cspVideoId
    if p.get("csp_video_id"):
        overrides["cspVideoId"] = str(p["csp_video_id"])

    # 营销图（线上实测：02:02 通过 / 反序时 020051 too small）：
    #   marketImg1 = 3:4 场景图（≥750x1000）
    #   marketImg2 = 1:1 白底图（≥800x800）
    # _mk 由 run()/ _market_images_for 按 [场景3:4, 白底1:1] 顺序返回
    if p.get("market_images"):
        _mk = p["market_images"]
        if len(_mk) >= 1:
            overrides["marketImg1"] = str(_mk[0])
        if len(_mk) >= 2:
            overrides["marketImg2"] = str(_mk[1])
        elif len(_mk) == 1:
            overrides["marketImg2"] = str(_mk[0])

    # 重量/尺寸：AI 估算或设置（ship = (weight, length, width, height)）
    if ship:
        w, l, wd, h = ship[0], ship[1], ship[2], ship[3]
        if w:
            overrides["grossWeight"] = str(w)
        if l and wd and h:
            overrides["packageLength"] = str(l)
            overrides["packageWidth"] = str(wd)
            overrides["packageHeight"] = str(h)

    return overrides
