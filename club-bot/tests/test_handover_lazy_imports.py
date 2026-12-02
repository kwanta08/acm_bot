"""handover: 重い依存を import 時に読み込まない（ADR 0013）。

別プロセスで import して ``sys.modules`` を調べる。同じプロセスだと、先に走った
テストが読み込んだ分で結果が変わるため。
"""

from __future__ import annotations

import os
import subprocess
import sys

BOT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

HEAVY = ["docx", "PIL", "pillow_heif", "anthropic", "googleapiclient", "google.oauth2"]

_SCRIPT = """
import importlib, sys
for name in {modules!r}:
    importlib.import_module(name)
bad = [m for m in {heavy!r} if m in sys.modules]
print("LOADED:" + ",".join(bad))
"""


def _loaded_after_import(modules: list[str]) -> list[str]:
    code = _SCRIPT.format(modules=modules, heavy=HEAVY)
    proc = subprocess.run(
        [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {BOT_ROOT!r})\n" + code],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        cwd=BOT_ROOT,
    )
    assert proc.returncode == 0, proc.stderr
    line = [ln for ln in proc.stdout.splitlines() if ln.startswith("LOADED:")][-1]
    return [m for m in line[len("LOADED:") :].split(",") if m]


def test_package_import_loads_no_heavy_dependency():
    assert _loaded_after_import(["cogs.handover"]) == []


def test_each_module_import_loads_no_heavy_dependency():
    mods = [
        "cogs.handover.models",
        "cogs.handover.repo",
        "cogs.handover.settings",
        "cogs.handover.storage",
        "cogs.handover.images",
        "cogs.handover.docx_builder",
        "cogs.handover.verifier",
        "cogs.handover.llm",
        "cogs.handover.summarizer",
        "cogs.handover.drive",
    ]
    assert _loaded_after_import(mods) == []


def test_the_check_detects_a_heavy_import():
    """検査自体が空振りしていないこと: Pillow を読むと検出される。"""
    code = _SCRIPT.format(modules=["PIL.Image"], heavy=HEAVY)
    proc = subprocess.run(
        [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {BOT_ROOT!r})\n" + code],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        cwd=BOT_ROOT,
    )
    assert "PIL" in proc.stdout


def test_anthropic_is_loaded_only_when_the_llm_is_called():
    code = (
        f"import sys, asyncio; sys.path.insert(0, {BOT_ROOT!r})\n"
        "from types import SimpleNamespace\n"
        "from cogs.handover import llm, summarizer\n"
        "from cogs.handover.settings import HandoverSettings\n"
        "assert 'anthropic' not in sys.modules\n"
        "resp = SimpleNamespace(stop_reason='end_turn', usage=SimpleNamespace(\n"
        "    input_tokens=1, output_tokens=2),\n"
        "    content=[SimpleNamespace(type='text', text='{}')])\n"
        "class EP:\n"
        "    async def create(self, **kw):\n"
        "        return resp\n"
        "client = SimpleNamespace(messages=EP())\n"
        "ai = llm.AnthropicLLM(HandoverSettings(llm_fallbacks=False), client=client)\n"
        "assert 'anthropic' not in sys.modules\n"
        "r = asyncio.run(ai.complete_json(system='s', user='u', schema={}))\n"
        "assert r.data == {} and 'anthropic' in sys.modules\n"
        "print('OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        cwd=BOT_ROOT,
    )
    assert proc.returncode == 0 and "OK" in proc.stdout, proc.stderr


def test_prepare_image_loads_pillow_only_when_called():
    code = (
        f"import sys; sys.path.insert(0, {BOT_ROOT!r})\n"
        "from cogs.handover import images\n"
        "assert 'PIL' not in sys.modules\n"
        "try:\n"
        "    images.prepare_image(b'x', 'x.png')\n"
        "except images.ImageConversionError:\n"
        "    pass\n"
        "assert 'PIL' in sys.modules\n"
        "print('OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        cwd=BOT_ROOT,
    )
    assert proc.returncode == 0 and "OK" in proc.stdout, proc.stderr
