# worldRobotNews — 多言語 RSS Podcast Generator

複数の言語からなる最新のニュース（AI、技術、自動車など）を RSS から自動収集・日本語で要約・音声化して、GitHub Pages 上で Podcast として配信するシステムです。RSS と Gemini Grounding Search を活用した自動メンテナンス機能を備えています。

サンプルとしてロボット関連のニュースを集めた Podcast、[朝刊ワールドロボットニュース](https://tasopen.github.io/worldRobotNews/index.html) を公開しています：

## 🏗 アーキテクチャ

```
毎朝 5:22 JST
    │
    ├─ cron-job.org ──→ workflow_dispatch（正確な時刻で起動）
    └─ GitHub cron  ──→ schedule '52 20 * * *'（05:52 JST・遅延するが保険として残す）
    │
    ├─ 同日エピソード存在チェック（feed.xml を grep）
    │     既にあれば全ステップを skip（二重生成を防止）
    │     schedule が 05:30 JST より前に届いた場合は前日分の遅延到着とみなし skip
    │
    ├─ backfill_srts.py → Releases から直近 dedupe_days 日分の SRT を復元
    │
    ├─ @scout    agents/scout.py   → 多言語 RSS (日・中・英) → 上位 7 記事
    │                                 [timing] ログ
    │
    ├─ @editor   agents/editor.py  → Gemini 3 Flash → カテゴリ別・動的台本生成
    │                                 API timeout: 120s / retry: max 3
    │                                 [timing] / [editor] ログ
    │
    ├─ @voice    agents/voice.py   → Gemini TTS → MP3 & SRT (字幕)
    │                                 tts_style を speech_metadata.style で指定
    │                                 API timeout: 120s / retry: max 3
    │                                 segment単位の [timing] / [voice] ログ
    │
    ├─ @android  agents/android.py → Podcast RSS (feed.xml) 更新
    │                                 [timing] ログ
    │
    └─ archive_episode.py → MP3/SRT を GitHub Releases へ退避
                            → feed.xml の URL 差し替え → コミット
                       │
毎週日曜 12:00 JST
    └─ @maintenance scripts/maintain_feeds.py → Gemini Grounding Search
                                             → 生存確認・URL復旧・新規発見
```

### スケジュール遅延への対策

GitHub Actions の `schedule` イベントは、負荷が高い時間帯（特に毎時 0 分）に大幅遅延します。実測では `0 19 * * *`（04:00 JST）の予定が **139〜414 分遅れ**（平均 235 分）で起動していました。

対策として二段構えにしています。

1. **cron-job.org から `workflow_dispatch` を叩く**（主系・時刻が正確・05:22 JST）
2. **GitHub cron を `52 20 * * *`（05:52 JST）で残す**（副系・毎時 0 分を回避）

主系と副系が同時刻に重ならないよう 30 分ずらしています。両方が発火しても、`concurrency: daily-podcast` による直列化と同日チェックで **1 日 1 エピソード**に収まります。

さらに、前日分の `schedule` が大幅に遅れて深夜（05:30 JST より前）に到着するケースがあるため、`schedule` イベントが 05:30 JST より前に届いた場合はガードステップで skip します（`workflow_dispatch` は時刻に関係なく実行）。これにより、遅延した前日分が主系より先に当日分を生成してしまうのを防ぎます。

## ⚙️ 独自の内容に変える手順

このテンプレートは、設定ファイルを書き換えるだけで別ジャンルの Podcast に流用できます。新しいテーマで使うときは、以下の順で変更すると手戻りが少なくなります。

1. **配信名と公開URLを決める**
   - GitHub リポジトリ名を変える場合は、この段階で変更
   - `config/podcast_meta.yml` の `base_url` を `https://<GitHubユーザー名>.github.io/<リポジトリ名>` に更新
   - `scripts/publish_to_github.py` は現在の Git 情報から owner/repo を自動判定するので、通常は追加修正不要
2. **番組メタ情報を変える**
   - `config/podcast_meta.yml` の `title`, `short_title`, `description`, `author`, `category` を更新
   - Apple Podcasts / Spotify 向けに `name` と `email` を設定すると、RSS に `itunes:owner` と `atom:link rel="self"` が入る
   - `prompt_persona`, `prompt_greeting` を新テーマ向けの語り口に合わせる
   - `tts_style` を新しい番組の話し方に合わせて書き換える（必須。空だと音声合成が失敗します）
   - 配信先URLが変わったら、既存の `docs/feed.xml` と `docs/index.html` は再生成される前提で扱う
3. **ニュースソースを入れ替える**
   - `config/sources.yml` の `keywords` を対象テーマ向けに変更
   - `rss_feeds` を収集したい媒体に入れ替える
4. **見た目を差し替える**
   - `docs/podcast_cover.jpg` を新しいカバー画像に差し替える
   - 推奨サイズは 1400x1400px、500KB 以下
5. **動作確認する**
   - `uv run python scripts/run_pipeline.py` を実行
   - 生成された `docs/feed.xml` と `docs/index.html` を確認
   - 問題なければ GitHub Pages と Podcast アプリで購読テスト

補足:
- `pyproject.toml` の `name` は Python プロジェクト名です。リポジトリ名と一致していなくても動作はしますが、配布名や環境表示も揃えたい場合は変更してください。
- `pyproject.toml` の `name` を変えた場合は `uv sync` または `uv lock` をやり直すのが安全です。

## 🔑 必要な Secrets

GitHub リポジトリの Settings → Secrets and variables → Actions に登録：

| 名前 | 取得元 | 役割 |
|------|--------|------|
| `GEMINI_API_KEY` | [Google AI Studio](https://aistudio.google.com/apikey) | 台本生成, 音声合成, Grounding Search |

## ⚙️ セットアップ

1. このリポジトリを fork / clone
2. `config/podcast_meta.yml` の `base_url` を自分の GitHub Pages URL に変更
3. GitHub Secrets (`GEMINI_API_KEY`) を設定
4. リポジトリの Settings → Pages → Source を `docs/` フォルダに設定
5. Actions タブから `daily_podcast.yml` を手動実行してテスト

## 🛠 フィード自動メンテナンス

`scripts/maintain_feeds.py` は以下の機能を提供します：
- **生存確認**: 応答がないフィードを検知（3回連続で自動削除）
- **自動修復**: URL が変わった場合、Gemini Grounding Search で新しいアドレスを検索・更新
- **自動発見**: 人気の RSS フィードを Grounding Search で定期的に検索し、リストに追加

## ✍️ エディタープロンプトの使い方

台本生成は、[config/podcast_meta.yml](config/podcast_meta.yml) の `editor_prompt_template` で定義したプロンプトをもとに行います。`agents/editor.py` では、このテンプレートが見つからない場合に備えてフォールバック用の既定プロンプトを持っています。

- 主要な調整ポイントは `prompt_persona`、`prompt_greeting`、`tts_model`、`tts_style`、`short_title` などです。
- 文章のトーン、見出しの長さ、ふりがなルール、記事の並び順などは、このテンプレート内で制御できます。
- 新しいテーマに切り替えるときは、まず `editor_prompt_template` を編集して、読み上げ方針や用語ルールを合わせるのがおすすめです。
- ふりがなについては、括弧は読みのためだけに使い、括弧内はひらがな・カタカナの単純な読みのみとするルールを明示すると、音声化時のノイズを減らせます。

## � 臨時メッセージ（お知らせ）

[config/announcements.yml](config/announcements.yml) に放送日を指定して文言を登録すると、その日のエピソードだけ Greeting の直後に読み上げられます。

```
Greeting → 臨時メッセージ → ニュースのヘッドライン → 本文
```

```yaml
announcements:
  - date: 2026-11-21
    text: "ごめんなさい。昨日11月20日、間違えて2回配信してしまいました。配信の仕組みを直したので、今日以降は大丈夫なはずです。それでは、本日のニュース。"
    enabled: true
```

- `date` は日本時間の `YYYY-MM-DD`。**その日のみ**有効です。
- `enabled: false` で一時停止できます（省略時は `true`）。
- 過去日付のエントリは自動的に無視されるため、削除し忘れても実害はありません。
- 同日に複数件ある場合は、上から順に連結して読み上げます。
- 文言は LLM を通さず一字一句そのまま音声化されます。TTS に直接渡るため、括弧はふりがな以外に使わず、英語・略語・記号を避けて句点で終えてください。
- この文言は音声と SRT にのみ含まれ、フィードの `description` は汚しません。

## 🎙 TTS の設定（`tts_style` / ふりがな / ログ）

音声合成の挙動は `config/podcast_meta.yml` の以下のキーで制御します。

| キー | 既定 | 説明 |
|------|------|------|
| `tts_style` | （必須） | 話し方・ペルソナの指示。台本本文とは別に `speech_metadata.style` として API に渡します。空だと `ValueError` で失敗します。 |
| `furigana_conversion` | `true` | `true` のとき、音声合成前に「名称（よみ）」を読みへ置き換えます。`false` なら括弧付きの原文をそのまま渡します。 |
| `log_tts_input` | `false` | `true` のとき、TTS に送信した style と台本全文を `----- TTS PROMPT BEGIN/END -----` で囲んでログ出力します（ログ量が増えるため通常は `false` 推奨）。 |

- 台本本文は `text` にそのまま渡し、ペルソナ指示は `speech_metadata.style` に分離しています（`agents/voice.py` の `_build_tts_contents`）。
- `--debug` を付けると、実際に送信する style と台本を `<mp3>.tts_prompt.txt` に保存します。

## 🔁 既存エピソードの再生成

公開済みエピソードの音声だけを作り直したい場合は `scripts/regenerate_episode.py` を使います。SRT からテキストを読み、TTS で再合成して MP3 と SRT を上書きし、`feed.xml` の `enclosure length` と `itunes:duration` を更新します（`guid` / `pubDate` / ファイル名は変えないため、購読者には同一エピソードとして届きます）。

```bash
# SRT を指定して再生成（announcements.yml の当日分も先頭に挿入される）
uv run python scripts/regenerate_episode.py docs/episodes/2026-12-18_052238.srt

# オプション
#   --no-announcements   臨時メッセージを挿入しない
#   --date YYYY-MM-DD    使用する announcements の日付を明示（既定は SRT ファイル名の日付）
#   --debug              PCM や送信プロンプトを保存
```

- 言語チェック（Gemini）で日本語以外と判定されたセグメントは最大 3 回まで再試行します。
- 再生成後は MP3/SRT を Releases の該当アセットへ `gh release upload episodes-YYYY-MM <files> --clobber` で差し替え、`feed.xml` をコミットして Pages ビルドを確認します。
- ローカルで実行する場合は `uv run python ...`（または `.venv\Scripts\python.exe`）を使ってください。素の `python` は依存パッケージの無いシステム Python に解決されることがあります。

## ✅ テスト

```bash
uv run python -m unittest tests.test_announcements tests.test_voice tests.test_scout -v
```

`tests/` には `__init__.py` が無いため、`unittest discover -s tests` ではなくモジュール名を直接指定して実行します。

## �📱 アプリでの購読

Podcast アプリ（AntennaPod, Apple Podcasts 等）を開き、以下の URL を登録：
```
https://<あなたのユーザー名>.github.io/<あなたのリポジトリ名>/feed.xml
```

## 📦 依存関係・環境構築

[uv](https://docs.astral.sh/uv/) を使用します。

```bash
# 依存パッケージのインストール
uv sync

# パイプラインの手動実行
uv run python scripts/run_pipeline.py

# フィードメンテナンスの手動実行
uv run python scripts/maintain_feeds.py --auto-add
```

## 🛠 開発とデバッグ

### デバッグモードの利用
パイプライン実行時に `--debug` フラグを付けることで、デバッグ情報が出力され、中間データが保存されます。

```bash
uv run python scripts/run_pipeline.py --debug
```

- **PCMデータの保存**: `docs/episodes/` 内に、TTSから返された生の音声データ (`.pcm`) が保存されます。音声品質の確認に利用できます。
- **詳細なエラーログ**: APIレスポンスの詳細（finish_reason や安全しきい値の状態など）が出力されます。

### 最近の改善点
- **TTS ペルソナを `speech_metadata.style` へ移行**: 台本本文にペルソナ指示を混ぜる方式をやめ、`config/podcast_meta.yml` の `tts_style` を `speech_metadata.style` として渡す方式に変更（`agents/voice.py` の `_build_tts_contents`）。指示文の読み上げ漏れを防ぎます。
- **ふりがな変換の ON/OFF**: `furigana_conversion` で音声合成前の「名称（よみ）」置換を切り替え可能に（worldRobotNews は `false` 運用）。
- **TTS プロンプトのログ出力**: `log_tts_input: true` で送信した style と台本全文をログに残せるように（既定 `false`）。
- **既存エピソードの再生成**: `scripts/regenerate_episode.py` が `--date` / `--no-announcements` / `--debug` に対応し、`announcements.yml` の当日分を先頭に挿入して再生成できるように。
- **パイプライン安定化 (3段階防御)**:
  - **実行時間ログ**: 全セクション（@scout, @editor, @voice, @android）とVoice各segmentの実行時間を `[timing]` / `[voice]` ログで出力。どこで時間を消費しているか特定可能。
  - **GitHub Actions タイムアウト**: `Run pipeline` ステップに `timeout-minutes: 60` を設定。長時間のハングを防止。
  - **API タイムアウト・リトライ**: Gemini API 呼び出しに120秒のタイムアウトと最大3回のリトライ（指数バックオフ+jitter）を実装。一時的なAPI障害を自動回復。恒久的エラー（400系）は即時失敗。
- エディタープロンプトでは、括弧はふりがな表示にのみ使用し、括弧内はひらがな・カタカナの単純な読みだけにするルールを明示しました。
- 音声合成前のテキスト整形では、1文に複数の括弧付き表記があっても、前後の文脈を巻き込まずに各ふりがなを処理するようにしました。

### 便利な環境変数
ローカルでの開発・テスト時に以下の環境変数を設定することで、動作をカスタマイズできます。

- `GEMINI_API_KEY`: 必須。
- `TEST_OUTPUT_PATH`: 出力先（通常は `docs/`）を一時的に別の場所に変更したい場合に使用します。

> ffmpeg が必要です。GitHub Actions には標準搭載されています。
