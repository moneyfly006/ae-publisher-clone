from pathlib import Path
import json
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from aeclone.api import ApiClient, ApiError


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.ok = status < 400
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, subscription, usage):
        self.subscription = subscription
        self.usage = usage

    def get(self, url, **kwargs):
        if url.endswith("/v1/dashboard/billing/subscription"):
            return FakeResponse(self.subscription)
        if url.endswith("/v1/dashboard/billing/usage"):
            return FakeResponse(self.usage)
        raise AssertionError("unexpected url " + url)


def client(subscription, usage):
    return ApiClient("https://api.example.test", "sk-test",
                     session=FakeSession(subscription, usage))


class BalanceTests(unittest.TestCase):
    def test_wallet_balance_uses_limit_minus_usage(self):
        # 新 Key 生产返回：账户余量 50,000,000 quota → 100 元，
        # total_usage 为 3035.603（分），换算 30.35603 元。
        result = client({"hard_limit_usd": 130.356},
                        {"total_usage": 3035.603}).balance()
        self.assertAlmostEqual(result["remain"], 100.0, places=4)
        self.assertFalse(result["unlimited"])

    def test_newapi_unlimited_sentinel_is_not_displayed_as_balance(self):
        # 生产故障数据：100000000 是无限额度哨兵，旧版显示成 ¥99,999,969。
        result = client({"hard_limit_usd": 100_000_000},
                        {"total_usage": 3035.603}).balance()
        self.assertIsNone(result["remain"])
        self.assertTrue(result["unlimited"])

    def test_billing_error_in_200_body_is_not_treated_as_zero_balance(self):
        with self.assertRaisesRegex(ApiError, "读取余额额度接口失败"):
            client({"error": {"message": "Invalid token"}},
                   {"total_usage": 0}).balance()

    def test_missing_fields_raise_clear_error(self):
        with self.assertRaisesRegex(ApiError, "缺少 hard_limit_usd"):
            client({"soft_limit_usd": 100}, {"total_usage": 0}).balance()
        with self.assertRaisesRegex(ApiError, "缺少 hard_limit_usd"):
            client({"hard_limit_usd": 100}, {"used": 0}).balance()

    def test_empty_billing_response_is_an_error_not_zero_balance(self):
        with self.assertRaisesRegex(ApiError, "接口不可用或返回为空"):
            client({}, {"total_usage": 0}).balance()


if __name__ == "__main__":
    unittest.main(verbosity=2)
