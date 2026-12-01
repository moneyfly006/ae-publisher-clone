"""2026-11-30 网站日志暴露问题的回归测试。

当天真实问题：
- 图片编辑 429 限流 / 余额不足 403（客户 / 测试机都遇到）；
- Cookie 含非 latin-1 字符导致 'latin-1' codec 崩溃；
- 关闭「自动识别类目」且模板无类目时，明明商品有类目却中止保存；
- 模板商品没有视频被当成 ERROR（应作为可选增强跳过）。
"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PIL import Image  # noqa: E402

from aeclone.api import ApiError  # noqa: E402
from aeclone.integrations.cookie_parse import parse_cookie_text  # noqa: E402
from aeclone.services import ImageService  # noqa: E402
from aeclone.services.api_save import build_save_payload  # noqa: E402


def _tmp_image(tmp: Path, size=(300, 300)):
    p = tmp / "img.png"
    Image.new("RGB", size, (10, 20, 30)).save(p)
    return p


class ImageRateQuotaTests(unittest.TestCase):
    def setUp(self):
        ImageService._quota_skip_until = 0.0

    def tearDown(self):
        ImageService._quota_skip_until = 0.0

    def test_429_rate_limit_retries_with_backoff(self):
        import tempfile
        tmp = Path(tempfile.mkdtemp())
        img = _tmp_image(tmp)
        calls = {"n": 0}

        class Fake:
            def images_edit(self, model, prompt, files, allow_fallback=True):
                calls["n"] += 1
                if calls["n"] <= 2:
                    raise ApiError("HTTP 429: rate limit exceeded", 429, "")
                return "https://img/ok.jpg"

        svc = ImageService(Fake(), SimpleNamespace(image_retry_times=0))
        with patch("time.sleep"), patch("aeclone.services.BUS.emit"):
            url = svc._img_edit("p", [img], model="qwen-image-2.1-turbo")
        self.assertEqual(url, "https://img/ok.jpg")
        self.assertEqual(calls["n"], 3)

    def test_quota_error_is_clear_and_stops_retries(self):
        import tempfile
        tmp = Path(tempfile.mkdtemp())
        img = _tmp_image(tmp)
        calls = {"n": 0}

        class Fake:
            def images_edit(self, model, prompt, files, allow_fallback=True):
                calls["n"] += 1
                raise ApiError("Not enough quota to pre-consume for this request: "
                               "¥0.17 remaining, ¥0.20 required", 403, "")

        svc = ImageService(Fake(), SimpleNamespace(image_retry_times=2))
        with self.assertRaises(RuntimeError) as ctx:
            svc._img_edit("p", [img], model="qwen-image-2.1-turbo")
        self.assertIn("余额不足", str(ctx.exception))
        self.assertEqual(calls["n"], 1)
        # 10 分钟内再次调用应直接快速失败，不再打接口
        with self.assertRaises(RuntimeError):
            svc._img_edit("p", [img], model="qwen-image-2.1-turbo")
        self.assertEqual(calls["n"], 1)


class CookieHeaderSafetyTests(unittest.TestCase):
    def test_non_latin1_cookie_is_percent_encoded(self):
        ck = parse_cookie_text({"ok": "plain", "bad": "x\u01fey"})
        self.assertEqual(ck["ok"], "plain")
        self.assertEqual(ck["bad"], "x%C7%BEy")
        # requests 组装 Cookie 头不再抛 UnicodeEncodeError
        import requests
        req = requests.Request("GET", "https://example.com", cookies=ck)
        header = req.prepare().headers.get("Cookie", "")
        self.assertIn("bad=x%C7%BEy", header)


def _product():
    return {
        "id": "220114600884675906",
        "categoryId": "100007204",
        "shopId": "7383887",
        "subject": "Spider Crane",
        "title": "Spider Crane",
        "imageURLs": "https://x/a.jpg",
        "aeopAeProductSKUs": '[{"id":"14:10","skuPrice":"10","ipmSkuStock":"1","aeopSKUProperty":[{"skuPropertyId":14,"propertyValueId":10}]}]',
        "aeopAeProductPropertys": "[]",
        "productMinPrice": "10",
        "productMaxPrice": "10",
        "freightTemplateId": "1",
        "promiseTemplateId": "0",
    }


class CategoryFallbackTests(unittest.TestCase):
    def test_auto_category_off_keeps_product_category(self):
        cfg = SimpleNamespace(auto_detect_category=False, custom_attr_drop="")
        payload = build_save_payload(_product(), {"categoryId": ""}, action="save_only",
                                     cfg=cfg)
        self.assertEqual(str(payload.get("categoryId")), "100007204")

    def test_auto_category_off_no_category_error_is_actionable(self):
        product = _product()
        product["categoryId"] = ""
        cfg = SimpleNamespace(auto_detect_category=False, custom_attr_drop="")
        with self.assertRaises(ValueError) as ctx:
            build_save_payload(product, {"categoryId": ""}, action="save_only", cfg=cfg)
        text = str(ctx.exception)
        self.assertIn("自动识别类目", text)
        self.assertIn("模板商品", text)


class VideoSkipSeverityTests(unittest.TestCase):
    def _pub(self, **cfg):
        from aeclone.services.publisher import Publisher
        pub = object.__new__(Publisher)
        base = dict(video_source="template", template_product_id="tpl")
        base.update(cfg)
        pub.cfg = SimpleNamespace(**base)
        pub.dxm = object()
        return pub

    def test_template_without_video_is_not_error(self):
        pub = self._pub()
        res = SimpleNamespace(steps=[])
        p = {"images": ["https://x/a.jpg"]}
        with patch("aeclone.services.publisher._cached_template_edit", return_value={}):
            pub._prepare_video(p, res, {"raw": {}}, dry_run=False)
        step = next(s for s in res.steps if getattr(s, "name", "") == "视频")
        self.assertTrue(step.ok, step.detail)
        self.assertIn("没有视频", step.detail)

    def test_template_csp_video_id_is_reused(self):
        pub = self._pub()
        res = SimpleNamespace(steps=[])
        p = {"images": []}
        with patch("aeclone.services.publisher._cached_template_edit",
                   return_value={"cspVideoId": "220114593302591924"}):
            pub._prepare_video(p, res, {"raw": {}}, dry_run=False)
        self.assertEqual(p["csp_video_id"], "220114593302591924")
        step = next(s for s in res.steps if getattr(s, "name", "") == "视频")
        self.assertTrue(step.ok, step.detail)
        self.assertIn("模板商品视频", step.detail)

    def test_collected_video_fetches_detail_when_list_lacks_url(self):
        class FakeDxm:
            def _get(self, path, params):
                return {"data": {"product": {"videoUrl": "https://v.example/x.mp4"}}}
        pub = self._pub(video_source="collected")
        pub.dxm = FakeDxm()
        res = SimpleNamespace(steps=[])
        p = {"id": "184807709078469053", "images": []}
        pub._prepare_video(p, res, {"id": "184807709078469053", "raw": {}}, dry_run=False)
        self.assertEqual(p["video_url"], "https://v.example/x.mp4")
        step = next(s for s in res.steps if getattr(s, "name", "") == "视频")
        self.assertTrue(step.ok, step.detail)
        self.assertIn("videoUrl", step.detail)

    def test_collected_without_video_reports_skipped_not_used(self):
        class FakeDxm:
            def _get(self, path, params):
                return {"data": {"product": {}}}
        pub = self._pub(video_source="collected")
        pub.dxm = FakeDxm()
        res = SimpleNamespace(steps=[])
        p = {"id": "1", "images": []}
        pub._prepare_video(p, res, {"id": "1", "raw": {}}, dry_run=False)
        step = next(s for s in res.steps if getattr(s, "name", "") == "视频")
        self.assertTrue(step.ok, step.detail)
        self.assertIn("没有视频", step.detail)


if __name__ == "__main__":
    unittest.main()
