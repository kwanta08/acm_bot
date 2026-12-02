"""引き継ぎ資料（handover）の Cog パッケージ。

フォーラムの投稿を集めて Word の引き継ぎ資料を作る（docs/handover-spec.md）。

このパッケージを import しただけで重いライブラリ（python-docx・Pillow・
anthropic・Google の SDK）を読み込まないこと。各モジュールは関数の中で遅延
import する。

bot.py は ``HANDOVER_ENABLED`` が有効のときだけこの拡張を読み込む（P1）。
"""


async def setup(bot) -> None:
    # Cog の本体はここで読む（パッケージの import だけでは読み込まない）
    from cogs.handover.commands import HandoverCog

    await bot.add_cog(HandoverCog(bot))
