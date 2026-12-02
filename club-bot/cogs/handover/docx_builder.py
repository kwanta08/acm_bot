"""DocPlan から引き継ぎ資料の .docx を組み立てる（仕様 5・6・7 章）。

- python-docx と Pillow は重いので関数の中で遅延 import する（ADR 0013）。
- 同期処理。イベントループの上では ``asyncio.to_thread`` 経由で呼ぶこと（plan 3 節）。
- 書式はテンプレート .docx（スタイル定義だけ）から読み込む。契約のスタイル
  （``HandoverStatement`` / ``HandoverCaption`` / ``HandoverRaw``）や見出しがテンプレートに
  無ければ、ここで足す。
- サークル名・班名はコードに書かず、DocPlan の値を使う（P8）。
- フォーラム由来の文字列は XML で使えない制御文字を取り除いてから入れる。
"""

from __future__ import annotations

import io
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from cogs.handover import images as _images
from cogs.handover.models import SECTION_KEYS, SECTION_TITLES, DocImage, DocPlan, Statement

logger = logging.getLogger(__name__)

TEMPLATE_DIR = Path(__file__).parent / "templates"
DEFAULT_TEMPLATE = TEMPLATE_DIR / "handover_template.docx"

STYLE_STATEMENT = "HandoverStatement"
STYLE_CAPTION = "HandoverCaption"
STYLE_RAW = "HandoverRaw"

#: A4 縦・余白 25mm の本文幅（cm）
PAGE_W_CM = 21.0
PAGE_H_CM = 29.7
MARGIN_CM = 2.5
BODY_W_CM = PAGE_W_CM - 2 * MARGIN_CM
#: 縦長の画像の高さの上限（cm）
MAX_IMAGE_HEIGHT_CM = 18.0
#: 画素数 → cm に直すときの解像度
_DPI = 96

LINK_COLOR = "0563C1"
SOURCE_LINK_HALF_PT = 18  # 9pt（本文 10.5pt より一段小さい）

PROP_DOC_ID = "HandoverDocId"
PROP_GENERATED_AT = "HandoverGeneratedAt"
PROP_THREAD_COUNT = "HandoverThreadCount"

_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff￾￿]")
_FILENAME_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')


class ImageEmbedError(Exception):
    """画像を変換できず、元の形式でも埋め込めない。"""

    def __init__(self, asset_id: str, filename: str = "", detail: str = ""):
        self.asset_id = asset_id
        self.filename = filename
        self.detail = detail
        super().__init__(f"画像を埋め込めない: {asset_id} {filename} {detail}".strip())


# ---------------------------------------------------------------------------
# 小さな部品
# ---------------------------------------------------------------------------


def _clean(text) -> str:
    """XML で使えない制御文字を取り除く。改行は ``\\n`` にそろえる。"""
    if text is None:
        return ""
    s = str(text).replace("\r\n", "\n").replace("\r", "\n")
    return _XML_BAD.sub("", s)


def _oneline(text) -> str:
    return _clean(text).replace("\n", " ").replace("\t", " ")


def _safe_url(url) -> str | None:
    """http / https の URL だけを返す（file: などをリンクにしない）。"""
    u = _oneline(url).strip()
    if not u:
        return None
    try:
        scheme = urlparse(u).scheme.lower()
    except ValueError:
        return None
    return u if scheme in ("http", "https") else None


def source_anchor(source_id: str) -> str:
    """``S-012`` → ``src_S_012``。出典一覧の該当行に付けるブックマーク名。"""
    return "src_" + re.sub(r"[^0-9A-Za-z]", "_", _oneline(source_id))


def docx_filename(team_name: str, date: str, doc_id: str) -> str:
    """``引き継ぎ_{班名}_{yyyymmdd}_{資料ID}.docx``。使えない文字は ``_`` にする。"""
    ymd = re.sub(r"[-/]", "", str(date))

    def part(s: str) -> str:
        return _FILENAME_BAD.sub("_", str(s)).strip()

    return f"引き継ぎ_{part(team_name)}_{part(ymd)}_{part(doc_id)}.docx"


def _fmt_dt(value: str | None) -> str:
    s = _oneline(value)
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})", s)
    return f"{m.group(1)} {m.group(2)}" if m else s


def _rpr(*, size_half_pt: int | None = None, color: str | None = None, underline: bool = False,
         bold: bool = False):
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    rpr = OxmlElement("w:rPr")
    if bold:
        rpr.append(OxmlElement("w:b"))
    if color:
        c = OxmlElement("w:color")
        c.set(qn("w:val"), color)
        rpr.append(c)
    if size_half_pt:
        for tag in ("w:sz", "w:szCs"):
            sz = OxmlElement(tag)
            sz.set(qn("w:val"), str(size_half_pt))
            rpr.append(sz)
    if underline:
        u = OxmlElement("w:u")
        u.set(qn("w:val"), "single")
        rpr.append(u)
    return rpr


def _link_run(text: str, *, size_half_pt: int | None, underline: bool):
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    run = OxmlElement("w:r")
    run.append(_rpr(size_half_pt=size_half_pt, color=LINK_COLOR, underline=underline))
    t = OxmlElement("w:t")
    t.text = _oneline(text)
    t.set(qn("xml:space"), "preserve")
    run.append(t)
    return run


def add_external_hyperlink(paragraph, url: str, text: str):
    """外部リンク（``w:hyperlink`` + ``r:id``。relationship は External）。"""
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    rid = paragraph.part.relate_to(_oneline(url).strip(), RT.HYPERLINK, is_external=True)
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), rid)
    link.set(qn("w:history"), "1")
    link.append(_link_run(text, size_half_pt=None, underline=True))
    paragraph._p.append(link)
    return link


def add_internal_hyperlink(paragraph, anchor: str, text: str):
    """内部リンク（``w:hyperlink`` + ``w:anchor``）。出典 ID 用に一段小さい青の文字にする。"""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    link = OxmlElement("w:hyperlink")
    link.set(qn("w:anchor"), _oneline(anchor))
    link.set(qn("w:history"), "1")
    link.append(_link_run(text, size_half_pt=SOURCE_LINK_HALF_PT, underline=False))
    paragraph._p.append(link)
    return link


def _next_bookmark_id(part, root) -> int:
    from docx.oxml.ns import qn

    nxt = getattr(part, "_handover_next_bookmark_id", None)
    if nxt is None:
        ids = [int(b.get(qn("w:id"))) for b in root.iter(qn("w:bookmarkStart"))
               if (b.get(qn("w:id")) or "").isdigit()]
        nxt = max(ids, default=-1) + 1
    part._handover_next_bookmark_id = nxt + 1
    return nxt


def add_bookmark(paragraph, name: str) -> None:
    """段落の中身全体を ``w:bookmarkStart`` / ``w:bookmarkEnd`` で囲む。"""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    bid = str(_next_bookmark_id(paragraph.part, paragraph._p.getroottree().getroot()))
    start = OxmlElement("w:bookmarkStart")
    start.set(qn("w:id"), bid)
    start.set(qn("w:name"), _oneline(name))
    end = OxmlElement("w:bookmarkEnd")
    end.set(qn("w:id"), bid)
    p = paragraph._p
    ppr = p.find(qn("w:pPr"))
    if ppr is not None:
        ppr.addnext(start)
    else:
        p.insert(0, start)
    p.append(end)


def _add_text(paragraph, text, *, size_pt: float | None = None, bold: bool = False,
              color: str | None = None):
    run = paragraph.add_run(_clean(text))
    if size_pt:
        from docx.shared import Pt

        run.font.size = Pt(size_pt)
    if bold:
        run.font.bold = True
    if color:
        from docx.shared import RGBColor

        run.font.color.rgb = RGBColor.from_string(color)
    return run


def _add_url(paragraph, url, text=None) -> None:
    """http(s) ならリンク、それ以外は文字だけ。"""
    safe = _safe_url(url)
    label = _oneline(text if text is not None else url)
    if safe:
        add_external_hyperlink(paragraph, safe, label)
    else:
        _add_text(paragraph, label)


def _add_source_links(paragraph, sources) -> None:
    for sid in sources:
        _add_text(paragraph, " ")
        add_internal_hyperlink(paragraph, source_anchor(sid), f"[{_oneline(sid)}]")


# ---------------------------------------------------------------------------
# スタイル
# ---------------------------------------------------------------------------

_MINCHO = ("Yu Mincho", "游明朝")
_GOTHIC = ("Yu Gothic", "游ゴシック")

# name: (base, fonts, size_pt, bold, align, before_pt, after_pt, outline, extra)
_STYLE_SPECS: dict[str, dict] = {
    "Normal": {"base": None, "fonts": _MINCHO, "size": 10.5, "after": 4},
    "Title": {"base": "Normal", "fonts": _GOTHIC, "size": 22, "bold": True, "align": "center", "before": 120,
                  "after": 24, "color": "000000"},
    "Heading 1": {"base": "Normal", "fonts": _GOTHIC, "size": 16, "bold": True, "before": 0, "after": 12,
                      "outline": 0, "keep_next": True, "page_break_before": True, "color": "000000"},
    "Heading 2": {"base": "Normal", "fonts": _GOTHIC, "size": 13, "bold": True, "before": 14, "after": 6,
                      "outline": 1, "keep_next": True, "color": "000000"},
    "Heading 3": {"base": "Normal", "fonts": _GOTHIC, "size": 11, "bold": True, "before": 10, "after": 4,
                      "outline": 2, "keep_next": True, "color": "000000"},
    STYLE_STATEMENT: {"base": "Normal", "fonts": _MINCHO, "size": 10.5, "after": 4, "indent_cm": 0.4},
    STYLE_CAPTION: {"base": "Normal", "fonts": _MINCHO, "size": 9, "align": "center", "after": 10,
                        "color": "404040"},
    STYLE_RAW: {"base": "Normal", "fonts": _MINCHO, "size": 9.5, "after": 6, "indent_cm": 0.5,
                    "left_border": True},
}

_CONTRACT_STYLES = (STYLE_STATEMENT, STYLE_CAPTION, STYLE_RAW)


def _set_fonts(style, fonts) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    rpr = style.element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.insert(0, rfonts)
    for key in list(rfonts.attrib):
        if "Theme" in key:
            del rfonts.attrib[key]
    ascii_name, east_name = fonts
    for attr, value in (("w:ascii", ascii_name), ("w:hAnsi", ascii_name), ("w:cs", ascii_name),
                        ("w:eastAsia", east_name)):
        rfonts.set(qn(attr), value)


def _apply_style_spec(style, spec: dict) -> None:
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Cm, Pt, RGBColor

    _set_fonts(style, spec["fonts"])
    style.font.size = Pt(spec["size"])
    style.font.bold = bool(spec.get("bold", False)) or None
    if spec.get("color"):
        style.font.color.rgb = RGBColor.from_string(spec["color"])
    pf = style.paragraph_format
    if spec.get("align") == "center":
        pf.alignment = WD_ALIGN_PARAGRAPH.CENTER
    if "before" in spec:
        pf.space_before = Pt(spec["before"])
    if "after" in spec:
        pf.space_after = Pt(spec["after"])
    if spec.get("keep_next"):
        pf.keep_with_next = True
    if spec.get("page_break_before"):
        pf.page_break_before = True
    if spec.get("indent_cm"):
        pf.left_indent = Cm(spec["indent_cm"])
    ppr = style.element.get_or_add_pPr()
    if "outline" in spec and ppr.find(qn("w:outlineLvl")) is None:
        lvl = OxmlElement("w:outlineLvl")
        lvl.set(qn("w:val"), str(spec["outline"]))
        ppr.append(lvl)
    if spec.get("left_border") and ppr.find(qn("w:pBdr")) is None:
        bdr = OxmlElement("w:pBdr")
        left = OxmlElement("w:left")
        for k, v in (("w:val", "single"), ("w:sz", "6"), ("w:space", "6"), ("w:color", "A6A6A6")):
            left.set(qn(k), v)
        bdr.append(left)
        ppr.insert(0, bdr)


def define_styles(document, *, overwrite: bool = False) -> None:
    """契約のスタイルと見出しを定義する。``overwrite=False`` なら無いものだけ足す。"""
    from docx.enum.style import WD_STYLE_TYPE

    styles = document.styles
    existing = {s.name for s in styles}
    for name, spec in _STYLE_SPECS.items():
        if name in existing:
            if not overwrite:
                continue
            style = styles[name]
        else:
            style = styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
            base = spec["base"]
            if base and base in {s.name for s in styles}:
                style.base_style = styles[base]
            style.quick_style = True
        _apply_style_spec(style, spec)


def _apply_page_setup(document) -> None:
    from docx.enum.section import WD_ORIENT
    from docx.shared import Cm

    for section in document.sections:
        section.orientation = WD_ORIENT.PORTRAIT
        section.page_width = Cm(PAGE_W_CM)
        section.page_height = Cm(PAGE_H_CM)
        section.left_margin = section.right_margin = Cm(MARGIN_CM)
        section.top_margin = section.bottom_margin = Cm(MARGIN_CM)
        section.header_distance = section.footer_distance = Cm(1.25)


# ---------------------------------------------------------------------------
# 文書全体
# ---------------------------------------------------------------------------


def _open_template(template_path: Path | None):
    import docx

    candidates = []
    if template_path is not None:
        candidates.append(Path(template_path))
    candidates.append(DEFAULT_TEMPLATE)
    for i, path in enumerate(candidates):
        try:
            document = docx.Document(str(path))
            break
        except Exception:
            if i == len(candidates) - 1:
                logger.warning("テンプレートを開けないので空の文書から作る", exc_info=True)
                document = docx.Document()
            else:
                logger.warning("指定のテンプレートを開けない。同梱のテンプレートで作る",
                               exc_info=True)
    # テンプレートの本文は使わない（スタイル定義だけを使う）。節の設定（sectPr）は残す
    from docx.oxml.ns import qn

    body = document.element.body
    for child in list(body):
        if child.tag != qn("w:sectPr"):
            body.remove(child)
    return document


def _add_field(paragraph, instr: str, placeholder: str) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    def fld(kind: str):
        r = OxmlElement("w:r")
        f = OxmlElement("w:fldChar")
        f.set(qn("w:fldCharType"), kind)
        if kind == "begin":
            f.set(qn("w:dirty"), "true")
        r.append(f)
        return r

    paragraph._p.append(fld("begin"))
    r = OxmlElement("w:r")
    it = OxmlElement("w:instrText")
    it.set(qn("xml:space"), "preserve")
    it.text = f" {instr} "
    r.append(it)
    paragraph._p.append(r)
    paragraph._p.append(fld("separate"))
    r = OxmlElement("w:r")
    t = OxmlElement("w:t")
    t.text = placeholder
    r.append(t)
    paragraph._p.append(r)
    paragraph._p.append(fld("end"))


def _request_field_update(document) -> None:
    """開いたときにフィールド（目次・ページ番号）の更新を促す。"""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    settings = document.settings.element
    if settings.find(qn("w:updateFields")) is not None:
        return
    el = OxmlElement("w:updateFields")
    el.set(qn("w:val"), "true")
    successors = ("w:hdrShapeDefaults", "w:footnotePr", "w:endnotePr", "w:compat", "w:docVars",
                  "w:rsids", "m:mathPr", "w:attachedSchema", "w:themeFontLang", "w:clrSchemeMapping",
                  "w:doNotIncludeSubdocsInStats", "w:doNotAutoCompressPictures", "w:forceUpgrade",
                  "w:captions", "w:readModeInkLockDown", "w:smartTagType", "w:schemaLibrary",
                  "w:shapeDefaults", "w:doNotEmbedSmartTags", "w:decimalSymbol", "w:listSeparator")
    for child in settings:
        if any(child.tag == qn(t) for t in successors):
            child.addprevious(el)
            return
    settings.append(el)


def _set_header_footer(document, plan: DocPlan) -> None:
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    section = document.sections[0]
    header = section.header
    header.is_linked_to_previous = False
    hp = header.paragraphs[0] if header.paragraphs else header.add_paragraph()
    for r in list(hp.runs):
        r._r.getparent().remove(r._r)
    _add_text(hp, f"{_oneline(plan.doc_id)}　{_oneline(plan.team_name)}", size_pt=9,
              color="595959")
    hp.alignment = WD_ALIGN_PARAGRAPH.RIGHT

    footer = section.footer
    footer.is_linked_to_previous = False
    fp = footer.paragraphs[0] if footer.paragraphs else footer.add_paragraph()
    for r in list(fp.runs):
        r._r.getparent().remove(r._r)
    fp.alignment = WD_ALIGN_PARAGRAPH.CENTER
    fld = OxmlElement("w:fldSimple")
    fld.set(qn("w:instr"), " PAGE ")
    run = OxmlElement("w:r")
    run.append(_rpr(size_half_pt=18))
    t = OxmlElement("w:t")
    t.text = "1"
    run.append(t)
    fld.append(run)
    fp._p.append(fld)


def _set_custom_properties(document, plan: DocPlan) -> None:
    """資料 ID・生成日時・対象スレッド数を ``docProps/custom.xml`` に書く（仕様 5 章）。"""
    from docx.opc.packuri import PackURI
    from docx.opc.part import Part
    from lxml import etree

    ns = "http://schemas.openxmlformats.org/officeDocument/2006/custom-properties"
    vt = "http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"
    root = etree.Element(f"{{{ns}}}Properties", nsmap={None: ns, "vt": vt})
    items = [
        (PROP_DOC_ID, "lpwstr", _oneline(plan.doc_id)),
        (PROP_GENERATED_AT, "lpwstr", _oneline(plan.generated_at)),
        (PROP_THREAD_COUNT, "i4", str(len(plan.threads))),
    ]
    for pid, (name, kind, value) in enumerate(items, start=2):
        prop = etree.SubElement(root, f"{{{ns}}}property", fmtid="{D5CDD505-2E9C-101B-9397-08002B2CF9AE}",
                                pid=str(pid), name=name)
        etree.SubElement(prop, f"{{{vt}}}{kind}").text = value
    blob = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)

    package = document.part.package
    for part in package.iter_parts():
        if str(part.partname) == "/docProps/custom.xml":
            part._blob = blob
            return
    part = Part(
        PackURI("/docProps/custom.xml"),
        "application/vnd.openxmlformats-officedocument.custom-properties+xml",
        blob,
        package,
    )
    package.relate_to(
        part, "http://schemas.openxmlformats.org/officeDocument/2006/relationships/custom-properties"
    )


def _set_core_properties(document, plan: DocPlan) -> None:
    props = document.core_properties
    props.title = _oneline(f"{plan.club_name} 引き継ぎ資料　{plan.team_name}")
    props.author = _oneline(plan.club_name)
    props.last_modified_by = _oneline(plan.club_name)
    props.subject = _oneline(plan.doc_id)
    try:
        props.created = datetime.fromisoformat(plan.generated_at)
    except (TypeError, ValueError):
        pass


# ---------------------------------------------------------------------------
# 本文の部品
# ---------------------------------------------------------------------------


class _Ctx:
    """組み立て中に持ち回る状態（図番号・置いた画像・出典の引き当て）。"""

    def __init__(self, document, plan: DocPlan):
        self.doc = document
        self.plan = plan
        self.figure_no = 0
        self.placed: set[str] = set()
        self.title_by_source = {s.source_id: s.thread_title for s in plan.sources}


def _statement(ctx: _Ctx, st: Statement) -> None:
    p = ctx.doc.add_paragraph(style=STYLE_STATEMENT)
    _add_text(p, st.text)
    if st.url:
        _add_text(p, " ")
        _add_url(p, st.url)
    _add_source_links(p, st.sources)


def _statements(ctx: _Ctx, items, on_each=None) -> None:
    for st in items:
        _statement(ctx, st)
        if on_each is not None:
            on_each(st)


def _meta_line(ctx: _Ctx, label: str, text: str):
    p = ctx.doc.add_paragraph()
    _add_text(p, f"{label}：", bold=True)
    _add_text(p, text)
    return p


def _fit_cm(width_px: int, height_px: int) -> tuple[float, float]:
    """本文幅と高さ 18cm に収める（小さい画像は拡大しない）。"""
    w = max(width_px, 1) * 2.54 / _DPI
    h = max(height_px, 1) * 2.54 / _DPI
    scale = min(1.0, BODY_W_CM / w, MAX_IMAGE_HEIGHT_CM / h)
    return w * scale, h * scale


def _load_picture(img: DocImage) -> tuple[bytes, int, int, bool]:
    """(埋め込むバイト列, 幅 px, 高さ px, アニメーションか)。変換できなければ元形式を試す。"""
    try:
        data = Path(img.path).read_bytes()
    except OSError as exc:
        raise ImageEmbedError(img.asset_id, img.filename, "実体を読めない") from exc
    try:
        prepared = _images.prepare_image(data, img.filename)
        return prepared.data, prepared.width_px, prepared.height_px, prepared.animated
    except _images.ImageConversionError:
        logger.warning("画像の変換に失敗。元の形式で埋め込みを試す: %s", img.asset_id)
    try:
        from docx.image.image import Image as DocxImage

        info = DocxImage.from_blob(data)
        return data, int(info.px_width), int(info.px_height), False
    except Exception as exc:
        raise ImageEmbedError(img.asset_id, img.filename, "元の形式でも埋め込めない") from exc


def _place_image(ctx: _Ctx, img: DocImage) -> None:
    if img.asset_id in ctx.placed:
        return
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Cm

    data, w_px, h_px, animated = _load_picture(img)
    w_cm, h_cm = _fit_cm(w_px, h_px)
    pic_p = ctx.doc.add_paragraph()
    pic_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    pic_p.paragraph_format.keep_with_next = True
    try:
        shape = pic_p.add_run().add_picture(io.BytesIO(data), width=Cm(w_cm), height=Cm(h_cm))
    except Exception as exc:
        raise ImageEmbedError(img.asset_id, img.filename, "埋め込みに失敗") from exc
    shape._inline.docPr.set("descr", f"asset:{_oneline(img.asset_id)}")
    ctx.placed.add(img.asset_id)

    ctx.figure_no += 1
    cap = ctx.doc.add_paragraph(style=STYLE_CAPTION)
    title = ctx.title_by_source.get(img.source_id, "")
    head = f"図{ctx.figure_no}　{_oneline(title)}（{_oneline(img.author_name)}／{_oneline(img.date)}）"
    _add_text(cap, head)
    _add_source_links(cap, [img.source_id])
    _add_text(cap, f"　{_oneline(img.filename)}")
    if img.is_spoiler:
        _add_text(cap, "　［スポイラー指定］")
    if animated:
        _add_text(cap, "　［アニメーション（1 フレーム目を掲載）］")
    if img.from_embed and img.source_url:
        _add_text(cap, "　元リンク：")
        _add_url(cap, img.source_url)


def _place_images(ctx: _Ctx, images) -> None:
    for img in images:
        _place_image(ctx, img)


def _raw_entry(ctx: _Ctx, source) -> None:
    p = ctx.doc.add_paragraph(style=STYLE_RAW)
    state = "" if source.state == "通常" else f"　［{_oneline(source.state)}］"
    _add_text(p, f"{_oneline(source.source_id)}　{_oneline(source.author_name)}　"
                 f"{_fmt_dt(source.created_at)}{state}", bold=True, size_pt=9)
    if source.content is not None:
        p.add_run().add_break()
        _add_text(p, source.content)


def _table(ctx: _Ctx, headers: list[str], widths_cm: list[float]):
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Cm

    table = ctx.doc.add_table(rows=1, cols=len(headers))
    tbl_pr = table._tbl.tblPr
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        b = OxmlElement(f"w:{edge}")
        for k, v in (("w:val", "single"), ("w:sz", "4"), ("w:space", "0"), ("w:color", "808080")):
            b.set(qn(k), v)
        borders.append(b)
    table.autofit = False  # tblLayout=fixed
    # tblPr の子の順序（tblBorders は shd / tblLayout / tblCellMar / tblLook より前）を守る
    successor = next((c for c in tbl_pr if c.tag in (qn("w:shd"), qn("w:tblLayout"),
                                                      qn("w:tblCellMar"), qn("w:tblLook"))), None)
    if successor is not None:
        successor.addprevious(borders)
    else:
        tbl_pr.append(borders)
    for cell, text, width in zip(table.rows[0].cells, headers, widths_cm):
        cell.width = Cm(width)
        _add_text(cell.paragraphs[0], text, bold=True, size_pt=8.5)
    trpr = table.rows[0]._tr.get_or_add_trPr()
    trpr.append(OxmlElement("w:tblHeader"))
    return table


def _table_row(table, widths_cm):
    from docx.shared import Cm

    row = table.add_row()
    for cell, width in zip(row.cells, widths_cm):
        cell.width = Cm(width)
    return row.cells


def _appendix_files(ctx: _Ctx) -> None:
    ctx.doc.add_paragraph("付録A　添付ファイル一覧", style="Heading 1")
    files = ctx.plan.files
    if not files:
        ctx.doc.add_paragraph("画像以外の添付ファイルはありません。")
        return
    widths = [4.5, 2.0, 1.7, 7.8]
    table = _table(ctx, ["ファイル名", "サイズ", "出典", "ジャンプ URL"], widths)
    for f in files:
        cells = _table_row(table, widths)
        _add_text(cells[0].paragraphs[0], f.filename, size_pt=8.5)
        _add_text(cells[1].paragraphs[0], _human_size(f.size), size_pt=8.5)
        add_internal_hyperlink(cells[2].paragraphs[0], source_anchor(f.source_id),
                               f"[{_oneline(f.source_id)}]")
        _add_url(cells[3].paragraphs[0], f.jump_url)


def _human_size(size: int) -> str:
    n = float(size or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{int(n)} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{size} B"


def _appendix_sources(ctx: _Ctx) -> None:
    ctx.doc.add_paragraph("付録B　出典一覧", style="Heading 1")
    widths = [1.6, 3.4, 2.2, 2.4, 2.2, 4.2]
    table = _table(ctx, ["出典 ID", "投稿タイトル", "作者", "日時", "状態", "ジャンプ URL"], widths)
    for s in ctx.plan.sources:
        cells = _table_row(table, widths)
        first = cells[0].paragraphs[0]
        _add_text(first, s.source_id, size_pt=8.5)
        add_bookmark(first, source_anchor(s.source_id))
        _add_text(cells[1].paragraphs[0], s.thread_title, size_pt=8.5)
        _add_text(cells[2].paragraphs[0], s.author_name, size_pt=8.5)
        _add_text(cells[3].paragraphs[0], _fmt_dt(s.created_at), size_pt=8.5)
        _add_text(cells[4].paragraphs[0], s.state, size_pt=8.5)
        _add_url(cells[5].paragraphs[0], s.jump_url)


def _appendix_raw(ctx: _Ctx) -> None:
    ctx.doc.add_paragraph("付録C　原文アーカイブ", style="Heading 1")
    shown = [s for s in ctx.plan.sources if s.content is not None]
    if not shown:
        ctx.doc.add_paragraph("原文はありません。")
    for s in shown:
        _raw_entry(ctx, s)


# ---------------------------------------------------------------------------
# 章
# ---------------------------------------------------------------------------


def _period_text(plan: DocPlan) -> str:
    if plan.period_from and plan.period_to:
        return f"{_oneline(plan.period_from)} ～ {_oneline(plan.period_to)}"
    if plan.period_from:
        return f"{_oneline(plan.period_from)} ～"
    if plan.period_to:
        return f"～ {_oneline(plan.period_to)}"
    return "全期間"


def _unique_images(plan: DocPlan) -> list[DocImage]:
    seen: dict[str, DocImage] = {}
    for t in plan.threads:
        for imgs in t.images_by_source.values():
            for i in imgs:
                seen.setdefault(i.asset_id, i)
    for i in plan.other_images:
        seen.setdefault(i.asset_id, i)
    return list(seen.values())


def _cover(ctx: _Ctx) -> None:
    plan = ctx.plan
    doc = ctx.doc
    doc.add_paragraph(f"{_oneline(plan.club_name)} 引き継ぎ資料　{_oneline(plan.team_name)}",
                      style="Title")
    _meta_line(ctx, "対象期間", _period_text(plan))
    _meta_line(ctx, "生成日時", _fmt_dt(plan.generated_at))
    _meta_line(ctx, "資料 ID", _oneline(plan.doc_id))
    _meta_line(ctx, "形式", "原文（raw）" if plan.mode == "raw" else "要約")
    _meta_line(ctx, "対象", f"投稿 {len(plan.threads)} 件・画像 {len(_unique_images(plan))} 枚")


def _toc(ctx: _Ctx) -> None:
    p = ctx.doc.add_paragraph()
    p.paragraph_format.page_break_before = True
    _add_text(p, "目次", bold=True, size_pt=14)
    toc = ctx.doc.add_paragraph()
    _add_field(toc, r'TOC \o "1-2" \h \z \u', "（目次は、開いたときに更新されます）")


def _chapter_overview(ctx: _Ctx) -> None:
    plan = ctx.plan
    ctx.doc.add_paragraph("第1章　班の総括", style="Heading 1")
    if plan.overview:
        ctx.doc.add_paragraph("班全体の要約", style="Heading 2")
        _statements(ctx, plan.overview)
    if plan.open_issues:
        ctx.doc.add_paragraph("未解決事項", style="Heading 2")
        _statements(ctx, plan.open_issues)
    if not plan.overview and not plan.open_issues:
        ctx.doc.add_paragraph("総括の記述はありません。")


def _thread_summary_body(ctx: _Ctx, t) -> None:
    def place_for(st: Statement) -> None:
        for sid in st.sources:
            _place_images(ctx, t.images_by_source.get(sid, ()))

    for key in SECTION_KEYS:
        items = t.sections.get(key) or []
        if not items:
            continue
        ctx.doc.add_paragraph(SECTION_TITLES[key], style="Heading 3")
        _statements(ctx, items, place_for)
    if t.unsummarized_source_ids:
        ctx.doc.add_paragraph("要約できなかった投稿", style="Heading 3")
        _raw_block(ctx, t, t.unsummarized_source_ids)


def _raw_block(ctx: _Ctx, t, source_ids) -> None:
    by_id = {s.source_id: s for s in ctx.plan.sources}
    for sid in source_ids:
        s = by_id.get(sid)
        if s is not None:
            _raw_entry(ctx, s)
        _place_images(ctx, t.images_by_source.get(sid, ()))


def _chapter_threads(ctx: _Ctx) -> None:
    plan = ctx.plan
    ctx.doc.add_paragraph("第2章　投稿別まとめ", style="Heading 1")
    if not plan.threads:
        ctx.doc.add_paragraph("対象の投稿はありません。")
    for t in plan.threads:
        ctx.doc.add_paragraph(_oneline(t.title) or "（無題）", style="Heading 2")
        tags = "、".join(_oneline(x) for x in t.tag_names) or "なし"
        _meta_line(ctx, "タグ", tags)
        _meta_line(ctx, "作成者", _oneline(t.owner_name))
        _meta_line(ctx, "作成日", _oneline(t.created_date))
        p = _meta_line(ctx, "投稿", "")
        _add_url(p, t.jump_url)
        if plan.mode == "raw":
            _raw_block(ctx, t, t.raw_source_ids)
        else:
            _thread_summary_body(ctx, t)
        if plan.mode == "raw":
            # 原文に出典が無い画像も落とさない（保険）。summary モードの置き残しは第 3 章へ回す
            for imgs in t.images_by_source.values():
                _place_images(ctx, imgs)


def _chapter_other_images(ctx: _Ctx) -> None:
    ctx.doc.add_paragraph("第3章　その他の画像", style="Heading 1")
    # other_images に加え、summary モードで記述の直後に置かれなかった images_by_source の画像
    candidates = list(ctx.plan.other_images)
    for t in ctx.plan.threads:
        for imgs in t.images_by_source.values():
            candidates.extend(imgs)
    pending: list[DocImage] = []
    seen: set[str] = set()
    for i in candidates:
        if i.asset_id not in ctx.placed and i.asset_id not in seen:
            seen.add(i.asset_id)
            pending.append(i)
    if not pending:
        ctx.doc.add_paragraph("どの記述からも引用されなかった画像はありません。")
    _place_images(ctx, pending)


# ---------------------------------------------------------------------------
# 公開関数
# ---------------------------------------------------------------------------


def build_docx(plan: DocPlan, out_path: Path, *, template_path: Path | None = None) -> None:
    """DocPlan から .docx を作って ``out_path`` に保存する。

    画像を変換できず元の形式でも埋め込めないときは ``ImageEmbedError``（ファイルは作らない）。
    """
    document = _open_template(template_path)
    define_styles(document)
    _apply_page_setup(document)
    ctx = _Ctx(document, plan)

    _cover(ctx)
    _toc(ctx)
    _chapter_overview(ctx)
    _chapter_threads(ctx)
    _chapter_other_images(ctx)
    _appendix_files(ctx)
    _appendix_sources(ctx)
    if plan.mode != "raw":  # raw モードでは第 2 章が原文アーカイブを兼ねる
        _appendix_raw(ctx)

    _set_header_footer(document, plan)
    _request_field_update(document)
    _set_custom_properties(document, plan)
    _set_core_properties(document, plan)

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".part")
    try:
        document.save(str(tmp))
        os.replace(tmp, out)
    finally:
        if tmp.exists():
            tmp.unlink()
