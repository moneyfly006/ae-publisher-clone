"""Amazon 类目结构更新/路径失效时的自动恢复。

生产日志（2026-11，1.0.18–1.0.25）常见两类失败：
- 保存前：「类目路径不存在：Patio, Lawn & Garden/.../Sprayers」
- 保存时：「您选择的分类结构有更新或者该分类下还有子分类，请重新选择分类!」
修复：按标题关键词重新搜索末级类目；保存报类目错误时自动换类目重试一次。
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aeclone.services.amazon_publish import (  # noqa: E402
    _category_keywords, _category_payload_from_node, recover_category,
    repair_category_payload,
)


def _leaf(cid, name, path):
    return {"categoryId": cid, "categoryName": name, "nodePath": path,
            "isLeaf": 1, "children": []}


class _FakeAmazon:
    def __init__(self, rows):
        self.rows = rows
        self.queries = []

    def search_categories(self, site_code, keyword):
        self.queries.append(keyword)
        return list(self.rows.get(keyword.lower(), []))


class CategoryKeywordTests(unittest.TestCase):
    def test_keywords_skip_common_words(self):
        kws = _category_keywords(
            "5 Ton Diesel Wheeled Backhoe Loader Heavy Duty Construction Machine")
        self.assertIn("Diesel", kws)
        self.assertNotIn("the", [k.lower() for k in kws])
        self.assertLessEqual(len(kws), 3)


class CategoryRecoveryTests(unittest.TestCase):
    def test_recover_picks_best_leaf_by_title(self):
        fake = _FakeAmazon({
            "sprayer": [
                _leaf("111", "Garden Sprayers", "1/2/111"),
                _leaf("222", "Lawn Mowers", "1/3/222"),
            ],
            "backpack": [
                _leaf("333", "Backpack Sprayers", "1/2/333"),
            ],
        })
        node = recover_category(fake, "US", "Gas Backpack Sprayer for Garden")
        self.assertEqual(str(node.get("categoryId")), "333")
        self.assertTrue(fake.queries)

    def test_payload_from_node_updates_category_fields(self):
        payload = {"categoryId": "old", "categoryBrowsePath": "old/path", "fullCid": "old"}
        node = _leaf("333", "Backpack Sprayers", "1/2/333")
        fixed = _category_payload_from_node(payload, node)
        self.assertEqual(fixed["categoryId"], "333")
        self.assertEqual(fixed["categoryBrowsePath"], "1/2/333")
        self.assertEqual(fixed["fullCid"], "333")
        self.assertEqual(payload["categoryId"], "old")  # 不改原对象

    def test_repair_category_payload_uses_marketplace_site(self):
        fake = _FakeAmazon({
            "sprayer": [_leaf("333", "Backpack Sprayers", "1/2/333")],
        })
        payload = {"marketPlaceId": "ATVPDKIKX0DER",
                   "title": "Gas Backpack Sprayer for Garden",
                   "categoryId": "", "categoryBrowsePath": ""}
        fixed = repair_category_payload(fake, payload)
        self.assertIsNotNone(fixed)
        self.assertEqual(fixed["categoryId"], "333")
        self.assertEqual(fixed["categoryBrowsePath"], "1/2/333")

    def test_repair_prefers_same_category_id_new_path(self):
        # Amazon 重组类目后路径变化：按原 categoryId 找回新 nodePath，不按标题乱猜
        _sprayer = _leaf("492090011", "Sprayers", "1/2/3333")
        _sprayer["nodePathId"] = "1/2/3333"
        fake = _FakeAmazon({
            "sprayers": [_sprayer],
            "backpack": [_leaf("830000011", "Picnic Backpack Accessories", "1/9/830000011")],
        })
        payload = {"marketPlaceId": "ATVPDKIKX0DER",
                   "title": "Gas Backpack Sprayer for Garden",
                   "categoryId": "492090011",
                   "categoryBrowsePath": "Old Root/Sprayers"}
        fixed = repair_category_payload(fake, payload)
        self.assertIsNotNone(fixed)
        self.assertEqual(fixed["categoryId"], "492090011")
        self.assertEqual(fixed["categoryBrowsePath"], "1/2/3333")

    def test_repair_returns_none_when_no_match(self):
        fake = _FakeAmazon({})
        payload = {"marketPlaceId": "ATVPDKIKX0DER", "title": "Something",
                   "categoryId": "", "categoryBrowsePath": ""}
        self.assertIsNone(repair_category_payload(fake, payload))


if __name__ == "__main__":
    unittest.main()
