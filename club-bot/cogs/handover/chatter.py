"""雑談の 1 段目（ルール）、正規化、定型語候補と文字数分布の集計（仕様 4 章「雑談の除外」）。

純粋な関数だけで、DB にも discord にも触れない。2 段目（LLM）の結果の保存や、
候補を ``handover_chatter_terms`` に入れる処理は呼び出し側が行う。

``excluded_reason`` の値：``emoji_only`` / ``term`` / ``llm_chatter``（この関数が返すのは前 2 つ）。
"""

from __future__ import annotations

import re
import statistics
import unicodedata
from collections import Counter
from collections.abc import Iterable

from cogs.handover.models import MessageSnap

REASON_EMOJI_ONLY = "emoji_only"
REASON_TERM = "term"
REASON_LLM_CHATTER = "llm_chatter"

# 候補にする最小の出現回数（P14）
MIN_CANDIDATE_HITS = 2

# 文字数分布の区切り（上端を含む）。最後は上限なし
LENGTH_BUCKET_EDGES = (5, 10, 20, 40, 80)

# Discord のカスタム絵文字（<:name:123> / <a:name:123>）
_CUSTOM_EMOJI = re.compile(r"<a?:\w+:\d+>")
# キーキャップ絵文字（1️⃣ など）
_KEYCAP = re.compile(r"[0-9#*]️?⃣")


def _is_variation_selector(ch: str) -> bool:
    cp = ord(ch)
    return 0xFE00 <= cp <= 0xFE0F or 0xE0100 <= cp <= 0xE01EF


def normalize(text: str | None) -> str:
    """空白・句読点・絵文字・記号（「！」「〜」など）を除いた比較用の本文。

    NFKC で全角・半角を揃え、大文字小文字を畳む。カスタム絵文字も除く。
    文字・数字・結合文字（濁点など）・長音符は残す。
    """
    if not text:
        return ""
    s = _CUSTOM_EMOJI.sub("", str(text))
    s = _KEYCAP.sub("", s)
    s = unicodedata.normalize("NFKC", s).casefold()
    out: list[str] = []
    for ch in s:
        if _is_variation_selector(ch):
            continue
        cat = unicodedata.category(ch)
        if cat[0] in ("Z", "P", "S", "C"):
            continue
        out.append(ch)
    return "".join(out)


# 絵文字でない記号（標準ライブラリに Extended_Pictographic が無いための近似）。
# 2600-27BF のうち、チェック・音符・星のように文章中の記号として使うもの
_NOT_EMOJI_SYMBOLS = frozenset(
    {0x2605, 0x2606, 0x2669, 0x266A, 0x266B, 0x266C, 0x266D, 0x266E, 0x266F}
    | set(range(0x2713, 0x2719))
)
# 2600-27BF の外にある BMP の絵文字（異体字セレクタ無しでも絵文字扱い）
_BMP_EMOJI = frozenset({0x2B50, 0x2B55, 0x2B1B, 0x2B1C, 0x3030, 0x303D, 0x3297, 0x3299})


def _is_emoji_char(ch: str, following: str) -> bool:
    """絵文字の 1 文字か。○ △ ✓ ★ ■ ♪ ℃ 〒 などの記号は絵文字に数えない。"""
    cp = ord(ch)
    if 0x1F000 <= cp <= 0x1FAFF:  # 絵文字・国旗・肌の色の修飾子（Unicode の版によらず絵文字扱い）
        return True
    if unicodedata.category(ch) != "So":
        return False
    if following == "️":  # 絵文字表示の指定がある
        return True
    if 0x2600 <= cp <= 0x27BF:
        return cp not in _NOT_EMOJI_SYMBOLS
    return cp in _BMP_EMOJI


def is_emoji_only(content: str | None, sticker_count: int, has_attachments: bool) -> bool:
    """絵文字・カスタム絵文字・スタンプだけのメッセージか。

    本文が絵文字だけなら、添付があっても True（本文の除外理由が付く。画像は別に扱う）。
    本文が空のとき：スタンプがあれば True。スタンプも無く添付だけ（または何も無い）なら
    False（本文の無い添付だけの投稿を、この規則では除外しない）。
    """
    del has_attachments  # 本文だけで決める。引数は契約上の形を保つために受ける
    text = str(content or "")
    # カスタム絵文字とキーキャップは絵文字として数え、残りの文字を調べる
    had_emoji = bool(_CUSTOM_EMOJI.search(text) or _KEYCAP.search(text))
    rest = _KEYCAP.sub("", _CUSTOM_EMOJI.sub("", text))
    remaining: list[str] = []
    for i, ch in enumerate(rest):
        if ch.isspace() or _is_variation_selector(ch):
            continue
        if _is_emoji_char(ch, rest[i + 1 : i + 2]):
            had_emoji = True
            continue
        cat = unicodedata.category(ch)
        if cat in ("Cf", "Me", "Mn") or cat[0] == "Z":
            continue  # ZWJ・結合文字など。単独では絵文字にも本文にも数えない
        remaining.append(ch)
    if remaining:
        return False
    if had_emoji:
        return True
    # 本文に文字が無く、絵文字も無い
    return sticker_count > 0


def _covered_by_terms(text: str, terms: set[str]) -> bool:
    """text が terms の語をつなげただけで作れるか（語の分け方は問わない）。"""
    n = len(text)
    reach = [False] * (n + 1)
    reach[0] = True
    for i in range(n):
        if not reach[i]:
            continue
        for term in terms:
            if text.startswith(term, i):
                reach[i + len(term)] = True
    return reach[n]


def stage1_reason(msg: MessageSnap, active_terms: set[str], max_len: int | None) -> str | None:
    """1 段目の除外理由。``'emoji_only'`` / ``'term'`` / None。スターターは常に None。

    - 基準（max_len）が未設定：正規化後の全文が採用済みの定型語 1 つに完全一致するときだけ ``term``
    - 設定後（P13）：正規化後の長さが基準以下で、定型語だけの組み合わせで作れるとき ``term``
    """
    if msg.is_starter:
        return None
    if is_emoji_only(msg.content, msg.sticker_count, False):
        return REASON_EMOJI_ONLY
    text = normalize(msg.content)
    if not text:
        return None
    terms = {t for t in (normalize(x) for x in active_terms) if t}
    if not terms:
        return None
    if max_len is None:
        return REASON_TERM if text in terms else None
    if len(text) <= max_len and _covered_by_terms(text, terms):
        return REASON_TERM
    return None


def candidate_counts(chatter_texts: Iterable[str]) -> dict[str, int]:
    """雑談と判定されたメッセージの本文から、正規化後に 2 回以上現れる語とその回数。"""
    counter: Counter[str] = Counter()
    for raw in chatter_texts:
        norm = normalize(raw)
        if norm:
            counter[norm] += 1
    return {term: n for term, n in counter.items() if n >= MIN_CANDIDATE_HITS}


def _bucket_labels() -> list[str]:
    labels = []
    low = 1
    for edge in LENGTH_BUCKET_EDGES:
        labels.append(f"{low}-{edge}")
        low = edge + 1
    labels.append(f"{low}+")
    return labels


def length_distribution(lengths: Iterable[int]) -> dict:
    """文字数の分布。``count`` / ``min`` / ``max`` / ``median`` / ``buckets``（区間 → 件数）。

    0 以下の長さは数えない。空のとき ``count`` は 0、``min`` / ``max`` / ``median`` は None。
    """
    values = sorted(int(x) for x in lengths if int(x) > 0)
    labels = _bucket_labels()
    buckets = dict.fromkeys(labels, 0)
    for v in values:
        for label, edge in zip(labels, LENGTH_BUCKET_EDGES):
            if v <= edge:
                buckets[label] += 1
                break
        else:
            buckets[labels[-1]] += 1
    if not values:
        return {"count": 0, "min": None, "max": None, "median": None, "buckets": buckets}
    return {
        "count": len(values),
        "min": values[0],
        "max": values[-1],
        "median": statistics.median(values),
        "buckets": buckets,
    }
