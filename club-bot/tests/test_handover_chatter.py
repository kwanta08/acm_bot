"""handover の chatter（cogs/handover/chatter.py）の単体テスト（W3）。

- 絵文字・カスタム絵文字・スタンプだけの判定（添付があっても本文は除外理由が付く）
- 正規化（空白・句読点・絵文字・「！」「〜」など）
- スターターは除外しない
- 基準が未設定なら完全一致だけ、設定後は P13（定型語だけの組み合わせ）
- 候補は 2 回以上、却下した語は出ない（repo と合わせて）
- 文字数の分布
"""

from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from unittest import mock

sys.modules.setdefault("dotenv", mock.MagicMock())

import pytest

from cogs.handover.chatter import (
    candidate_counts,
    is_emoji_only,
    length_distribution,
    normalize,
    stage1_reason,
)
from cogs.handover.models import MessageSnap
from cogs.handover.repo import HandoverRepo
from utils.db import Database

G1 = 100000000000000001


def _msg(content: str, *, starter: bool = False, stickers: int = 0) -> MessageSnap:
    return MessageSnap(
        message_id="1600000000000000100", thread_id="1600000000000000010",
        author_id="1600000000000000099", author_name="テスト太郎", content=content,
        created_at="2026-05-10T03:00:00+00:00", edited_at=None, deleted_at=None,
        is_starter=starter, excluded_reason=None, llm_class=None, sticker_count=stickers,
    )


# ---------------------------------------------------------------------
# is_emoji_only
# ---------------------------------------------------------------------
@pytest.mark.parametrize("content", [
    "😀", "👍👍", "😀 🎉", "❤️", "👍🏻", "<:ok:123456789012345678>",
    "<a:dance:123456789012345678> <:ok:123456789012345678>", "1️⃣", "🎉 <:ok:1234>",
])
def test_emoji_only_texts(content):
    assert is_emoji_only(content, 0, False) is True


@pytest.mark.parametrize("content", [
    "了解 👍", "<:ok:1234> お願いします", "!!!", "ok", "1", "...",
])
def test_texts_with_words_or_punctuation_are_not_emoji_only(content):
    assert is_emoji_only(content, 0, False) is False


@pytest.mark.parametrize("content", [
    "✅", "❌", "⭐", "✨", "❤", "☺️", "✔️", "🇯🇵", "👨‍👩‍👧", "🎉✅",
])
def test_more_real_emoji_are_emoji_only(content):
    assert is_emoji_only(content, 0, False) is True


@pytest.mark.parametrize("content", [
    "○", "◯", "△", "✓", "✔", "★★★", "◎", "■", "♪", "℃", "°", "〒", "㈱", "^^",
    "×", "→", "↑↑", "※", "○ ×", "○ 👍",
])
def test_non_emoji_symbols_are_not_emoji_only(content):
    assert is_emoji_only(content, 0, False) is False


@pytest.mark.parametrize("content", ["✓", "○", "△"])
def test_a_symbol_reply_is_kept_by_stage1(content):
    assert stage1_reason(_msg(content), set(), None) is None
    assert stage1_reason(_msg(content), set(), 10) is None


def test_sticker_only_message_is_emoji_only():
    assert is_emoji_only("", 1, False) is True
    assert is_emoji_only("  ", 2, False) is True


def test_emoji_only_text_is_excluded_even_with_attachments():
    assert is_emoji_only("👍", 0, True) is True
    assert stage1_reason(_msg("👍"), set(), None) == "emoji_only"


def test_attachment_only_or_empty_message_is_not_emoji_only():
    assert is_emoji_only("", 0, True) is False
    assert is_emoji_only("", 0, False) is False


def test_sticker_with_real_text_is_not_emoji_only():
    assert is_emoji_only("見てください", 1, False) is False


# ---------------------------------------------------------------------
# normalize
# ---------------------------------------------------------------------
@pytest.mark.parametrize("raw,expected", [
    ("おつかれさまです！", "おつかれさまです"),
    ("お つ か れ", "おつかれ"),
    ("おつかれ〜〜", "おつかれ"),
    ("おつかれ～", "おつかれ"),
    ("おつかれ😀", "おつかれ"),
    ("おつかれ<:ok:123456789>", "おつかれ"),
    ("おつかれ、です。", "おつかれです"),
    ("了解!!", "了解"),
    ("ＯＫ！", "ok"),
    ("ｱﾘｶﾞﾄｳ", "アリガトウ"),
    ("  \n\t", ""),
    ("！！〜〜", ""),
    ("", ""),
    (None, ""),
])
def test_normalize(raw, expected):
    assert normalize(raw) == expected


def test_normalize_keeps_the_long_vowel_mark_and_digits():
    assert normalize("テスト1ー！") == "テスト1ー"


def test_normalize_makes_variants_equal():
    variants = ["おつかれさまです！", "おつかれさまです〜", "おつかれさまです 😀", "おつかれさまです"]
    assert len({normalize(v) for v in variants}) == 1


# ---------------------------------------------------------------------
# stage1_reason
# ---------------------------------------------------------------------
def test_starter_is_never_excluded():
    terms = {"了解"}
    assert stage1_reason(_msg("👍", starter=True), terms, 10) is None
    assert stage1_reason(_msg("了解", starter=True), terms, 10) is None
    assert stage1_reason(_msg("了解", starter=True), terms, None) is None
    assert stage1_reason(_msg("", starter=True, stickers=1), terms, None) is None


def test_sticker_only_message_gets_emoji_only_reason():
    assert stage1_reason(_msg("", stickers=1), set(), None) == "emoji_only"


def test_without_a_length_threshold_only_a_whole_message_match_counts():
    terms = {"了解"}
    assert stage1_reason(_msg("了解！"), terms, None) == "term"
    assert stage1_reason(_msg("了 解〜"), terms, None) == "term"
    assert stage1_reason(_msg("了解です"), terms, None) is None
    assert stage1_reason(_msg("了解了解"), terms, None) is None  # 組み合わせは基準の設定後
    assert stage1_reason(_msg("積層の件、了解"), terms, None) is None


def test_with_a_threshold_a_combination_of_terms_is_excluded():
    terms = {"了解", "です"}
    assert stage1_reason(_msg("了解です！"), terms, 10) == "term"
    assert stage1_reason(_msg("了解"), terms, 10) == "term"
    assert stage1_reason(_msg("了解了解です"), terms, 10) == "term"


def test_with_a_threshold_a_short_message_with_other_content_is_kept():
    terms = {"了解", "です"}
    assert stage1_reason(_msg("桁です"), terms, 10) is None
    assert stage1_reason(_msg("接着剤、了解"), terms, 10) is None


def test_a_term_combination_longer_than_the_threshold_is_kept():
    terms = {"了解", "です"}
    assert stage1_reason(_msg("了解です了解です"), terms, 3) is None
    assert stage1_reason(_msg("了解です"), terms, 4) == "term"
    assert stage1_reason(_msg("了解です"), terms, 3) is None


def test_combination_search_does_not_depend_on_segmentation_order():
    terms = {"ab", "abc", "cd"}
    assert stage1_reason(_msg("abcd"), terms, 10) == "term"  # ab + cd（abc では作れない）


def test_empty_term_list_excludes_nothing_but_emoji_only():
    assert stage1_reason(_msg("了解"), set(), None) is None
    assert stage1_reason(_msg("了解"), set(), 10) is None
    assert stage1_reason(_msg("😀"), set(), None) == "emoji_only"


def test_terms_given_with_symbols_are_normalized_before_matching():
    assert stage1_reason(_msg("了解"), {"了解！"}, None) == "term"


def test_punctuation_only_message_is_not_a_term_match():
    assert stage1_reason(_msg("！！！"), {"了解"}, 10) is None


def test_ordinary_information_is_kept():
    assert stage1_reason(_msg("積層の前に主桁の長さを確認する"), {"了解"}, 30) is None


# ---------------------------------------------------------------------
# candidate_counts と repo
# ---------------------------------------------------------------------
def test_candidate_counts_needs_two_or_more_after_normalization():
    counts = candidate_counts([
        "おつかれさまです！", "おつかれさまです〜", "お つ か れ さ ま で す", "了解", "😀",
        "ありがとう", "ありがとう！",
    ])
    assert counts == {"おつかれさまです": 3, "ありがとう": 2}


def test_candidate_counts_empty_and_single():
    assert candidate_counts([]) == {}
    assert candidate_counts(["了解", "！", ""]) == {}


def _with_db(tmp_path, body):
    async def scenario():
        db = Database(str(tmp_path / "chatter.db"))
        await db.connect()
        try:
            await body(db)
        finally:
            await db.close()

    asyncio.run(scenario())


def test_candidates_with_repo_skip_rejected_terms_and_feed_stage1(tmp_path):
    async def body(db):
        repo = HandoverRepo(db, G1)
        texts = ["おつかれさまです！"] * 2 + ["了解〜", "了解", "ありがとう", "ありがとう！", "単発"]
        counts = candidate_counts(texts)
        assert set(counts) == {"おつかれさまです", "了解", "ありがとう"}
        await repo.decide_term("ありがとう", "rejected", "1600000000000000099")
        for term, n in counts.items():
            await repo.upsert_candidate(term, n)

        candidates = {t["term"]: t["hit_count"] for t in await repo.list_terms("candidate")}
        assert candidates == {"おつかれさまです": 2, "了解": 2}
        assert "ありがとう" not in candidates
        rejected = await repo.list_terms("rejected")
        assert [t["term"] for t in rejected] == ["ありがとう"]

        # 再集計しても却下は戻らない
        for term, n in candidate_counts(texts + ["ありがとう"]).items():
            await repo.upsert_candidate(term, n)
        assert "ありがとう" not in {t["term"] for t in await repo.list_terms("candidate")}

        # 採用した語だけが 1 段目に使われる
        await repo.decide_term("了解", "active", "1600000000000000099")
        active = {t["term"] for t in await repo.list_terms("active")}
        assert active == {"了解"}
        assert stage1_reason(_msg("了解！"), active, None) == "term"
        assert stage1_reason(_msg("おつかれさまです"), active, None) is None
        assert stage1_reason(_msg("ありがとう"), active, None) is None

    _with_db(tmp_path, body)


# ---------------------------------------------------------------------
# length_distribution
# ---------------------------------------------------------------------
def test_length_distribution_summary_and_buckets():
    dist = length_distribution([1, 2, 5, 6, 10, 11, 20, 21, 40, 41, 80, 81, 500])
    assert dist["count"] == 13
    assert dist["min"] == 1
    assert dist["max"] == 500
    assert dist["median"] == 20
    assert dist["buckets"] == {
        "1-5": 3, "6-10": 2, "11-20": 2, "21-40": 2, "41-80": 2, "81+": 2,
    }
    assert sum(dist["buckets"].values()) == dist["count"]


def test_length_distribution_even_count_median_and_ignores_non_positive():
    dist = length_distribution([0, -3, 2, 4])
    assert dist["count"] == 2
    assert dist["median"] == 3


def test_length_distribution_empty():
    dist = length_distribution([])
    assert dist["count"] == 0
    assert dist["min"] is None and dist["max"] is None and dist["median"] is None
    assert set(dist["buckets"].values()) == {0}


def test_length_distribution_accepts_a_generator():
    assert length_distribution(n for n in (3, 3, 3))["buckets"]["1-5"] == 3
