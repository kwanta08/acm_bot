"""Gateway Intents の回帰テスト（公開 Bot 化 P0-1）。

`message_content` は特権インテントであり、本 Bot はスラッシュコマンドのみで
動作するため要求しない。将来の実装で誤って再び有効化されたり、
`on_message` ハンドラ・`message.content` 参照・prefix コマンドが持ち込まれた
場合にここで落ちる。
"""

from __future__ import annotations

import io
import os
import re
import sys
import tokenize

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from bot import build_intents

BOT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

# 走査対象（テスト自身とサードパーティは除く）
SCAN_DIRS = ["cogs", "services", "repositories", "utils", "scripts"]
SCAN_FILES = ["bot.py", "config.py"]
EXCLUDED_DIR_NAMES = {"venv", "__pycache__", ".git", "tests", "node_modules"}

# メッセージ本文へのアクセス／prefix コマンドの兆候
FORBIDDEN_PATTERNS = {
    "on_message ハンドラ": re.compile(r"(?:async\s+)?def\s+on_message\s*\("),
    "message.content 参照": re.compile(r"\b(?:message|msg|m)\.content\b"),
    "prefix コマンド定義": re.compile(r"@(?:commands|bot|self\.bot)\.(?:command|group)\s*\("),
    "message_content インテント": re.compile(r"message_content\s*="),
}

# handover Cog（HANDOVER_ENABLED の後ろに置く。ADR 0017 を覆す要件）は、保存済みの
# メッセージ（MessageSnap.content）を読むため、次の 2 つのパターンだけ cogs/handover/ の
# 下で許す。prefix コマンドと message_content の検査はそこでも有効のまま
HANDOVER_DIR = "cogs/handover/"
EXEMPT_UNDER_HANDOVER = frozenset({"on_message ハンドラ", "message.content 参照"})

# bot.py で HANDOVER_ENABLED のときだけ message_content を立てる 1 行（P1）。
# 行そのものがこの形で、直前のコード行がこの条件のときだけ、bot.py の中で 1 回だけ許す
FLAG_FILE = "bot.py"
FLAG_CONDITION = "if _handover_on(handover_enabled):"
FLAG_LINE = "intents.message_content = True"


def _iter_source_files():
    for name in SCAN_FILES:
        path = os.path.join(BOT_ROOT, name)
        if os.path.isfile(path):
            yield path
    for rel in SCAN_DIRS:
        root_dir = os.path.join(BOT_ROOT, rel)
        if not os.path.isdir(root_dir):
            continue
        for dirpath, dirnames, filenames in os.walk(root_dir):
            dirnames[:] = [d for d in dirnames if d not in EXCLUDED_DIR_NAMES]
            for filename in filenames:
                if filename.endswith(".py"):
                    yield os.path.join(dirpath, filename)


def _code_only(source: str) -> str:
    """コメントと文字列リテラルを空白に潰す（行番号は保持する）。

    docstring やコメントでの言及を違反として拾わないようにするため、
    実行されるコードだけを走査対象にする。
    """
    lines = [list(line) for line in source.splitlines(keepends=True)]
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return source  # 解析できない場合は元のまま走査する（安全側）
    for tok in tokens:
        if tok.type not in (tokenize.COMMENT, tokenize.STRING):
            continue
        (srow, scol), (erow, ecol) = tok.start, tok.end
        for row in range(srow, min(erow, len(lines)) + 1):
            line = lines[row - 1]
            start = scol if row == srow else 0
            end = ecol if row == erow else len(line)
            for i in range(start, min(end, len(line))):
                if line[i] != "\n":
                    line[i] = " "
    return "".join("".join(line) for line in lines)


def _is_flag_line(code_lines: list[str], line_no: int) -> bool:
    """bot.py のフラグで分けた 1 行か（行の形と、直前のコード行の条件の両方を見る）。"""
    if code_lines[line_no - 1].strip() != FLAG_LINE:
        return False
    for prev in reversed(code_lines[: line_no - 1]):
        if prev.strip():
            return prev.strip() == FLAG_CONDITION
    return False


def _scan_source(rel: str, source: str) -> list[str]:
    """1 ファイル分の違反を返す。rel は BOT_ROOT からの相対パス。"""
    rel_posix = rel.replace(os.sep, "/").replace("\\", "/")
    under_handover = rel_posix.startswith(HANDOVER_DIR)
    code = _code_only(source)
    code_lines = code.split("\n")
    flag_exempted = False
    found: list[str] = []
    for label, pattern in FORBIDDEN_PATTERNS.items():
        if under_handover and label in EXEMPT_UNDER_HANDOVER:
            continue
        for match in pattern.finditer(code):
            line_no = code.count("\n", 0, match.start()) + 1
            if (label == "message_content インテント" and rel_posix == FLAG_FILE
                    and not flag_exempted and _is_flag_line(code_lines, line_no)):
                flag_exempted = True
                continue
            found.append(f"{rel}:{line_no}: {label} ({match.group(0)!r})")
    return found


def test_message_content_intent_is_not_requested():
    assert build_intents().message_content is False


def test_message_content_intent_is_not_requested_when_handover_is_disabled():
    intents = build_intents(handover_enabled=False)
    assert intents.message_content is False
    assert intents.presences is False
    assert intents.members is True
    assert intents.guilds is True and intents.reactions is True


def test_message_content_intent_is_requested_only_when_handover_is_enabled():
    on = build_intents(handover_enabled=True)
    off = build_intents(handover_enabled=False)
    assert on.message_content is True
    assert on.presences is False
    # 違いは message_content だけ
    off.message_content = True
    assert on.value == off.value


def test_build_intents_follows_the_config_flag_by_default():
    from config import config

    saved = config.handover_enabled
    try:
        config.handover_enabled = True
        assert build_intents().message_content is True
        config.handover_enabled = False
        assert build_intents().message_content is False
    finally:
        config.handover_enabled = saved


def test_only_members_privileged_intent_is_requested():
    """特権インテントは members のみ（presences / message_content は要求しない）。"""
    intents = build_intents()
    assert intents.members is True
    assert intents.presences is False
    assert intents.message_content is False


def test_required_non_privileged_intents_remain_enabled():
    """スラッシュコマンドとリアクション投票に必要なインテントは維持する。"""
    intents = build_intents()
    assert intents.guilds is True
    assert intents.reactions is True


def test_no_message_content_dependent_code_in_sources():
    """message.content / on_message / prefix コマンドが存在しないこと。"""
    violations: list[str] = []
    for path in _iter_source_files():
        with open(path, encoding="utf-8") as f:
            source = f.read()
        violations.extend(_scan_source(os.path.relpath(path, BOT_ROOT), source))
    assert not violations, (
        "message_content 特権インテントを必要とするコードが混入しています:\n"
        + "\n".join(violations)
    )


def test_scan_actually_covers_sources():
    """走査対象が空でないこと（テストが空振りしていないことの確認）。"""
    files = list(_iter_source_files())
    assert len(files) > 10
    assert any(os.path.basename(p) == "bot.py" for p in files)


_ON_MESSAGE = "async def on_message(self, message):\n    pass\n"
_CONTENT_REF = "def f(msg):\n    return msg.content\n"


def test_content_reading_patterns_are_allowed_only_under_cogs_handover():
    assert _scan_source("cogs/handover/summarizer.py", _CONTENT_REF) == []
    assert _scan_source("cogs/handover/commands.py", _ON_MESSAGE) == []
    # Windows の区切りでも同じ
    assert _scan_source("cogs\\handover\\summarizer.py", _CONTENT_REF) == []


def test_the_same_patterns_outside_cogs_handover_are_still_violations():
    for rel in ("cogs/reminders.py", "cogs/handover_like.py", "services/x.py", "bot.py",
                "utils/handover/x.py", "cogs/handoverx/y.py"):
        content = _scan_source(rel, _CONTENT_REF)
        assert len(content) == 1 and "message.content 参照" in content[0], rel
        handler = _scan_source(rel, _ON_MESSAGE)
        assert len(handler) == 1 and "on_message ハンドラ" in handler[0], rel


def test_other_checks_still_apply_under_cogs_handover():
    flagged = _scan_source("cogs/handover/commands.py", "intents.message_content = True\n")
    assert len(flagged) == 1 and "message_content インテント" in flagged[0]
    source = "@commands.command()\nasync def x(): ...\n"
    flagged = _scan_source("cogs/handover/commands.py", source)
    assert len(flagged) == 1 and "prefix コマンド定義" in flagged[0]


_FLAGGED_BOT = (
    "def build_intents(handover_enabled=None):\n"
    "    intents = discord.Intents.default()\n"
    "    if _handover_on(handover_enabled):\n"
    "        intents.message_content = True  # コメント\n"
    "    return intents\n"
)


def test_the_flagged_line_is_allowed_only_in_bot_py():
    assert _scan_source("bot.py", _FLAGGED_BOT) == []
    for rel in ("config.py", "cogs/reminders.py", "cogs/handover/commands.py", "utils/x.py"):
        flagged = _scan_source(rel, _FLAGGED_BOT)
        assert len(flagged) == 1 and "message_content インテント" in flagged[0], rel


def test_other_message_content_assignments_in_bot_py_are_still_violations():
    # 条件なし
    flagged = _scan_source("bot.py", "intents.message_content = True\n")
    assert len(flagged) == 1 and "message_content インテント" in flagged[0]
    # 別の条件
    assert len(_scan_source("bot.py", "if True:\n    intents.message_content = True\n")) == 1
    # フラグの行に加えて 2 か所目
    flagged = _scan_source("bot.py", _FLAGGED_BOT + "intents.message_content = False\n")
    assert len(flagged) == 1 and "bot.py:6:" in flagged[0]
    # フラグの条件の下に 2 行
    twice = _FLAGGED_BOT.replace(
        "        intents.message_content = True  # コメント\n",
        "        intents.message_content = True\n        intents.message_content = True\n",
    )
    assert len(_scan_source("bot.py", twice)) == 1


def test_bot_py_actually_has_the_flagged_line():
    """除外が空振りしていない（bot.py にフラグの行がちょうど 1 つあり、ほかに違反が無い）。"""
    with open(os.path.join(BOT_ROOT, "bot.py"), encoding="utf-8") as f:
        source = f.read()
    code_lines = _code_only(source).split("\n")
    hits = [i + 1 for i, line in enumerate(code_lines) if "message_content" in line
            and "=" in line]
    assert len(hits) == 1 and _is_flag_line(code_lines, hits[0])
    assert _scan_source("bot.py", source) == []
