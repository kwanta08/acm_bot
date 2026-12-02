"""A2（単体）: Word に入れる画像への変換（WebP・HEIC・アニメ GIF・EXIF 回転）。

入力の画像は tests/handover_fakes.py が作る。結果は Pillow で開き直して確かめる
（HEIC の opener をテスト側で登録しない。登録は実装の責任）。
"""

from __future__ import annotations

import io
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pytest
from handover_fakes import (
    BLUE,
    RED,
    animated_gif_bytes,
    exif_rotated_jpeg_bytes,
    heic_bytes,
    jpeg_bytes,
    png_bytes,
    webp_bytes,
)
from PIL import Image

WORD_FORMATS = {"png": "PNG", "jpeg": "JPEG"}


def _open(prepared) -> Image.Image:
    assert prepared.ext in WORD_FORMATS, prepared.ext
    im = Image.open(io.BytesIO(prepared.data))
    assert im.format == WORD_FORMATS[prepared.ext]
    assert im.size == (prepared.width_px, prepared.height_px)
    return im


def _close(c1, c2, tol=60) -> bool:
    return all(abs(a - b) <= tol for a, b in zip(c1[:3], c2[:3]))


def test_webp_is_converted_to_png_or_jpeg():
    from cogs.handover.images import prepare_image

    out = prepare_image(webp_bytes(3, (48, 32)), "photo.webp")
    im = _open(out)
    assert out.converted is True
    assert out.animated is False
    assert im.size == (48, 32)


def test_heic_is_converted_to_png_or_jpeg():
    from cogs.handover.images import prepare_image

    out = prepare_image(heic_bytes(4, (48, 32)), "IMG_0001.HEIC")
    im = _open(out)
    assert out.converted is True
    assert im.size == (48, 32)


def test_animated_gif_uses_the_first_frame():
    from cogs.handover.images import prepare_image

    data = animated_gif_bytes(5, (40, 30), colors=(RED, BLUE))
    assert getattr(Image.open(io.BytesIO(data)), "n_frames", 1) == 2  # 入力の前提
    out = prepare_image(data, "anim.gif")
    im = _open(out).convert("RGB")
    assert out.animated is True
    assert getattr(im, "n_frames", 1) == 1
    assert _close(im.getpixel((20, 15)), RED), im.getpixel((20, 15))


def test_exif_orientation_is_applied():
    from cogs.handover.images import prepare_image

    # 格納は 40x20（左が赤・右が青）、Orientation=6（時計回りに 90 度回して表示）
    out = prepare_image(exif_rotated_jpeg_bytes(6, (40, 20), orientation=6), "phone.jpg")
    im = _open(out).convert("RGB")
    assert (out.width_px, out.height_px) == (20, 40)
    assert _close(im.getpixel((10, 5)), RED), im.getpixel((10, 5))
    assert _close(im.getpixel((10, 35)), BLUE), im.getpixel((10, 35))
    # 回転を焼き込んだ後に向きの情報が残っていない（Word が二重に回さない）
    assert im.getexif().get(0x0112, 1) == 1


def test_long_side_is_capped_at_2000px():
    from cogs.handover.images import prepare_image

    out = prepare_image(png_bytes(7, (4000, 1000)), "wide.png")
    _open(out)
    assert (out.width_px, out.height_px) == (2000, 500)

    out2 = prepare_image(jpeg_bytes(8, (1200, 3000)), "tall.jpg")
    _open(out2)
    assert (out2.width_px, out2.height_px) == (800, 2000)


def test_small_png_keeps_its_size():
    from cogs.handover.images import prepare_image

    out = prepare_image(png_bytes(9, (64, 48)), "small.png")
    _open(out)
    assert (out.width_px, out.height_px) == (64, 48)
    assert out.animated is False


def test_broken_data_raises_image_conversion_error():
    from cogs.handover.images import ImageConversionError, prepare_image

    with pytest.raises(ImageConversionError):
        prepare_image(b"this is not an image", "broken.png")
    with pytest.raises(ImageConversionError):
        prepare_image(webp_bytes(1)[:20], "truncated.webp")
