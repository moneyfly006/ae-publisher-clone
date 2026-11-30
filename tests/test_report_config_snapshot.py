"""日志上报附带「脱敏配置快照」：管理员可判断客户配置问题还是程序问题。"""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aeclone.config import AppConfig  # noqa: E402
from aeclone.core import report  # noqa: E402


def _cfg():
    return AppConfig({
        "api_key": "sk-super-secret-123",
        "license_token": "tok-secret",
        "manual_cookies": {"dxm_i": "cookie-secret"},
        "amazon_cookies": "dxm_i=amz-secret",
        "only_sku_prefix_checkbox": True,
        "custom_sku_prefix_enable": True,
        "custom_sku_prefix": "",
        "auto_generate_sku_code": False,
        "enable_ai_title": True,
        "title_prompt": "p" * 5000,
        "overlay_watermark_enable": True,
        "watermark": "",
    })


class SnapshotTests(unittest.TestCase):
    def test_sensitive_values_redacted(self):
        snap = report.config_snapshot(_cfg())
        settings = snap["settings"]
        self.assertEqual(settings["api_key"], "<redacted>")
        self.assertEqual(settings["license_token"], "<redacted>")
        self.assertEqual(settings["manual_cookies"], "<redacted>")
        self.assertEqual(settings["amazon_cookies"], "<redacted>")
        self.assertNotIn("sk-super-secret-123", json.dumps(snap, ensure_ascii=False))
        self.assertNotIn("cookie-secret", json.dumps(snap, ensure_ascii=False))

    def test_long_text_truncated(self):
        snap = report.config_snapshot(_cfg())
        prompt = snap["settings"]["title_prompt"]
        self.assertLessEqual(len(prompt), 4100)
        self.assertIn("截断", prompt)

    def test_changed_only_non_defaults(self):
        snap = report.config_snapshot(_cfg())
        changed = snap["changed"]
        self.assertIn("title_prompt", changed)
        self.assertIn("overlay_watermark_enable", changed)
        self.assertNotIn("api_key", changed)

    def test_warnings_include_config_conflicts(self):
        snap = report.config_snapshot(_cfg())
        titles = " ".join(w["title"] for w in snap["warnings"])
        self.assertIn("水印", titles)

    def test_upload_payload_contains_redacted_config(self):
        sent = {}

        class Resp:
            status_code = 200
            text = "ok"

        def fake_post(url, json=None, timeout=None):
            sent.update(json or {})
            return Resp()

        with patch("aeclone.core.report.config_snapshot",
                   return_value={"settings": {"api_key": "<redacted>", "x": 1},
                                 "changed": {"x": 1}, "warnings": []}), \
             patch("requests.post", fake_post):
            res = report.upload("https://license.example.invalid", "ID-1", "log")
        self.assertTrue(res.get("ok"), res)
        self.assertIn("config", sent)
        self.assertEqual(sent["config"]["settings"]["api_key"], "<redacted>")


if __name__ == "__main__":
    unittest.main()
