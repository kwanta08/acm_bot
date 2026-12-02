"""handover のテナント分離（A8）。

2 つのギルドを同じ DB・同じストレージに入れて build する。両ギルドは同じ班名を使い、
同じ内容の画像を持つ（混ざりやすい条件をわざと作る）。

- 同じ内容の画像を両ギルドに置いても保存先が分かれる
- guild A の資料に guild B の本文・画像・出典が無い
- guild A の repo から guild B の行が読めず、書き換えられない
- guild A から guild B の資料 ID で trace_source しても None
- 当月費用の合計（monthly_cost_usd）だけが両ギルドを含む
"""

from __future__ import annotations

import asyncio
import os
import sys
from dataclasses import dataclass, field

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from unittest import mock

sys.modules.setdefault("dotenv", mock.MagicMock())  # config が読む

from handover_fakes import (
    JUMP_IN_TEXT_RE,
    JUMP_RE,
    FakeAttachment,
    FakeAuthor,
    FakeForum,
    FakeGuild,
    FakeLLM,
    FakeTag,
    HandoverEnv,
    IdGen,
    asset_key,
    at,
    jump,
    make_image,
    scan_docx,
)

GA = 100000000000000001
GB = 200000000000000002
TEAM = "テスト設計班"   # 両ギルドで同じ班名
KINDS = ("png", "webp", "heic", "jpeg", "gif", "exif")
AT_ISO = "2026-11-15T03:00:00+00:00"


def run(coro):
    return asyncio.run(coro)


@dataclass
class Tenant:
    guild: FakeGuild
    forum: FakeForum
    tag: FakeTag
    label: str
    thread_ids: list[int] = field(default_factory=list)
    msg_ids: list[int] = field(default_factory=list)
    contents: list[str] = field(default_factory=list)
    image_keys: set = field(default_factory=set)
    pairs: set = field(default_factory=set)


def _tenant(guild_id: int, base: int, label: str) -> Tenant:
    ids = IdGen(base)
    guild = FakeGuild(guild_id)
    tag = FakeTag(ids(), "設計")
    forum = FakeForum(ids(), guild=guild, available_tags=[tag])
    tn = Tenant(guild, forum, tag, label)
    author = FakeAuthor(ids(), f"テスト{label}太郎")
    seed = 0
    for i in range(3):
        tid = ids()
        rid = ids()
        atts = []
        # 投稿 0 の返信には画像を 2 枚置く（1 つのメッセージに複数枚）
        for _ in range(3 if i == 0 else 2):
            kind = KINDS[seed % len(KINDS)]
            seed += 1  # 両ギルドで同じ seed → 同じバイト列
            data, ext, ctype = make_image(kind, seed)
            atts.append(FakeAttachment(ids(), f"{label}_{seed}.{ext}", data, ctype))
        starter = f"{label}の投稿{i}の本文。積層の手順を書く。"
        reply = f"{label}の投稿{i}への返信。治具の注意点。"
        thread = forum.create_thread(tid, title=f"{label}の投稿{i}", owner=author, tags=[tag],
                                     created_at=at(i), starter_content=starter,
                                     attachments=[atts[0]])
        thread.add_message(rid, author=author, content=reply, created_at=at(i, 5),
                           attachments=atts[1:])
        tn.thread_ids.append(tid)
        tn.msg_ids += [tid, rid]
        tn.contents += [starter, reply]
        tn.image_keys |= {(str(tid), "attachment", atts[0].filename)}
        tn.image_keys |= {(str(rid), "attachment", a.filename) for a in atts[1:]}
        tn.pairs |= {(str(tid), str(tid)), (str(tid), str(rid))}
    return tn


def _expected_cost(llm: FakeLLM, settings) -> float:
    return (llm.total_input_tokens * settings.price_input_per_mtok
            + llm.total_output_tokens * settings.price_output_per_mtok) / 1_000_000


def test_two_guilds_share_db_and_storage_without_mixing(tmp_path):
    # 2 つのサブモジュールを並べるので `from cogs.handover import` の形（handover_fakes の注）
    from cogs.handover import pipeline, repo

    trace_source = pipeline.trace_source
    monthly_cost_usd = repo.monthly_cost_usd

    async def scenario():
        env = await HandoverEnv(tmp_path).open()
        try:
            a = _tenant(GA, 1_100_000_000_000_000_000, "ギルドA")
            b = _tenant(GB, 1_200_000_000_000_000_000, "ギルドB")
            await env.register(GA, a.forum, {a.tag.id: TEAM}, drive_id="fake-drive-a")
            await env.register(GB, b.forum, {b.tag.id: TEAM}, drive_id="fake-drive-b")
            repo_a, repo_b = env.repo(GA), env.repo(GB)

            # --- guild A の build（この時点の当月費用は A だけ）
            llm_a = FakeLLM()
            res_a = await env.build(a.guild, [a.forum], team_name=TEAM, llm=llm_a)
            assert res_a.status == "delivered", (res_a.status, res_a.message)
            doc_a = scan_docx(env.drive.uploads[-1].data)
            assert env.drive.uploads[-1].drive_id == "fake-drive-a"
            cost_a = _expected_cost(llm_a, env.settings)
            assert cost_a > 0
            assert abs(await monthly_cost_usd(env.db, 2026, 11) - cost_a) < 1e-6

            # --- guild B の build（同じ班名・同じ DB・同じストレージ）
            llm_b = FakeLLM()
            res_b = await env.build(b.guild, [b.forum], team_name=TEAM, llm=llm_b)
            assert res_b.status == "delivered", (res_b.status, res_b.message)
            doc_b = scan_docx(env.drive.uploads[-1].data)
            assert env.drive.uploads[-1].drive_id == "fake-drive-b"
            cost_b = _expected_cost(llm_b, env.settings)

            # 当月費用の合計だけが両ギルドを含む
            assert abs(await monthly_cost_usd(env.db, 2026, 11) - (cost_a + cost_b)) < 1e-6
            assert await monthly_cost_usd(env.db, 2026, 10) == 0

            # --- 同じ内容の画像でも保存先が分かれる
            rows_a = await repo_a.list_assets([str(m) for m in a.msg_ids])
            rows_b = await repo_b.list_assets([str(m) for m in b.msg_ids])
            assert len(rows_a) == len(rows_b) == 7
            shas_a = {r.sha256: r for r in rows_a}
            shas_b = {r.sha256: r for r in rows_b}
            assert set(shas_a) == set(shas_b), "同じ内容の画像のはず"
            for sha, ra in shas_a.items():
                rb = shas_b[sha]
                assert ra.storage_path.replace("\\", "/").startswith(f"{GA}/")
                assert rb.storage_path.replace("\\", "/").startswith(f"{GB}/")
                assert env.store.abspath(ra.storage_path) != env.store.abspath(rb.storage_path)
                assert env.store.exists(ra.storage_path) and env.store.exists(rb.storage_path)

            # --- A の資料に B の本文・画像・出典が無い（B についても逆を確かめる）
            for doc, me, other, rows, grepo, res, llm in (
                (doc_a, a, b, rows_a, repo_a, res_a, llm_a),
                (doc_b, b, a, rows_b, repo_b, res_b, llm_b),
            ):
                text = doc.all_text
                assert any(c in text for c in me.contents)
                for c in other.contents:
                    assert c not in text
                assert other.label not in text
                by_id = {r.asset_id: r for r in rows}
                assert len(doc.asset_ids) == 7
                assert all(x in by_id for x in doc.asset_ids)
                assert {asset_key(by_id[x]) for x in doc.asset_ids} == me.image_keys
                sids = ["S-" + n[len("src_S_"):] for n in doc.bookmark_index
                        if n.startswith("src_S_")]
                assert sids
                my_msgs = {str(m) for m in me.msg_ids}
                for sid in sids:
                    assert await grepo.get_doc_source(res.doc_id, sid) in my_msgs
                # LLM に「[S-xxx] … 本文」で渡したメッセージそのものが S-xxx の出典
                # （実装どうしの自己整合でなく、LLM の入力と突き合わせる）
                id_by_content = dict(zip(me.contents, me.msg_ids))
                # 出典 ID は資料の通し番号（P6）: 同じ ID が別の本文で渡らず、全 6 件が渡る
                assert llm.id_collisions == [], llm.id_collisions[:3]
                assert len(llm.sent_bodies) == len(me.msg_ids) == 6
                for sid, body in llm.sent_bodies.items():
                    assert body in id_by_content, f"相手のギルドの本文が LLM に渡った: {body}"
                    mid = id_by_content[body]
                    assert await grepo.get_doc_source(res.doc_id, sid) == str(mid), sid
                    row_text, row_urls = doc.bookmark_context["src_" + sid.replace("-", "_")]
                    tid = me.thread_ids[me.msg_ids.index(mid) // 2]
                    url = jump(me.guild.id, tid, mid)
                    assert url in row_urls or url in row_text, sid
                urls = [u for u, _ in doc.external_links if u.startswith("https://discord.com/")]
                urls += JUMP_IN_TEXT_RE.findall(text)
                assert urls
                for u in urls:
                    m = JUMP_RE.match(u)
                    assert m and int(m.group(1)) == me.guild.id, u
                    assert (m.group(2), m.group(3)) in me.pairs, u

            # --- A の repo から B の行が読めない
            b_tid, b_mid = str(b.thread_ids[0]), str(b.msg_ids[1])
            assert await repo_a.get_thread(b_tid) is None
            assert await repo_a.get_message(b_mid) is None
            assert await repo_a.list_messages(b_tid) == []
            assert await repo_a.list_assets([str(m) for m in b.msg_ids]) == []
            assert await repo_a.list_revisions(b_mid) == []
            assert await repo_a.get_doc(res_b.doc_id) is None
            assert await repo_a.get_doc_source(res_b.doc_id, "S-001") is None
            assert {t.thread_id for t in await repo_a.list_threads()} == \
                {str(t) for t in a.thread_ids}
            assert {f["channel_id"] for f in await repo_a.list_forums(enabled_only=False)} == \
                {str(a.forum.id)}
            assert set(await repo_a.get_tag_map()) == {str(a.tag.id)}
            assert {d["doc_id"] for d in await repo_a.list_docs()} == {res_a.doc_id}
            assert await repo_a.list_image_assets_in_scope(
                [str(t) for t in b.thread_ids], None, None) == []

            # --- A の repo から B の行を書き換えられない
            # B の行は build を通った後の状態（llm_class は 'info' など）なので、値を決め打ちせず、
            # A の書き込みの前に控えて後と比べる
            await repo_b.upsert_candidate("テスト定型語", 3)
            b_msg_before = await repo_b.get_message(b_mid)
            b_thread_before = await repo_b.get_thread(b_tid)
            b_doc_before = await repo_b.get_doc(res_b.doc_id)
            b_src_before = await repo_b.get_doc_source(res_b.doc_id, "S-001")
            b_terms_before = await repo_b.list_terms()
            b_tag_map_before = await repo_b.get_tag_map(str(b.forum.id))
            # A の書き込みが B の行に届けば値が変わる（届いても同じ値のままにならない）こと
            assert b_msg_before.deleted_at is None
            assert b_msg_before.excluded_reason != "term"
            assert b_msg_before.llm_class != "chatter"
            assert b_thread_before.deleted_at is None
            assert b_doc_before["status"] != "failed"
            assert b_src_before is not None and b_src_before != str(a.msg_ids[0])
            assert [t["status"] for t in b_terms_before
                    if t["term"] == "テスト定型語"] == ["candidate"]
            assert b_tag_map_before == {str(b.tag.id): TEAM}
            attempts = [
                repo_a.mark_message_deleted(b_mid, AT_ISO),
                repo_a.mark_thread_deleted(b_tid, AT_ISO),
                repo_a.set_excluded_reason(b_mid, "term"),
                repo_a.set_llm_class([b_mid], "chatter"),
                repo_a.update_doc(res_b.doc_id, status="failed"),
                repo_a.replace_doc_sources(res_b.doc_id, [("S-001", str(a.msg_ids[0]))]),
                repo_a.decide_term("テスト定型語", "active", "900000000000000009"),
                repo_a.set_tag_map(str(b.forum.id), {str(b.tag.id): "別の班"}),
            ]
            for coro in attempts:
                try:
                    await coro
                except (LookupError, ValueError, PermissionError):
                    pass  # 他ギルドの行を拒むのも可。黙って書き換えるのだけが不可

            # 前後で同じ（MessageSnap / ThreadSnap は全列の比較）
            assert await repo_b.get_message(b_mid) == b_msg_before
            assert await repo_b.get_thread(b_tid) == b_thread_before
            assert await repo_b.get_doc(res_b.doc_id) == b_doc_before
            assert await repo_b.get_doc_source(res_b.doc_id, "S-001") == b_src_before
            assert await repo_b.list_terms() == b_terms_before
            assert await repo_b.get_tag_map(str(b.forum.id)) == b_tag_map_before

            # --- trace_source はギルドをまたがない
            assert await trace_source(env.db, GB, res_b.doc_id, "S-001") is not None
            assert await trace_source(env.db, GA, res_b.doc_id, "S-001") is None
            assert await trace_source(env.db, GB, res_a.doc_id, "S-001") is None
        finally:
            await env.close()

    run(scenario())
