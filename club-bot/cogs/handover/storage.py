"""画像などの実体ファイルの保存先（``HANDOVER_STORAGE_DIR``）。

配置は ``{root}/{guild_id}/{sha256 先頭 2 文字}/{sha256}.{ext}``、生成した .docx は
``{root}/{guild_id}/docs/``。ギルドごとにフォルダを分け、重複排除もギルドの中だけで行う
（別ギルドの同じ内容は別のファイルになる。削除が他ギルドに波及しないため）。

同期 I/O なので、イベントループの上では ``asyncio.to_thread`` 経由で呼ぶこと。
標準ライブラリだけを import する。
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
from pathlib import Path

_GUILD_RE = re.compile(r"[0-9]+")
_EXT_RE = re.compile(r"[a-z0-9]{1,10}")


def _guild_part(guild_id: int | str) -> str:
    text = str(guild_id)
    if not _GUILD_RE.fullmatch(text):
        raise ValueError(f"invalid guild_id: {guild_id!r}")
    return text


class AssetStore:
    def __init__(self, root: Path):
        self.root = Path(root)

    # -- パス ------------------------------------------------------------

    def _safe(self, path: Path, guild: str | None = None) -> Path:
        """root の中に収まることを確かめた絶対パスを返す（外なら ValueError）。

        ``guild`` を渡すと、リンクをたどった後も ``{root}/{guild}`` の中に収まることを求める
        （root の中にある別ギルドのフォルダへのリンクを通さない）。
        """
        root = self.root.resolve()
        resolved = path.resolve()
        base = root / guild if guild is not None else root
        try:
            resolved.relative_to(base)
        except ValueError:
            raise ValueError(f"path escapes the storage root: {path}") from None
        return resolved

    def abspath(self, relpath: str) -> Path:
        rel = str(relpath).replace("\\", "/")
        if not rel or rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
            raise ValueError(f"invalid relative path: {relpath!r}")
        if any(part in ("", ".", "..") for part in rel.split("/")):
            raise ValueError(f"invalid relative path: {relpath!r}")
        return self._safe(self.root / rel, rel.split("/")[0])

    def exists(self, relpath: str) -> bool:
        return self.abspath(relpath).is_file()

    def doc_path(self, guild_id: int | str, filename: str) -> Path:
        name = str(filename)
        if (
            not name
            or name in (".", "..")
            or "/" in name
            or "\\" in name
            or "\x00" in name
            or re.match(r"^[A-Za-z]:", name)
        ):
            raise ValueError(f"invalid filename: {filename!r}")
        guild = _guild_part(guild_id)
        return self._safe(self.root / guild / "docs" / name, guild)

    # -- 保存 ------------------------------------------------------------

    def save(self, guild_id: int | str, data: bytes, ext: str) -> tuple[str, str]:
        """内容を保存し ``(sha256, 相対パス)`` を返す。同じ内容は 1 つにまとめる。"""
        guild = _guild_part(guild_id)
        ext_norm = str(ext).lower().lstrip(".")
        if not _EXT_RE.fullmatch(ext_norm):
            raise ValueError(f"invalid extension: {ext!r}")
        digest = hashlib.sha256(data).hexdigest()
        rel = f"{guild}/{digest[:2]}/{digest}.{ext_norm}"
        target = self.abspath(rel)
        if target.is_file():
            return digest, rel
        target.parent.mkdir(parents=True, exist_ok=True)
        # 書きかけのファイルを見せないよう、同じフォルダの一時ファイルから置き換える
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return digest, rel

    # -- 容量・削除 --------------------------------------------------------

    def usage_ratio(self) -> float:
        """保存先のあるファイルシステムの使用率（0.0〜1.0）。"""
        probe = self.root
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        usage = shutil.disk_usage(probe)
        if usage.total <= 0:
            return 0.0
        return min(1.0, max(0.0, usage.used / usage.total))

    def purge_guild(self, guild_id: int | str) -> int:
        """``{root}/{guild_id}/`` を丸ごと消し、消したファイル数を返す。"""
        guild = _guild_part(guild_id)
        raw = self.root / guild
        if raw.is_symlink():  # リンクの先（別ギルドかもしれない）を消さない
            raise ValueError(f"guild folder is a symlink: {raw}")
        folder = self._safe(raw, guild)
        if not folder.exists():
            return 0
        if not folder.is_dir():
            raise ValueError(f"not a guild folder: {folder}")
        count = sum(1 for p in folder.rglob("*") if p.is_file() or p.is_symlink())
        shutil.rmtree(folder)
        return count
