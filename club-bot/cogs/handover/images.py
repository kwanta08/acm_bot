"""Word に入れる画像への変換（仕様 6 章「変換」）。

- EXIF の向きを補正して焼き込む
- 長辺 2000px・JPEG 品質 85 を上限に縮小する（小さい画像は拡大しない）
- WebP・HEIC・AVIF などは PNG か JPEG にする（透明や色数の少ない図は PNG、写真は JPEG）
- アニメーションは 1 フレーム目だけ使う

Pillow と pillow-heif は重いので、関数の中で遅延 import する（ADR 0013）。
同期処理なので、イベントループの上では ``asyncio.to_thread`` 経由で呼ぶこと。
"""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass
from typing import Literal

logger = logging.getLogger(__name__)

MAX_LONG_SIDE = 2000
JPEG_QUALITY = 85
# 展開後の画素数の上限。圧縮爆弾（小さいファイルで巨大な画像）でメモリを使い切らないため
MAX_PIXELS = 100_000_000

_WORD_NATIVE = {"PNG", "JPEG"}


class ImageConversionError(Exception):
    """画像を読めない、または変換できない。"""


@dataclass(frozen=True)
class PreparedImage:
    data: bytes
    ext: Literal["png", "jpeg"]
    width_px: int
    height_px: int
    animated: bool
    converted: bool


_heif_registered = False


def _register_heif() -> None:
    global _heif_registered
    if _heif_registered:
        return
    try:
        from pillow_heif import register_heif_opener

        register_heif_opener()
    except Exception:
        logger.warning("pillow_heif を登録できない。HEIC は読めない", exc_info=True)
    _heif_registered = True


def prepare_image(data: bytes, filename: str) -> PreparedImage:
    """画像のバイト列を Word に入れられる PNG / JPEG にする。読めなければ ImageConversionError。"""
    from PIL import Image, ImageOps

    _register_heif()
    try:
        src = Image.open(io.BytesIO(data))
        src_format = (src.format or "").upper()
        if src.width * src.height > MAX_PIXELS:
            raise ImageConversionError(f"image is too large: {filename}")
        animated = bool(getattr(src, "is_animated", False)) or getattr(src, "n_frames", 1) > 1
        if animated:
            src.seek(0)
        src.load()
        im = ImageOps.exif_transpose(src)  # 向きを焼き込み、Orientation を外した画像を返す
        has_alpha = im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info
        use_png = has_alpha or im.mode == "P" or src_format in ("PNG", "GIF")
        if src_format == "JPEG":
            use_png = False
        if im.width > MAX_LONG_SIDE or im.height > MAX_LONG_SIDE:
            scale = MAX_LONG_SIDE / max(im.width, im.height)
            size = (max(1, round(im.width * scale)), max(1, round(im.height * scale)))
            im = im.convert("RGBA" if has_alpha else "RGB").resize(size, Image.LANCZOS)
        out = io.BytesIO()
        if use_png:
            if im.mode not in ("RGB", "RGBA", "L", "LA"):
                im = im.convert("RGBA" if has_alpha else "RGB")
            im.save(out, format="PNG", optimize=True)
            ext: Literal["png", "jpeg"] = "png"
        else:
            if im.mode != "RGB":
                im = im.convert("RGB")
            im.save(out, format="JPEG", quality=JPEG_QUALITY, optimize=True)
            ext = "jpeg"
        return PreparedImage(
            data=out.getvalue(),
            ext=ext,
            width_px=im.width,
            height_px=im.height,
            animated=animated,
            converted=src_format not in _WORD_NATIVE,
        )
    except ImageConversionError:
        raise
    except Exception as exc:  # Pillow は壊れた入力でさまざまな例外を出す
        raise ImageConversionError(f"cannot convert {filename}: {exc}") from exc
