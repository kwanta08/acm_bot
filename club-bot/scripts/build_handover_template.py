"""引き継ぎ資料のテンプレート .docx（スタイル定義だけ）を作る。

    cd club-bot && python scripts/build_handover_template.py [出力先]

出力先の既定は ``cogs/handover/templates/handover_template.docx``。本文は游明朝 10.5pt、
見出しは游ゴシック、A4 縦、余白 25mm。契約のスタイル（HandoverStatement / HandoverCaption /
HandoverRaw）を含む。見た目を変えたいときは、この .docx を Word で開いてスタイルを直して保存し、
``HANDOVER_TEMPLATE_PATH`` で指す（契約のスタイルが無くても builder が足す）。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import docx

from cogs.handover import docx_builder


def build(out: Path) -> None:
    document = docx.Document()
    body = document.element.body
    for child in list(body):
        if not child.tag.endswith("}sectPr"):
            body.remove(child)
    docx_builder.define_styles(document, overwrite=True)
    docx_builder._apply_page_setup(document)
    out.parent.mkdir(parents=True, exist_ok=True)
    document.save(str(out))


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else docx_builder.DEFAULT_TEMPLATE
    build(target)
    print(f"wrote {target}")
