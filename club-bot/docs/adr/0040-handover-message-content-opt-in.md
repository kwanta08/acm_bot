---
id: 0040
title: "引き継ぎ資料の機能は Message Content Intent を機能フラグの後ろに置き、重いライブラリは遅延 import にする"
slug: handover-message-content-opt-in
status: accepted
date: 2026-12-02
supersedes: —
superseded_by: —
---

# 0040: 引き継ぎ資料の機能は Message Content Intent を機能フラグの後ろに置き、重いライブラリは遅延 import にする

## 文脈

引き継ぎ資料の機能（`cogs/handover/`。仕様は [`handover-spec.md`](../handover-spec.md)）は、
サークルが指定したフォーラムの投稿の**本文**を保存し、班ごとの Word 資料にまとめる。
本文を受け取るには **Message Content 特権インテント**が要る。

これまでの Bot は `message_content` を要求せず、`on_message` ハンドラも prefix コマンドも持たない方針だった
（`tests/test_intents.py` が再混入を検出する）。特権インテントは Bot 全体（導入している全サーバー）に掛かる。
利用者から見た「メッセージの本文を読まない」という約束にも関わり、100 サーバーを超えると
Discord の審査で用途の説明も要る。

もう一つの事情として、この機能は Word・画像変換・Claude API・Google Drive のために 5 つのライブラリ
（python-docx、Pillow、pillow-heif、anthropic、google-api-python-client）を要する。
Google Sheets 連携の撤去で `google-auth` を依存から外した経緯があり、使わない機能のために
常駐メモリを増やしたくない。

## 選択肢

| | 内容 |
|---|---|
| **A** | `message_content` を常に要求し、機能は常に読み込む |
| **B** | 機能フラグ `HANDOVER_ENABLED`（既定は無効）の後ろに置く。無効のときは今まで通り特権インテントを要求せず、Cog も読み込まない。5 つのライブラリは使う関数の中で遅延 import する |
| **C** | 本文を使わない別の方法（Bot が取得せず、利用者が書き出したファイルを取り込む等）にする |
| **D** | 別プロセス・別の Bot として切り出す |

## 決定

**B を採用する。**

1. 環境変数 `HANDOVER_ENABLED`（既定は無効）が有効のときだけ、`build_intents()` が `message_content` を立て、
   `bot.py` が `cogs.handover` を読み込む。無効のときのインテントと Cog の一覧は、この変更の前と同じ
2. 有効のときは、prefix コマンドの解釈を止める（本文を持つので、全サーバーのメッセージを prefix コマンドとして解釈しないため）
3. 本文を保存するのは、各サーバーの管理者が `/handover setup` で登録したフォーラムだけ。
   登録していないチャンネル・DM・別サーバーのメッセージは、保存せずに捨てる
4. 5 つのライブラリは `requirements.txt` に足すが、**関数の中で遅延 import** する。`import cogs.handover` と
   各モジュールの import だけでは `sys.modules` に載らないことを、別プロセスで確かめるテスト
   （`tests/test_handover_lazy_imports.py`）で守る
5. `tests/test_intents.py` の検査は、フラグが無効のときについては変えない。`on_message` と `message.content` の
   走査から外すのは `cogs/handover/` の下だけ

## 理由

- **既定の動作を変えない。** 既存のサーバーと、この機能を使わない運営者は、特権インテントも審査も依存の増加も負わない
- **有効にする判断を運営者に残せる。** 特権インテントは Bot 全体の性質で、Developer Portal の設定と、
  導入サークルへの説明（PRIVACY.md）が要る。コードの既定ではなく、運営者が選ぶ
- **機能を使わない限り常駐メモリを増やさない。** 遅延 import なら、Bot の起動時にも、機能が無効の間にも、
  5 つのライブラリは読み込まれない
- フラグの切り替えは環境変数と再起動だけで済み、DB の移行は要らない（テーブルはフラグに関係なく作る）

## 却下した案

- **A（常に要求）**: 使わない運営者とサークルにも特権インテントの審査・説明の負担と、
  「本文を読まない」という前提の変更を負わせる。依存も常に読み込まれる
- **C（取り込み方式）**: 仕様が求める「投稿の編集・削除・添付を含む履歴を、後から突き合わせる」ことができず、
  利用者の手作業が増える。本文を保存しない利点はあるが、機能の目的（資料のすべての記述から元メッセージへ戻れる）を満たさない
- **D（別プロセス・別 Bot）**: 特権インテントを分けられる利点はあるが、別の Bot の招待・運用・ギルドごとの設定の二重化が要る。
  テナント分離・データ削除・設定の仕組みを共有できなくなる

## 影響範囲

- 有効にすると Bot 全体（全サーバー）が `message_content` を持つ。登録していないチャンネルの本文は、受け取っても保存しない
- `docs/SETUP.md`・`docs/OPERATION.md`・`docs/PRIVACY.md`・`docs/GUIDE.md`・`README.md` の「本文を読まない」という記述は、
  「引き継ぎ資料の機能を有効にしたときを除く」に改めた
- 5 つのライブラリは機能を 1 回使うと読み込まれたまま残る。**この常駐メモリは実測していない**
- Claude API・Google Drive への送信が加わる（`docs/PRIVACY.md` の 5 章）
- ギルドのデータ削除（`/data delete`、退出後の猶予の満了）は、DB の行に加えて保存先のファイルも消す
  （機能フラグが無効でも消す）

## 覆す条件

- **本番で有効にするかどうかは、運営者の判断として残っている。** この ADR は、有効にする場合の置き方を決めたもので、
  有効にすることを決めたものではない
- 常時有効が正しいと運営者が判断した場合は、フラグの既定値を変えるだけでよい（本 ADR は置き換える）
- 5 つのライブラリを使った後の常駐メモリを実測し、許容できない大きさだった場合は、別プロセスへの切り出し（選択肢 D）を再検討する
- Discord が特権インテントの要件を変えた場合

## 根拠

- [`handover-spec.md`](../handover-spec.md) 2 章（前提）・10 章（非機能要件）
- `bot.py`（`build_intents()`、`extensions_to_load()`）、`config.py`（`handover_enabled`）
- `tests/test_intents.py`、`tests/test_handover_cog_loading.py`、`tests/test_handover_lazy_imports.py`
