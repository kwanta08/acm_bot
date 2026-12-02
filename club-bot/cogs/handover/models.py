"""handover のモジュール間で受け渡すデータ型（plan 4.1）。

Discord の ID はすべて文字列で持つ（DB の列も TEXT。PostgreSQL の int4 溢れを避ける）。
日時は ISO 8601 の文字列。
"""

from __future__ import annotations

from dataclasses import dataclass

# ---------------------------------------------------------------------------
# DB の行に対応するスナップショット
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MessageSnap:
    message_id: str
    thread_id: str
    author_id: str
    author_name: str
    content: str
    created_at: str
    edited_at: str | None
    deleted_at: str | None
    is_starter: bool
    excluded_reason: str | None  # 'emoji_only' | 'term' | 'llm_chatter' | None
    llm_class: str | None  # 'info' | 'chatter' | None（未判定）
    sticker_count: int


@dataclass(frozen=True)
class ThreadSnap:
    thread_id: str
    channel_id: str
    title: str
    owner_id: str
    tag_ids: tuple[str, ...]
    created_at: str
    archived: bool
    last_synced_at: str | None
    deleted_at: str | None


@dataclass(frozen=True)
class AssetRow:
    asset_id: str
    message_id: str
    source: str  # 'attachment' | 'embed'
    filename: str
    content_type: str | None
    size: int
    sha256: str | None
    storage_path: str | None
    is_spoiler: bool
    status: str  # 'ok' | 'missing'
    source_url: str | None
    missing_reason: str | None

    @property
    def is_image(self) -> bool:
        """Word に画像として入れる対象か（content_type が image/、または埋め込み画像）。"""
        if self.source == "embed":
            return True
        return (self.content_type or "").lower().startswith("image/")


# ---------------------------------------------------------------------------
# 要約
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Statement:
    text: str
    sources: tuple[str, ...]  # 出典 ID
    url: str | None = None  # 関連リンクの節だけ


SECTION_KEYS = ("overview", "howto", "cautions", "open_issues", "links")
SECTION_TITLES = {
    "overview": "概要",
    "howto": "手順・ノウハウ",
    "cautions": "注意点・失敗談",
    "open_issues": "未解決事項",
    "links": "関連リンク",
}


@dataclass
class ThreadSummary:
    thread_id: str
    sections: dict[str, list[Statement]]  # キーは SECTION_KEYS
    chatter_message_ids: list[str]  # 2 段目で雑談と判定したメッセージ
    unsummarized_message_ids: list[str]  # 記述を捨てた結果、raw で載せるメッセージ
    input_tokens: int
    output_tokens: int


@dataclass
class TeamOverview:
    summary: list[Statement]
    open_issues: list[Statement]
    input_tokens: int
    output_tokens: int


# ---------------------------------------------------------------------------
# 資料の中身（docx_builder の入力、verifier の期待値の元）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SourceEntry:
    source_id: str
    message_id: str
    thread_id: str
    thread_title: str
    author_name: str
    created_at: str
    state: str  # '通常' | '編集あり（最終 yyyy-mm-dd）' | '削除済み'
    jump_url: str
    content: str | None  # 原文アーカイブに載せる本文。除外したメッセージは None


@dataclass(frozen=True)
class DocImage:
    asset_id: str
    source_id: str
    path: str  # 保存済みの実体の絶対パス
    filename: str
    author_name: str
    date: str  # yyyy-mm-dd
    is_spoiler: bool
    from_embed: bool
    source_url: str | None


@dataclass(frozen=True)
class DocFile:
    """画像以外の添付。"""

    filename: str
    size: int
    jump_url: str
    source_id: str


@dataclass
class DocThread:
    thread_id: str
    title: str
    tag_names: list[str]
    owner_name: str
    created_date: str
    jump_url: str
    sections: dict[str, list[Statement]]  # summary モード。raw モードでは空
    raw_source_ids: list[str]  # raw モード：時系列の出典 ID
    unsummarized_source_ids: list[str]
    images_by_source: dict[str, list[DocImage]]  # 出典 ID → そのメッセージの画像


@dataclass
class DocPlan:
    guild_id: int
    doc_id: str
    club_name: str
    team_name: str
    mode: str  # 'summary' | 'raw'
    period_from: str | None
    period_to: str | None
    generated_at: str
    overview: list[Statement]
    open_issues: list[Statement]
    threads: list[DocThread]
    other_images: list[DocImage]  # 第 3 章
    files: list[DocFile]  # 付録 A
    sources: list[SourceEntry]  # 付録 B・C。出典 ID 順
