"""handover の受入テスト（E2E）。A5・A6・A7、C1・C2・C3・C4・C5・C7。

疑似フォーラム（tests/handover_fakes.py の疑似 discord オブジェクト）→ 同期 → build →
生成された .docx をテストが自分で開き直して走査する。LLM と Drive はフェイク、
DB は SQLite の一時ファイル、ストレージは一時フォルダ。ネットワークには出ない。

**期待値はテストが自分で持つ。** 画像の枚数と asset の集合は下の疑似フォーラムの定義から、
記述の出典数は FakeLLM が返した応答から数える。verifier や docx_builder の関数では数えない。

疑似フォーラム（``_build_forum``）:

- 班のタグが付いた投稿 20 件（うち 5 件はアーカイブ済み）。各投稿はスターター + 返信 2 件
- 画像 50 枚: 投稿 0〜9 に 3 枚、10〜19 に 2 枚。種類は PNG / JPEG / WebP / HEIC /
  アニメ GIF / EXIF で回転した JPEG を順に回す。うち埋め込み（リンクプレビュー）画像 3 枚
  （2 枚は ``image``、1 枚は ``thumbnail`` だけ）、スポイラー指定 2 枚、
  絵文字だけのメッセージ（1 段目で除外）の画像 1 枚、
  雑談（FakeLLM が 2 段目で雑談と判定）のメッセージの画像 1 枚
- 1 つのメッセージに画像が複数ある場面: 3 枚（投稿 8・9 の返信 1）、2 枚（投稿 10〜13 の
  スターター）、埋め込みと添付の組（投稿 2 の返信 1）
- 画像以外の添付 2 つ（付録 A に載る）
- 班のタグが付いていない投稿 1 件（画像 1 枚。資料に載らない）
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
from collections import Counter
from dataclasses import dataclass, field

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from unittest import mock

sys.modules.setdefault("dotenv", mock.MagicMock())  # config が読む

from handover_fakes import (
    JUMP_IN_TEXT_RE,
    JUMP_RE,
    EmbedMedia,
    FakeAttachment,
    FakeAuthor,
    FakeEmbed,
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
    marks_in,
    scan_docx,
)

G = 100000000000000001
TEAM = "テスト設計班"
KIND_ORDER = ("png", "jpeg", "webp", "heic", "gif", "exif")
EMOJI_TEXT = "👍"
CHATTER_TEXT = "おつかれさまでした〜また明日"
UNTAGGED_TEXT = "タグの付いていない投稿の本文です（資料に載らない）"
STAGES = ["収集", "要約", "生成", "検証", "配信"]


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# 疑似フォーラムの定義
# ---------------------------------------------------------------------------


@dataclass
class MsgDef:
    message_id: int
    thread_id: int
    content: str
    author_name: str


@dataclass
class ImageDef:
    message_id: int
    thread_id: int
    source: str                   # 'attachment' | 'embed'
    filename: str | None          # 埋め込みは None
    kind: str
    spoiler: bool
    attachment: FakeAttachment | None

    @property
    def key(self) -> tuple[str, str, str | None]:
        return (str(self.message_id), self.source, self.filename)


@dataclass
class Scenario:
    guild: FakeGuild
    forum: FakeForum
    team_tag: FakeTag
    msgs: dict[int, MsgDef] = field(default_factory=dict)
    images: list[ImageDef] = field(default_factory=list)
    thread_ids: list[int] = field(default_factory=list)     # 班のタグが付いた投稿
    untagged_thread_id: int = 0
    emoji_msg_id: int = 0
    chatter_msg_id: int = 0
    files: list[str] = field(default_factory=list)
    embed_payloads: dict[str, bytes] = field(default_factory=dict)

    @property
    def in_scope_msgs(self) -> list[MsgDef]:
        scope = set(self.thread_ids)
        return [m for m in self.msgs.values() if m.thread_id in scope]

    @property
    def known_pairs(self) -> set[tuple[str, str]]:
        return {(str(m.thread_id), str(m.message_id)) for m in self.in_scope_msgs}

    @property
    def expected_image_keys(self) -> set[tuple[str, str, str | None]]:
        scope = set(self.thread_ids)
        return {i.key for i in self.images if i.thread_id in scope}

    def image(self, thread_index: int, k: int) -> ImageDef:
        tid = self.thread_ids[thread_index]
        return [i for i in self.images if i.thread_id == tid][k]


def _slot(i: int, k: int) -> int:
    """投稿 i の k 枚目の画像を置くメッセージ（0 = スターター、1・2 = 返信）。"""
    if i in (8, 9):
        return 1            # 返信 1 に 3 枚
    if 10 <= i <= 13:
        return 0            # スターターに 2 枚
    if i == 2 and k == 2:
        return 1            # 返信 1 に埋め込み画像（k=1）と添付の画像
    return k % 3


def _build_forum() -> Scenario:
    ids = IdGen(1_300_000_000_000_000_000)
    guild = FakeGuild(G)
    team_tag = FakeTag(ids(), "設計")
    other_tag = FakeTag(ids(), "その他")
    forum = FakeForum(ids(), guild=guild, available_tags=[team_tag, other_tag])
    sc = Scenario(guild=guild, forum=forum, team_tag=team_tag)
    authors = [FakeAuthor(ids(), n) for n in ("テスト太郎", "テスト花子", "テスト次郎")]
    seed = 0

    for i in range(20):
        tid = ids()
        owner = authors[i % 3]
        contents = [
            f"投稿{i:02d}の説明。治具を温めてから積層する。",
            f"投稿{i:02d}への返信1。離型剤を塗り忘れないこと。",
            f"投稿{i:02d}への返信2。次回は硬化時間を記録する。",
        ]
        if i in (2, 3, 4):
            contents[1] = f"投稿{i:02d}への返信1。参考 https://example.com/page{i} を見た"
        if i == 0:
            contents[2] = EMOJI_TEXT
        if i == 1:
            contents[2] = CHATTER_TEXT
        reply_authors = [owner, authors[(i + 1) % 3], authors[(i + 2) % 3]]
        msg_ids = [tid, ids(), ids()]

        per_msg_atts: list[list[FakeAttachment]] = [[], [], []]
        per_msg_embeds: list[list[FakeEmbed]] = [[], [], []]
        n_images = 3 if i < 10 else 2
        for k in range(n_images):
            kind = KIND_ORDER[seed % len(KIND_ORDER)]
            seed += 1
            data, ext, ctype = make_image(kind, seed)
            slot = _slot(i, k)
            if i in (2, 3, 4) and k == 1:
                proxy = f"https://media.discordapp.net/external/fake{i}/img{i}.{ext}"
                media = EmbedMedia(url=f"https://example.com/img{i}.{ext}", proxy_url=proxy)
                if i == 3:  # 画像が thumbnail にだけある埋め込み
                    emb = FakeEmbed(url=f"https://example.com/page{i}", thumbnail=media)
                else:
                    emb = FakeEmbed(url=f"https://example.com/page{i}", image=media)
                per_msg_embeds[slot].append(emb)
                sc.embed_payloads[proxy] = data
                sc.images.append(ImageDef(msg_ids[slot], tid, "embed", None, kind, False, None))
                continue
            spoiler = i in (5, 6) and k == 0
            att = FakeAttachment(ids(), f"photo_{i:02d}_{k}.{ext}", data, ctype, spoiler=spoiler)
            per_msg_atts[slot].append(att)
            sc.images.append(ImageDef(msg_ids[slot], tid, "attachment", att.filename, kind,
                                      spoiler, att))
        if i == 7:
            per_msg_atts[0].append(FakeAttachment(ids(), "治具図面.pdf", b"%PDF-1.4 fake",
                                                  "application/pdf"))
            sc.files.append("治具図面.pdf")
        if i == 12:
            per_msg_atts[1].append(FakeAttachment(
                ids(), "積層記録.xlsx", b"PK fake xlsx",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"))
            sc.files.append("積層記録.xlsx")

        thread = forum.create_thread(
            tid, title=f"テスト投稿{i:02d}", owner=owner, tags=[team_tag], created_at=at(i),
            starter_content=contents[0], archived=i >= 15,
            attachments=per_msg_atts[0], embeds=per_msg_embeds[0],
        )
        for slot in (1, 2):
            thread.add_message(msg_ids[slot], author=reply_authors[slot], content=contents[slot],
                               created_at=at(i, 10 * slot), attachments=per_msg_atts[slot],
                               embeds=per_msg_embeds[slot])
        for slot in range(3):
            sc.msgs[msg_ids[slot]] = MsgDef(msg_ids[slot], tid, contents[slot],
                                            reply_authors[slot].display_name)
        sc.thread_ids.append(tid)
        if i == 0:
            sc.emoji_msg_id = msg_ids[2]
        if i == 1:
            sc.chatter_msg_id = msg_ids[2]

    # 班のタグが付いていない投稿（画像 1 枚）
    utid = ids()
    data, ext, ctype = make_image("png", 999)
    att = FakeAttachment(ids(), f"untagged.{ext}", data, ctype)
    forum.create_thread(utid, title="タグなしの投稿", owner=authors[0], tags=[other_tag],
                        created_at=at(25), starter_content=UNTAGGED_TEXT, attachments=[att])
    sc.msgs[utid] = MsgDef(utid, utid, UNTAGGED_TEXT, authors[0].display_name)
    sc.images.append(ImageDef(utid, utid, "attachment", att.filename, "png", False, att))
    sc.untagged_thread_id = utid
    return sc


def test_fixture_matches_the_scenario():
    """疑似フォーラムの定義そのものの確認（期待値の元が意図どおりか）。"""
    sc = _build_forum()
    in_scope = [i for i in sc.images if i.thread_id in set(sc.thread_ids)]
    assert len(sc.thread_ids) == 20
    assert len(in_scope) == 50 == len(sc.expected_image_keys)
    kinds = Counter(i.kind for i in in_scope)
    assert kinds["webp"] > 0 and kinds["heic"] > 0 and kinds["gif"] > 0 and kinds["exif"] > 0
    assert sum(1 for i in in_scope if i.source == "embed") == 3
    embeds = [e for t in sc.forum.all_threads for m in t.messages for e in m.embeds]
    assert sum(1 for e in embeds if e.image.proxy_url and not e.thumbnail.proxy_url) == 2
    assert sum(1 for e in embeds if e.thumbnail.proxy_url and not e.image.proxy_url) == 1
    assert sum(1 for i in in_scope if i.spoiler) == 2
    # 1 つのメッセージに画像が 2 枚以上ある（3 枚、添付と埋め込みの組を含む）
    per_msg = Counter(i.message_id for i in in_scope)
    assert max(per_msg.values()) == 3
    assert sum(1 for n in per_msg.values() if n >= 2) >= 5
    assert any({i.source for i in in_scope if i.message_id == mid} == {"attachment", "embed"}
               for mid in per_msg)
    for t in sc.forum.all_threads:  # 定義と疑似オブジェクトの添付が食い違っていない
        for m in t.messages:
            n_img = sum(1 for a in m.attachments if (a.content_type or "").startswith("image/"))
            n_img += sum(1 for e in m.embeds if e.image.proxy_url or e.thumbnail.proxy_url)
            assert n_img == sum(1 for i in sc.images if i.message_id == m.id)
    assert any(i.message_id == sc.emoji_msg_id for i in in_scope)
    assert any(i.message_id == sc.chatter_msg_id for i in in_scope)
    assert sum(1 for t in sc.forum.all_threads if t.archived) == 5


# ---------------------------------------------------------------------------
# 共通の手順
# ---------------------------------------------------------------------------


async def _open(tmp_path) -> tuple[HandoverEnv, Scenario]:
    sc = _build_forum()
    env = await HandoverEnv(tmp_path).open()
    for url, data in sc.embed_payloads.items():
        env.fetcher.register(url, data)
    await env.register(G, sc.forum, {sc.team_tag.id: TEAM})
    return env, sc


async def _build(env: HandoverEnv, sc: Scenario, llm, mode: str = "summary"):
    return await env.build(sc.guild, [sc.forum], team_name=TEAM, llm=llm, mode=mode)


async def _asset_rows_by_id(env: HandoverEnv, sc: Scenario) -> dict:
    rows = await env.repo(G).list_assets([str(m.message_id) for m in sc.in_scope_msgs])
    return {r.asset_id: r for r in rows}


def _source_id_of_anchor(anchor: str) -> str:
    assert re.fullmatch(r"src_S_\d{3,}", anchor), anchor
    return "S-" + anchor[len("src_S_"):]


def _delivered_scan(env: HandoverEnv, res):
    assert res.status == "delivered", (res.status, res.message)
    assert env.drive.uploads, "Drive に上がっていない"
    return scan_docx(env.drive.uploads[-1].data)


async def _assert_all_images(env: HandoverEnv, sc: Scenario, scan) -> None:
    """A5・C1: 50 枚すべてがちょうど 1 回ずつ入り、asset の集合が定義と一致する。"""
    by_id = await _asset_rows_by_id(env, sc)
    assert len(scan.asset_ids) == 50
    assert len(set(scan.asset_ids)) == 50, "同じ画像が 2 回入っている"
    assert sorted(scan.asset_ids_with_blip) == sorted(scan.asset_ids), "画像の実体が無い描画"
    unknown = [a for a in scan.asset_ids if a not in by_id]
    assert unknown == [], f"対象の投稿のものではない asset: {unknown}"
    assert {asset_key(by_id[a]) for a in scan.asset_ids} == sc.expected_image_keys


def _assert_jump_urls(sc: Scenario, scan) -> None:
    """A7・C3: すべてのジャンプ URL が形式に合い、そのギルドの (thread, message) に対応する。"""
    discord_links = [u for u, _ in scan.external_links if u.startswith("https://discord.com/")]
    in_text = JUMP_IN_TEXT_RE.findall(scan.all_text)
    assert discord_links, "ジャンプ URL のリンクが 1 本も無い"
    seen_threads = set()
    for url in discord_links + in_text:
        m = JUMP_RE.match(url)
        assert m, f"形式の違うジャンプ URL: {url}"
        assert int(m.group(1)) == G, url
        assert (m.group(2), m.group(3)) in sc.known_pairs, f"DB に無いメッセージ: {url}"
        seen_threads.add(int(m.group(2)))
    assert seen_threads == set(sc.thread_ids), "ジャンプ URL の無い投稿がある"


def _expected_llm_message_count(sc: Scenario) -> int:
    """summary の build の最初の回で、投稿ごとの要約に渡るはずのメッセージ数。

    対象の投稿のメッセージ 60 件から、1 段目で除外される絵文字だけのメッセージ 1 件を
    引いた 59 件（2 段目の雑談はこの呼び出しで判定されるので、渡る側に数える）。
    """
    return sum(1 for m in sc.in_scope_msgs if m.message_id != sc.emoji_msg_id)


def _assert_llm_ids_are_document_wide(llm: FakeLLM, sc: Scenario) -> None:
    """LLM に渡した出典 ID が資料の中で通し番号になっている（P6）。

    投稿ごとに S-001 から振り直す実装では、同じ ID が別の投稿の本文で渡る。
    そのとき段落の目印と anchor は同じ（誤った）ID を指して一致してしまうので、
    ID と本文の対応が 1 対 1 で、渡ったメッセージの数が定義どおりであることを先に確かめる。
    """
    assert llm.id_collisions == [], f"同じ出典 ID が別の本文で渡った: {llm.id_collisions[:3]}"
    assert len(llm.sent_bodies) == _expected_llm_message_count(sc),         f"LLM に渡った出典 ID の数: {len(llm.sent_bodies)}"
    assert len(set(llm.sent_bodies.values())) == len(llm.sent_bodies)


def _assert_statements_linked(llm: FakeLLM, sc: Scenario, scan) -> None:
    """A6・C2: 記述の段落 1 つずつについて、張られた出典リンクの並びが、FakeLLM がその記述に
    付けた sources と一致する（総数だけでなく、どの段落にどの出典が張られているか）。

    FakeLLM の正しい記述の text には目印「《種類:S-002・S-004》」が入っている。
    LLM に渡す出典 ID は資料の出典 ID そのもの（P6・4.7）なので、目印の ID と
    段落のリンクの anchor が指す ID は一致するはず。
    """
    _assert_llm_ids_are_document_wide(llm, sc)
    expected = llm.expected_statements()
    assert expected
    paras = scan.by_style("HandoverStatement")
    assert paras, "記述の段落が無い"
    got = []
    for p in paras:
        assert p.anchors, f"出典リンクの無い記述: {p.text}"
        marks = marks_in(p.text)
        assert len(marks) == 1, f"FakeLLM の記述がちょうど 1 つ入っていない段落: {p.text}"
        _, sources = marks[0]
        linked = [_source_id_of_anchor(a) for a, _ in p.anchors]
        assert linked == list(sources), f"段落のリンク {linked} と記述の出典 {sources}: {p.text}"
        for a, text in p.anchors:
            assert text.strip() == f"[{_source_id_of_anchor(a)}]"
        got.append(marks[0])
    assert Counter(got) == Counter(expected), "載っていない記述か、2 回載った記述がある"
    assert len(scan.statement_anchors) == llm.expected_statement_sources() > 0


def _assert_sources_point_to_llm_input(llm: FakeLLM, sc: Scenario, scan) -> None:
    """C3: LLM に「[S-xxx] … 本文」で渡したメッセージと、出典一覧の S-xxx の行の
    ジャンプ URL が同じメッセージを指す（実装の DB を通さずに確かめる）。"""
    _assert_llm_ids_are_document_wide(llm, sc)
    by_content = {m.content: m for m in sc.in_scope_msgs}
    rows = scan.bookmark_context
    for sid, body in llm.sent_bodies.items():
        assert body in by_content, f"{sid} の本文が疑似フォーラムに無い: {body}"
        msg = by_content[body]
        anchor = "src_" + sid.replace("-", "_")
        assert anchor in rows, f"出典一覧に {sid} の行（ブックマーク）が無い"
        text, urls = rows[anchor]
        url = jump(G, msg.thread_id, msg.message_id)
        assert url in urls or url in text, f"{sid} の行のジャンプ URL が {body} を指していない"
        assert sid in text


# ---------------------------------------------------------------------------
# テスト
# ---------------------------------------------------------------------------


def test_summary_build_embeds_every_image_and_links_every_statement(tmp_path):
    """A5・A6・A7、C1・C2・C3。"""

    async def scenario():
        env, sc = await _open(tmp_path)
        try:
            llm = FakeLLM()
            res = await _build(env, sc, llm)
            scan = _delivered_scan(env, res)

            assert res.doc_id and re.fullmatch(r"HD-[0-9a-f]{8}", res.doc_id)
            assert res.drive_link == "https://drive.example.invalid/file/fake-file-1"
            assert len(env.drive.uploads) == 1
            up = env.drive.uploads[0]
            assert up.team_name == TEAM
            assert up.drive_id == "fake-shared-drive"
            assert up.filename == f"引き継ぎ_{TEAM}_20261115_{res.doc_id}.docx"
            assert res.report is not None and res.report.ok
            assert res.missing_images == [] and res.failed_threads == []
            assert list(dict.fromkeys(env.progress)) == STAGES

            # A5・C1
            await _assert_all_images(env, sc, scan)

            # A6・C2: 記述の段落ごとに、FakeLLM が返した出典がその順で張られている
            assert len(llm.calls_of("thread")) == 20
            assert len(llm.calls_of("team")) >= 1
            _assert_statements_linked(llm, sc, scan)
            bookmarks = scan.bookmark_index
            appendix = scan.appendix_index
            assert appendix is not None, "付録の見出しが無い"
            assert scan.all_anchors
            for anchor, _ in scan.all_anchors:
                assert anchor in bookmarks, f"ブックマークの無い内部リンク: {anchor}"
                if anchor.startswith("src_"):
                    assert bookmarks[anchor] > appendix, f"出典一覧の外のブックマーク: {anchor}"

            # キャプション: 画像 1 枚につき 1 段落、内部リンク 1 本
            captions = scan.by_style("HandoverCaption")
            assert len(captions) == 50
            for cap in captions:
                assert len(cap.anchors) == 1
                assert cap.anchors[0][0] in bookmarks
            assert any("スポイラー指定" in c.text for c in captions)
            assert any("アニメーション" in c.text for c in captions)

            # 除外したメッセージ・対象外の投稿の本文は載らない。画像以外の添付は付録 A に載る
            assert CHATTER_TEXT not in scan.all_text
            assert UNTAGGED_TEXT not in scan.all_text
            for name in sc.files:
                assert name in scan.all_text

            # A7・C3
            _assert_jump_urls(sc, scan)
            _assert_sources_point_to_llm_input(llm, sc, scan)
        finally:
            await env.close()

    run(scenario())


def test_missing_image_in_db_blocks_delivery(tmp_path):
    """C5: 取得できず DB 上 missing になった画像があると配信しない。"""

    async def scenario():
        env, sc = await _open(tmp_path)
        try:
            img = sc.image(11, 0)
            img.attachment.always_fail = True
            llm = FakeLLM()
            res = await _build(env, sc, llm)

            assert res.status == "verify_failed", (res.status, res.message)
            assert env.drive.uploads == [] and env.drive.attempts == 0
            assert res.drive_link is None
            assert res.file_path is None
            assert list(env.root.rglob("*.docx")) == [], ".docx を作っている"
            got = [{"filename": m["filename"], "jump_url": m["jump_url"]}
                   for m in res.missing_images]
            assert got == [{"filename": img.filename,
                            "jump_url": jump(G, img.thread_id, img.message_id)}]
            missing = await env.repo(G).list_missing_assets()
            assert [r.filename for r in missing] == [img.filename]
            assert missing[0].status == "missing"
        finally:
            await env.close()

    run(scenario())


def test_deleting_a_stored_image_blocks_delivery(tmp_path):
    """C5: 保存済みの画像を 1 枚消すと verify_failed、Drive に上がらず欠落の一覧が返る。"""

    async def scenario():
        env, sc = await _open(tmp_path)
        try:
            await env.collector.sync_forum(sc.guild, sc.forum)
            img = sc.image(13, 1)
            rows = await env.repo(G).list_assets([str(img.message_id)])
            row = next(r for r in rows if r.filename == img.filename)
            assert row.status == "ok" and row.storage_path
            path = env.store.abspath(row.storage_path)
            assert path.exists()
            path.unlink()
            img.attachment.always_fail = True  # 添付の URL も失効していて取り直せない

            res = await _build(env, sc, FakeLLM())

            assert res.status == "verify_failed", (res.status, res.message)
            assert env.drive.uploads == [] and env.drive.attempts == 0
            assert res.drive_link is None
            got = [{"filename": m["filename"], "jump_url": m["jump_url"]}
                   for m in res.missing_images]
            assert {"filename": img.filename,
                    "jump_url": jump(G, img.thread_id, img.message_id)} in got
            assert len(got) == 1
        finally:
            await env.close()

    run(scenario())


def test_llm_chatter_is_left_out_of_summary_but_shown_in_raw(tmp_path):
    """2 段目で雑談と判定されたメッセージは summary に載らず、raw では載る。raw は LLM を呼ばない。"""

    async def scenario():
        env, sc = await _open(tmp_path)
        try:
            res1 = await _build(env, sc, FakeLLM())
            scan1 = _delivered_scan(env, res1)
            assert CHATTER_TEXT not in scan1.all_text
            await _assert_all_images(env, sc, scan1)  # 雑談のメッセージの画像は載る
            repo = env.repo(G)
            assert (await repo.get_message(str(sc.chatter_msg_id))).excluded_reason \
                == "llm_chatter"
            assert (await repo.get_message(str(sc.emoji_msg_id))).excluded_reason \
                == "emoji_only"

            raw_llm = FakeLLM()
            res2 = await _build(env, sc, raw_llm, mode="raw")
            scan2 = _delivered_scan(env, res2)
            assert raw_llm.calls == [], "raw モードで LLM を呼んだ"
            raw_paras = scan2.by_style("HandoverRaw")
            assert any(CHATTER_TEXT in p.text for p in raw_paras)
            assert not any(EMOJI_TEXT in p.text for p in raw_paras), "1 段目の除外が raw で効かない"
            for m in sc.in_scope_msgs:
                if m.message_id == sc.emoji_msg_id:
                    continue
                assert any(m.content in p.text for p in raw_paras), m.content
            await _assert_all_images(env, sc, scan2)
            _assert_jump_urls(sc, scan2)
        finally:
            await env.close()

    run(scenario())


def test_deleted_message_stays_in_archive_marked_deleted(tmp_path):
    """C4: 元メッセージを削除して再同期・再生成しても、原文アーカイブに本文が残り「削除済み」。"""

    async def scenario():
        env, sc = await _open(tmp_path)
        try:
            res1 = await _build(env, sc, FakeLLM())
            _delivered_scan(env, res1)

            tid = sc.thread_ids[10]
            victim = [m for m in sc.in_scope_msgs if m.thread_id == tid][2]
            assert victim.message_id != tid
            thread = next(t for t in sc.forum.all_threads if t.id == tid)
            thread.delete_message(victim.message_id)

            res2 = await _build(env, sc, FakeLLM())
            scan = _delivered_scan(env, res2)

            snap = await env.repo(G).get_message(str(victim.message_id))
            assert snap.deleted_at is not None
            assert snap.content == victim.content

            sid = None
            repo = env.repo(G)
            for name in scan.bookmark_index:
                if not name.startswith("src_S_"):
                    continue
                cand = _source_id_of_anchor(name)
                if await repo.get_doc_source(res2.doc_id, cand) == str(victim.message_id):
                    sid = cand
            assert sid is not None, "削除したメッセージが出典一覧に無い"

            appendix = scan.appendix_index
            assert any(p.index > appendix and victim.content in p.text
                       for p in scan.by_style("HandoverRaw")), "原文アーカイブに本文が無い"
            rows = [t for t in scan.row_texts if sid in t] or \
                [p.text for p in scan.paragraphs if sid in p.text and p.index > appendix]
            assert any("削除済み" in t for t in rows), "出典一覧に「削除済み」と出ない"
        finally:
            await env.close()

    run(scenario())


def test_trace_source_returns_jump_url_and_original_text(tmp_path):
    """C7: 出典 ID から元メッセージのジャンプ URL と原文が返る。"""
    from cogs.handover.pipeline import trace_source

    async def scenario():
        env, sc = await _open(tmp_path)
        try:
            llm = FakeLLM()
            res = await _build(env, sc, llm)
            scan = _delivered_scan(env, res)
            source_ids = [_source_id_of_anchor(b) for b in scan.bookmark_index
                          if b.startswith("src_S_")]
            assert len(source_ids) > 0

            # LLM に「[S-xxx] … 本文」で渡したメッセージが、trace_source(S-xxx) で返る
            _assert_llm_ids_are_document_wide(llm, sc)
            by_content = {m.content: m for m in sc.in_scope_msgs}
            for sid, body in llm.sent_bodies.items():
                assert sid in source_ids
                info = await trace_source(env.db, G, res.doc_id, sid)
                assert info is not None, sid
                assert info["content"] == body, sid
                msg = by_content[body]
                assert info["jump_url"] == jump(G, msg.thread_id, msg.message_id), sid
                assert info["author_name"] == msg.author_name

            # 資料のすべての出典（LLM に渡していない除外メッセージを含む）で返る
            for sid in source_ids:
                info = await trace_source(env.db, G, res.doc_id, sid)
                assert info is not None, sid
                m = JUMP_RE.match(info["jump_url"])
                assert m and int(m.group(1)) == G, info["jump_url"]
                assert (m.group(2), m.group(3)) in sc.known_pairs
                msg = sc.msgs[int(m.group(3))]
                assert info["content"] == msg.content
                assert info["author_name"] == msg.author_name
            assert await trace_source(env.db, G, res.doc_id, "S-9999") is None
            assert await trace_source(env.db, G, "HD-00000000", source_ids[0]) is None
        finally:
            await env.close()

    run(scenario())


def test_invalid_source_ids_are_regenerated_once_then_fall_back_to_raw(tmp_path):
    """不正な出典 ID を返す LLM: 1 回だけ再生成し、残った記述は捨てて「要約できなかった投稿」に raw。"""

    async def scenario():
        env, sc = await _open(tmp_path)
        try:
            llm = FakeLLM("bad_sources")
            res = await _build(env, sc, llm)
            scan = _delivered_scan(env, res)

            attempts = llm.attempts_per_group("thread")
            assert len(attempts) == 20
            assert attempts == [2] * 20, "再生成は 1 回だけ"
            firsts = {c.group: c for c in llm.calls_of("thread") if not c.is_retry}
            for c in llm.calls_of("thread"):
                if c.is_retry:  # 同じ入力の末尾に不正だった点を足して呼び直している
                    first = firsts[c.group]
                    assert c.user.startswith(first.user) and len(c.user) > len(first.user)
                    assert c.schema is first.schema

            assert FakeLLM.BAD_TEXT_UNKNOWN not in scan.all_text
            assert FakeLLM.BAD_TEXT_EMPTY not in scan.all_text
            _assert_statements_linked(llm, sc, scan)
            _assert_sources_point_to_llm_input(llm, sc, scan)

            appendix = scan.appendix_index
            assert appendix is not None
            heading = scan.first_index(lambda p: "要約できなかった投稿" in p.text)
            assert heading is not None and heading < appendix
            body_raw = [p for p in scan.by_style("HandoverRaw") if p.index < appendix]
            assert len(llm.bad_target_bodies) == 20
            for body in llm.bad_target_bodies:
                assert any(body in p.text for p in body_raw), f"raw で載っていない: {body}"
            await _assert_all_images(env, sc, scan)
        finally:
            await env.close()

    run(scenario())
