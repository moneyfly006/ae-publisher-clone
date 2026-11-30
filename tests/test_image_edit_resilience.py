"""图片编辑韧性：多图 524 时自动降采样并逐级减少输入图重试。

生产日志（2026-11）最常见错误：6 张主图融合 → HTTP 524（126s×2）。修复后
先降采样，再按 3→2→1 张逐级重试，1 张通常 <60s 能成功。
"""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PIL import Image  # noqa: E402

from aeclone.api import ApiError  # noqa: E402
from aeclone.services import ImageService, _downscale_for_edit  # noqa: E402


def _make_image(path: Path, size=(2000, 2000)):
    Image.new("RGB", size, (200, 100, 50)).save(path, "PNG")
    return path


class _FakeClient:
    def __init__(self, fail_counts=(2,), url="https://img/out.jpg"):
        self.fail_counts = list(fail_counts)
        self.calls = []
        self.url = url

    def images_edit(self, model, prompt, images, allow_fallback=True, **_kw):
        files = list(images)
        self.calls.append({
            "model": model, "n": len(files),
            "sizes": [Image.open(f).size for f in files if Path(f).is_file()],
        })
        if self.fail_counts and self.fail_counts[0] > 0:
            self.fail_counts[0] -= 1
            raise ApiError("HTTP 524: gateway timeout", 524, "")
        return self.url


class DownscaleTests(unittest.TestCase):
    def test_large_image_downscaled(self):
        tmp = Path(tempfile.mkdtemp())
        src = _make_image(tmp / "big.png", (2400, 1200))
        out = Path(_downscale_for_edit(src, 1280, tmp))
        self.assertLessEqual(max(Image.open(out).size), 1280)
        self.assertNotEqual(out, src)

    def test_small_image_kept(self):
        tmp = Path(tempfile.mkdtemp())
        src = _make_image(tmp / "small.png", (800, 600))
        self.assertEqual(Path(_downscale_for_edit(src, 1280, tmp)), src)


class ImageEditLadderTests(unittest.TestCase):
    def _service(self, client):
        cfg = SimpleNamespace(image_retry_times=0)
        return ImageService(client, cfg)

    def test_multi_image_524_falls_back_to_one_image(self):
        tmp = Path(tempfile.mkdtemp())
        files = [_make_image(tmp / f"i{i}.png") for i in range(3)]
        client = _FakeClient(fail_counts=(2,))
        svc = self._service(client)
        url = svc._img_edit("merge these photos", files,
                            model="qwen-image-2.1-turbo")
        self.assertEqual(url, "https://img/out.jpg")
        self.assertEqual([c["n"] for c in client.calls], [3, 2, 1])
        # 第一次调用前已降采样（2000px → 1280/1024）
        self.assertLessEqual(max(client.calls[0]["sizes"][0]), 1280)
        self.assertLessEqual(max(client.calls[1]["sizes"][0]), 1024)
        self.assertLessEqual(max(client.calls[2]["sizes"][0]), 1024)

    def test_single_image_retries_once_then_raises(self):
        tmp = Path(tempfile.mkdtemp())
        files = [_make_image(tmp / "one.png", (1000, 1000))]
        client = _FakeClient(fail_counts=(5,))
        svc = self._service(client)
        with self.assertRaises(ApiError):
            svc._img_edit("edit", files, model="qwen-image-2.1-turbo")
        self.assertEqual([c["n"] for c in client.calls], [1])

    def test_text_to_image_model_rejected_for_edit(self):
        tmp = Path(tempfile.mkdtemp())
        files = [_make_image(tmp / "one.png", (100, 100))]
        svc = self._service(_FakeClient())
        with self.assertRaises(RuntimeError) as ctx:
            svc._img_edit("edit", files, model="z-image-turbo")
        self.assertIn("只支持文生图", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
