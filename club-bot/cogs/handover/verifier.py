"""生成後検証（仕様 6 章・10 章・11 章、plan.md 4.9）。

保存された .docx を開き直して、画像・出典リンク・ジャンプ URL を数える。docx_builder の
関数は使わない（builder の誤りを検証が一緒に見逃さないため）。画像は DB の行と突き合わせる。
docx（python-docx）は関数の中で遅延 import する。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cogs.handover.models import DocPlan

log = logging.getLogger(__name__)

JUMP_URL_RE = re.compile(r"^https://discord\.com/channels/(\d+)/(\d+)/(\d+)$")
_SOURCE_TEXT_RE = re.compile(r"\[(S-\d+)\]")
ASSET_PREFIX = "asset:"
STATEMENT_STYLE = "HandoverStatement"
CAPTION_STYLE = "HandoverCaption"


@dataclass
class VerifyReport:
    ok: bool
    image_count: int
    expected_image_count: int
    source_link_count: int
    expected_source_link_count: int
    unknown_source_ids: list[str] = field(default_factory=list)  # 本文にあって出典一覧に無い
    dangling_anchors: list[str] = field(default_factory=list)  # ブックマークの無い内部リンク
    bad_jump_urls: list[str] = field(default_factory=list)
    missing_images: list[dict] = field(default_factory=list)  # {'filename', 'jump_url'}
    # 契約への追加（既定値つき）: 画像の集合の食い違い、.docx を開けなかった理由
    unexpected_asset_ids: list[str] = field(default_factory=list)  # DB に無い、または重複
    absent_asset_ids: list[str] = field(default_factory=list)  # DB にあって .docx に無い
    # 記述ごとの食い違い（段落の順・出典リンクの文字と anchor・ブックマークの行）
    bad_statements: list[str] = field(default_factory=list)
    error: str | None = None


@dataclass(frozen=True)
class ExpectedImage:
    """DB の handover_assets の行から作る期待値。"""

    asset_id: str
    filename: str
    jump_url: str
    status: str
    abspath: Path | None


def jump_url(guild_id: int, thread_id: str, message_id: str) -> str:
    return f"https://discord.com/channels/{guild_id}/{thread_id}/{message_id}"


def expected_statement_links(plan: DocPlan) -> int:
    """記述（総括・未解決事項・各投稿の節）の出典の総数。"""
    n = sum(len(s.sources) for s in plan.overview)
    n += sum(len(s.sources) for s in plan.open_issues)
    for t in plan.threads:
        for stmts in t.sections.values():
            n += sum(len(s.sources) for s in stmts)
    return n


def _is_missing(img: ExpectedImage) -> bool:
    if img.status != "ok" or img.abspath is None:
        return True
    try:
        return not Path(img.abspath).is_file()
    except OSError:
        return True


def find_missing_images(db_images: list[ExpectedImage]) -> list[dict]:
    """status が ok でない（missing）、または実体ファイルが無い画像。"""
    return [
        {"filename": i.filename, "jump_url": i.jump_url} for i in db_images if _is_missing(i)
    ]


def _check_jump(url: str, guild_id: int, known: set[tuple[str, str]]) -> bool:
    m = JUMP_URL_RE.match(url)
    if not m or m.group(1) != str(guild_id):
        return False
    return (m.group(2), m.group(3)) in known


def verify_docx(
    path: Path,
    plan: DocPlan,
    *,
    guild_id: int,
    db_images: list[ExpectedImage],
    known_message_ids: set[tuple[str, str]],
) -> VerifyReport:
    expected_links = expected_statement_links(plan)
    missing = find_missing_images(db_images)
    report = VerifyReport(
        ok=False,
        image_count=0,
        expected_image_count=len(db_images),
        source_link_count=0,
        expected_source_link_count=expected_links,
        missing_images=missing,
    )
    try:
        scan = _open_and_scan(Path(path))
    except Exception as exc:  # noqa: BLE001  壊れた .docx は不合格にする（配信しない）
        log.warning("handover verify: cannot open the document (%s)", type(exc).__name__)
        report.error = f"開けない .docx: {type(exc).__name__}"
        return report

    # --- 画像: DB の行と突き合わせる ---
    ids = scan["asset_ids"]
    report.image_count = len(ids) + scan["untagged_pictures"]
    expected_ids = [i.asset_id for i in db_images]
    expected_set = set(expected_ids)
    seen: set[str] = set()
    unexpected: list[str] = []
    for a in ids:
        if a not in expected_set or a in seen:
            unexpected.append(a)
        seen.add(a)
    report.unexpected_asset_ids = unexpected
    report.absent_asset_ids = [a for a in dict.fromkeys(expected_ids) if a not in seen]
    images_ok = (
        not unexpected
        and not report.absent_asset_ids
        and scan["untagged_pictures"] == 0
        and len(expected_ids) == len(expected_set)
        and not missing
    )

    # --- 出典リンク ---
    report.source_link_count = scan["statement_links"]
    known_sources = {s.source_id for s in plan.sources}
    report.unknown_source_ids = [
        sid for sid in dict.fromkeys(scan["body_source_ids"]) if sid not in known_sources
    ]
    report.dangling_anchors = [
        a for a in dict.fromkeys(scan["anchors"]) if a not in scan["bookmarks"]
    ]
    report.bad_statements = _check_statements(plan, scan)

    # --- ジャンプ URL: システムが置く場所（出典一覧・付録 A・投稿の行）だけを見る ---
    # 利用者の本文・関連リンク・元リンクにある URL は検査しない。plan の値が形式に合い、
    # そのとおりのリンク（外部）として .docx にあることを確かめる。
    planned = [s.jump_url for s in plan.sources]
    planned += [f.jump_url for f in plan.files]
    planned += [t.jump_url for t in plan.threads]
    present = scan["external_urls"]
    report.bad_jump_urls = [
        u
        for u in dict.fromkeys(planned)
        if not _check_jump(u, guild_id, known_message_ids) or u not in present
    ]

    report.ok = (
        images_ok
        and report.image_count == report.expected_image_count
        and report.source_link_count == expected_links
        and not report.unknown_source_ids
        and not report.dangling_anchors
        and not report.bad_statements
        and not report.bad_jump_urls
    )
    return report


def _anchor_name(source_id: str) -> str:
    """出典 ID → ブックマーク名（契約 4.8: ``S-012`` → ``src_S_012``。builder とは別に書く）。"""
    return "src_" + re.sub(r"[^0-9A-Za-z]", "_", source_id)


def _expected_statements(plan: DocPlan) -> list[tuple[str, ...]]:
    """資料に現れる順の、記述ごとの出典 ID の列（総括 → 未解決事項 → 各投稿の節）。"""
    from cogs.handover.models import SECTION_KEYS

    out = [tuple(s.sources) for s in plan.overview]
    out += [tuple(s.sources) for s in plan.open_issues]
    if plan.mode != "raw":
        for t in plan.threads:
            for key in SECTION_KEYS:
                out += [tuple(s.sources) for s in t.sections.get(key) or []]
    return out


def _check_statements(plan: DocPlan, scan: dict) -> list[str]:
    """記述の段落ごとに、出典リンクの文字と anchor と、ブックマークの置かれた行を確かめる。"""
    found = scan["statements"]
    expected = _expected_statements(plan)
    problems: list[str] = []
    if len(found) != len(expected):
        problems.append(f"記述の段落の数: {len(found)}（期待 {len(expected)}）")
    for n, (para, want) in enumerate(zip(found, expected, strict=False), 1):
        links = para["links"]
        # 出典の無い記述は、plan の側でも .docx の側でも配信しない
        if not want:
            problems.append(f"記述 {n}: plan の出典が空")
        if not links:
            problems.append(f"記述 {n}: 出典リンクが 0 本")
        if [t for _, t in links] != [f"[{sid}]" for sid in want]:
            problems.append(f"記述 {n}: 出典リンクが {[t for _, t in links]}（期待 {list(want)}）")
            continue
        for (anchor, _), sid in zip(links, want, strict=True):
            if anchor != _anchor_name(sid):
                problems.append(f"記述 {n}: {sid} の anchor が {anchor}")
            elif scan["bookmark_text"].get(anchor, "").strip() != sid:
                problems.append(f"記述 {n}: {anchor} が出典一覧の {sid} の行にない")
    return problems


def _open_and_scan(path: Path) -> dict:
    import docx
    from docx.image.image import Image as DocxImage
    from docx.oxml.ns import qn

    document = docx.Document(str(path))
    part = document.part
    style_names = {s.style_id: s.name for s in document.styles}
    body = document.element.body

    def text_of(el) -> str:
        return "".join(t.text or "" for t in el.iter(qn("w:t")))

    statements: list[dict] = []
    statement_links = 0
    body_source_ids: list[str] = []
    anchors: list[str] = []
    for p in body.iter(qn("w:p")):
        ppr = p.find(qn("w:pPr"))
        style_id = None
        if ppr is not None:
            ps = ppr.find(qn("w:pStyle"))
            if ps is not None:
                style_id = ps.get(qn("w:val"))
        style = style_names.get(style_id, style_id)
        links: list[tuple[str, str]] = []
        for h in p.iter(qn("w:hyperlink")):
            anchor = h.get(qn("w:anchor"))
            if anchor is None:
                continue
            anchors.append(anchor)
            links.append((anchor, text_of(h).strip()))
            if style == STATEMENT_STYLE:
                statement_links += 1
        if style == STATEMENT_STYLE:
            statements.append({"links": links})
        if style in (STATEMENT_STYLE, CAPTION_STYLE):
            # リンクの文字でも、リンクになっていない目印でも、出典 ID として検査する
            body_source_ids += _SOURCE_TEXT_RE.findall(text_of(p))

    bookmarks: set[str] = set()
    bookmark_text: dict[str, str] = {}
    for b in body.iter(qn("w:bookmarkStart")):
        name = b.get(qn("w:name"))
        bookmarks.add(name)
        para = b.getparent()
        while para is not None and para.tag != qn("w:p"):
            para = para.getparent()
        # 出典一覧（表）の行にあるブックマークだけを、その段落の文字と対応づける
        node = para
        in_table = False
        while node is not None:
            if node.tag == qn("w:tr"):
                in_table = True
                break
            node = node.getparent()
        if para is not None and in_table:
            bookmark_text.setdefault(name, text_of(para))

    external_urls: set[str] = set()
    for h in body.iter(qn("w:hyperlink")):
        rid = h.get(qn("r:id"))
        rel = part.rels.get(rid) if rid else None
        if rel is not None and rel.is_external:
            external_urls.add(rel.target_ref)

    asset_ids: list[str] = []
    untagged = 0
    for tag in ("wp:inline", "wp:anchor"):
        for container in body.iter(qn(tag)):
            docpr = container.find(qn("wp:docPr"))
            descr = (docpr.get("descr") or "") if docpr is not None else ""
            has_image = _has_image(container, part, qn, DocxImage)
            if descr.startswith(ASSET_PREFIX):
                if has_image:
                    asset_ids.append(descr[len(ASSET_PREFIX):])
            elif has_image:
                untagged += 1

    return {
        "statements": statements,
        "statement_links": statement_links,
        "body_source_ids": body_source_ids,
        "anchors": anchors,
        "bookmarks": bookmarks,
        "bookmark_text": bookmark_text,
        "external_urls": external_urls,
        "asset_ids": asset_ids,
        "untagged_pictures": untagged,
    }


def _has_image(container, part, qn, image_cls) -> bool:
    """図が、文書内の画像パート（中身があり、画像として読める）を指しているか。"""
    for blip in container.iter(qn("a:blip")):
        rid = blip.get(qn("r:embed"))
        rel = part.rels.get(rid) if rid else None
        if rel is None or rel.is_external or "image" not in rel.reltype:
            continue
        blob = getattr(rel.target_part, "blob", b"")
        if not blob:
            continue
        try:
            image_cls.from_blob(blob)
        except Exception as exc:  # noqa: BLE001  読めない画像は実体なしとして数えない
            log.warning("handover verify: unreadable image part (%s)", type(exc).__name__)
            continue
        return True
    return False
