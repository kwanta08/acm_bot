"""handover（引き継ぎ資料の自動生成）の受入テストで共有するフェイク。

テストファイルではない（pytest は ``test_*.py`` だけを集める）。中身は 4 つ:

1. 疑似 discord オブジェクト（guild / forum / thread / message / attachment /
   embed / sticker）。plan.md 4.11 の「collector が読む属性」だけを用意する
2. テスト用画像の生成（PNG・JPEG・WebP・HEIC・アニメ GIF・EXIF で回転した JPEG）
3. ``FakeLLM`` / ``FakeDrive`` / ``FakeUrlFetcher``（外部とのやり取りの差し替え）
4. 生成された .docx をテストが自分で開いて走査する ``scan_docx``
   （verifier や docx_builder の関数を使わずに数えるため）

**このモジュールの先頭では cogs.handover を import しない。** 実装が無い段階でも
疑似オブジェクトと画像の生成を単独で動かして確かめられるようにするため。
cogs.handover の名前は、それを必要とするメソッドの中でだけ import する。

import の書き方: 関数の中で ``cogs.handover`` のサブモジュールを他の import と同じ
ブロックに並べるときは ``from cogs.handover import <モジュール>`` の形にする。
ruff の並び替え（I001）は ``cogs.handover.<モジュール>`` のファイルがあるかどうかで
自前か外部かを分けるので、``from cogs.handover.summarizer import ...`` の形を
他の import と並べると、実装のモジュールが増えるたびに指摘が出たり消えたりする。
``cogs.handover`` パッケージ自体は常にあるので、この形なら分類が変わらない。
ブロックに 1 文しか無い場合はどちらの形でもよい。

ID・名前はすべて作り物（実在の ID・個人名を書かない）。ネットワークには出ない。
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import discord

UTC = timezone.utc

# ---------------------------------------------------------------------------
# discord の例外（response は status / reason だけを読む）
# ---------------------------------------------------------------------------


def http_exception(status: int = 500, message: str = "fake failure") -> discord.HTTPException:
    return discord.HTTPException(SimpleNamespace(status=status, reason="Fake"), message)


def forbidden(message: str = "fake forbidden") -> discord.Forbidden:
    return discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), message)


def not_found(message: str = "fake not found") -> discord.NotFound:
    return discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), message)


# ---------------------------------------------------------------------------
# ID の払い出し（Discord の snowflake に似せた 19 桁の作り物）
# ---------------------------------------------------------------------------


class IdGen:
    def __init__(self, base: int):
        self._next = base

    def __call__(self) -> int:
        self._next += 1
        return self._next


# ---------------------------------------------------------------------------
# 疑似 discord オブジェクト
# ---------------------------------------------------------------------------


@dataclass
class FakeGuild:
    id: int
    name: str = "テストサーバー"


@dataclass
class FakeTag:
    id: int
    name: str


@dataclass
class FakeAuthor:
    id: int
    display_name: str
    bot: bool = False

    @property
    def name(self) -> str:
        return self.display_name


@dataclass
class FakeSticker:
    id: int
    name: str = "テストスタンプ"


@dataclass
class EmbedMedia:
    url: str | None = None
    proxy_url: str | None = None


@dataclass
class FakeEmbed:
    """リンクプレビュー。画像は ``image`` か ``thumbnail`` のどちらか一方に置く。

    受入テストの疑似フォーラムには ``image`` だけの埋め込みと ``thumbnail`` だけの
    埋め込みがあり、どちらも 1 枚と数える。両方を持つ埋め込みは ``image`` の 1 枚だけを
    数え、``thumbnail`` は ``image`` が無いときだけ使う（plan 9 節）。この場面は疑似
    フォーラムに置いていない。
    """

    url: str | None = None
    image: EmbedMedia = field(default_factory=EmbedMedia)
    thumbnail: EmbedMedia = field(default_factory=EmbedMedia)
    type: str = "link"


class FakeAttachment:
    """``read()`` は保持しているバイト列を返す。

    - ``fail_reads``: 先頭から何回 ``read()`` を失敗させるか
    - ``always_fail``: True なら毎回失敗（URL が失効したまま取り直しても直らない）
    """

    def __init__(
        self,
        id: int,
        filename: str,
        data: bytes,
        content_type: str | None,
        *,
        spoiler: bool = False,
        fail_reads: int = 0,
        always_fail: bool = False,
    ):
        self.id = id
        self.filename = filename
        self.content_type = content_type
        self.size = len(data)
        self.url = f"https://cdn.discordapp.com/attachments/0/{id}/{filename}"
        self.proxy_url = f"https://media.discordapp.net/attachments/0/{id}/{filename}"
        self._data = data
        self._spoiler = spoiler
        self.fail_reads = fail_reads
        self.always_fail = always_fail
        self.read_calls = 0

    @property
    def data(self) -> bytes:
        return self._data

    def is_spoiler(self) -> bool:
        return self._spoiler

    async def read(self, *, use_cached: bool = False) -> bytes:
        self.read_calls += 1
        if self.always_fail:
            raise not_found("attachment url expired")
        if self.fail_reads > 0:
            self.fail_reads -= 1
            raise http_exception(503, "temporary failure")
        return self._data


class FakeMessage:
    def __init__(
        self,
        id: int,
        *,
        channel: FakeThread,
        author: FakeAuthor,
        content: str,
        created_at: datetime,
        attachments: list[FakeAttachment] | None = None,
        embeds: list[FakeEmbed] | None = None,
        stickers: list[FakeSticker] | None = None,
    ):
        self.id = id
        self.channel = channel
        self.guild = channel.guild
        self.author = author
        self.content = content
        self.created_at = created_at
        self.edited_at: datetime | None = None
        self.attachments = list(attachments or [])
        self.embeds = list(embeds or [])
        self.stickers = list(stickers or [])
        self.type = discord.MessageType.default

    @property
    def jump_url(self) -> str:
        return f"https://discord.com/channels/{self.guild.id}/{self.channel.id}/{self.id}"

    def edit_content(self, content: str, edited_at: datetime) -> None:
        self.content = content
        self.edited_at = edited_at


class FakeThread:
    """フォーラムの投稿。スターターのメッセージ ID はスレッド ID と同じにする
    （Discord のフォーラムと同じ）。

    - ``history_error``: 例外を入れると ``history()`` がそれを投げる
    - ``history_fail_after``: その件数を返した後に ``history_error`` を投げる
    """

    def __init__(
        self,
        id: int,
        *,
        forum: FakeForum,
        name: str,
        owner_id: int,
        applied_tags: list[FakeTag],
        created_at: datetime,
        archived: bool = False,
    ):
        self.id = id
        self.name = name
        self.owner_id = owner_id
        self.applied_tags = list(applied_tags)
        self.created_at = created_at
        self.archived = archived
        self.parent = forum
        self.parent_id = forum.id
        self.guild = forum.guild
        self.messages: list[FakeMessage] = []
        self.history_error: BaseException | None = None
        self.history_fail_after: int = 0
        self.history_calls = 0

    @property
    def jump_url(self) -> str:
        return f"https://discord.com/channels/{self.guild.id}/{self.id}"

    def add_message(
        self,
        message_id: int,
        *,
        author: FakeAuthor,
        content: str,
        created_at: datetime,
        attachments: list[FakeAttachment] | None = None,
        embeds: list[FakeEmbed] | None = None,
        stickers: list[FakeSticker] | None = None,
    ) -> FakeMessage:
        msg = FakeMessage(
            message_id,
            channel=self,
            author=author,
            content=content,
            created_at=created_at,
            attachments=attachments,
            embeds=embeds,
            stickers=stickers,
        )
        self.messages.append(msg)
        return msg

    def delete_message(self, message_id: int) -> FakeMessage:
        for i, m in enumerate(self.messages):
            if m.id == message_id:
                return self.messages.pop(i)
        raise KeyError(message_id)

    async def history(self, *, limit: int | None = None, oldest_first: bool | None = None,
                      **_kwargs: Any):
        self.history_calls += 1
        if self.history_error is not None and self.history_fail_after <= 0:
            raise self.history_error
        ordered = sorted(self.messages, key=lambda m: (m.created_at, m.id))
        if not oldest_first:  # discord.py と同じく、指定しなければ新しい順
            ordered = list(reversed(ordered))
        if limit is not None:
            ordered = ordered[:limit]
        for n, msg in enumerate(ordered):
            if self.history_error is not None and n >= self.history_fail_after > 0:
                raise self.history_error
            yield msg

    async def fetch_message(self, id: int) -> FakeMessage:
        for m in self.messages:
            if m.id == int(id):
                return m
        raise not_found("unknown message")


class FakeForum:
    """フォーラムチャンネル。アクティブな投稿は ``threads``、アーカイブ済みは
    ``archived_threads()`` から返る（``FakeThread.archived`` で振り分ける）。

    - ``archived_error``: 例外を入れると ``archived_threads()`` がそれを投げる
    """

    type = discord.ChannelType.forum

    def __init__(self, id: int, *, guild: FakeGuild, name: str = "引き継ぎフォーラム",
                 available_tags: list[FakeTag] | None = None):
        self.id = id
        self.guild = guild
        self.name = name
        self.available_tags = list(available_tags or [])
        self.all_threads: list[FakeThread] = []
        self.archived_error: BaseException | None = None

    @property
    def threads(self) -> list[FakeThread]:
        return [t for t in self.all_threads if not t.archived]

    def get_tag(self, tag_id: int) -> FakeTag | None:
        for t in self.available_tags:
            if t.id == tag_id:
                return t
        return None

    def create_thread(
        self,
        thread_id: int,
        *,
        title: str,
        owner: FakeAuthor,
        tags: list[FakeTag],
        created_at: datetime,
        starter_content: str,
        archived: bool = False,
        attachments: list[FakeAttachment] | None = None,
        embeds: list[FakeEmbed] | None = None,
    ) -> FakeThread:
        thread = FakeThread(
            thread_id,
            forum=self,
            name=title,
            owner_id=owner.id,
            applied_tags=tags,
            created_at=created_at,
            archived=archived,
        )
        thread.add_message(
            thread_id,
            author=owner,
            content=starter_content,
            created_at=created_at,
            attachments=attachments,
            embeds=embeds,
        )
        self.all_threads.append(thread)
        return thread

    def remove_thread(self, thread_id: int) -> FakeThread:
        for i, t in enumerate(self.all_threads):
            if t.id == thread_id:
                return self.all_threads.pop(i)
        raise KeyError(thread_id)

    async def archived_threads(self, *, limit: int | None = None, **_kwargs: Any):
        if self.archived_error is not None:
            raise self.archived_error
        archived = [t for t in self.all_threads if t.archived]
        if limit is not None:
            archived = archived[:limit]
        for t in archived:
            yield t


class FakeUrlFetcher:
    """埋め込み画像の取得（collector の ``fetch_url``）。登録した URL だけを返す。"""

    def __init__(self) -> None:
        self.responses: dict[str, bytes] = {}
        self.calls: list[str] = []

    def register(self, url: str, data: bytes) -> None:
        self.responses[url] = data

    async def __call__(self, url: str) -> bytes:
        self.calls.append(url)
        if url not in self.responses:
            raise http_exception(404, "unknown url")
        return self.responses[url]


# ---------------------------------------------------------------------------
# テスト用画像
# ---------------------------------------------------------------------------

#: 種類 → (拡張子, content_type)
IMAGE_KINDS: dict[str, tuple[str, str]] = {
    "png": ("png", "image/png"),
    "jpeg": ("jpg", "image/jpeg"),
    "webp": ("webp", "image/webp"),
    "heic": ("heic", "image/heic"),
    "gif": ("gif", "image/gif"),          # アニメーション（2 フレーム）
    "exif": ("jpg", "image/jpeg"),        # EXIF の Orientation = 6
}

RED = (220, 20, 20)
BLUE = (20, 20, 220)


def _seed_color(seed: int) -> tuple[int, int, int]:
    return ((seed * 53) % 200 + 30, (seed * 97) % 200 + 30, (seed * 31) % 200 + 30)


def _pattern_image(seed: int, size: tuple[int, int]):
    """seed ごとに中身の違う画像（同じ seed なら同じバイト列になる）。"""
    from PIL import Image, ImageDraw

    im = Image.new("RGB", size, _seed_color(seed))
    draw = ImageDraw.Draw(im)
    w, h = size
    x = seed % max(1, w - 4)
    draw.rectangle([x, 0, x + 3, h - 1], fill=(255 - seed % 255, seed % 255, 128))
    return im


def png_bytes(seed: int = 1, size: tuple[int, int] = (48, 32)) -> bytes:
    buf = io.BytesIO()
    _pattern_image(seed, size).save(buf, format="PNG")
    return buf.getvalue()


def jpeg_bytes(seed: int = 1, size: tuple[int, int] = (48, 32)) -> bytes:
    buf = io.BytesIO()
    _pattern_image(seed, size).save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def webp_bytes(seed: int = 1, size: tuple[int, int] = (48, 32)) -> bytes:
    buf = io.BytesIO()
    _pattern_image(seed, size).save(buf, format="WEBP", quality=90)
    return buf.getvalue()


def heic_bytes(seed: int = 1, size: tuple[int, int] = (48, 32)) -> bytes:
    """HEIC。Pillow に opener を登録しない（登録すると実装側の登録漏れを隠すため）。"""
    import pillow_heif

    buf = io.BytesIO()
    pillow_heif.from_pillow(_pattern_image(seed, size)).save(buf, quality=80)
    return buf.getvalue()


def animated_gif_bytes(
    seed: int = 1,
    size: tuple[int, int] = (48, 32),
    colors: tuple[tuple[int, int, int], ...] = (RED, BLUE),
) -> bytes:
    """フレームごとに単色のアニメーション GIF。1 フレーム目は ``colors[0]``。"""
    from PIL import Image, ImageDraw

    frames = []
    for i, c in enumerate(colors):
        im = Image.new("RGB", size, c)
        # seed ごとにバイト列を変える（中身の同じ画像が重複保存されないように）
        ImageDraw.Draw(im).point((seed % size[0], (seed + i) % size[1]), fill=(255, 255, 255))
        frames.append(im.convert("P", palette=Image.Palette.ADAPTIVE))
    buf = io.BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:],
                   duration=100, loop=0)
    return buf.getvalue()


def exif_rotated_jpeg_bytes(
    seed: int = 1, size: tuple[int, int] = (40, 20), orientation: int = 6
) -> bytes:
    """格納は横長（左半分が赤・右半分が青）で、EXIF の Orientation を付けた JPEG。

    Orientation = 6 は「表示するには時計回りに 90 度回す」。補正後は縦長になり、
    上半分が赤・下半分が青になる。
    """
    from PIL import Image, ImageDraw

    w, h = size
    im = Image.new("RGB", size, BLUE)
    draw = ImageDraw.Draw(im)
    draw.rectangle([0, 0, w // 2 - 1, h - 1], fill=RED)
    draw.point((w - 1, seed % h), fill=_seed_color(seed))
    exif = Image.Exif()
    exif[0x0112] = orientation
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=95, exif=exif.tobytes())
    return buf.getvalue()


def make_image(kind: str, seed: int) -> tuple[bytes, str, str]:
    """(データ, 拡張子, content_type)。"""
    ext, ctype = IMAGE_KINDS[kind]
    maker = {
        "png": png_bytes,
        "jpeg": jpeg_bytes,
        "webp": webp_bytes,
        "heic": heic_bytes,
        "gif": animated_gif_bytes,
        "exif": exif_rotated_jpeg_bytes,
    }[kind]
    return maker(seed), ext, ctype


# ---------------------------------------------------------------------------
# FakeLLM
# ---------------------------------------------------------------------------

# format_message_line の行（各メッセージの最初の行）: "[S-012] 2026-05-14 名前: 本文"
_THREAD_LINE_RE = re.compile(r"^\[(S-\d+)\] (\d{4}-\d{2}-\d{2}) ([^:\n]*): ?(.*)$", re.MULTILINE)
_TEAM_ID_RE = re.compile(r"\[(S-\d+)\]")
_URL_RE = re.compile(r"https?://[^\s　]+")

THREAD_SECTIONS_CYCLE = ("howto", "cautions", "open_issues")

#: FakeLLM が返す正しい記述の text に埋める目印。「《howto:S-005》」「《overview:S-002・S-004》」。
#: 資料の段落からこの目印を拾い、その段落に張られた出典リンクの並びと突き合わせる
STATEMENT_MARK_RE = re.compile(r"《([a-z_]+):(S-\d+(?:・S-\d+)*)》")


def statement_text(kind: str, source_ids) -> str:
    """FakeLLM の正しい記述の text。資料で一意に見分けられるよう出典 ID を目印に入れる。"""
    return f"記述《{kind}:{'・'.join(source_ids)}》の本文"


def marks_in(text: str) -> list[tuple[str, tuple[str, ...]]]:
    """段落の文字列にある目印の一覧（(種類, 出典 ID の並び)）。"""
    return [(m.group(1), tuple(m.group(2).split("・"))) for m in STATEMENT_MARK_RE.finditer(text)]


@dataclass
class LLMCall:
    kind: str            # 'thread' | 'team'
    system: str
    user: str
    schema: dict
    max_tokens: int
    group: int           # 再生成なら元の呼び出しと同じ番号
    is_retry: bool
    source_ids: list[str]
    response: dict
    #: 応答のうち、FakeLLM が正しいつもりで返した記述（text, sources）
    valid_statements: list[tuple[str, tuple[str, ...]]]

    @property
    def valid_source_count(self) -> int:
        return sum(len(s) for _, s in self.valid_statements)


class FakeLLM:
    """投稿ごとの要約と班の総括に、入力の出典 ID を使った決まった応答を返す。

    mode:
      - ``"ok"``: 入力にある出典 ID だけを使う
      - ``"bad_sources"``: 投稿ごとの要約で、毎回（再生成でも）
        ``[target, "S-9999"]`` を出典に持つ記述と、出典が空の記述を混ぜる。
        target は投稿のうちスターター以外で最後の「引き継ぎ情報」のメッセージで、
        正しい記述からは引用しない（捨てられた結果「要約できなかった投稿」に載るはず）
      - ``"unavailable"``: 呼ばれたら ``LLMUnavailable`` を投げる

    ``bad_team=True`` なら班の総括にも存在しない出典 ID の記述を混ぜる。

    雑談の判定は本文に ``chatter_markers`` のどれかを含むかで決める
    （スターターにも同じ判定を当てて返す。スターターを除外しないのは実装の責任）。
    """

    BAD_TEXT_UNKNOWN = "不正な記述（存在しない出典）"
    BAD_TEXT_EMPTY = "不正な記述（出典なし）"
    BAD_TEXT_TEAM = "不正な総括（存在しない出典）"

    def __init__(
        self,
        mode: str = "ok",
        *,
        chatter_markers: tuple[str, ...] = ("おつかれ",),
        input_tokens: int = 1200,
        output_tokens: int = 300,
        bad_team: bool = False,
    ):
        self.mode = mode
        self.chatter_markers = chatter_markers
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.bad_team = bad_team
        self.calls: list[LLMCall] = []
        self.bad_target_bodies: list[str] = []
        self.bad_target_ids: list[str] = []
        #: 投稿ごとの要約の入力に現れた「出典 ID → 本文（最初の行）」。資料の出典 ID が
        #: どのメッセージを指すかを、実装の DB を通さずに確かめる元
        self.sent_bodies: dict[str, str] = {}
        #: 同じ出典 ID が別の本文で渡されたもの（出典 ID, 先の本文, 後の本文）。
        #: 出典 ID は資料ごとの通し番号（P6）なので、正しい実装では空
        self.id_collisions: list[tuple[str, str, str]] = []

    # --- 集計（テストの期待値の元） -------------------------------------------

    @property
    def total_input_tokens(self) -> int:
        return self.input_tokens * len(self.calls)

    @property
    def total_output_tokens(self) -> int:
        return self.output_tokens * len(self.calls)

    def calls_of(self, kind: str) -> list[LLMCall]:
        return [c for c in self.calls if c.kind == kind]

    def final_calls(self) -> list[LLMCall]:
        """呼び出しの組（元の呼び出しと再生成）ごとに最後の応答。"""
        last: dict[int, LLMCall] = {}
        for c in self.calls:
            last[c.group] = c
        return [last[g] for g in sorted(last)]

    def expected_statement_sources(self) -> int:
        """資料に載るはずの記述の出典数（正しい記述の sources の総数）。"""
        return sum(c.valid_source_count for c in self.final_calls())

    def expected_statements(self) -> list[tuple[str, tuple[str, ...]]]:
        """資料に載るはずの記述の（目印, 出典 ID の並び）。目印は ``marks_in`` の形。"""
        out = []
        for c in self.final_calls():
            for text, sources in c.valid_statements:
                (mark,) = marks_in(text)
                assert mark[1] == sources
                out.append(mark)
        return out

    def attempts_per_group(self, kind: str) -> list[int]:
        counts: dict[int, int] = {}
        for c in self.calls:
            if c.kind == kind:
                counts[c.group] = counts.get(c.group, 0) + 1
        return [counts[g] for g in sorted(counts)]

    # --- LLMClient ------------------------------------------------------------

    async def complete_json(self, *, system: str, user: str, schema: dict,
                            max_tokens: int = 16000):
        # import の形はモジュールの docstring を参照（ruff の I001 を安定させるため）
        from cogs.handover import llm, summarizer

        if self.mode == "unavailable":
            raise llm.LLMUnavailable("fake outage")
        if schema is summarizer.THREAD_SCHEMA:
            kind = "thread"
        elif schema is summarizer.TEAM_SCHEMA:
            kind = "team"
        else:  # 契約にない形で呼ばれた
            raise AssertionError("FakeLLM: schema is neither THREAD_SCHEMA nor TEAM_SCHEMA")

        retry_of = None
        for prev in self.calls:
            if prev.kind == kind and not prev.is_retry and user != prev.user \
                    and user.startswith(prev.user):
                retry_of = prev
        if retry_of is not None:
            group, ids = retry_of.group, list(retry_of.source_ids)
            source_user = retry_of.user
        else:
            group = len({c.group for c in self.calls})
            source_user = user
            ids = []

        if kind == "thread":
            response, ids, valid = self._thread_response(source_user)
        else:
            response, ids, valid = self._team_response(source_user)

        self.calls.append(LLMCall(
            kind=kind, system=system, user=user, schema=schema, max_tokens=max_tokens,
            group=group, is_retry=retry_of is not None, source_ids=ids,
            response=response, valid_statements=valid,
        ))
        return llm.LLMResult(data=response, input_tokens=self.input_tokens,
                         output_tokens=self.output_tokens)

    # --- 応答の組み立て ---------------------------------------------------------

    def _thread_response(self, user: str) -> tuple[dict, list[str], list]:
        lines = [(m.group(1), m.group(4), m.group(0)) for m in _THREAD_LINE_RE.finditer(user)]
        ids: list[str] = []
        bodies: dict[str, str] = {}
        whole: dict[str, str] = {}
        for sid, body, line in lines:
            if sid not in bodies:
                ids.append(sid)
                bodies[sid] = body
                whole[sid] = line
        chatter = [s for s in ids if any(mk in whole[s] for mk in self.chatter_markers)]
        info = [s for s in ids if s not in chatter]

        target = None
        if self.mode == "bad_sources":
            candidates = info[1:]
            if candidates:
                target = candidates[-1]
                if target not in self.bad_target_ids:
                    self.bad_target_ids.append(target)
                    self.bad_target_bodies.append(bodies[target])
        valid_ids = [s for s in info if s != target]
        for sid in ids:
            prev = self.sent_bodies.setdefault(sid, bodies[sid])
            if prev != bodies[sid]:
                # 同じ出典 ID が別の本文で渡された（投稿ごとに S-001 から振り直す実装など）。
                # 例外にすると実装側で握られて原因が見えにくいので、記録してテストで見る
                self.id_collisions.append((sid, prev, bodies[sid]))

        sections: dict[str, list[dict]] = {k: [] for k in
                                           ("overview", "howto", "cautions", "open_issues")}
        links: list[dict] = []
        if valid_ids:
            sections["overview"].append(
                {"text": statement_text("overview", valid_ids[:2]), "sources": valid_ids[:2]}
            )
        for j, sid in enumerate(valid_ids[2:]):
            key = THREAD_SECTIONS_CYCLE[j % 3]
            sections[key].append({"text": statement_text(key, [sid]), "sources": [sid]})
        for sid in valid_ids:
            m = _URL_RE.search(bodies[sid])
            if m:
                links.append({"text": statement_text("links", [sid]), "url": m.group(0),
                              "sources": [sid]})

        valid = [(st["text"], tuple(st["sources"]))
                 for st in [*(s for sec in sections.values() for s in sec), *links]]

        if target is not None:
            sections["cautions"].append({"text": self.BAD_TEXT_UNKNOWN,
                                         "sources": [target, "S-9999"]})
            sections["howto"].append({"text": self.BAD_TEXT_EMPTY, "sources": []})

        response = {"chatter": chatter, **sections, "links": links}
        return response, ids, valid

    def _team_response(self, user: str) -> tuple[dict, list[str], list]:
        ids: list[str] = []
        for line in user.splitlines():
            if not line.startswith("- "):
                continue
            for sid in _TEAM_ID_RE.findall(line):
                if sid not in ids:
                    ids.append(sid)
        summary = ([{"text": statement_text("team_summary", ids[:3]), "sources": ids[:3]}]
                   if ids else [])
        open_issues = ([{"text": statement_text("team_open", ids[-1:]), "sources": ids[-1:]}]
                       if ids else [])
        valid = [(st["text"], tuple(st["sources"])) for st in summary + open_issues]
        if self.bad_team:
            summary.append({"text": self.BAD_TEXT_TEAM, "sources": ["S-9999"]})
        return {"summary": summary, "open_issues": open_issues}, ids, valid


# ---------------------------------------------------------------------------
# FakeDrive
# ---------------------------------------------------------------------------


@dataclass
class DriveUpload:
    local_path: str
    filename: str
    team_name: str
    drive_id: str
    parent_folder_id: str | None
    data: bytes


class FakeDrive:
    """upload の呼び出しを記録し、そのときのファイルの中身を控える。

    ``fail=True`` なら毎回 ``DriveError`` を投げる。
    """

    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.uploads: list[DriveUpload] = []
        self.attempts = 0

    async def upload(self, *, local_path, filename: str, team_name: str, drive_id: str,
                     parent_folder_id: str | None):
        from cogs.handover.drive import DriveError, DriveFile

        self.attempts += 1
        if self.fail:
            raise DriveError("fake drive failure")
        from pathlib import Path

        data = Path(local_path).read_bytes()
        self.uploads.append(DriveUpload(str(local_path), filename, team_name, drive_id,
                                        parent_folder_id, data))
        n = len(self.uploads)
        return DriveFile(file_id=f"fake-file-{n}",
                         web_link=f"https://drive.example.invalid/file/fake-file-{n}")


# ---------------------------------------------------------------------------
# .docx の走査（テストが自分で数える）
# ---------------------------------------------------------------------------


@dataclass
class ScannedParagraph:
    index: int
    style: str
    text: str
    anchors: list[tuple[str, str]]       # (anchor, リンクの文字列)
    bookmarks: list[str]


@dataclass
class DocxScan:
    paragraphs: list[ScannedParagraph]
    asset_ids: list[str]                 # wp:docPr の descr が "asset:" で始まるもの
    asset_ids_with_blip: list[str]       # そのうち a:blip が画像のパートを指すもの
    external_links: list[tuple[str, str]]   # (URL, リンクの文字列)
    row_texts: list[str]                 # 表の行ごとの文字列
    custom_properties: dict[str, str]
    #: ブックマーク名 → その行（表の行、表でなければ段落）の (文字列, 外部リンクの URL)
    bookmark_context: dict[str, tuple[str, list[str]]] = field(default_factory=dict)

    @property
    def all_text(self) -> str:
        return "\n".join(p.text for p in self.paragraphs)

    def by_style(self, style: str) -> list[ScannedParagraph]:
        return [p for p in self.paragraphs if p.style == style]

    @property
    def statement_anchors(self) -> list[tuple[str, str]]:
        return [a for p in self.by_style("HandoverStatement") for a in p.anchors]

    @property
    def all_anchors(self) -> list[tuple[str, str]]:
        return [a for p in self.paragraphs for a in p.anchors]

    @property
    def bookmark_index(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for p in self.paragraphs:
            for b in p.bookmarks:
                out.setdefault(b, p.index)
        return out

    def first_index(self, predicate) -> int | None:
        for p in self.paragraphs:
            if predicate(p):
                return p.index
        return None

    @property
    def appendix_index(self) -> int | None:
        """付録（付録A/B/C）の最初の見出しの位置。"""
        return self.first_index(lambda p: p.text.strip().startswith("付録"))


def _text_of(el) -> str:
    from docx.oxml.ns import qn

    return "".join(t.text or "" for t in el.iter(qn("w:t")))


def scan_docx(data: bytes) -> DocxScan:
    """保存された .docx（バイト列）を python-docx で開き直して走査する。"""
    import docx
    from docx.oxml.ns import qn

    document = docx.Document(io.BytesIO(data))
    part = document.part
    style_names = {s.style_id: s.name for s in document.styles}
    default_style = None
    for s in document.styles:
        if getattr(s, "type", None) == 1 and s.element.get(qn("w:default")) in ("1", "true"):
            default_style = s.name
    body = document.element.body

    paragraphs: list[ScannedParagraph] = []
    for i, p in enumerate(body.iter(qn("w:p"))):
        style_id = None
        ppr = p.find(qn("w:pPr"))
        if ppr is not None:
            ps = ppr.find(qn("w:pStyle"))
            if ps is not None:
                style_id = ps.get(qn("w:val"))
        style = style_names.get(style_id, style_id) if style_id else (default_style or "Normal")
        anchors = []
        for h in p.iter(qn("w:hyperlink")):
            anchor = h.get(qn("w:anchor"))
            if anchor is not None:
                anchors.append((anchor, _text_of(h)))
        bookmarks = [b.get(qn("w:name")) for b in p.iter(qn("w:bookmarkStart"))]
        paragraphs.append(ScannedParagraph(i, style, _text_of(p), anchors, bookmarks))

    # 段落の外（body 直下など）にあるブックマークも拾う
    for b in body.iter(qn("w:bookmarkStart")):
        name = b.get(qn("w:name"))
        if not any(name in p.bookmarks for p in paragraphs):
            paragraphs.append(ScannedParagraph(len(paragraphs), "(outside)", "", [], [name]))

    external_links = []
    for h in body.iter(qn("w:hyperlink")):
        rid = h.get(qn("r:id"))
        if rid is None:
            continue
        rel = part.rels.get(rid)
        if rel is not None and rel.is_external:
            external_links.append((rel.target_ref, _text_of(h)))

    asset_ids: list[str] = []
    with_blip: list[str] = []
    for docpr in body.iter(qn("wp:docPr")):
        descr = docpr.get("descr") or ""
        if not descr.startswith("asset:"):
            continue
        aid = descr[len("asset:"):]
        asset_ids.append(aid)
        container = docpr.getparent()  # wp:inline / wp:anchor
        for blip in container.iter(qn("a:blip")):
            rid = blip.get(qn("r:embed"))
            rel = part.rels.get(rid) if rid else None
            if rel is not None and not rel.is_external and "image" in rel.reltype:
                with_blip.append(aid)
                break

    row_texts = [_text_of(tr) for tr in body.iter(qn("w:tr"))]

    def _external_urls(el) -> list[str]:
        urls = []
        for h in el.iter(qn("w:hyperlink")):
            rid = h.get(qn("r:id"))
            rel = part.rels.get(rid) if rid else None
            if rel is not None and rel.is_external:
                urls.append(rel.target_ref)
        return urls

    # ブックマークの置かれた行（表の行。表でなければ段落）の文字列と外部リンク
    bookmark_context: dict[str, tuple[str, list[str]]] = {}
    for b in body.iter(qn("w:bookmarkStart")):
        name = b.get(qn("w:name"))
        container = None
        node = b.getparent()
        while node is not None:
            if node.tag == qn("w:tr"):
                container = node
                break
            node = node.getparent()
        if container is None:
            node = b.getparent()
            while node is not None and node.tag != qn("w:p"):
                node = node.getparent()
            container = node
        if container is None:  # body 直下: 次の段落
            container = b.getnext()
        if container is not None and name not in bookmark_context:
            bookmark_context[name] = (_text_of(container), _external_urls(container))

    custom: dict[str, str] = {}
    for pkg_part in part.package.iter_parts():
        if str(pkg_part.partname) == "/docProps/custom.xml":
            from lxml import etree

            root = etree.fromstring(pkg_part.blob)
            for prop in root:
                name = prop.get("name")
                value = "".join(prop.itertext())
                if name:
                    custom[name] = value

    return DocxScan(paragraphs, asset_ids, with_blip, external_links, row_texts, custom,
                    bookmark_context)


# ---------------------------------------------------------------------------
# E2E の環境（DB は SQLite の一時ファイル、ストレージは一時フォルダ）
# ---------------------------------------------------------------------------

#: build の時刻（JST 2026-11-15 12:00）
FIXED_NOW = datetime(2026, 11, 15, 3, 0, tzinfo=UTC)


class HandoverEnv:
    """DB・ストレージ・collector・FakeDrive をまとめる。cogs.handover は中で import する。

    1 つの ``asyncio.run`` の中で ``open()`` → 操作 → ``close()`` する。
    """

    def __init__(self, root, *, now: datetime = FIXED_NOW):
        from pathlib import Path

        self.root = Path(root)
        self.now = now
        self.fetcher = FakeUrlFetcher()
        self.drive = FakeDrive()
        self.progress: list[str] = []
        self.db = None
        self.store = None
        self.settings = None
        self.collector = None

    async def open(self) -> HandoverEnv:
        from cogs.handover import collector, storage
        from cogs.handover import settings as handover_settings
        from utils.db import Database

        self.db = Database(str(self.root / "handover_test.db"))
        await self.db.connect()
        storage_dir = self.root / "storage"
        storage_dir.mkdir(parents=True, exist_ok=True)
        self.store = storage.AssetStore(storage_dir)
        self.settings = handover_settings.HandoverSettings(storage_dir=storage_dir)
        self.collector = collector.Collector(self.db, self.store, fetch_url=self.fetcher,
                                             now=lambda: self.now)
        return self

    async def close(self) -> None:
        if self.db is not None:
            await self.db.close()

    def repo(self, guild_id: int):
        from cogs.handover.repo import HandoverRepo

        return HandoverRepo(self.db, guild_id)

    async def register(self, guild_id: int, forum: FakeForum, tag_map: dict[int, str], *,
                       drive_id: str = "fake-shared-drive") -> None:
        """/handover setup が保存するもの（フォーラム・タグ対応・Drive の設定）を入れる。"""
        from cogs.handover import settings as handover_settings
        from repositories.settings_repository import SettingsRepository

        repo = self.repo(guild_id)
        await repo.upsert_forum(str(forum.id), enabled=True)
        await repo.set_tag_map(str(forum.id), {str(k): v for k, v in tag_map.items()})
        await SettingsRepository(self.db).set(guild_id, handover_settings.KEY_DRIVE_ID, drive_id)

    async def build(self, guild: FakeGuild, forums: list[FakeForum], *, team_name: str,
                    llm, mode: str = "summary", since=None, until=None,
                    created_by: str = "900000000000000009"):
        from cogs.handover.pipeline import BuildContext, build_document

        ctx = BuildContext(db=self.db, store=self.store, settings=self.settings,
                           collector=self.collector, llm=llm, drive=self.drive,
                           now=lambda: self.now)
        self.progress = []

        async def progress(stage: str) -> None:
            self.progress.append(stage)

        return await build_document(ctx, guild, forums=forums, team_name=team_name, mode=mode,
                                    since=since, until=until, created_by=created_by,
                                    progress=progress)


def asset_key(row) -> tuple[str, str, str | None]:
    """AssetRow を疑似フォーラムの定義と突き合わせるキー。

    添付は (message_id, 'attachment', ファイル名)、埋め込みは (message_id, 'embed', None)。
    疑似フォーラムでは 1 メッセージに埋め込み画像を高々 1 つしか置かない（添付の画像は
    同じメッセージに何枚あってもよい。ファイル名で区別する）。
    """
    return (row.message_id, row.source, row.filename if row.source == "attachment" else None)


# ---------------------------------------------------------------------------
# 小物
# ---------------------------------------------------------------------------

JUMP_RE = re.compile(r"^https://discord\.com/channels/(\d+)/(\d+)/(\d+)$")
JUMP_IN_TEXT_RE = re.compile(r"https://discord\.com/channels/[^\s　]*")


def jump(guild_id: int, thread_id: int | str, message_id: int | str) -> str:
    """テストが自分で組み立てるジャンプ URL（実装の jump_url を使わない）。"""
    return f"https://discord.com/channels/{guild_id}/{thread_id}/{message_id}"


def at(day: int, minute: int = 0) -> datetime:
    """2026-05-01 03:00 UTC（JST 12:00）から day 日後。日付が JST と UTC でずれない時刻。"""
    return datetime(2026, 5, 1, 3, 0, tzinfo=UTC) + timedelta(days=day, minutes=minute)
