"""2026-12-02 ~ 12-09 线上日志问题回归：

- 必填属性被平台标记 visible=0 时不能跳过（发布报「必填属性不能为空」）
- 列表接口 productStatusType 为空、offline 商品被误判「状态未知」整批跳过
- 自有图床故障时营销图退到店小秘相册上传
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PIL import Image  # noqa: E402

from aeclone.integrations.dianxiaomi import DianxiaomiClient  # noqa: E402
from aeclone.services import smt_attributes as SA  # noqa: E402
from aeclone.services.publisher import Publisher  # noqa: E402


def _hidden_required_attrs():
    return [{
        "arrtNameId": "999001", "nameEn": "Hidden Required", "nameZh": "隐藏必填",
        "required": 1, "sku": 0, "visible": 0,
        "values": json.dumps([{"id": "11", "names": {"en": "Option A"}}]),
    }]


class HiddenRequiredAttributeTests(unittest.TestCase):
    def test_repair_adds_required_even_if_invisible(self):
        rep = SA.repair_product_attributes(
            {"id": "1", "categoryId": "100", "aeopAeProductPropertys": "[]"},
            _hidden_required_attrs())
        props = json.loads(rep["payload"]["aeopAeProductPropertys"])
        ids = {str(p.get("attrNameId")) for p in props}
        self.assertIn("999001", ids, props)

    def test_detect_missing_reports_required_invisible(self):
        attrs = SA.parse_category_attributes(_hidden_required_attrs())
        missing = SA.detect_missing({"id": "1", "categoryId": "100"}, attrs)
        names = [m.get("name") for m in missing]
        self.assertIn("Hidden Required", names, missing)


class StatusMappingTests(unittest.TestCase):
    def _map(self, **item):
        c = object.__new__(DianxiaomiClient)
        return c._map_item(item)

    def test_offline_wait_publish_is_editable(self):
        row = self._map(id="1", dxmState="offline", dxmOfflineState="waitPublish")
        self.assertEqual(row["status"], "waitPublish")

    def test_offline_publish_fail_is_editable(self):
        row = self._map(id="1", dxmState="offline", dxmOfflineState="publishFail")
        self.assertEqual(row["status"], "publishFail")

    def test_offline_plain_is_offline(self):
        row = self._map(id="1", dxmState="offline", dxmOfflineState="offline")
        self.assertEqual(row["status"], "offline")

    def test_draft(self):
        row = self._map(id="1", dxmState="draft")
        self.assertEqual(row["status"], "draft")


class MarketingFallbackTests(unittest.TestCase):
    def test_host_failure_falls_back_to_dianxiaomi_album(self):
        tmp = Path(tempfile.mkdtemp())
        src = tmp / "main.jpg"
        Image.new("RGB", (1000, 1000), (250, 250, 250)).save(src, "JPEG")
        pub = object.__new__(Publisher)
        pub.cfg = SimpleNamespace(upload_full_cid="cid-1")
        pub.dxm = object()
        res = SimpleNamespace(steps=[])
        with patch("aeclone.services.hosting.upload", side_effect=RuntimeError("host down")), \
             patch("aeclone.integrations.cos_upload.upload_image",
                   return_value=SimpleNamespace(url="https://dxm.example/mk.jpg")):
            out = pub._market_images_for(str(src), res)
        self.assertEqual(out, ["https://dxm.example/mk.jpg"] * 2)
        self.assertTrue(any("店小秘相册" in getattr(s, "detail", "") for s in res.steps))


if __name__ == "__main__":
    unittest.main()
