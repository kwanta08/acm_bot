# セットアップ手順書（初心者向け）

鳥人間サークル 統合運営 Discord Bot を、**さくらのVPS** で 24 時間動かすまでの手順です。
サーバーを触ったことがない人でも、上から順にコピペしていけば完成するように書いています。

> このBotは「Discordのメッセージやコマンドに反応して自動で動くプログラム」です。
> パソコンを閉じても動き続けるように、レンタルサーバー（VPS）の上で常に起動させておきます。
> VPS = Virtual Private Server（仮想専用サーバー）。月数百円で借りられる自分専用のLinuxパソコンだと思ってください。

---

## この手順で使う言葉（超入門）

| 言葉 | かんたんな意味 |
|---|---|
| ターミナル / コンソール | サーバーに文字で命令を出す黒い画面 |
| SSH | 自分のPCからサーバーへ安全に接続するしくみ |
| コマンド | サーバーに打ち込む1行の命令。`$` の後ろの部分を打つ |
| ディレクトリ | フォルダのこと |
| `.env` | パスワードやトークンを書いておく設定ファイル |
| systemd | プログラムを「サービス」として常駐・自動再起動させるLinuxの仕組み |

> 以降、`$` で始まる行はコマンドです。`$` は打たず、その後ろだけを入力します。
> `#` で始まる行は「説明メモ（コメント）」なので打たなくてOKです。

---

## 全体の流れ（所要 1〜2 時間）

1. **【準備A】** Discord Bot を作ってトークンと各種 ID を用意する
2. **【準備B】**（任意）Todoist の連携情報を準備する
3. **【STEP1】** さくらのVPSを契約して Ubuntu を用意する
4. **【STEP2】** VPSに接続して、初期設定（更新・作業ユーザー作成）
5. **【STEP3】** Bot のファイルを配置し、`.env` を設定する
6. **【STEP4】** 手動で起動して動作確認する
7. **【STEP4+】** Discord 上で `/setup` を実行し、通知チャンネル・ロールの設定と班の作成を行う
8. **【STEP5】** systemd で 24 時間常駐させる
9. **【STEP6】** バックアップと日常メンテ

> Todoist は未設定でも Bot は動きます（その機能だけOFFになります）。
> まずは Discord だけで動かし、後から追加でも大丈夫です。

---

# 【準備A】Discord Bot を作る

## A-1. Bot アプリの作成とトークン取得

1. [Discord Developer Portal](https://discord.com/developers/applications) を開き、右上「**New Application**」。名前は自由（例: 鳥人間運営Bot）。
2. 左メニュー「**Bot**」→「**Reset Token**」→ 表示された文字列を**コピーして安全な場所に保存**。
   これが `DISCORD_TOKEN` です。**他人に見せない・SNS等に貼らない**でください。
3. 同じ Bot 画面の「**Privileged Gateway Intents**」で、次の1つだけを**ONにして保存**します。
   - ✅ SERVER MEMBERS INTENT（班・メンバー管理でメンバー情報の取得に必要）
   - ❌ MESSAGE CONTENT INTENT（**引き継ぎ資料の機能を使う場合だけ ON にする。使わないなら OFF のまま**。手順は [引き継ぎ資料を使う（任意）](#任意引き継ぎ資料を使う)）
   - ❌ PRESENCE INTENT（**OFF のままにする**）

   本 Bot のコマンドはスラッシュコマンドだけで、通常はメッセージ本文を読みません
   （prefix コマンドも持ちません）。引き継ぎ資料の機能（`HANDOVER_ENABLED`。既定は無効）を
   有効にしたときだけ、フォーラムの投稿の本文を読むために MESSAGE CONTENT を使います。
   使わないのに ON にしても機能は増えず、公開 Bot の審査負担が増えるだけです。

## A-2. Bot をサーバーに招待する

**かんたんな方法**: bot を起動すると、最小権限の招待 URL が起動ログに
出力されます（`招待リンク（最小権限）: https://discord.com/...`）。
この URL をブラウザで開き、対象のサークルサーバーを選んで招待してください。

手動で URL を作る場合は次の手順です。

1. 左メニュー「**OAuth2**」→「**URL Generator**」。
2. **SCOPES** で `bot` と `applications.commands` にチェック。
3. **BOT PERMISSIONS** で以下にチェック（最小構成）。
   - View Channels（チャンネル閲覧）
   - Send Messages（メッセージ送信）
   - Embed Links（埋め込み表示）
   - Add Reactions（リアクション追加）
   - Read Message History（履歴の読み取り）
   - Attach Files（CSV出力・進捗グラフ表示に必要）

   以下は使う機能に応じて任意で追加します（無くても該当機能を
   スキップして動作します）。
   - Manage Messages（投票の重複リアクション削除に必要）
   - Mention Everyone（未回答者への一斉通知に必要）
   - Manage Roles（`/setup` での班ロール・管理者ロールの自動作成に必要）
   - Manage Channels（`#bot-log` チャンネルの自動作成に必要）
4. ページ下部に出る URL をコピーしてブラウザで開き、対象のサークルサーバーを選んで招待します。

> スラッシュコマンドはグローバル登録のため、招待後の反映に最大1時間程度
> かかることがあります。

## A-3. 各種 ID を取得する

Discord アプリの「**ユーザー設定 → 詳細設定 → 開発者モード**」を **ON** にすると、
右クリックで各種 ID をコピーできるようになります。

| `.env` の項目 | 取り方 |
|---|---|
| `GUILD_ID` | サーバー名を右クリック →「サーバーIDをコピー」 |
| `BOT_LOG_CHANNEL_ID` などチャンネル系 | 各チャンネルを右クリック →「チャンネルIDをコピー」 |
| `EXEC_ROLE_ID` / `ADMIN_ROLE_ID` / `LEADER_ROLE_IDS` | サーバー設定 → ロール → 各ロールを右クリック →「ロールIDをコピー」 |

班長ロールが班ごとに分かれている場合、`LEADER_ROLE_IDS` はカンマ区切りで並べます。
例: `LEADER_ROLE_IDS=111111111,222222222,333333333`

> **`.env` に書いた場合は `.env` が優先されます。** `/setup` や `/set_role` で
> 班長ロールを全部外しても、`.env` の値が残っていれば権限は残ります
> （コマンドの結果にその旨が表示されます）。
> サーバーごとに設定を変えたい場合は `.env` から `LEADER_ROLE_IDS` を消し、
> `/setup` の「班長ロール」で設定してください。

### おすすめチャンネル構成

| チャンネル例 | 対応する `.env` 項目 |
|---|---|
| `#全体連絡` | `DEFAULT_ANNOUNCE_CHANNEL_ID` |
| `#進捗まとめ` | `DEFAULT_PROGRESS_CHANNEL_ID` |
| `#タスク通知` | `DEFAULT_TASK_CHANNEL_ID` |
| `#出欠管理` | `DEFAULT_SCHEDULE_CHANNEL_ID` |
| `#bot-log` | `BOT_LOG_CHANNEL_ID` |

> **`.env` のチャンネル ID は、そのチャンネルがあるサーバーでだけ使われます。**
> 同じ Bot を2つ目以降のサーバーにも入れた場合、他のサーバーでは `.env` の
> チャンネルへは送りません（通知は送られず、`/schedule create` は
> 「投稿先チャンネルが特定できません」と表示して `channel` の指定を求めます）。
> 2つ目以降のサーバーでは `/setup` でチャンネルを設定してください。

---

# 【準備B】Todoist（任意）

## B-1. Todoist（タスク連携）

Todoist の API トークンは **`.env` には書きません**。セキュリティのため、
暗号化して DB に保存する方式になっています。

1. 暗号鍵を生成して `.env` の `ENCRYPTION_KEY` に設定します（全サーバー共通で1つ）。
   ```bash
   $ python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```
   表示された文字列を `.env` の `ENCRYPTION_KEY=` の右に書きます。
   **この鍵はバックアップして安全に保管してください**（紛失すると保存済み
   トークンを復号できなくなります）。この鍵1本が**参加している全サーバーの**
   トークンを保護するため、紛失・漏洩の影響は全サーバーに及びます。
   保管・ローテーション・漏洩時の手順は
   [`OPERATION.md` 7章「暗号鍵（ENCRYPTION_KEY）の管理」](OPERATION.md#7-暗号鍵encryption_keyの管理)
   を参照してください。
2. [Todoist の開発者設定](https://todoist.com/app/settings/integrations/developer) で
   **API トークン**をコピーします。
3. Discord で各サーバーの管理者が `/todoist-setup` を実行します（サーバーごとに登録）。
   - 管理者にだけ見えるメッセージとボタンが表示されるので、
     ボタンを押して開いたフォーム（Modal）にトークンを入力します。
   - Modal の入力値はチャンネルの履歴に残りません。
   - トークンは Fernet で暗号化して DB に保存され、画面・ログには表示されません。
4. 登録状況は `/todoist-status`、削除は `/todoist-remove` で行えます。
5. 「今日やること」ラベルは `/task sync` 実行時に自動で作られます。

## B-2. 本番データベース（PostgreSQL・任意）

本番では記録の正本を **PostgreSQL** とします
（`deploy/docker-compose.postgres.yml` で PostgreSQL を起動し、
`.env` の `DATABASE_URL` で Bot を接続します）。
ローカル・小規模運用では SQLite（`DB_PATH`）のままでも動作します。

> かつて閲覧 UI として提供していた Directus / NocoDB 連携は廃止しました
> （NocoDB の旧手順は [`archive/NOCODB.md`](archive/NOCODB.md) に参照用として残しています）。

> 以前のバージョンで使っていた Google Sheets 連携は廃止されました。
> 旧 Sheets のデータを移す場合は `scripts/migrate_sheets_to_db.py` を使います
> （[`archive/NOCODB.md`](archive/NOCODB.md) 8章）。

---

# 【STEP1】さくらのVPSを用意する

## 1-1. 申し込み

1. [さくらのVPS](https://vps.sakura.ad.jp/) にアクセスして会員登録・申し込み。
   クレジットカード払いなら **2週間の無料お試し**があります（まず試したい人向け）。
2. **プランを選ぶ**（このBotは軽量なので最小〜1GBで十分です）。

   | プラン | メモリ | CPU | SSD | 月額(石狩・税込) | このBotでの目安 |
   |---|---:|---:|---:|---:|---|
   | 512MB | 512MB | 1コア | 25GB | 643円〜 | Bot単体なら動く（最小構成） |
   | **1G**（推奨） | 1GB | 2コア | 50GB | 880円〜 | 余裕あり。将来拡張も安心 |
   | 2G | 2GB | 3コア | 100GB | 1,738円〜 | かなり余裕 |

   ※料金は 2026年時点・石狩リージョンの月払い税込。年額一括にすると約1か月分お得です（[さくらのVPS 料金・仕様](https://vps.sakura.ad.jp/specification/)）。
   ※リージョンは料金が最安の**石狩**でOK。速度差はこの用途ではほぼ気になりません。

3. **OSは「Ubuntu」**（できれば 24.04 LTS など新しめのLTS版）を選びます。
   OSインストール時に「**管理ユーザー名（例: ubuntu）」と「パスワード**」を決める画面があれば、
   忘れないようにメモしてください。無ければ契約完了メールに初期ログイン情報が届きます。

## 1-2. 契約後に控えるもの

- **サーバーのIPアドレス**（例: `160.16.xxx.xxx`）… コントロールパネルに表示されます
- **ログインユーザー名**（`ubuntu` または `root`）と**パスワード**

## 1-3. パケットフィルタ（さくらの無料ファイアウォール）

さくらのVPSには「**パケットフィルタ**」という無料のファイアウォールがあります。
初期状態で **SSH（ポート22）が許可**されていれば、この手順ではそのままでOKです。
（コントロールパネル →「パケットフィルタ設定」で確認できます。Bot は外部から接続を受けないため、
追加でポートを開ける必要はありません。参考: [さくらのVPS パケットフィルターマニュアル](https://manual.sakura.ad.jp/vps/network/packetfilter.html)）

---

# 【STEP2】VPSに接続して初期設定

## 2-1. サーバーに接続する（SSH）

**Windows** なら「ターミナル」または「PowerShell」、**Mac** なら「ターミナル」を開きます。
次のコマンドの `xxx.xxx.xxx.xxx` を、自分のサーバーIPに置き換えて実行します。

```bash
# ubuntu ユーザーがある場合
$ ssh ubuntu@xxx.xxx.xxx.xxx

# root しかない場合はこちら（この後 2-3 で作業用ユーザーを作ります）
$ ssh root@xxx.xxx.xxx.xxx
```

- 初回は「Are you sure you want to continue connecting?」と聞かれます → `yes` と入力。
- パスワードを聞かれたら、契約時に決めた（またはメールに届いた）パスワードを入力。
  ※入力しても画面に文字は出ません（仕様です）。そのまま Enter。

接続に成功すると、プロンプトが `ubuntu@...:~$` のような表示に変わります。

## 2-2. まずはOSを最新化

```bash
$ sudo apt update && sudo apt upgrade -y
```

途中で何か聞かれたら基本 Enter（既定のまま）で進めて問題ありません。

## 2-3.（rootで入った人だけ）作業用ユーザーを作る

`root` は権限が強すぎて危険なので、普段使い用のユーザーを作ります。
**すでに `ubuntu` で入れている人はこの 2-3 を飛ばして 2-4 へ。**

```bash
# ubuntu という名前のユーザーを作る（パスワードを聞かれるので設定）
# adduser 実行後の質問（氏名など）は空Enterで飛ばしてOK
$ adduser ubuntu

# sudo（管理者コマンド）を使えるようにする
$ usermod -aG sudo ubuntu

# 作ったユーザーに切り替え
$ su - ubuntu
```

## 2-4. 必要なソフトを入れる

```bash
$ sudo apt install python3 python3-venv python3-pip git -y
```

Python のバージョンを確認しておきます（3.10 以上であればOK）。

```bash
$ python3 --version
```

---

# 【STEP3】Botファイルを配置して設定する

## 3-1. 置き場所を作る

```bash
$ mkdir -p ~/club-bot
$ cd ~/club-bot
```

これで `/home/ubuntu/club-bot/` というフォルダができました（`~` は自分のホームの意味）。

## 3-2. プログラム一式を置く

**目標の配置**（GitHub Actions のデプロイ・systemd のユニット定義もこの前提です）:

```
~/club-bot/            ← リポジトリのクローン先（= git のルート）
  ├ club-bot/          ← コード本体。bot.py・dashboard/・deploy/ はこの中
  │   └ venv/          ← Python の仮想環境
  ├ .env               ← bot の設定（Git には入らない）
  ├ dashboard.env      ← ダッシュボードの設定（同上）
  ├ data/              ← SQLite 運用時の DB 置き場
  └ logs/              ← ログ
```

`.env`・`data/`・`logs/` は Git の管理外なので、デプロイ（`git reset --hard`）で
消えることはありません。

方法は2通り。どちらか1つでOKです。**Git を使える場合は方法B を推奨**します
（以後の更新が `git pull` だけで済み、GitHub Actions からの自動デプロイも使えます）。

### 方法A: 自分のPCからアップロードする（zipを持っている場合）

自分のPC側のターミナルで（VPSではなく手元のPCで）実行します。

```bash
# 手元PCで実行。zipをサーバーのホームに送る
$ scp club-bot.zip ubuntu@xxx.xxx.xxx.xxx:~/
```

送れたら、VPS側に戻って解凍・配置します。

```bash
# VPS側で実行
$ cd ~
$ sudo apt install unzip -y
$ unzip club-bot.zip          # club-bot/ というフォルダが展開される
$ mv club-bot ~/club-bot-app-tmp     # 名前が被らないよう一旦退避
$ mkdir -p ~/club-bot
$ mv ~/club-bot-app-tmp ~/club-bot/club-bot
$ ls ~/club-bot/club-bot           # bot.py などが見えればOK
```

> ※ zip の中身の構成によっては展開後のフォルダ名が異なります。
> 最終的に **`~/club-bot/club-bot/bot.py` が存在する**状態になっていれば正解です。

### 方法B: Git リポジトリから取得する（推奨）

`~/club-bot` そのものをクローン先にします（リポジトリの中に `club-bot/` という
コード用ディレクトリが含まれているため、これで上の配置になります）。

```bash
$ cd ~
$ rmdir club-bot 2>/dev/null      # 3-1 で作った空フォルダがあれば消す
$ git clone <リポジトリのURL> club-bot
$ ls ~/club-bot/club-bot          # bot.py などが見えればOK
```

## 3-3. Python の仮想環境を作って依存をインストール

仮想環境はコード本体と同じ `~/club-bot/club-bot` の中に作ります
（systemd のユニット定義もこの位置を指しています）。

```bash
$ cd ~/club-bot/club-bot
$ python3 -m venv venv
$ venv/bin/pip install --upgrade pip
$ venv/bin/pip install -r requirements.txt
```

エラーなく終われば準備完了です。

## 3-4. `.env`（設定ファイル）を作る

ひな形をコピーして編集します。

```bash
$ cp ~/club-bot/club-bot/.env.example ~/club-bot/.env
$ nano ~/club-bot/.env
```

`nano` はかんたんなテキストエディタです。矢印キーで移動し、値を書き込みます。
**最低限、次の3つを埋めれば起動できます。**

```
DISCORD_TOKEN=（準備Aで控えたトークン）
GUILD_ID=（準備Aで控えたサーバーID）
ENCRYPTION_KEY=（準備B-1 で生成した暗号鍵）
```

余裕があれば、チャンネルID・ロールID の項目も埋めます。
Todoist は `.env` ではなく、起動後に Discord 上で `/todoist-setup` を使って登録します（準備B-1）。
VPSでは**絶対パス**で書くのが安全です。おすすめの書き方：

```
DB_PATH=/home/ubuntu/club-bot/data/club.db
TZ=Asia/Tokyo
```

書き終えたら **Ctrl+O → Enter（保存）→ Ctrl+X（終了）**。

## 3-5. ログ・データ用フォルダを作る

systemd のユニット定義（`deploy/club-bot.service`・
`deploy/club-bot-dashboard.service`）は `ReadWritePaths` でこの2つを指しています。
**存在しないと `status=226/NAMESPACE` でサービスが起動できず、10秒ごとに
再起動を繰り返す**ので、常駐化の前に必ず作っておきます。

```bash
$ mkdir -p ~/club-bot/logs ~/club-bot/data
```

---

# 【STEP4】まず手動で起動して動作確認

いきなり常駐させる前に、手で起動してエラーが出ないか確認します。

> **Docker で動かす場合**: リポジトリルートの `docker-compose.yml` を使えば
> venv や systemd のセットアップ（STEP3 の一部・STEP5）を省略できます。
> `club-bot/.env` を用意して `docker compose up -d --build` を実行してください。
> DB（`club-bot/data/`）とログはホスト側に永続化されます。
> 以降はこの手順書の venv/systemd 版の説明として読み進めてください。

```bash
$ cd ~/club-bot/club-bot
$ venv/bin/python bot.py
```

- 「ログイン完了」「スラッシュコマンドを同期」などのログが出れば成功です。
- Discord 側で `/ping` を打って Pong が返るか、`/health` で連携状態を確認しましょう。
- 確認できたら **Ctrl+C** で一旦止めます（次の STEP5 で常駐させます）。

## 【STEP4+】Discord 上で `/setup` を実行して班を作成する

Bot が動いたら、Discord のサーバー上で**管理者が `/setup` を実行**します。

1. 設定状況の一覧（通知チャンネル・ログチャンネル・管理者ロール）が表示されます。
   未設定の項目はセレクトメニューから対話的に設定できます。
2. 「**班を一括作成**」ボタンを押し、班名をカンマ区切りで入力すると、
   班と対応する Discord ロールをまとめて作成できます
   （例: `設計班, 製造班, 広報班`）。
3. 班は**自動作成されません**。必ずこの手順か `/team-add` で作成してください。
   後からの追加・変更は `/team-add` `/team-remove` `/team-role` で行えます。

これで運用開始です。

> **エラーが出たら**：末尾の「トラブルシューティング」を確認してください。
> よくあるのは「必須設定が不足」（= `.env` の DISCORD_TOKEN / GUILD_ID 未設定）です。

---

# 【STEP5】systemd で 24 時間常駐させる

手動起動だとターミナルを閉じると止まってしまいます。
`systemd` に登録して、**サーバー起動時に自動開始・落ちても自動再起動**するようにします。

## 5-1. サービス定義ファイルを設置

配布物の `deploy/club-bot.service` をそのまま使えます（パスは `/home/ubuntu/club-bot/` 前提）。

```bash
$ sudo cp ~/club-bot/club-bot/deploy/club-bot.service /etc/systemd/system/club-bot.service
```

> **作業ユーザー名や配置場所を変えた人**は、中身を編集して合わせます。
> ```bash
> $ sudo nano /etc/systemd/system/club-bot.service
> ```
> `User=` `WorkingDirectory=` `ExecStart=` `EnvironmentFile=` `StandardOutput=` `StandardError=`
> の `ubuntu` やパスを、自分の環境に書き換えて保存してください。

## 5-2. 有効化して起動

```bash
$ sudo systemctl daemon-reload
$ sudo systemctl enable club-bot     # サーバー起動時に自動でONにする
$ sudo systemctl start club-bot      # 今すぐ起動
```

## 5-3. 動いているか確認

```bash
$ sudo systemctl status club-bot     # active (running) と緑色で出ればOK
```

ログをリアルタイムで見たいとき：

```bash
$ journalctl -u club-bot -f          # Ctrl+C で抜ける
```

## 5-4. よく使う操作

```bash
$ sudo systemctl restart club-bot    # 設定変更後などに再起動
$ sudo systemctl stop club-bot       # 停止
$ sudo systemctl status club-bot     # 状態確認
```

`.env` を変更したら、必ず `restart` してください。

## 5-5. ログのたまり過ぎを防ぐ（任意）

```bash
$ sudo cp ~/club-bot/club-bot/deploy/club-bot.logrotate /etc/logrotate.d/club-bot
```

これでログファイルが自動で日ごとに整理・圧縮されます。

---

# 【STEP6】バックアップと日常メンテ

- **データのバックアップ**：
  - SQLite 運用: `~/club-bot/data/club.db` を定期的にコピー保管。
    ```bash
    $ cp ~/club-bot/data/club.db ~/club-bot/backup_$(date +%Y%m%d).db
    ```
  - PostgreSQL 運用: `pg_dump` で定期的に取得（手順は [`archive/NOCODB.md`](archive/NOCODB.md) 5章）。
- **タスクの控え**：週1回 Discord で `/report export-tasks` を実行して CSV を保存。
- **状態チェック**：Discord で `/health`、サーバーで `sudo systemctl status club-bot`。

---

# 【STEP6・任意】Web ダッシュボードを公開する

ブラウザから表形式でデータを閲覧・編集できる Web ダッシュボードを
公開できます（**任意**。動かさなくても bot は通常どおり動きます）。

必要なもの: ドメイン1つ（例 `dashboard.example.com`）と、80/443 の開放。

手順は [`DASHBOARD_SETUP.md`](DASHBOARD_SETUP.md) にまとめています
（Discord Developer Portal の OAuth2 設定 → 依存インストール → 設定ファイル →
動作確認 → DNS → Caddy で HTTPS → systemd 常駐 → ログイン確認）。

---

# 【任意】引き継ぎ資料を使う

フォーラムの投稿から班ごとの引き継ぎ資料（Word）を作り、Google Drive（運営者のマイドライブのフォルダ）に保存する機能です。
**既定は無効**で、使わないなら何もしなくて構いません（特権インテントも要求しません）。
使い方は [`GUIDE.md`](GUIDE.md) の 4.9、コマンドは [`OPERATION.md`](OPERATION.md) の 2 章を参照してください。

> **有効にすると**: Bot 全体（導入している全サーバー）が MESSAGE CONTENT 特権インテントを持ちます。
> 本文を保存するのは各サーバーの管理者が登録したフォーラムだけですが、**100 サーバーを超えて運営する場合は、
> Discord の審査でこのインテントの用途を説明する必要があります**。また要約のため、投稿の本文などが
> **Anthropic の Claude API に送られます**。導入するサークルへ、先に [プライバシーポリシー](PRIVACY.md) を案内してください。
> 本番で有効にするかどうかは運営者の判断です（理由は [ADR 0040](adr/0040-handover-message-content-opt-in.md)）。

## H-1. Developer Portal で MESSAGE CONTENT INTENT を ON にする

[Discord Developer Portal](https://discord.com/developers/applications) → アプリ → 「**Bot**」→
「**Privileged Gateway Intents**」で **MESSAGE CONTENT INTENT** を ON にして保存します。
**必ず先に ON にしてください。** ON にしないまま `HANDOVER_ENABLED=true` で起動すると、Discord が接続を拒否し
（discord.py の `PrivilegedIntentsRequired`。実機では確かめていません）、Bot はログインできず、
導入している全サーバーで止まります。起動に失敗したら、まず Developer Portal の設定を確かめてください。

## H-2. 依存と環境変数

1. 依存を入れ直します（`pip install -r requirements.txt`。Word・画像・Claude API・Google Drive 用のライブラリが入ります。
   これらは機能を使うときだけ読み込まれます）
2. 保存先のフォルダを作り、bot を動かすユーザーが書けるようにします（既定は `/var/lib/acm_bot/handover`。
   `HANDOVER_STORAGE_DIR` で変えられます）
3. `.env` に次を書きます（一覧と既定値は `.env.example` の「引き継ぎ資料」の節）。**実際の値は `.env` にだけ書き、リポジトリへコミットしません**

   | 変数 | 内容 |
   |---|---|
   | `HANDOVER_ENABLED` | `true` で有効 |
   | `ANTHROPIC_API_KEY` | [Anthropic Console](https://console.anthropic.com/) で発行した API キー |
   | `HANDOVER_GOOGLE_OAUTH_TOKEN_FILE` | Google Drive の OAuth トークンファイル（JSON）のパス（H-3 で作ります）。権限は所有者だけが読める（`chmod 600`）に |
   | `HANDOVER_STORAGE_DIR` ほか | 任意。月の費用の上限（`HANDOVER_MONTHLY_BUDGET_USD`、既定 50 ドル）など |

## H-3. Google Drive の OAuth トークンと保存先フォルダを用意する

保存は、Bot が**運営者本人として**運営者のマイドライブへ行います（理由は [ADR 0041](adr/0041-handover-mydrive-oauth.md)。
共有ドライブは個人の Google アカウントでは作れないため使いません）。

1. [Google Cloud Console](https://console.cloud.google.com/) でプロジェクトを選び、**Google Drive API を有効**にします
2. 「OAuth 同意画面」を設定し、「認証情報」で **OAuth クライアント ID（種類: デスクトップアプリ）** を作って、
   クライアントの JSON をダウンロードします（この JSON 自体は Bot には渡しません）
3. Bot を動かすマシンで、一度だけ同意フローを実行してトークン JSON を作ります。
   同意用のライブラリはこの場限りなので、その場で追加します

   ```bash
   pip install google-auth-oauthlib
   python3 - <<'PY'
   from google_auth_oauthlib.flow import InstalledAppFlow
   flow = InstalledAppFlow.from_client_secrets_file(
       "ダウンロードしたクライアント JSON のパス",
       ["https://www.googleapis.com/auth/drive"],
   )
   creds = flow.run_console()  # 表示される URL をブラウザで開き、運営者の Google アカウントで同意する
   open("handover_oauth_token.json", "w").write(creds.to_json())
   PY
   chmod 600 handover_oauth_token.json
   ```

   スコープは Drive 全体です（運営者が作った保存先フォルダを Bot が探すために必要です。
   同意画面で対象を確かめてください）。
   トークン JSON はアカウントへのアクセス権そのものなので、**リポジトリにコミットせず**、
   パスを `.env` の `HANDOVER_GOOGLE_OAUTH_TOKEN_FILE` に書きます
4. 運営者のマイドライブに、資料の保存先ルートフォルダ（例:「引き継ぎ資料」）を作ります。
   班ごとのフォルダは Bot が自動で作ります。そのフォルダの ID（フォルダを開いた URL の末尾の英数字）を、
   各サークルの管理者が `/handover setup` に入力します。
   **保存先は運営者のマイドライブなので、別のサークルの管理者が他人のフォルダ ID を入れると、
   運営者のドライブのそのフォルダへ書けてしまいます。** 各サークルの管理者には、運営者が案内した
   フォルダ ID を確認してもらってください

> サークル内での共有は、この保存先フォルダから先の段（例: 大学の Box への定期コピー）で担います。
> 転送の設定は Bot の外の話なので、この手順書には含めていません（ADR 0041 を参照）。

## H-4. 費用の上限を二重にかける

- Bot は月の費用の概算が `HANDOVER_MONTHLY_BUDGET_USD` に達すると、summary モードを止めます
  （80% で運営者に DM）。ただしこれは使ったトークン数からの**概算**です
- **Anthropic Console の利用上限（Spend limit）も同額にしてください。** 実際の請求の上限は Console 側が守ります

## H-5. 起動して `/handover setup`

1. bot を再起動します（`sudo systemctl restart club-bot.service`）。Discord で `/handover` が出ることを確かめます（反映に時間がかかることがあります）
2. 各サーバーの管理者が、Discord で `/handover setup forum:<フォーラム>` を実行し、タグと班の対応と
   Google Drive の保存先を設定します
3. `/handover sync` → `/handover build team:<班> mode:raw` の順で、まず LLM を使わない raw モードで動作を確かめるのがおすすめです

> 実際の Discord・Claude API・Google Drive に接続しての動作確認は、この手順書を書いた時点では行っていません。
> 初回は小さなフォーラムで試してください。

**無効に戻すとき**: `HANDOVER_ENABLED` を外して再起動します。MESSAGE CONTENT INTENT も OFF に戻せます。
保存済みのデータとファイルは残ります（サーバーごとの削除は [OPERATION.md](OPERATION.md) の「データの削除」）。

---

# トラブルシューティング

| 症状 | 確認すること |
|---|---|
| 起動時「必須設定が不足しています」 | `~/club-bot/.env` の `DISCORD_TOKEN` と `GUILD_ID` が埋まっているか |
| スラッシュコマンドが Discord に出ない | 招待時に `applications.commands` を付けたか / コマンドはグローバル登録のため反映に最大1時間程度かかることがある（Ctrl+R でクライアント再起動も試す） |
| メンバー一覧が取れない | Developer Portal で **SERVER MEMBERS INTENT** が ON か |
| 投票のリアクションが反映されない | Bot に **Add Reactions** / **Read Message History** 権限があるか（引き継ぎ資料の機能を使わないなら MESSAGE CONTENT INTENT は不要。OFF のままで正常です） |
| `/schedule create` で「投稿できません（不足: …）」と出る | 投稿先のチャンネルで Bot の **View Channels** / **Send Messages**（スレッドでは **Send Messages in Threads**）/ **Embed Links** のどれかが拒否されていないか（チャンネルごとの権限の上書きも確認） |
| `/health` で Todoist が「未登録」 | そのサーバーで `/todoist-setup` を実行したか。`ENCRYPTION_KEY` が `.env` に正しく設定されているか |
| `sudo systemctl status` が failed | `journalctl -u club-bot -e` で赤いエラー行を確認。多くは `.env` かパスのミス |
| SSHで接続できない | IPアドレス/ユーザー名/パスワード、さくらの「パケットフィルタ」でSSH(22)が許可されているか |
| `pip install` が失敗する | `sudo apt install python3-venv python3-pip -y` を先に実行したか |

困ったときは、まず `journalctl -u club-bot -e` の**最後のエラー行**を読むのが近道です。
その内容を「トラブルシューティング」表と照らし合わせてください。

---

## 参考リンク

- [さくらのVPS 公式](https://vps.sakura.ad.jp/) / [料金・仕様一覧](https://vps.sakura.ad.jp/specification/)
- [さくらのVPS マニュアル（Ubuntuインストール）](https://manual.sakura.ad.jp/vps/os-reinstall/iso-install/ubuntu.html)
- [さくらのVPS マニュアル（パケットフィルター）](https://manual.sakura.ad.jp/vps/network/packetfilter.html)
- [Discord Developer Portal](https://discord.com/developers/applications)
