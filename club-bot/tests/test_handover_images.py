"""handover: images.py の追加確認（受入テスト test_handover_accept_images.py の補い）。"""

from __future__ import annotations

import io
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pytest
from handover_fakes import jpeg_bytes, png_bytes
from PIL import Image

from cogs.handover import images


def test_jpeg_stays_jpeg_and_is_not_marked_converted():
    out = images.prepare_image(jpeg_bytes(1, (64, 48)), "a.jpg")
    assert out.ext == "jpeg"
    assert out.converted is False


def test_png_stays_png_and_keeps_alpha():
    buf = io.BytesIO()
    Image.new("RGBA", (10, 10), (255, 0, 0, 0)).save(buf, format="PNG")
    out = images.prepare_image(buf.getvalue(), "a.png")
    assert out.ext == "png"
    assert out.converted is False
    assert Image.open(io.BytesIO(out.data)).mode == "RGBA"


def test_transparent_webp_becomes_png():
    buf = io.BytesIO()
    Image.new("RGBA", (10, 10), (0, 255, 0, 0)).save(buf, format="WEBP", lossless=True)
    out = images.prepare_image(buf.getvalue(), "a.webp")
    assert out.ext == "png"
    assert out.converted is True


def test_avif_is_converted():
    buf = io.BytesIO()
    try:
        Image.new("RGB", (32, 24), (10, 200, 10)).save(buf, format="AVIF")
    except Exception:  # noqa: BLE001
        pytest.skip("この環境の Pillow は AVIF を書けない")
    out = images.prepare_image(buf.getvalue(), "a.avif")
    assert out.converted is True
    assert (out.width_px, out.height_px) == (32, 24)


def test_exactly_2000px_is_not_resized():
    out = images.prepare_image(png_bytes(2, (2000, 10)), "w.png")
    assert (out.width_px, out.height_px) == (2000, 10)


def test_oversized_pixel_count_is_rejected(monkeypatch):
    monkeypatch.setattr(images, "MAX_PIXELS", 100)
    with pytest.raises(images.ImageConversionError):
        images.prepare_image(png_bytes(3, (20, 20)), "big.png")


def test_empty_data_is_rejected():
    with pytest.raises(images.ImageConversionError):
        images.prepare_image(b"", "x.png")


def test_jpeg_quality_is_85():
    src = Image.effect_noise((300, 200), 60).convert("RGB")
    buf = io.BytesIO()
    src.save(buf, format="JPEG", quality=100)
    out = images.prepare_image(buf.getvalue(), "q.jpg")
    assert out.ext == "jpeg"
    expected = io.BytesIO()
    Image.open(io.BytesIO(buf.getvalue())).convert("RGB").save(
        expected, format="JPEG", quality=85, optimize=True
    )
    got = Image.open(io.BytesIO(out.data)).quantization
    want = Image.open(io.BytesIO(expected.getvalue())).quantization
    assert got == want
