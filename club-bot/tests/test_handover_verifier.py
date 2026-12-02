"""W6: verifier（生成後検証）。.docx を python-docx で開き直して数える（仕様 6・11 章）。

検査の入力の .docx は、builder を使わずに python-docx で手で組み立てる。builder の誤りを
検証が一緒に見逃さないことを確かめるため。builder で作った正しい .docx を通す検査も 1 本ある。
ID・名前はすべて作り物。
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import re
from dataclasses import dataclass, field
from pathlib import Path

import docx
import pytest
from docx.enum.style import WD_STYLE_TYPE
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from handover_fakes import png_bytes

from cogs.handover import verifier
from cogs.handover.models import DocPlan, DocThread, SourceEntry, Statement
from cogs.handover.verifier import (
    ExpectedImage,
    expected_statement_links,
    find_missing_images,
    jump_url,
    verify_docx,
)

G = 100000000000000001
THREAD = "200000000000000001"


def _mid(n: int) -> str:
    return f"3000000000000000{n:02d}"


def _jump(n: int, guild: int = G, thread: str = THREAD) -> str:
    return f"https://discord.com/channels/{guild}/{thread}/{_mid(n)}"


KNOWN = {(THREAD, _mid(n)) for n in range(1, 6)}


def _source(n: int, url: str | None = None) -> SourceEntry:
    return SourceEntry(
        source_id=f"S-{n:03d}", message_id=_mid(n), thread_id=THREAD, thread_title="治具の件",
        author_name="テスト太郎", created_at="2026-05-14T10:30:00+09:00", state="通常",
        jump_url=url or _jump(n), content="原文",
    )


def _plan(sources=None, overview=None, sections=None, open_issues=None) -> DocPlan:
    thread = DocThread(
        thread_id=THREAD, title="治具の件", tag_names=[], owner_name="テスト太郎",
        created_date="2026-05-10", jump_url=_jump(1), sections=sections or {},
        raw_source_ids=[], unsummarized_source_ids=[], images_by_source={},
    )
    return DocPlan(
        guild_id=G, doc_id="HD-0123abcd", club_name="テストサークル", team_name="テスト班",
        mode="summary", period_from=None, period_to=None, generated_at="2026-11-15T09:00:00+09:00",
        overview=overview if overview is not None else [Statement("方針。", ("S-001",))],
        open_issues=open_issues or [], threads=[thread], other_images=[], files=[],
        sources=sources if sources is not None else [_source(1), _source(2), _source(3)],
    )


def _default_plan() -> DocPlan:
    return _plan(
        sections={"overview": [Statement("60 度で温める。", ("S-001", "S-002"))]},
        open_issues=[Statement("強度が未確認。", ("S-003",))],
    )  # 記述の出典の総数 = 1 + 1 + 2 = ... 下の _good_spec と同じ 4


# ---------------------------------------------------------------------------
# .docx の手組み（docx_builder を使わない）
# ---------------------------------------------------------------------------


@dataclass
class Spec:
    # 記述の段落: (本文, [出典 ID の anchor に使う ID])
    statements: list[tuple[str, list[str]]] = field(default_factory=lambda: [
        ("方針。", ["S-001"]), ("強度が未確認。", ["S-003"]),
        ("60 度で温める。", ["S-001", "S-002"])])  # 総括 → 未解決事項 → 投稿の節の順
    captions: list[tuple[str, list[str]]] = field(default_factory=lambda: [("図1 [S-001]", ["S-001"])])
    asset_ids: list[str] = field(default_factory=lambda: ["A1", "A2"])
    bookmarks: list[str] = field(default_factory=lambda: ["S-001", "S-002", "S-003"])
    urls: list[str] = field(default_factory=lambda: [_jump(1), _jump(2), _jump(3)])
    anchor_override: dict[str, str] = field(default_factory=dict)  # source id → anchor 名


def _anchor(sid: str) -> str:
    return "src_" + sid.replace("-", "_")


def _bookmark(paragraph, name: str, bid: int) -> None:
    start = OxmlElement("w:bookmarkStart")
    start.set(qn("w:id"), str(bid))
    start.set(qn("w:name"), name)
    end = OxmlElement("w:bookmarkEnd")
    end.set(qn("w:id"), str(bid))
    paragraph._p.append(start)
    paragraph._p.append(end)


def _int_link(paragraph, anchor: str, text: str) -> None:
    h = OxmlElement("w:hyperlink")
    h.set(qn("w:anchor"), anchor)
    r = OxmlElement("w:r")
    t = OxmlElement("w:t")
    t.text = text
    r.append(t)
    h.append(r)
    paragraph._p.append(h)


def _ext_link(paragraph, url: str, text: str) -> None:
    rid = paragraph.part.relate_to(url, RT.HYPERLINK, is_external=True)
    h = OxmlElement("w:hyperlink")
    h.set(qn("r:id"), rid)
    r = OxmlElement("w:r")
    t = OxmlElement("w:t")
    t.text = text
    r.append(t)
    h.append(r)
    paragraph._p.append(h)


def _picture(document, asset_id: str, tmp_path: Path, tag: bool = True) -> None:
    path = tmp_path / f"{asset_id}.png"
    path.write_bytes(png_bytes())
    document.add_picture(str(path))
    inline = document.element.body.findall(".//" + qn("wp:inline"))[-1]
    if tag:
        inline.find(qn("wp:docPr")).set("descr", f"asset:{asset_id}")


def build_by_hand(tmp_path: Path, spec: Spec | None = None, name: str = "hand.docx") -> Path:
    spec = spec or Spec()
    d = docx.Document()
    for style in ("HandoverStatement", "HandoverCaption", "HandoverRaw"):
        d.styles.add_style(style, WD_STYLE_TYPE.PARAGRAPH)
    for text, sids in spec.statements:
        p = d.add_paragraph(text, style="HandoverStatement")
        for sid in sids:
            _int_link(p, spec.anchor_override.get(sid, _anchor(sid)), f"[{sid}]")
    for text, sids in spec.captions:
        p = d.add_paragraph(text.split(" [")[0], style="HandoverCaption")
        for sid in sids:
            _int_link(p, _anchor(sid), f"[{sid}]")
    for aid in spec.asset_ids:
        _picture(d, aid, tmp_path)
    table = d.add_table(rows=len(spec.bookmarks), cols=2)
    for i, sid in enumerate(spec.bookmarks):
        cell = table.rows[i].cells[0].paragraphs[0]
        cell.add_run(sid)
        _bookmark(cell, _anchor(sid), i + 1)
    for i, url in enumerate(spec.urls):
        _ext_link(table.rows[i % len(spec.bookmarks)].cells[1].paragraphs[0], url, url)
    out = tmp_path / name
    d.save(str(out))
    return out


def _images(tmp_path: Path, ids=("A1", "A2"), status="ok", with_files=True) -> list[ExpectedImage]:
    out = []
    for i, aid in enumerate(ids, 1):
        path = tmp_path / f"{aid}.png"
        if with_files:
            path.write_bytes(png_bytes())
        out.append(ExpectedImage(
            asset_id=aid, filename=f"photo{i}.png", jump_url=_jump(i), status=status,
            abspath=path if with_files else None,
        ))
    return out


def _verify(path: Path, plan=None, db_images=None, known=None, guild_id=G):
    return verify_docx(
        path, plan or _default_plan(), guild_id=guild_id,
        db_images=db_images if db_images is not None else _images(path.parent),
        known_message_ids=KNOWN if known is None else known,
    )


# ---------------------------------------------------------------------------
# 正しい資料
# ---------------------------------------------------------------------------


def test_a_correct_hand_built_document_is_ok(tmp_path):
    rep = _verify(build_by_hand(tmp_path))
    assert rep.ok, rep
    assert (rep.image_count, rep.expected_image_count) == (2, 2)
    assert (rep.source_link_count, rep.expected_source_link_count) == (4, 4)
    assert rep.unknown_source_ids == [] and rep.dangling_anchors == []
    assert rep.bad_jump_urls == [] and rep.missing_images == []


def test_expected_statement_links_counts_every_source_of_every_statement():
    assert expected_statement_links(_default_plan()) == 4
    assert expected_statement_links(_plan(overview=[], sources=[])) == 0


def test_jump_url_and_the_regex():
    u = jump_url(G, THREAD, _mid(1))
    assert u == _jump(1) and verifier.JUMP_URL_RE.match(u)
    assert not verifier.JUMP_URL_RE.match(u + "/")
    assert not verifier.JUMP_URL_RE.match(u.replace("https", "http"))


# ---------------------------------------------------------------------------
# 画像: DB の行と突き合わせる
# ---------------------------------------------------------------------------


def test_a_document_missing_one_image_is_rejected(tmp_path):
    rep = _verify(build_by_hand(tmp_path, Spec(asset_ids=["A1"])))
    assert not rep.ok
    assert (rep.image_count, rep.expected_image_count) == (1, 2)
    assert rep.absent_asset_ids == ["A2"]


def test_the_same_image_twice_is_rejected_even_when_the_count_matches(tmp_path):
    rep = _verify(build_by_hand(tmp_path, Spec(asset_ids=["A1", "A1"])))
    assert not rep.ok
    assert rep.image_count == rep.expected_image_count == 2  # 数は同じでも集合が違う
    assert rep.unexpected_asset_ids == ["A1"] and rep.absent_asset_ids == ["A2"]


def test_an_image_that_is_not_in_the_db_is_rejected(tmp_path):
    rep = _verify(build_by_hand(tmp_path, Spec(asset_ids=["A1", "A2", "A9"])))
    assert not rep.ok
    assert rep.unexpected_asset_ids == ["A9"]
    assert rep.image_count == 3


def test_a_stray_picture_without_an_asset_tag_is_rejected(tmp_path):
    spec = Spec(asset_ids=["A1", "A2"])
    path = build_by_hand(tmp_path, spec)
    d = docx.Document(str(path))
    _picture(d, "ZZ", tmp_path, tag=False)
    d.save(str(path))
    rep = _verify(path)
    assert not rep.ok and rep.image_count == 3


def test_a_missing_row_in_the_db_fails_whatever_the_document_contains(tmp_path):
    path = build_by_hand(tmp_path)  # .docx の側には 2 枚とも入っている
    imgs = _images(tmp_path)
    imgs[1] = ExpectedImage("A2", "photo2.png", _jump(2), "missing", None)
    rep = _verify(path, db_images=imgs)
    assert not rep.ok
    assert rep.missing_images == [{"filename": "photo2.png", "jump_url": _jump(2)}]
    assert rep.image_count == rep.expected_image_count == 2


def test_a_row_marked_ok_whose_file_is_gone_is_reported(tmp_path):
    path = build_by_hand(tmp_path)
    imgs = _images(tmp_path)
    Path(imgs[0].abspath).unlink()
    rep = _verify(path, db_images=imgs)
    assert not rep.ok
    assert rep.missing_images == [{"filename": "photo1.png", "jump_url": _jump(1)}]


def test_find_missing_images_covers_status_path_and_file(tmp_path):
    ok = _images(tmp_path, ("A1",))[0]
    gone = ExpectedImage("A2", "b.png", _jump(2), "ok", tmp_path / "nothing.png")
    no_path = ExpectedImage("A3", "c.png", _jump(3), "ok", None)
    marked = ExpectedImage("A4", "d.png", _jump(4), "missing", ok.abspath)
    got = find_missing_images([ok, gone, no_path, marked])
    assert [m["filename"] for m in got] == ["b.png", "c.png", "d.png"]
    assert find_missing_images([ok]) == []
    assert find_missing_images([]) == []


def test_zero_images_in_both_is_ok(tmp_path):
    rep = _verify(build_by_hand(tmp_path, Spec(asset_ids=[])), db_images=[])
    assert rep.ok, rep


def test_duplicate_asset_ids_in_the_db_are_not_accepted(tmp_path):
    imgs = _images(tmp_path, ("A1", "A1"))
    rep = _verify(build_by_hand(tmp_path, Spec(asset_ids=["A1", "A1"])), db_images=imgs)
    assert not rep.ok


# ---------------------------------------------------------------------------
# 出典リンク
# ---------------------------------------------------------------------------


def test_removing_a_statement_link_breaks_the_count(tmp_path):
    spec = Spec(statements=[("方針。", ["S-001"]), ("強度が未確認。", ["S-003"]),
                            ("60 度で温める。", ["S-001"])])
    rep = _verify(build_by_hand(tmp_path, spec))
    assert not rep.ok
    assert (rep.source_link_count, rep.expected_source_link_count) == (3, 4)


def test_caption_links_are_not_counted(tmp_path):
    spec = Spec(captions=[("図1", ["S-001"]), ("図2", ["S-002"]), ("図3", ["S-003"])])
    rep = _verify(build_by_hand(tmp_path, spec))
    assert rep.ok, rep
    assert rep.source_link_count == 4  # キャプションの 3 本は入らない


def test_an_extra_link_in_a_statement_also_breaks_the_count(tmp_path):
    spec = Spec(statements=[("方針。", ["S-001", "S-002"]), ("強度が未確認。", ["S-003"]),
                            ("60 度で温める。", ["S-001", "S-002"])])
    rep = _verify(build_by_hand(tmp_path, spec))
    assert not rep.ok and rep.source_link_count == 5


def test_links_in_other_styles_are_not_counted(tmp_path):
    path = build_by_hand(tmp_path)
    d = docx.Document(str(path))
    p = d.add_paragraph("普通の段落")
    _int_link(p, _anchor("S-001"), "[S-001]")
    d.save(str(path))
    rep = _verify(path)
    assert rep.ok and rep.source_link_count == 4


def test_a_source_id_not_in_the_source_list_is_detected(tmp_path):
    spec = Spec(statements=[("方針。", ["S-001"]), ("強度が未確認。", ["S-099"]),
                            ("60 度で温める。", ["S-001", "S-002"])], bookmarks=["S-001", "S-002", "S-003", "S-099"])
    rep = _verify(build_by_hand(tmp_path, spec))
    assert not rep.ok
    assert rep.unknown_source_ids == ["S-099"]


def test_an_unlinked_source_marker_with_an_unknown_id_is_detected(tmp_path):
    path = build_by_hand(tmp_path)
    d = docx.Document(str(path))
    d.add_paragraph("リンクの無い目印 [S-077]", style="HandoverStatement")
    d.save(str(path))
    rep = _verify(path)
    assert not rep.ok and rep.unknown_source_ids == ["S-077"]


def test_an_anchor_without_a_bookmark_is_dangling(tmp_path):
    spec = Spec(bookmarks=["S-001", "S-002"])  # S-003 の行にブックマークが無い
    rep = _verify(build_by_hand(tmp_path, spec))
    assert not rep.ok
    assert rep.dangling_anchors == [_anchor("S-003")]


def test_a_misspelled_anchor_is_dangling(tmp_path):
    spec = Spec(anchor_override={"S-002": "src_S_02"})
    rep = _verify(build_by_hand(tmp_path, spec))
    assert not rep.ok and rep.dangling_anchors == ["src_S_02"]


# ---------------------------------------------------------------------------
# ジャンプ URL
# ---------------------------------------------------------------------------


def _plan_with_source3_url(url: str) -> DocPlan:
    return _plan(sources=[_source(1), _source(2), _source(3, url=url)],
                 sections={"overview": [Statement("60 度で温める。", ("S-001", "S-002"))]},
                 open_issues=[Statement("強度が未確認。", ("S-003",))])


@pytest.mark.parametrize("bad", [
    "https://discord.com/channels/abc/1/2",
    "https://discord.com/channels/100000000000000001/200000000000000001",
    "http://discord.com/channels/100000000000000001/200000000000000001/300000000000000001",
    "https://discord.com/channel/100000000000000001/200000000000000001/300000000000000001",
    "https://discord.com/channels/100000000000000001/200000000000000001/300000000000000001/",
    "https://example.com/x",
])
def test_a_jump_url_of_the_wrong_shape_is_detected(tmp_path, bad):
    path = build_by_hand(tmp_path, Spec(urls=[_jump(1), _jump(2), bad]))
    rep = _verify(path, plan=_plan_with_source3_url(bad))
    assert not rep.ok and rep.bad_jump_urls == [bad]


def test_a_jump_url_of_another_guild_is_detected(tmp_path):
    other = _jump(3, guild=G + 1)
    path = build_by_hand(tmp_path, Spec(urls=[_jump(1), _jump(2), other]))
    rep = _verify(path, plan=_plan_with_source3_url(other))
    assert not rep.ok and rep.bad_jump_urls == [other]


def test_a_jump_url_for_a_pair_the_db_does_not_have_is_detected(tmp_path):
    unknown = _jump(9)
    path = build_by_hand(tmp_path, Spec(urls=[_jump(1), _jump(2), unknown]))
    rep = _verify(path, plan=_plan_with_source3_url(unknown))
    assert not rep.ok and rep.bad_jump_urls == [unknown]
    # thread が違っても同じ（スレッドとメッセージの組で引く）
    wrong_thread = _jump(3, thread="200000000000000009")
    path = build_by_hand(tmp_path, Spec(urls=[_jump(1), _jump(2), wrong_thread]), "b.docx")
    rep = _verify(path, plan=_plan_with_source3_url(wrong_thread))
    assert not rep.ok and rep.bad_jump_urls == [wrong_thread]


def test_a_plan_url_that_is_not_a_link_in_the_document_is_detected(tmp_path):
    # 正しい形でも、資料の中に外部リンクとして無ければ不合格（リンクが別の宛先にすり替わった）
    path = build_by_hand(tmp_path, Spec(urls=[_jump(1), _jump(2), _jump(4)]))
    rep = _verify(path)
    assert not rep.ok and rep.bad_jump_urls == [_jump(3)]


def test_a_thread_and_a_file_jump_url_are_checked_too(tmp_path):
    from cogs.handover.models import DocFile

    foreign = _jump(2, guild=G + 1)
    plan = _default_plan()
    plan.files = [DocFile(filename="a.pdf", size=10, jump_url=foreign, source_id="S-002")]
    path = build_by_hand(tmp_path, Spec(urls=[_jump(1), _jump(2), _jump(3), foreign]))
    rep = _verify(path, plan=plan)
    assert not rep.ok and rep.bad_jump_urls == [foreign]

    two_part = "https://discord.com/channels/1/2"
    plan = _default_plan()
    plan.threads[0].jump_url = two_part
    path = build_by_hand(tmp_path, Spec(urls=[_jump(1), _jump(2), _jump(3), two_part]), "c.docx")
    rep = _verify(path, plan=plan)
    assert not rep.ok and rep.bad_jump_urls == [two_part]


@pytest.mark.parametrize("case", ["J1", "J2", "J3", "J4", "J5", "J6"])
def test_urls_written_by_users_are_not_jump_urls(tmp_path, case):
    """利用者の本文・関連リンク・元リンクにある Discord 系の URL で、正しい資料を落とさない。"""
    from cogs.handover import docx_builder
    from cogs.handover.models import DocImage

    user_urls = {
        "J1": f"https://discord.com/channels/{G}/999/888",
        "J2": "https://discord.gg/abcdef",
        "J3": "https://support.discord.com/hc/ja/articles/1",
        "J4": "https://github.com/Rapptz/discord.py",
        "J5": "https://cdn.discordapp.com/attachments/1/2/x.png",
        "J6": _jump(1),
    }
    url = user_urls[case]
    img = tmp_path / "x.png"
    img.write_bytes(png_bytes())
    di = DocImage(asset_id="A1", source_id="S-001", path=str(img), filename="photo1.png",
                  author_name="テスト太郎", date="2026-05-14", is_spoiler=False,
                  from_embed=case == "J5", source_url=url if case == "J5" else None)
    links = [Statement("関連資料", ("S-002",), url=url)] if case in ("J3", "J4") else []
    plan = _plan(
        sections={"overview": [Statement("60 度で温める。", ("S-001", "S-002")), *links]},
        open_issues=[Statement("強度が未確認。", ("S-003",))],
    )
    plan.threads[0].images_by_source = {"S-001": [di]}
    src = plan.sources[1]
    suffix = "です" if case == "J6" else ""
    body = f"見てください {url}{suffix}" if case in ("J1", "J2", "J6") else "本文"
    plan.sources[1] = SourceEntry(
        source_id=src.source_id, message_id=src.message_id, thread_id=src.thread_id,
        thread_title=src.thread_title, author_name=src.author_name, created_at=src.created_at,
        state=src.state, jump_url=src.jump_url, content=body)
    out = tmp_path / "u.docx"
    docx_builder.build_docx(plan, out)
    imgs = [ExpectedImage("A1", "photo1.png", _jump(1), "ok", img)]
    rep = _verify(out, plan=plan, db_images=imgs)
    assert rep.ok, (case, rep)
    assert rep.bad_jump_urls == []


# ---------------------------------------------------------------------------
# 記述ごとの出典（総数では見落とすもの）
# ---------------------------------------------------------------------------


def test_a_statement_without_any_link_fails_even_when_the_total_matches(tmp_path):
    # E1: 2 つ目の記述にリンクが無く、1 つ目に余分な 2 本。総数は 4 のまま
    spec = Spec(statements=[("方針。", ["S-001", "S-001", "S-002"]), ("強度が未確認。", []),
                            ("60 度で温める。", ["S-001"])])
    rep = _verify(build_by_hand(tmp_path, spec))
    assert rep.source_link_count == rep.expected_source_link_count == 4
    assert not rep.ok and rep.bad_statements


def test_a_removed_statement_with_a_link_added_elsewhere_fails(tmp_path):
    spec = Spec(statements=[("方針。", ["S-001", "S-003"]), ("60 度で温める。", ["S-001", "S-002"])])
    rep = _verify(build_by_hand(tmp_path, spec))
    assert rep.source_link_count == 4
    assert not rep.ok and rep.bad_statements


def test_swapped_sources_between_statements_fail(tmp_path):
    spec = Spec(statements=[("方針。", ["S-003"]), ("強度が未確認。", ["S-001"]),
                            ("60 度で温める。", ["S-001", "S-002"])])
    rep = _verify(build_by_hand(tmp_path, spec))
    assert not rep.ok and rep.bad_statements and rep.source_link_count == 4


def test_a_link_pointing_to_another_sources_row_fails(tmp_path):
    spec = Spec(anchor_override={"S-003": _anchor("S-001")})  # 文字は [S-003]、宛先は S-001 の行
    rep = _verify(build_by_hand(tmp_path, spec))
    assert not rep.ok and rep.bad_statements and rep.dangling_anchors == []


def test_a_link_to_a_bookmark_outside_the_source_table_fails(tmp_path):
    path = build_by_hand(tmp_path)
    d = docx.Document(str(path))
    _bookmark(d.add_paragraph("目次の見出し"), "_Toc1", 99)
    for p in d.paragraphs:
        for h in p._p.iter(qn("w:hyperlink")):
            if h.get(qn("w:anchor")) == _anchor("S-003"):
                h.set(qn("w:anchor"), "_Toc1")
    d.save(str(path))
    rep = _verify(path)
    assert not rep.ok and rep.bad_statements and rep.dangling_anchors == []


def _plan_with_sourceless_overview() -> DocPlan:
    return _plan(
        overview=[Statement("出典の無い記述。", ())],
        sections={"overview": [Statement("60 度で温める。", ("S-001", "S-002"))]},
        open_issues=[Statement("強度が未確認。", ("S-003",))],
    )


def test_a_statement_without_sources_in_the_plan_fails_by_hand(tmp_path):  # R1
    spec = Spec(statements=[("出典の無い記述。", []), ("強度が未確認。", ["S-003"]),
                            ("60 度で温める。", ["S-001", "S-002"])])
    rep = _verify(build_by_hand(tmp_path, spec), plan=_plan_with_sourceless_overview())
    assert rep.source_link_count == rep.expected_source_link_count == 3  # 総数は合う
    assert not rep.ok and rep.bad_statements


def test_a_statement_without_sources_in_the_plan_fails_through_the_builder(tmp_path):  # R2
    from cogs.handover import docx_builder

    plan = _plan_with_sourceless_overview()
    out = tmp_path / "r2.docx"
    docx_builder.build_docx(plan, out)
    rep = _verify(out, plan=plan, db_images=[])
    assert not rep.ok and rep.bad_statements


def test_a_linkless_paragraph_fails_even_when_the_plan_agrees_it_has_none(tmp_path):
    plan = _plan_with_sourceless_overview()
    plan.overview = [Statement("出典の無い記述。", ("S-001",)), *plan.overview]
    spec = Spec(statements=[("出典あり。", ["S-001"]), ("出典の無い記述。", []),
                            ("強度が未確認。", ["S-003"]), ("60 度で温める。", ["S-001", "S-002"])])
    rep = _verify(build_by_hand(tmp_path, spec), plan=plan)
    assert not rep.ok and any("0 本" in p for p in rep.bad_statements)


def test_a_raw_mode_plan_expects_no_thread_statements(tmp_path):
    plan = _plan(overview=[], open_issues=[])
    plan.mode = "raw"
    plan.threads[0].sections = {"overview": [Statement("無視される。", ("S-001",))]}
    rep = _verify(build_by_hand(tmp_path, Spec(statements=[], captions=[])), plan=plan)
    assert rep.bad_statements == []


# ---------------------------------------------------------------------------
# 画像の実体
# ---------------------------------------------------------------------------


def _doc_rewrite(path: Path, fn) -> None:
    d = docx.Document(str(path))
    fn(d)
    d.save(str(path))


def _last_inline(d):
    return d.element.body.findall(".//" + qn("wp:inline"))[-1]


def test_a_figure_without_a_picture_is_not_counted(tmp_path):
    path = build_by_hand(tmp_path)

    def cut(d):
        for blip in list(_last_inline(d).iter(qn("a:blip"))):
            blip.getparent().remove(blip)

    _doc_rewrite(path, cut)
    rep = _verify(path)
    assert not rep.ok and rep.absent_asset_ids == ["A2"] and rep.image_count == 1


def test_a_figure_pointing_to_an_external_image_is_not_counted(tmp_path):
    path = build_by_hand(tmp_path)

    def swap(d):
        rid = d.part.relate_to("https://example.com/a.png", RT.IMAGE, is_external=True)
        next(_last_inline(d).iter(qn("a:blip"))).set(qn("r:embed"), rid)

    _doc_rewrite(path, swap)
    rep = _verify(path)
    assert not rep.ok and rep.absent_asset_ids == ["A2"]


@pytest.mark.parametrize("blob", [b"", b"not an image"])
def test_an_empty_or_unreadable_image_part_is_not_counted(tmp_path, blob):
    path = build_by_hand(tmp_path)

    def empty(d):
        rid = next(_last_inline(d).iter(qn("a:blip"))).get(qn("r:embed"))
        d.part.related_parts[rid]._blob = blob

    _doc_rewrite(path, empty)
    rep = _verify(path)
    # 同じ中身の 2 枚は 1 つの画像パートを共有するので、どちらも実体なしになる
    assert not rep.ok and rep.absent_asset_ids == ["A1", "A2"] and rep.image_count == 0


def test_untagged_pictures_after_many_tagged_ones_are_all_counted(tmp_path):
    ids = [f"A{n}" for n in range(1, 21)]
    path = build_by_hand(tmp_path, Spec(asset_ids=ids))
    d = docx.Document(str(path))
    for n in range(3):
        _picture(d, f"Z{n}", tmp_path, tag=False)
    d.save(str(path))
    rep = _verify(path, db_images=_images(tmp_path, ids))
    assert not rep.ok and rep.image_count == 23 and rep.expected_image_count == 20


def test_interleaved_tagged_and_untagged_pictures_are_counted(tmp_path):
    path = build_by_hand(tmp_path, Spec(asset_ids=[]))
    d = docx.Document(str(path))
    for n in range(32):
        _picture(d, f"A{n}", tmp_path, tag=n % 2 == 0)
    d.save(str(path))
    ids = [f"A{n}" for n in range(0, 32, 2)]
    rep = _verify(path, db_images=_images(tmp_path, ids))
    assert not rep.ok and rep.image_count == 32


# ---------------------------------------------------------------------------
# 開けない .docx、builder との結合
# ---------------------------------------------------------------------------


def test_a_broken_file_is_rejected_not_raised(tmp_path):
    bad = tmp_path / "broken.docx"
    bad.write_bytes(b"not a zip")
    rep = _verify(bad)
    assert not rep.ok and rep.error
    rep = _verify(tmp_path / "nothing.docx")
    assert not rep.ok and rep.error


def test_a_document_made_by_the_builder_passes(tmp_path):
    from cogs.handover import docx_builder
    from cogs.handover.models import DocImage

    img = tmp_path / "x.png"
    img.write_bytes(png_bytes())
    di = DocImage(asset_id="A1", source_id="S-001", path=str(img), filename="photo1.png",
                  author_name="テスト太郎", date="2026-05-14", is_spoiler=False,
                  from_embed=False, source_url=None)
    plan = _plan(
        sections={"overview": [Statement("60 度で温める。", ("S-001", "S-002"))]},
        open_issues=[Statement("強度が未確認。", ("S-003",))],
    )
    plan.threads[0].images_by_source = {"S-001": [di]}
    out = tmp_path / "built.docx"
    docx_builder.build_docx(plan, out)
    imgs = [ExpectedImage("A1", "photo1.png", _jump(1), "ok", img)]
    rep = _verify(out, plan=plan, db_images=imgs)
    assert rep.ok, rep
    assert rep.source_link_count == expected_statement_links(plan) == 4

    # 同じ .docx でも、DB 側に 1 行足せば（.docx に無い画像）不合格
    rep = _verify(out, plan=plan, db_images=[*imgs, *_images(tmp_path, ("A7",))])
    assert not rep.ok and rep.absent_asset_ids == ["A7"]


def test_the_verifier_does_not_use_builder_functions():
    src = Path(verifier.__file__).read_text(encoding="utf-8")
    assert not re.search(r"^\s*(from|import)\s+cogs\.handover\.docx_builder", src, re.MULTILINE)
    assert not re.search(r"^\s*from\s+cogs\.handover\s+import\s+.*docx_builder", src, re.MULTILINE)
