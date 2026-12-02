"""A1（単体）: .docx のハイパーリンク要素の組み立て（外部 / 内部）とブックマーク。

python-docx にはハイパーリンクの高水準 API が無いので、docx_builder が ``w:hyperlink`` を
直接組み立てる。ここでは組み立てた要素の形と、保存して開き直しても残ることを確かめる。
検査は python-docx と lxml で直接行い、docx_builder の他の関数を使わない。
"""

from __future__ import annotations

import io
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import docx
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml.ns import qn

URL = "https://example.com/handover/page?a=1&b=2"


def _reopen(document) -> docx.document.Document:
    buf = io.BytesIO()
    document.save(buf)
    return docx.Document(io.BytesIO(buf.getvalue()))


def _text(el) -> str:
    return "".join(t.text or "" for t in el.iter(qn("w:t")))


def test_external_hyperlink_uses_external_relationship():
    from cogs.handover.docx_builder import add_external_hyperlink

    document = docx.Document()
    p = document.add_paragraph("前置き ")
    el = add_external_hyperlink(p, URL, "参考ページ")

    assert el.tag == qn("w:hyperlink")
    assert el.getparent() is p._p, "段落の子として入っていない"
    assert el.get(qn("w:anchor")) is None
    rid = el.get(qn("r:id"))
    assert rid
    rel = document.part.rels[rid]
    assert rel.is_external
    assert rel.reltype == RT.HYPERLINK
    assert rel.target_ref == URL
    assert _text(el) == "参考ページ"
    assert el.find(qn("w:r")) is not None, "文字列が run に入っていない"

    reopened = _reopen(document)
    links = list(reopened.element.body.iter(qn("w:hyperlink")))
    assert len(links) == 1
    rel2 = reopened.part.rels[links[0].get(qn("r:id"))]
    assert rel2.is_external and rel2.target_ref == URL
    assert _text(links[0]) == "参考ページ"


def test_two_external_links_get_their_own_relationships():
    from cogs.handover.docx_builder import add_external_hyperlink

    document = docx.Document()
    p = document.add_paragraph()
    a = add_external_hyperlink(p, "https://example.com/a", "A")
    b = add_external_hyperlink(p, "https://example.com/b", "B")
    ra, rb = a.get(qn("r:id")), b.get(qn("r:id"))
    assert document.part.rels[ra].target_ref == "https://example.com/a"
    assert document.part.rels[rb].target_ref == "https://example.com/b"


def test_internal_hyperlink_points_to_anchor_without_relationship():
    from cogs.handover.docx_builder import add_internal_hyperlink

    document = docx.Document()
    p = document.add_paragraph("記述の本文")
    rels_before = len(document.part.rels)
    el = add_internal_hyperlink(p, "src_S_012", "[S-012]")

    assert el.tag == qn("w:hyperlink")
    assert el.getparent() is p._p
    assert el.get(qn("w:anchor")) == "src_S_012"
    assert el.get(qn("r:id")) is None
    assert len(document.part.rels) == rels_before, "内部リンクに relationship を作っている"
    assert _text(el) == "[S-012]"

    reopened = _reopen(document)
    links = list(reopened.element.body.iter(qn("w:hyperlink")))
    assert [h.get(qn("w:anchor")) for h in links] == ["src_S_012"]


def test_bookmark_wraps_with_matching_ids():
    from cogs.handover.docx_builder import add_bookmark

    document = docx.Document()
    p1 = document.add_paragraph("S-001 の行")
    p2 = document.add_paragraph("S-002 の行")
    add_bookmark(p1, "src_S_001")
    add_bookmark(p2, "src_S_002")

    reopened = _reopen(document)
    body = reopened.element.body
    starts = list(body.iter(qn("w:bookmarkStart")))
    ends = list(body.iter(qn("w:bookmarkEnd")))
    names = [s.get(qn("w:name")) for s in starts]
    assert names == ["src_S_001", "src_S_002"]
    start_ids = [s.get(qn("w:id")) for s in starts]
    assert len(set(start_ids)) == 2, "ブックマークの w:id が重複している"
    assert sorted(e.get(qn("w:id")) for e in ends) == sorted(start_ids)
    # 各段落の中に開始と終了がそろっている
    for p in reopened.element.body.iter(qn("w:p")):
        s = [x.get(qn("w:id")) for x in p.iter(qn("w:bookmarkStart"))]
        e = [x.get(qn("w:id")) for x in p.iter(qn("w:bookmarkEnd"))]
        assert sorted(s) == sorted(e)


def test_internal_link_resolves_to_bookmark_after_reopen():
    from cogs.handover.docx_builder import add_bookmark, add_internal_hyperlink, source_anchor

    document = docx.Document()
    st = document.add_paragraph("治具は 60 度で温める。")
    add_internal_hyperlink(st, source_anchor("S-007"), "[S-007]")
    row = document.add_paragraph("S-007 テスト投稿 テスト太郎 2026-05-14")
    add_bookmark(row, source_anchor("S-007"))

    reopened = _reopen(document)
    body = reopened.element.body
    anchors = {h.get(qn("w:anchor")) for h in body.iter(qn("w:hyperlink"))}
    marks = {b.get(qn("w:name")) for b in body.iter(qn("w:bookmarkStart"))}
    assert anchors == {"src_S_007"}
    assert anchors <= marks


def test_source_anchor_format():
    from cogs.handover.docx_builder import source_anchor

    assert source_anchor("S-012") == "src_S_012"
    assert source_anchor("S-001") == "src_S_001"
    assert source_anchor("S-1000") == "src_S_1000"
    assert source_anchor("S-012") != source_anchor("S-013")
