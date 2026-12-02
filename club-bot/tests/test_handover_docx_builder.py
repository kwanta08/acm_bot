"""W5: docx_builder が組み立てる .docx の構成・書式・リンク・画像（仕様 5〜7 章）。

検査は python-docx と ``tests/handover_fakes.scan_docx`` で .docx を開き直して行い、
verifier や docx_builder の走査用の関数を使わない。ID・名前はすべて作り物。
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import io
import re
from pathlib import Path

import docx
import pytest
from docx.oxml.ns import qn
from docx.shared import Emu
from handover_fakes import animated_gif_bytes, jpeg_bytes, png_bytes, scan_docx

from cogs.handover import docx_builder
from cogs.handover.models import (
    DocFile,
    DocImage,
    DocPlan,
    DocThread,
    SourceEntry,
    Statement,
)

G = 100000000000000001
JUMP = f"https://discord.com/channels/{G}/200000000000000001/300000000000000001"


def _jump(n: int) -> str:
    return f"https://discord.com/channels/{G}/200000000000000001/3000000000000000{n:02d}"


def _source(n: int, *, state: str = "通常", content: str | None = "原文です", title: str = "治具の件"):
    return SourceEntry(
        source_id=f"S-{n:03d}", message_id=f"3000000000000000{n:02d}",
        thread_id="200000000000000001", thread_title=title, author_name="テスト太郎",
        created_at="2026-05-14T10:30:00+09:00", state=state, jump_url=_jump(n), content=content,
    )


def _image(tmp_path: Path, n: int, data: bytes, *, asset: str | None = None, source: int = 1,
           spoiler: bool = False, embed: bool = False, url: str | None = None,
           name: str | None = None) -> DocImage:
    path = tmp_path / f"img{n}.bin"
    path.write_bytes(data)
    return DocImage(
        asset_id=asset or f"A{n}", source_id=f"S-{source:03d}", path=str(path),
        filename=name or f"photo{n}.png", author_name="テスト太郎", date="2026-05-14",
        is_spoiler=spoiler, from_embed=embed, source_url=url,
    )


def _thread(**kw) -> DocThread:
    base = {
        "thread_id": "200000000000000001", "title": "治具の件", "tag_names": ["設計"], "owner_name": "テスト太郎",
        "created_date": "2026-05-10", "jump_url": JUMP, "sections": {}, "raw_source_ids": [],
        "unsummarized_source_ids": [], "images_by_source": {},
    }
    base.update(kw)
    return DocThread(**base)


def _plan(**kw) -> DocPlan:
    base = {
        "guild_id": G, "doc_id": "HD-0123abcd", "club_name": "テストサークル", "team_name": "テスト設計班",
        "mode": "summary", "period_from": None, "period_to": None, "generated_at": "2026-11-15T09:00:00+09:00",
        "overview": [Statement("班の方針。", ("S-001",))], "open_issues": [],
        "threads": [_thread(sections={"overview": [Statement("治具は 60 度で温める。",
                                                           ("S-001", "S-002"))]})],
        "other_images": [], "files": [], "sources": [_source(1), _source(2)],
    }
    base.update(kw)
    return DocPlan(**base)


def _build(tmp_path: Path, plan: DocPlan, **kw) -> tuple[Path, bytes]:
    out = tmp_path / "out" / "doc.docx"
    docx_builder.build_docx(plan, out, **kw)
    return out, out.read_bytes()


def _doc(data: bytes):
    return docx.Document(io.BytesIO(data))


# ---------------------------------------------------------------------------
# 構成と書式
# ---------------------------------------------------------------------------


def test_cover_toc_chapters_and_update_prompt(tmp_path):
    _, data = _build(tmp_path, _plan(period_from="2026-04-01", period_to="2026-09-30"))
    scan = scan_docx(data)
    texts = [p.text for p in scan.paragraphs]
    assert "テストサークル 引き継ぎ資料　テスト設計班" in texts  # P8: 値は DocPlan から
    assert any(t.startswith("対象期間") and "2026-04-01 ～ 2026-09-30" in t for t in texts)
    assert any("HD-0123abcd" in t and t.startswith("資料 ID") for t in texts)
    assert any(t.startswith("対象") and "投稿 1 件・画像 0 枚" in t for t in texts)
    heads = [p.text for p in scan.paragraphs if p.style.startswith("Heading 1")]
    assert heads == ["第1章　班の総括", "第2章　投稿別まとめ", "第3章　その他の画像",
                     "付録A　添付ファイル一覧", "付録B　出典一覧", "付録C　原文アーカイブ"]

    doc = _doc(data)
    body = doc.element.body
    instr = [e.text for e in body.iter(qn("w:instrText"))]
    assert any(i.strip().startswith("TOC ") for i in instr)
    upd = doc.settings.element.find(qn("w:updateFields"))
    assert upd is not None and upd.get(qn("w:val")) == "true"


def test_page_setup_header_footer_and_fonts(tmp_path):
    _, data = _build(tmp_path, _plan())
    doc = _doc(data)
    sec = doc.sections[0]
    assert (sec.page_width.mm, sec.page_height.mm) == pytest.approx((210, 297), abs=0.1)
    for m in (sec.left_margin, sec.right_margin, sec.top_margin, sec.bottom_margin):
        assert m.mm == pytest.approx(25, abs=0.1)
    assert "HD-0123abcd" in sec.header.paragraphs[0].text
    assert "テスト設計班" in sec.header.paragraphs[0].text
    assert any(e.get(qn("w:instr")).strip() == "PAGE"
               for e in sec.footer._element.iter(qn("w:fldSimple")))
    normal = doc.styles["Normal"]
    assert normal.font.size.pt == 10.5
    assert normal.element.rPr.find(qn("w:rFonts")).get(qn("w:eastAsia")) == "游明朝"
    h1 = doc.styles["Heading 1"]
    assert h1.element.rPr.find(qn("w:rFonts")).get(qn("w:eastAsia")) == "游ゴシック"


def test_bundled_template_defines_the_contract_styles():
    d = docx.Document(str(docx_builder.DEFAULT_TEMPLATE))
    names = {s.name for s in d.styles}
    assert {"HandoverStatement", "HandoverCaption", "HandoverRaw"} <= names
    assert [p.text for p in d.paragraphs] == [], "テンプレートはスタイル定義だけ"


def test_custom_properties(tmp_path):
    _, data = _build(tmp_path, _plan())
    props = scan_docx(data).custom_properties
    assert props[docx_builder.PROP_DOC_ID] == "HD-0123abcd"
    assert props[docx_builder.PROP_GENERATED_AT] == "2026-11-15T09:00:00+09:00"
    assert props[docx_builder.PROP_THREAD_COUNT] == "1"


def test_empty_subheadings_are_not_emitted(tmp_path):
    t = _thread(sections={"overview": [Statement("概要の記述。", ("S-001",))],
                          "howto": [], "cautions": [Statement("注意の記述。", ("S-002",))]})
    _, data = _build(tmp_path, _plan(threads=[t]))
    h3 = [p.text for p in scan_docx(data).paragraphs if p.style == "Heading 3"]
    assert h3 == ["概要", "注意点・失敗談"]


def test_statements_have_one_internal_link_per_source_in_order(tmp_path):
    _, data = _build(tmp_path, _plan(open_issues=[Statement("未解決の件。", ("S-002",))]))
    scan = scan_docx(data)
    paras = scan.by_style("HandoverStatement")
    assert [[a for a, _ in p.anchors] for p in paras] == [
        ["src_S_001"], ["src_S_002"], ["src_S_001", "src_S_002"]]
    assert [t.strip() for p in paras for _, t in p.anchors] == ["[S-001]", "[S-002]", "[S-001]",
                                                                "[S-002]"]


def test_links_section_statement_gets_external_link_only_for_http(tmp_path):
    t = _thread(sections={"links": [Statement("資料", ("S-001",), url="https://example.com/a"),
                                    Statement("変なリンク", ("S-001",), url="file:///etc/passwd")]})
    _, data = _build(tmp_path, _plan(threads=[t]))
    scan = scan_docx(data)
    urls = [u for u, _ in scan.external_links]
    assert "https://example.com/a" in urls
    assert not any(u.startswith("file:") for u in urls)
    assert "file:///etc/passwd" in scan.all_text  # 文字としては残す


# ---------------------------------------------------------------------------
# 出典一覧・付録
# ---------------------------------------------------------------------------


def test_source_list_rows_have_bookmarks_state_and_jump_url(tmp_path):
    sources = [_source(1), _source(2, state="編集あり（最終 2026-06-01）"),
               _source(3, state="削除済み", content=None)]
    _, data = _build(tmp_path, _plan(sources=sources))
    scan = scan_docx(data)
    for n in (1, 2, 3):
        text, urls = scan.bookmark_context[f"src_S_00{n}"]
        assert f"S-00{n}" in text
        assert _jump(n) in urls
    assert "編集あり（最終 2026-06-01）" in scan.bookmark_context["src_S_002"][0]
    assert "削除済み" in scan.bookmark_context["src_S_003"][0]
    ap = scan.appendix_index
    assert all(scan.bookmark_index[f"src_S_00{n}"] > ap for n in (1, 2, 3))


def test_appendix_files_and_raw_archive_skips_excluded(tmp_path):
    files = [DocFile("図面.pdf", 2048, _jump(1), "S-001")]
    sources = [_source(1, content="本文その一\n二行目"), _source(2, content=None)]
    _, data = _build(tmp_path, _plan(files=files, sources=sources))
    scan = scan_docx(data)
    assert "図面.pdf" in scan.all_text
    row = next(r for r in scan.row_texts if "図面.pdf" in r)
    assert "2.0 KB" in row and "[S-001]" in row
    raw = scan.by_style("HandoverRaw")
    assert len(raw) == 1 and "本文その一" in raw[0].text and "二行目" in raw[0].text


# ---------------------------------------------------------------------------
# 画像
# ---------------------------------------------------------------------------


def _inline_sizes(data: bytes) -> list[tuple[float, float]]:
    out = []
    for ext in _doc(data).element.body.iter(qn("wp:extent")):
        out.append((Emu(int(ext.get("cx"))).cm, Emu(int(ext.get("cy"))).cm))
    return out


def test_image_size_limits_and_alt_text(tmp_path):
    from PIL import Image

    def png(size):
        buf = io.BytesIO()
        Image.new("RGB", size, (200, 30, 30)).save(buf, format="PNG")
        return buf.getvalue()

    imgs = [_image(tmp_path, 1, png((1600, 400))),    # 横長: 幅 16cm に収まる
            _image(tmp_path, 2, png((400, 1600))),    # 縦長: 高さ 18cm 以内
            _image(tmp_path, 3, png((60, 30)))]       # 小さい画像は拡大しない
    t = _thread(images_by_source={"S-001": imgs})
    _, data = _build(tmp_path, _plan(threads=[t]))
    sizes = _inline_sizes(data)
    assert len(sizes) == 3
    for w, h in sizes:
        assert w <= 16.0 + 0.01 and h <= 18.0 + 0.01
    assert sizes[0][0] == pytest.approx(16.0, abs=0.02)
    assert sizes[1][1] == pytest.approx(18.0, abs=0.02)
    assert sizes[1][0] / sizes[1][1] == pytest.approx(0.25, rel=0.02)
    assert sizes[2][0] == pytest.approx(60 * 2.54 / 96, rel=0.02)
    scan = scan_docx(data)
    assert scan.asset_ids == ["A1", "A2", "A3"]
    assert sorted(scan.asset_ids_with_blip) == ["A1", "A2", "A3"]


def test_caption_content_and_flags(tmp_path):
    imgs = [
        _image(tmp_path, 1, png_bytes(1), spoiler=True),
        _image(tmp_path, 2, animated_gif_bytes(2), name="anim.gif"),
        _image(tmp_path, 3, jpeg_bytes(3), embed=True, url="https://example.com/page",
               name="preview.jpg"),
    ]
    t = _thread(images_by_source={"S-001": imgs})
    _, data = _build(tmp_path, _plan(threads=[t]))
    scan = scan_docx(data)
    caps = scan.by_style("HandoverCaption")
    assert len(caps) == 3
    for c in caps:
        assert [a for a, _ in c.anchors] == ["src_S_001"]
        assert "治具の件（テスト太郎／2026-05-14）" in c.text
    assert caps[0].text.startswith("図1　") and "スポイラー指定" in caps[0].text
    assert "photo1.png" in caps[0].text
    assert "アニメーション" in caps[1].text and "anim.gif" in caps[1].text
    assert "スポイラー指定" not in caps[1].text and "アニメーション" not in caps[0].text
    assert "preview.jpg" in caps[2].text and "元リンク" in caps[2].text
    assert ("https://example.com/page", "https://example.com/page") in scan.external_links


def test_image_goes_after_the_first_statement_citing_it_exactly_once(tmp_path):
    img = _image(tmp_path, 1, png_bytes(1), source=2)
    t = _thread(
        sections={"overview": [Statement("一つ目。", ("S-001",)), Statement("二つ目。", ("S-002",)),
                               Statement("三つ目。", ("S-002",))]},
        images_by_source={"S-002": [img]},
    )
    _, data = _build(tmp_path, _plan(threads=[t], overview=[]))
    doc = _doc(data)
    body_ps = [p for p in doc.element.body.iter(qn("w:p"))]

    def label(p):
        txt = "".join(x.text or "" for x in p.iter(qn("w:t")))
        if list(p.iter(qn("w:drawing"))):
            return "IMG"
        return txt

    seq = [label(p) for p in body_ps]
    i = next(k for k, s in enumerate(seq) if s.startswith("二つ目"))
    assert seq[i + 1] == "IMG" and seq[i + 2].startswith("図1")
    assert seq.count("IMG") == 1


def test_uncited_images_in_chapter_3_and_never_duplicated(tmp_path):
    a = _image(tmp_path, 1, png_bytes(1))
    b = _image(tmp_path, 2, png_bytes(2))
    t = _thread(images_by_source={"S-001": [a]})
    _, data = _build(tmp_path, _plan(threads=[t], other_images=[b, a]))
    scan = scan_docx(data)
    assert sorted(scan.asset_ids) == ["A1", "A2"]
    heading3 = next(p.index for p in scan.paragraphs if p.text.startswith("第3章"))
    caps = scan.by_style("HandoverCaption")
    assert len(caps) == 2
    assert [c.text.split("　")[0] for c in caps] == ["図1", "図2"]
    assert caps[1].index > heading3


def test_unconvertible_image_falls_back_to_original_format(tmp_path, monkeypatch):
    def boom(data, filename):
        raise docx_builder._images.ImageConversionError("変換できない")

    monkeypatch.setattr(docx_builder._images, "prepare_image", boom)
    _, data = _build(tmp_path, _plan(threads=[_thread(
        images_by_source={"S-001": [_image(tmp_path, 1, png_bytes(1))]})]))
    assert scan_docx(data).asset_ids_with_blip == ["A1"]


def test_unembeddable_image_raises_and_leaves_no_file(tmp_path):
    bad = _image(tmp_path, 1, b"not an image at all", asset="A-bad", name="broken.webp")
    t = _thread(images_by_source={"S-001": [bad]})
    out = tmp_path / "out" / "doc.docx"
    with pytest.raises(docx_builder.ImageEmbedError) as ei:
        docx_builder.build_docx(_plan(threads=[t]), out)
    assert ei.value.asset_id == "A-bad"
    assert not out.exists() and not list(out.parent.glob("*"))


def test_missing_image_file_raises(tmp_path):
    img = _image(tmp_path, 1, png_bytes(1), asset="A-gone")
    Path(img.path).unlink()
    with pytest.raises(docx_builder.ImageEmbedError) as ei:
        docx_builder.build_docx(_plan(other_images=[img]), tmp_path / "x.docx")
    assert ei.value.asset_id == "A-gone"


# ---------------------------------------------------------------------------
# raw モード
# ---------------------------------------------------------------------------


def test_raw_mode_chapter_2_is_the_archive(tmp_path):
    img = _image(tmp_path, 1, png_bytes(1), source=2)
    t = _thread(raw_source_ids=["S-001", "S-002"], images_by_source={"S-002": [img]})
    sources = [_source(1, content="一つ目の原文"), _source(2, content="二つ目の原文",
                                                         state="削除済み")]
    _, data = _build(tmp_path, _plan(mode="raw", threads=[t], sources=sources, overview=[]))
    scan = scan_docx(data)
    heads = [p.text for p in scan.paragraphs if p.style == "Heading 1"]
    assert "付録C　原文アーカイブ" not in heads
    assert scan.by_style("HandoverStatement") == []
    raw = scan.by_style("HandoverRaw")
    assert [("一つ目の原文" in r.text, "二つ目の原文" in r.text) for r in raw] == [
        (True, False), (False, True)]
    assert "削除済み" in raw[1].text
    assert scan.asset_ids == ["A1"]
    # 原文の直後に画像が来る
    assert raw[1].index < scan.paragraphs[-1].index
    assert scan.by_style("HandoverCaption")[0].index > raw[1].index
    # 出典一覧のブックマークは付録 B にだけある
    assert set(scan.bookmark_index) == {"src_S_001", "src_S_002"}


def test_unsummarized_threads_appear_as_raw_with_their_images(tmp_path):
    img = _image(tmp_path, 1, png_bytes(1), source=2)
    t = _thread(sections={}, unsummarized_source_ids=["S-002"], images_by_source={"S-002": [img]})
    _, data = _build(tmp_path, _plan(threads=[t], sources=[_source(1), _source(2, content="捨てた記述の元")]))
    scan = scan_docx(data)
    h3 = [p for p in scan.paragraphs if p.style == "Heading 3"]
    assert [p.text for p in h3] == ["要約できなかった投稿"]
    raws = [p for p in scan.by_style("HandoverRaw") if p.index > h3[0].index
            and "捨てた記述の元" in p.text]
    assert raws and scan.by_style("HandoverCaption")[0].index > raws[0].index


# ---------------------------------------------------------------------------
# 堅牢さ
# ---------------------------------------------------------------------------


def test_control_characters_do_not_break_the_document(tmp_path):
    bad = "題\x00名\x0b\x1f\ud800￾"
    src = _source(1, content="本文\x00\x08の中\r\nの改行", title=bad)
    t = _thread(title=bad, owner_name=bad, jump_url=JUMP + "\x00\x01", tag_names=[bad],
                sections={"overview": [Statement(f"記述{bad}", ("S-001",))],
                          "links": [Statement("l", ("S-001",), url="https://example.com/\x00x")]})
    img = _image(tmp_path, 1, png_bytes(1), name=bad + ".png", embed=True,
                 url="https://example.com/\x07")
    t.images_by_source = {"S-001": [img]}
    plan = _plan(threads=[t], sources=[src], files=[DocFile(bad, 1, JUMP + "\x00", "S-001")],
                 team_name=bad, club_name=bad)
    _, data = _build(tmp_path, plan)
    doc = _doc(data)  # 開き直せる
    xml = doc.element.xml
    assert not re.search("[\x00-\x08\x0b\x0c\x0e-\x1f]", xml)
    assert "題名" in scan_docx(data).all_text


def test_template_without_contract_styles_still_works(tmp_path):
    plain = tmp_path / "plain.docx"
    d = docx.Document()
    d.add_paragraph("テンプレートの本文は使わない")
    d.save(str(plain))
    _, data = _build(tmp_path, _plan(), template_path=plain)
    scan = scan_docx(data)
    assert "テンプレートの本文は使わない" not in scan.all_text
    assert scan.by_style("HandoverStatement")


def test_broken_or_missing_template_falls_back_to_bundled(tmp_path):
    broken = tmp_path / "broken.docx"
    broken.write_bytes(b"not a zip")
    for tpl in (broken, tmp_path / "nope.docx"):
        _, data = _build(tmp_path, _plan(), template_path=tpl)
        assert scan_docx(data).by_style("HandoverStatement")


def test_docx_filename_replaces_unusable_characters():
    assert docx_builder.docx_filename("設計班", "20261115", "HD-0123abcd") == \
        "引き継ぎ_設計班_20261115_HD-0123abcd.docx"
    assert docx_builder.docx_filename("設計/班:A*?", "2026-11-15", "HD-1") == \
        "引き継ぎ_設計_班_A___20261115_HD-1.docx"
    assert "/" not in docx_builder.docx_filename("a/../b\\c", "20261115", "HD-1")


def test_table_properties_keep_schema_order(tmp_path):
    _, data = _build(tmp_path, _plan())
    for tbl_pr in _doc(data).element.body.iter(qn("w:tblPr")):
        tags = [c.tag.split("}")[1] for c in tbl_pr]
        assert tags.index("tblBorders") < tags.index("tblLayout") < tags.index("tblLook")
        assert tags.count("tblLayout") == 1


def test_zero_threads_still_builds(tmp_path):
    _, data = _build(tmp_path, _plan(threads=[], overview=[], sources=[]))
    scan = scan_docx(data)
    assert scan.appendix_index is not None and scan.asset_ids == []


def test_summary_images_not_cited_by_any_statement_go_to_chapter_3(tmp_path):
    cited = _image(tmp_path, 1, png_bytes(1), source=1)
    uncited = _image(tmp_path, 2, png_bytes(2), source=2)
    t = _thread(sections={"overview": [Statement("only S-001", ("S-001",))]},
                images_by_source={"S-001": [cited], "S-002": [uncited]})
    _, data = _build(tmp_path, _plan(threads=[t], other_images=[uncited]))
    scan = scan_docx(data)
    ch3 = next(p.index for p in scan.paragraphs if p.text.startswith("第3章"))
    caps = scan.by_style("HandoverCaption")
    assert sorted(scan.asset_ids) == ["A1", "A2"]
    assert [c.index > ch3 for c in caps] == [False, True]
    assert "[S-002]" in caps[1].text
    assert "ありません" not in scan.all_text.split("第3章")[-1].split("付録A")[0]


def test_summary_uncited_image_only_in_images_by_source_also_goes_to_chapter_3(tmp_path):
    uncited = _image(tmp_path, 2, png_bytes(2), source=2)
    t = _thread(sections={"overview": [Statement("only S-001", ("S-001",))]},
                images_by_source={"S-002": [uncited]})
    _, data = _build(tmp_path, _plan(threads=[t]))
    scan = scan_docx(data)
    ch3 = next(p.index for p in scan.paragraphs if p.text.startswith("第3章"))
    assert scan.asset_ids == ["A2"]
    assert scan.by_style("HandoverCaption")[0].index > ch3


def test_chapter_3_says_none_only_when_nothing_is_placed(tmp_path):
    _, data = _build(tmp_path, _plan())
    assert "どの記述からも引用されなかった画像はありません。" in scan_docx(data).all_text


def test_thread_header_lines_and_jump_url(tmp_path):
    t = _thread(tag_names=["設計", "積層"], owner_name="作者A", created_date="2026-05-10")
    _, data = _build(tmp_path, _plan(threads=[t]))
    scan = scan_docx(data)
    texts = [p.text for p in scan.paragraphs]
    assert "タグ：設計、積層" in texts
    assert "作成者：作者A" in texts
    assert "作成日：2026-05-10" in texts
    assert any(x.startswith("投稿：") for x in texts)
    assert (JUMP, JUMP) in scan.external_links


def test_chapter_1_omits_empty_subheadings(tmp_path):
    _, data = _build(tmp_path, _plan(overview=[], open_issues=[Statement("未解決", ("S-002",))]))
    h2 = [p.text for p in scan_docx(data).paragraphs if p.style == "Heading 2"]
    assert h2[0] == "未解決事項" and "班全体の要約" not in h2
    _, data = _build(tmp_path, _plan(overview=[], open_issues=[]))
    h2 = [p.text for p in scan_docx(data).paragraphs if p.style == "Heading 2"]
    assert "班全体の要約" not in h2 and "未解決事項" not in h2


def test_cover_has_generated_at_and_counts_each_image_once(tmp_path):
    a = _image(tmp_path, 1, png_bytes(1))
    b = _image(tmp_path, 2, png_bytes(2))
    t = _thread(images_by_source={"S-001": [a]})
    _, data = _build(tmp_path, _plan(threads=[t], other_images=[a, b]))
    texts = [p.text for p in scan_docx(data).paragraphs]
    assert "生成日時：2026-11-15 09:00" in texts
    assert "対象：投稿 1 件・画像 2 枚" in texts


def test_source_links_are_small_and_blue(tmp_path):
    _, data = _build(tmp_path, _plan())
    body = _doc(data).element.body
    links = [h for p in body.iter(qn("w:p")) for h in p.iter(qn("w:hyperlink"))
             if h.get(qn("w:anchor"))]
    assert links
    for h in links:
        rpr = h.find(qn("w:r")).find(qn("w:rPr"))
        assert int(rpr.find(qn("w:sz")).get(qn("w:val"))) < 21  # 本文 10.5pt = 21
        assert rpr.find(qn("w:color")).get(qn("w:val")) == "0563C1"
