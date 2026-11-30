"""日志清理相关修复：SKU 前缀为空、变种属性缺失时的兜底。"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aeclone.services.publisher import Publisher  # noqa: E402


def _cfg(**over):
    base = dict(
        custom_sku_prefix="", custom_sku_prefix_enable=True,
        only_sku_prefix_checkbox=True, sku_split_char="-",
        stock_quantity="", auto_generate_sku_code=False,
        combo_enable=False, combo_multiplier="2", combo_prefix="套装",
        max_sku_count=256,
    )
    base.update(over)
    return SimpleNamespace(**base)


class PrefixEmptyTests(unittest.TestCase):
    def test_only_prefix_with_empty_prefix_keeps_original_sku(self):
        pub = object.__new__(Publisher)
        pub.cfg = _cfg()
        product = {"skus": [{"sku": "ABC-001"}, {"sku": "ABC-002"}]}
        out = pub._normalize(product)
        self.assertEqual([s["sku"] for s in out["skus"]], ["ABC-001", "ABC-002"])

    def test_only_prefix_with_real_prefix_rewrites(self):
        pub = object.__new__(Publisher)
        pub.cfg = _cfg(custom_sku_prefix="MY", sku_split_char="-")
        out = pub._normalize({"skus": [{"sku": "ABC-001"}]})
        self.assertEqual(out["skus"][0]["sku"], "MY-001")


class VariantAttrFallbackTests(unittest.TestCase):
    def test_uses_sku_attributes_when_product_attributes_missing(self):
        pub = object.__new__(Publisher)
        pub.cfg = _cfg(custom_sku_prefix="")
        p = {
            "attributes": [],
            "skus": [
                {"sku": "A", "attributes": {"Model Number": "X1", "Power": "16kw"}},
                {"sku": "B", "prop": {"Model Number": "X2"}},
            ],
            "target_attributes": [],
        }
        names = pub._variant_attr_names(p)
        self.assertEqual(names, ["Model Number", "Power"])
        pub._map_variants(p)
        self.assertEqual(p["_variant_attrs"], ["Model Number", "Power"])


if __name__ == "__main__":
    unittest.main()
