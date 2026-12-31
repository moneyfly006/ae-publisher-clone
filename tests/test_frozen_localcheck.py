from pathlib import Path
import contextlib
import io
import sys
import socket
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"src"))
from aeclone.localcheck import run
from aeclone.platforms import PageItem, get_platform

class LocalCheckTests(unittest.TestCase):
    def test_packaging_smoke_checks_need_no_network_or_shop(self):
        with patch.object(socket.socket,"connect",side_effect=AssertionError("network forbidden")):
            self.assertEqual(run(),0)

    def test_retired_automatic_collection_page_is_still_rejected(self):
        """旧自动处理采集箱入口要拦住，但商品准备里的选品页不能被误伤。"""
        real = get_platform
        retired = PageItem(999, "采集箱商品", "自动处理", "INVENTORY_2_OUTLINED", "listing")

        def platform_with_retired_page(name):
            platform = real(name)
            if name != "amazon":
                return platform
            return platform.__class__(**{**platform.__dict__,
                                         "pages": platform.pages + (retired,)})

        output = io.StringIO()
        with patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")), \
             patch("aeclone.platforms.get_platform", side_effect=platform_with_retired_page), \
             contextlib.redirect_stdout(output):
            self.assertEqual(run(), 1)
        self.assertIn("Retired list page is still in navigation", output.getvalue())

if __name__=='__main__':unittest.main(verbosity=2)
