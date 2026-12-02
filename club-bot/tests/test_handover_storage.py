"""handover: AssetStore（保存先・重複排除・root の外の拒否・削除）。"""

from __future__ import annotations

import hashlib
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import pytest

from cogs.handover import storage


def _store(tmp_path):
    return storage.AssetStore(tmp_path / "root")


def test_save_uses_sha256_path(tmp_path):
    st = _store(tmp_path)
    data = b"hello"
    digest, rel = st.save(111, data, "png")
    assert digest == hashlib.sha256(data).hexdigest()
    assert rel == f"111/{digest[:2]}/{digest}.png"
    assert st.abspath(rel).read_bytes() == data
    assert st.exists(rel)


def test_same_content_is_stored_once(tmp_path):
    st = _store(tmp_path)
    d1, r1 = st.save(111, b"same", "png")
    path = st.abspath(r1)
    mtime = path.stat().st_mtime_ns
    d2, r2 = st.save(111, b"same", "png")
    assert (d1, r1) == (d2, r2)
    assert path.stat().st_mtime_ns == mtime
    files = [p for p in (tmp_path / "root").rglob("*") if p.is_file()]
    assert len(files) == 1  # 一時ファイルも残らない


def test_same_content_in_two_guilds_is_two_files(tmp_path):
    st = _store(tmp_path)
    _, ra = st.save(111, b"x", "png")
    _, rb = st.save(222, b"x", "png")
    assert ra != rb
    assert st.exists(ra) and st.exists(rb)


def test_paths_outside_root_are_rejected(tmp_path):
    st = _store(tmp_path)
    for bad in ("../x", "111/../../x", "/etc/passwd", "C:/x", "..\\x", "", "a//b", "./a"):
        with pytest.raises(ValueError):
            st.abspath(bad)
        with pytest.raises(ValueError):
            st.exists(bad)


def test_symlink_pointing_outside_is_rejected(tmp_path):
    st = _store(tmp_path)
    st.save(111, b"x", "png")
    outside = tmp_path / "outside"
    outside.mkdir()
    link = st.root / "999"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink を作れない環境")
    with pytest.raises(ValueError):
        st.abspath("999/anything.png")


def test_bad_guild_id_and_ext_are_rejected(tmp_path):
    st = _store(tmp_path)
    for g in ("../x", "a/b", "", "1 2", "111\n"):
        with pytest.raises(ValueError):
            st.save(g, b"x", "png")
        with pytest.raises(ValueError):
            st.doc_path(g, "a.docx")
        with pytest.raises(ValueError):
            st.purge_guild(g)
    for e in ("../png", "p/g", "", "png;", "png\n"):
        with pytest.raises(ValueError):
            st.save(111, b"x", e)
    assert not (tmp_path / "x").exists()


def test_ext_is_normalized(tmp_path):
    st = _store(tmp_path)
    _, rel = st.save(111, b"x", ".PNG")
    assert rel.endswith(".png")


def test_doc_path_is_under_the_guild_docs_folder(tmp_path):
    st = _store(tmp_path)
    p = st.doc_path(111, "a.docx")
    assert p == (st.root / "111" / "docs" / "a.docx").resolve()
    for bad in ("../a.docx", "x/a.docx", "x\\a.docx", "..", ""):
        with pytest.raises(ValueError):
            st.doc_path(111, bad)


def test_usage_ratio_is_between_zero_and_one(tmp_path):
    st = _store(tmp_path)  # root はまだ無い（親をたどる）
    assert 0.0 <= st.usage_ratio() <= 1.0


def test_usage_ratio_reads_the_disk_usage(tmp_path, monkeypatch):
    from collections import namedtuple

    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda p: usage(1000, 850, 150))
    assert _store(tmp_path).usage_ratio() == pytest.approx(0.85)
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda p: usage(0, 0, 0))
    assert _store(tmp_path).usage_ratio() == 0.0


def test_purge_guild_removes_only_that_guild(tmp_path):
    st = _store(tmp_path)
    _, a1 = st.save(111, b"a1", "png")
    _, a2 = st.save(111, b"a2", "jpeg")
    st.doc_path(111, "d.docx").parent.mkdir(parents=True, exist_ok=True)
    st.doc_path(111, "d.docx").write_bytes(b"doc")
    _, b1 = st.save(1111, b"b1", "png")  # 前方一致するギルド ID
    _, c1 = st.save(222, b"c1", "png")
    assert st.purge_guild(111) == 3
    assert not st.exists(a1) and not st.exists(a2)
    assert not (st.root / "111").exists()
    assert st.exists(b1) and st.exists(c1)
    assert st.purge_guild(111) == 0  # 二度目は何もしない
    assert st.purge_guild(999) == 0


def _link(link, target):
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink を作れない環境")


def test_symlink_to_another_guild_is_not_followed(tmp_path):
    st = _store(tmp_path)
    _, victim = st.save(222, b"victim", "png")
    _link(st.root / "333", st.root / "222")
    with pytest.raises(ValueError):
        st.purge_guild(333)
    assert st.exists(victim)
    with pytest.raises(ValueError):
        st.abspath(victim.replace("222/", "333/", 1))
    with pytest.raises(ValueError):
        st.save(333, b"more", "png")
    with pytest.raises(ValueError):
        st.doc_path(333, "a.docx")
    assert not any(p.name.startswith("more") for p in (st.root / "222").rglob("*"))
