"""A4（単体）: フォーラムタグ → 班の対応付け。

- ``teams_for_thread``（純粋関数）: 対応の無いタグは無視、重複は除く、順序は tag_ids の順
- repo のタグ対応表: フォーラムごとに置き換え、班名の一覧、どの班にも当たらない投稿の一覧。
  ギルドをまたがない

班名はサークルごとに違うので、コードに書かずタグ対応表が持つ（P8）。ここの班名は作り物。
"""

from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from unittest import mock

sys.modules.setdefault("dotenv", mock.MagicMock())

G1 = 100000000000000001
G2 = 200000000000000002
FORUM_1 = "1500000000000000001"
FORUM_2 = "1500000000000000002"
TAG_A, TAG_B, TAG_C, TAG_X = (
    "1500000000000000011", "1500000000000000012", "1500000000000000013", "1500000000000000019")


def run(coro):
    return asyncio.run(coro)


def test_teams_for_thread_maps_ignores_unknown_and_dedupes_in_order():
    from cogs.handover.repo import teams_for_thread

    tag_map = {TAG_A: "テスト翼班", TAG_B: "テスト桁班", TAG_C: "テスト翼班"}
    assert teams_for_thread([TAG_B, TAG_X, TAG_A, TAG_C], tag_map) == ["テスト桁班", "テスト翼班"]
    assert teams_for_thread([TAG_A, TAG_B], tag_map) == ["テスト翼班", "テスト桁班"]
    assert teams_for_thread([TAG_X], tag_map) == []
    assert teams_for_thread([], tag_map) == []
    assert teams_for_thread((t for t in [TAG_C]), tag_map) == ["テスト翼班"]
    assert teams_for_thread([TAG_A], {}) == []


def _thread(thread_id: str, tags: tuple[str, ...], channel_id: str = FORUM_1):
    from cogs.handover.models import ThreadSnap

    return ThreadSnap(thread_id=thread_id, channel_id=channel_id, title=f"投稿{thread_id[-2:]}",
                      owner_id="1500000000000000099", tag_ids=tags,
                      created_at="2026-05-01T03:00:00+00:00", archived=False,
                      last_synced_at=None, deleted_at=None)


def test_tag_map_is_per_forum_replaced_and_scoped_by_guild(tmp_path):
    # utils と並べるので `from cogs.handover import` の形（handover_fakes の注）
    from cogs.handover import repo
    from utils.db import Database

    HandoverRepo = repo.HandoverRepo

    async def scenario():
        db = Database(str(tmp_path / "tagmap.db"))
        await db.connect()
        try:
            r1, r2 = HandoverRepo(db, G1), HandoverRepo(db, G2)
            await r1.upsert_forum(FORUM_1)
            await r1.upsert_forum(FORUM_2)
            await r1.set_tag_map(FORUM_1, {TAG_A: "テスト翼班", TAG_B: "テスト桁班"})
            await r1.set_tag_map(FORUM_2, {TAG_C: "テスト電装班"})
            await r2.upsert_forum(FORUM_1)
            await r2.set_tag_map(FORUM_1, {TAG_A: "別ギルドの班"})

            assert await r1.get_tag_map(FORUM_1) == {TAG_A: "テスト翼班", TAG_B: "テスト桁班"}
            assert await r1.get_tag_map() == {TAG_A: "テスト翼班", TAG_B: "テスト桁班",
                                              TAG_C: "テスト電装班"}
            assert sorted(await r1.team_names()) == sorted(["テスト翼班", "テスト桁班",
                                                            "テスト電装班"])
            assert await r2.get_tag_map() == {TAG_A: "別ギルドの班"}
            assert await r2.team_names() == ["別ギルドの班"]

            # 置き換え: 前の対応は残らない。他のフォーラムと他のギルドには触れない
            await r1.set_tag_map(FORUM_1, {TAG_B: "テスト翼班"})
            assert await r1.get_tag_map(FORUM_1) == {TAG_B: "テスト翼班"}
            assert await r1.get_tag_map(FORUM_2) == {TAG_C: "テスト電装班"}
            assert sorted(await r1.team_names()) == sorted(["テスト翼班", "テスト電装班"])
            assert await r2.get_tag_map(FORUM_1) == {TAG_A: "別ギルドの班"}

            forums = await r1.list_forums()
            assert {f["channel_id"] for f in forums} == {FORUM_1, FORUM_2}
            await r1.upsert_forum(FORUM_2, enabled=False)
            assert {f["channel_id"] for f in await r1.list_forums()} == {FORUM_1}
            assert {f["channel_id"] for f in await r1.list_forums(enabled_only=False)} == \
                {FORUM_1, FORUM_2}
            assert {f["channel_id"] for f in await r2.list_forums()} == {FORUM_1}
        finally:
            await db.close()

    run(scenario())


def test_untagged_threads_are_those_matching_no_team(tmp_path):
    # utils と並べるので `from cogs.handover import` の形（handover_fakes の注）
    from cogs.handover import repo
    from utils.db import Database

    HandoverRepo = repo.HandoverRepo

    async def scenario():
        db = Database(str(tmp_path / "untagged.db"))
        await db.connect()
        try:
            r1, r2 = HandoverRepo(db, G1), HandoverRepo(db, G2)
            await r1.upsert_forum(FORUM_1)
            await r1.set_tag_map(FORUM_1, {TAG_A: "テスト翼班"})
            await r1.upsert_thread(_thread("1500000000000000101", (TAG_A,)))
            await r1.upsert_thread(_thread("1500000000000000102", (TAG_X, TAG_A)))
            await r1.upsert_thread(_thread("1500000000000000103", (TAG_X,)))     # 対応なし
            await r1.upsert_thread(_thread("1500000000000000104", ()))          # タグなし
            await r1.upsert_thread(_thread("1500000000000000105", ()))          # 削除済み
            await r1.mark_thread_deleted("1500000000000000105", "2026-06-01T00:00:00+00:00")
            await r2.upsert_thread(_thread("1500000000000000201", ()))          # 別ギルド

            untagged = await r1.list_untagged_threads()
            assert sorted(t.thread_id for t in untagged) == [
                "1500000000000000103", "1500000000000000104"]

            # 対応を足すと未分類から外れる
            await r1.set_tag_map(FORUM_1, {TAG_A: "テスト翼班", TAG_X: "テスト桁班"})
            untagged = await r1.list_untagged_threads()
            assert [t.thread_id for t in untagged] == ["1500000000000000104"]

            got = await r1.get_thread("1500000000000000102")
            assert tuple(got.tag_ids) == (TAG_X, TAG_A)
        finally:
            await db.close()

    run(scenario())
