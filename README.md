# GijirokuStudio（議事録スタジオ）

リモート会議を **音声（MP3）＋ 画面スライド（JPEG）＋ 文字起こし** で記録し、話者を分けた **議事録（Markdown / HTML / DOCX）** を生成する Windows 向けデスクトップアプリです。既定ではすべてローカルで動作し、会議音声が外部に送信されることはありません。

---

## ✨ 主な機能

- **リアルタイム MP3 録音** — スピーカー（ループバック）・マイクを複数同時録音し ffmpeg で MP3 エンコード
- **話者分離** — マイク＝自分 / スピーカー＝相手 として役割別トラックを記録し、議事録に「自分 / 相手」を付与（diarization モデル不要）
- **スライド自動キャプチャ** — 5秒ごとに画面変化（dHash）を検知し、切り替わった瞬間だけ JPEG で保存。手動キャプチャも可能
- **キャプチャ範囲の指定** — ドラッグで資料領域だけを切り出し。誤検知が減り、OCR 精度とファイルサイズも改善
- **⭐ マーカー** — 会議中に「今の重要」をワンボタン／グローバルホットキーで記録。議事録でハイライトされ、AI要約でも優先される
- **リアルタイム文字起こし（高負荷モード）** — 高速なReazonSpeech（日英）・高精度日本語ASR（Haas/Parakeet）・faster-whisper を選択可能
- **リアルタイム話者分離** — マイクとスピーカーを別々に認識し、暫定字幕から最終HTMLまで「自分 / 相手」を維持
- **英語→日本語のローカル字幕翻訳** — 日英の自動判定を維持し、英語の確定字幕だけを翻訳。横長GUIの左列に原文、右列に日本語訳と日本語の発言を、同じ時刻・話者・順序で表示
- **議事録の自動生成（後処理）** — 高速ASR（日英）・高精度日本語ASR（Haas）・Whisper から選択して再文字起こし → スライドOCR → AI要約 → Markdown / HTML / DOCX 出力
- **AI要約** — サマリ・決定事項・アクションアイテム（担当／期限）・未決事項を抽出。Ollama（ローカル完結）または Claude API を選択
- **スライドOCR** — Windows 内蔵の日本語 OCR でスライドの文字を抽出。音声で拾えない数値・固有名詞を補完（既定 OFF）
- **記録一覧ブラウザ** — 過去の記録を一覧・全文検索し、その場で再後処理
- **用語辞書（glossary.csv）** — 固有名詞の誤認識を正しい表記に寄せる

---

## 🖥️ 動作環境

- Windows 10 / 11
- Python 3.14
- FFmpeg（`SETUP.bat` がプロジェクト直下に自動導入）
- マイク・スピーカーが利用可能なオーディオ環境

---

## ソースコードの配置

アプリの実装は `src/gijiroku/` にまとめ、機能ごとに管理します。

```text
src/
  main.py                   GUI・CLIの起動口
  setup_fast_asr.py          音声認識モデルの導入
  gijiroku/
    gui.py                  録音画面・録音セッションの制御
    paths.py                ファイルの保存先・共通の名前
    settings.py             設定・用語辞書の読み込み
    audio/
      capture_worker.py     機器ごとの録音・再接続用の子プロセス
      clock.py              音声の取得時刻・プロセス間で渡すデータ
      pipeline.py           時刻合わせ・エコー除去・音声の混合
    asr/                    リアルタイム音声認識・句読点・重複抑制
    postprocess/            文字起こし・OCR・要約・議事録の出力
tests/                    自動テスト
docs/                     仕様書・実機検証手順
```

起動は `python src/main.py` です。音声の子プロセスは `src/` を作業フォルダとして
`python -m gijiroku.audio.capture_worker` でアプリから起動します。
`ffmpeg.exe`、`models/`、`settings.json`、`glossary.csv`、会議フォルダは
プロジェクト直下に置きます。

テストはプロジェクト直下で実行します。

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -t . -v
```

---

## 📦 セットアップ

初期導入は、プロジェクト直下の **`SETUP.bat` をダブルクリック**してください。
Python 3.14 の64bit版が必要です。`SETUP.bat` は動作する `ffmpeg.exe` がプロジェクト直下にあれば再利用し、必要な場合は Windows 用 FFmpeg をダウンロードして検証・配置します。
初回はインターネットに接続し、完了するまでウィンドウを閉じずに待ってください。

Pipenvでの `.venv` の作成、`Pipfile.lock` の `default`・`local` に固定した実行用ライブラリ、日英文字起こしモデル、
省電力のElanMT-tiny英日翻訳モデル、高精度日本語文字起こしモデル（Haas）を順に導入します。既存の仮想環境と導入済みモデルは再利用します。
翻訳モデルの変換用PyTorch・TransformersやHaasの変換用ONNXライブラリは一時環境だけで使い、終了後に削除します。
エラー時はその段階で停止し、内容を表示します。完了後は `RUN_EXE.bat` で起動してください。
コマンドから終了待ちを省略する場合は `SETUP.bat --no-pause` を使えます。

### 高精度日本語文字起こし（Haas-ja v1.5: speech.cpp 内蔵 / ONNX）

#### 1. speech.cpp 組み込み版（推奨・Vulkan GPU / CPU 対応・カスタム語彙対応）

`python src/setup_speech_cpp.py` は [nyosegawa/speech.cpp](https://github.com/nyosegawa/speech.cpp)（Windows x64 Vulkan 版の `speech.dll` 一式）と
[sakasegawa/Haas-ja-v1.5-GGUF](https://huggingface.co/sakasegawa/Haas-ja-v1.5-GGUF)（既定 `Q4_K` 約 379MB、SHA-256 検証済み）を `models/fast_ja_en/speech_cpp/` に導入します。
GijirokuStudio から `ctypes` でインプロセス呼び出しするため外部サーバーは不要で、以下が有効になります。

- **Vulkan（GPU / 内蔵 GPU）アクセラレーション**（CPU 負荷を抑えて高速推論、非対応時は自動で CPU へフォールバック）
- **`Haas実行デバイス` 設定**: `自動（Vulkan GPU優先）` / `内蔵GPU優先（Vulkan iGPU）` / `CPUのみ`
- **用語辞書（`glossary.csv`）の推論時ブースト**: `表記=読み` を Haas のカスタム語彙（`keywords`）として直接渡せます

#### 2. ONNX 4bit 版（フォールバック・CPU 専用）

`python src/setup_haas_asr.py` は [StudioYebisu-ship-it/Haas-ja-v1.5-Ternary-4bit](https://huggingface.co/StudioYebisu-ship-it/Haas-ja-v1.5-Ternary-4bit)
（Apache-2.0）の4bit重み（約323MB、リビジョンとSHA-256を固定）をダウンロードし、
一時環境（numpy + onnx のみ）で ONNX に無劣化変換して `models/fast_ja_en/haas-ja-v1.5-q4-onnx/` に置きます。
`speech.cpp` が未導入の環境では自動でこちらが使われます。

- **後処理**: 設定の「後処理ASR」で「高精度 日本語（Haas）/英語（Parakeet）」を選択（CLIは `--postprocess-backend haas_ja`）。
  日本語は Haas、英語は Parakeet で認識します。
- **リアルタイム（直接 Haas・確定のみ高精度）**: 設定の「リアルタイムASR」で「高精度 日本語（Haas・確定のみ）/英語（Parakeet）」を選択。
  途中字幕を省いて確定認識に集中させ、文脈区間（無音 0.5秒・最大 15秒）＋前後マージン付きで高精度に日本語の確定字幕を表示します（英語は Parakeet）。
  「Haas認識スタイル」で **整文（フィラー除去・読みやすい）**（既定）と **逐語** を切り替えられます。
- **リアルタイム（ReazonSpeech + Haas 清書）**: リアルタイムASRは「高速 日本語/英語（ReazonSpeech）」のまま、
  「日本語の清書（確定後の補正）に高精度なHaasを使う」をONにすると、途中字幕・最初の確定字幕は
  高速な ReazonSpeech、発話の切れ目の清書だけを Haas で置き換えます。

```powershell
# 推奨: speech.cpp 組み込み版（既定 Q4_K 約379MB・Vulkan GPU / CPU・カスタム語彙対応）
python src/setup_speech_cpp.py
# さらに高精度な Q8_0（約684MB）を選ぶ場合
python src/setup_speech_cpp.py --quant q8_0 --force
```

手動で導入する場合:

```bash
# 1) 仮想環境を作成して依存パッケージをインストール
python -m pipenv --python 3.14
pipenv sync --categories "default local preview" # 録音・ローカルASR・翻訳・会議プレビューを導入
```

pip を直接使う場合は `python -m pip install -r requirements.txt` で録音・文字起こし・
英日翻訳の実行用ライブラリを導入できます。モデルファイルは下記のセットアップで別途導入します。
DOCX出力・OCRフォールバック・Claude要約の依存は必要な場合のみ追加してください。


主な依存パッケージ: `mss`, `pillow`, `imagehash`, `pyaudiowpatch`, `sounddevice`, `numpy`, `scipy`, `faster-whisper`

高速な日本語／英語文字起こしを初回セットアップする場合（リアルタイム・後処理共通）:

```powershell
.venv\Scripts\python.exe src/setup_fast_asr.py
```

CPU向けの `sherpa-onnx`、日本語ReazonSpeech、英語Parakeet、日英言語判定、
日本語句読点復元、Silero VADを `models/fast_ja_en/` に導入します。発話中の
途中字幕は日本語・英語ともに1秒間隔で更新します。未処理の音声が1秒以上たまると、
二段パス補正を録音後に回します。既定の「途中＋確定」では、未処理音声が3秒以上あり、1秒ごとの確認で遅れが
減っていなければ、途中字幕を休み、発言ごとの確定字幕を表示します。遅れが1.5秒以下に
戻ると途中字幕、0.5秒以下に戻ると通常の補正を再開します。保留した発話は停止・保存時に
自動で補正し、話者と発話時刻を保って最終稿に反映します。従来のfaster-whisperへは
「設定 → 設定を開く」から戻せます。

英語→日本語のローカル字幕翻訳を使う場合は、一度だけ翻訳モデルを導入します。

```powershell
.venv\Scripts\python.exe src/setup_translation.py
# 標準のFuguMTも使う場合:
.venv\Scripts\python.exe src/setup_translation.py --model fugumt
```

既定は省電力向けのElanMT-tinyです。ElanMT-tiny と FuguMT は INT8 で
`models/translation_en_ja/` に保存します。導入時だけネット接続とPyTorch・Transformersが
必要です。変換用ライブラリは一時環境に導入し、完了・失敗時に削除します。
アプリの実行環境には残りません。会議中はCTranslate2・SentencePiece・sacremosesでローカル処理します。

PLaMo 3 Translate を使う場合は、Windows 版 Ollama をインストールして起動します。[Ollama ダウンロード](https://ollama.com/download/windows)

容量を抑えたい場合は 0.8B を選べます。2B はより大きく、開発元の英日翻訳評価で 0.8B より高いスコアを記録しています。[公式の評価・サイズ比較](https://huggingface.co/pfnet/plamo-3-translate-0.8b-GGUF#model-list)

プロジェクトのフォルダーで、使うサイズのコマンドを実行してください。公式 GGUF の Q4_K_M 版を Ollama のモデル保存先にダウンロードします。

```powershell
# 0.8B（約0.57 GB）
.\.venv\Scripts\python.exe src/setup_translation.py --model plamo-3-translate-0.8b
# 2B（約1.81 GB）
.\.venv\Scripts\python.exe src/setup_translation.py --model plamo-3-translate-2b
```

「設定 → 設定を開く」の「翻訳モデル」で導入したサイズを選び、保存します。会議中は Ollama を起動しておいてください。英語の確定字幕が同じ PC の Ollama（`127.0.0.1:11434`）で日本語に翻訳されます。配布ファイル、評価結果、利用条件は各モデルカードに記載されています。[0.8B モデルカード](https://huggingface.co/pfnet/plamo-3-translate-0.8b-GGUF)・[2B モデルカード](https://huggingface.co/pfnet/plamo-3-translate-2b-GGUF)

翻訳は起動時OFFです。左の操作欄にある「英語 → 日本語の翻訳を使う」にチェックを入れると、
以後の英語の確定字幕を翻訳します。録音中も切り替えられます。チェックを外すと新しい翻訳と待機中の翻訳を停止します。
処理中の一文は完了する場合があります。OFFでは日本語表示欄を隠し、原文欄を広く表示します。
ONにした後の日本語の発言は、訳文との前後関係が分かるよう右にもそのまま表示します。
「設定 → 設定を開く」で翻訳モデルを選べます。モデル変更は次の録音から反映します。
`settings.json` の `translation_threads`（既定1）でCPUスレッド数も指定できます。

横長GUIは左が操作欄、中央が原文、右が日本語表示です。日本語の確定発言は右にもそのまま表示し、
英語の確定発言だけ翻訳します。左右の時刻と話者は共通です。翻訳待ちの行をその場で置き換えるため、
後続の日本語発言との順序も維持します。暫定字幕と再認識による補正字幕は原文欄に表示し、再翻訳しません。
英語の確定原文と訳文は会議フォルダの `translation_en_ja.txt` / `translation_en_ja.jsonl` に保存します。
未導入・翻訳失敗・翻訳待ち上限の場合も録音と原文保存を継続し、画面に警告を表示します。

任意の追加パッケージ（使う機能に応じて）:

| パッケージ | 必要になる場面 |
|---|---|
| `anthropic` | AI要約で `summary_provider="claude"` を選ぶ場合 |
| `python-docx` | DOCX 出力（`export_docx=true`）を使う場合 |
| `rapidocr-onnxruntime` | OCR のフォールバック。Windows 内蔵 OCR が動く環境では不要（onnxruntime 込みで約100MB） |

---

## 🚀 起動方法

```bash
.venv\Scripts\python.exe src/main.py
# または RUN_EXE.bat
```

後処理だけをコマンドラインで実行する（GUI 不要）：

```bash
python src/main.py --post-process "<会議フォルダのパス>"
# 一回だけ方式を指定する場合（fast_ja_en / haas_ja / whisper / reuse_transcript）
python src/main.py --post-process "<会議フォルダのパス>" --postprocess-backend haas_ja
# 既存のリアルタイム文字起こしを使って OCR・AI要約・HTML再生成だけ行う場合
python src/main.py --post-process "<会議フォルダのパス>" --postprocess-backend reuse_transcript
```

### ローカル後処理サーバー・サーバー連携（検証用）

録音データを受け取ってバックグラウンドで議事録を生成し、共有URLからブラウザ閲覧できるローカルテストサーバーを起動できます。

```powershell
$env:GJI_UPLOAD_TOKEN = "<32文字以上の送信トークン>"
$env:GJI_VIEW_TOKEN   = "<32文字以上の閲覧トークン（送信トークンとは別の値）>"
.\.venv\Scripts\python.exe src/main.py --server --server-data "<保存先フォルダ>" --port 8443
# 議事録の保存先を分ける場合は --server-reports "<出力先フォルダ>"、ASR方式を固定する場合は --postprocess-backend を併用
```

- サーバー本体は `127.0.0.1` でのみ待ち受け、既定では `Host` / `Origin` を `127.0.0.1`・`localhost` に限定しています。リバースプロキシ（HTTPS終端）経由で外部PCから使う場合は `--server-public-host <公開ホスト名>` を指定します（`Secure` Cookie も自動で有効になります）。
- サーバー後処理でスライドOCRや AI要約を有効にする場合は `--server-ocr` / `--server-summary` を追加します（既定はいずれも OFF）。
- ブラウザで `http://127.0.0.1:8443/share#<閲覧トークン>` を開くと、`HttpOnly` Cookie を発行して会議一覧（`/meetings/`）へ遷移します。
- GUI 側は **設定 → 動作モード・サーバー接続...** から「サーバー連携」に切り替えて送信先アドレスと送信用トークンを入力すると、録音フォルダの送信・処理状況の確認・完了時のブラウザ閲覧ができます（送信用トークンはアプリ起動中のみメモリに保持され、`settings.json` には保存されません。外部ホスト宛は `https://` のみ許可します）。

---

## 🎬 使い方

「会議プレビュー」または「録画設定・ログ」の「ウィンドウを選ぶ」を押し、Teams や Edge のウィンドウをクリックします。アプリが手前に戻り、選んだ映像がプレビューと記録対象の両方に設定され、アプリ名サフィックス（`| Microsoft Teams` や `- Google Chrome` など）を除いたウィンドウ名が「会議名」欄に自動で入ります（既に入力がある場合も上書きします）。Esc で選択を取り消せます。プレビューは録音前から使えます。「録画設定・ログ」で高負荷モードを選び、記録を開始すると、右側にリアルタイム字幕が表示されます。

1. **会議名を入力**（省略可。フォルダ名・議事録タイトルに使われます）
2. **対象画面** と **音声デバイス** を選択
   - 対象画面は「全画面」「ディスプレイ指定」に加えて **「範囲を指定（ドラッグ）」** が選べます
   - 通常は利用可能なスピーカーをすべて、マイクは対応するヘッドセット（なければ Windows の既定）の1台を選びます。**「🔊 全スピーカー＋ヘッドセットマイク」** で選び直せます
   - 必要な機器を追加する場合は Ctrl/Shift+クリックで複数選択できます
   - 全候補を選んだ場合は、録音開始時に複数スピーカーを残してマイクだけをヘッドセットまたは既定の1台へ整理します。複数マイクも必要な場合は、必要な機器だけを個別に選びます
   - 録音中にヘッドセットが切れた場合、マイクは別の利用可能なマイクへ切り替え、再接続後は元のマイクへ戻ります。選択したスピーカーが複数あれば、残ったスピーカーの録音を続け、切れたスピーカーの再接続も待ちます。各機器の録音処理は別プロセスで動き、音声ドライバーが落ちても録画本体は継続します
   - 切替中の短い音声は復元できません。Teams などの再生先・通話用マイクの切替は会議アプリまたは Windows 側の設定に従います
   - **マイクとスピーカーを両方選ぶと話者分離が有効**になります
   - 録音を開始したあとでも、デバイスの再検出・選択変更をして **「✔ 選択中のデバイスを録音に反映」** を押す（または **「🔊 全スピーカー＋ヘッドセットマイク」** を押す）と、録音を止めずにスピーカー／マイクを切り替えられます
3. **動作モード** を選択
   - `軽量（録音のみ）` — 後処理で一括文字起こし
   - `高負荷（リアルタイム文字起こし）` — 録音中に文字起こしを表示
   - **動作モードは録音開始後でも切り替えられます**（録音のみから途中でリアルタイム文字起こしを開始／停止可能）
   - 「原文・文字起こし」欄の「字幕表示」で、`途中＋確定`（既定）、`途中のみ（確定なし）`、`確定のみ` を選べます。「途中のみ」は話者ごとに直近の途中字幕を更新し、「確定のみ」は発話が確定したときに表示します。
   - 録音中に切り替えると、それ以降の原文字幕に適用されます。選択は次回起動時にも引き継がれます。どの表示でも確定した発言は議事録に保存され、英日翻訳が有効なら翻訳にも使われます。
4. **▶ 会議記録を開始**
   - **⭐ マーカー**（既定 `Ctrl+Shift+M`）で重要な瞬間を記録。**他アプリが前面でも効きます**
   - **📷 手動キャプチャ**で任意のタイミングに撮影できます。自動・手動ともに、画像を保存すると会議プレビューの右上に小さな赤い丸が点灯し、約0.65秒で消えます。
5. **■ 記録を停止して保存**
6. **📄 議事録を生成（後処理）** — 「設定 → 設定を開く」の「後処理ASR」で高速ASR（日英）または Whisper を選択できます。進捗バーが表示され、**✖ 中断**でいつでも止められます

過去の記録は **メニュー → 記録 → 記録一覧を開く** から一覧・検索・再後処理できます。

### 保存先フォルダを選ぶ

「録画設定・ログ」の「保存先」で、記録と議事録を保存する親フォルダを選べます。

- **📂 選択...** — 次の記録・動画取込から使います。アプリを終了すると既定の保存先に戻ります
- **既定にする** — 今の保存先を `settings.json` の `output_dir` に保存し、次回起動時も使います
- **標準に戻す** — プロジェクト直下に戻します。既定も戻す場合は続けて「既定にする」を押します

録音を始める前に書き込めるかを確認します。外付けドライブが外れている場合などは、録音を始めずに知らせます。
記録一覧には、プロジェクト直下・既定の保存先・現在の保存先にある記録が表示されます。

### 未処理の記録をまとめて後処理する

1. **📚 未処理を一括処理**（または メニュー → 記録 → 未処理の記録を一括処理）を押し、記録フォルダが入っている親フォルダを選ぶ
2. 後処理をしていない記録が自動で検知され、すべて選ばれた状態で表示される（3階層下まで検索）
3. **▶ ○件を処理** を押すと、古い記録から順に処理する

- 「議事録なし」に加えて、録音中の字幕から作られた「リアルタイムのみ」の記録も対象です。後者はチェックで外せます。後処理すると、リアルタイム議事録は上書きされます
- 1件が失敗しても残りを続け、最後に結果を表示します。**✖ 中断**した場合、残りは次回また検知されます
- 録音中の記録は対象になりません。サーバー連携がONでも、一括処理はこのPCで実行します

コマンドラインでは、確認なしで検知から処理まで実行します。

```powershell
.venv\Scripts\python.exe src/main.py --batch-process "D:\会議記録"
# リアルタイム議事録がある記録を対象から外す場合
.venv\Scripts\python.exe src/main.py --batch-process "D:\会議記録" --batch-skip-realtime
```

### 録画済み動画から生成する

1. **🎬 動画から生成**を押す
2. 必要に応じて **「動画入力時、画面変化を画像として保存・議事録に表示」** を切り替える
3. MP4 / MOV / MKV / WebM / AVI などの動画ファイルを選ぶ
4. ffmpeg が動画の音声を抽出し、そのまま文字起こしと議事録生成を実行します

元動画は移動・変更されません。保存先フォルダ（既定はプロジェクト直下）に動画名を付けた取込フォルダが作られ、
`audio_main.mp3`、`metadata.txt`、議事録ファイルが保存されます。画像保存を有効にすると、
動画を5秒間隔で確認し、画面が変化したフレームを画像として議事録へ挿入します。
動画が単一音声トラックのため、録音時のマイク／スピーカー別の話者タグは付きません。

CLIから実行する場合:

```powershell
pipenv run python src/main.py --import-video "D:\Videos\meeting.mp4" --video-snapshots
```

---

## 🖱 キャプチャ範囲の指定

「対象画面」で **範囲を指定（ドラッグ）** を選ぶと、画面が暗転してドラッグで矩形を選べます。

- ドラッグ中はサイズを表示。**Esc または右クリックでキャンセル**
- 選んだ範囲は `settings.json` に保存され、次回起動時もそのまま使えます
- 録画中は変更できません（開始時の範囲で固定されます）
- ディスプレイ構成が変わって範囲が画面外になった場合は、開始前に確認を出します

資料の領域だけに絞ると副次的な効果があります:

- **dHash が資料だけを見る** — タスクバーの時計や通知トーストで誤検知しなくなり、スライドの小さな変化には敏感になります
- **OCR の精度が上がる** — 文字が画像内で相対的に大きくなるため
- **ファイルと HTML が小さくなる**

画像は長辺が `capture_max_edge`（既定 1600px）を超える場合だけ縮小されます。4K画面の全画面選択でも肥大化しません。

---

## 🗣️ 話者分離について

マイクとスピーカーを**両方**選択して録音すると、通常の `audio_main.mp3` に加えて役割別のトラックが保存されます。

| ファイル | 内容 |
|---|---|
| `audio_main.mp3` | 全ソースのミックス（再生用・192kbps） |
| `audio_self.mp3` | マイクのみ＝**自分**（再生・文字起こし用・48kHz mono 128kbps） |
| `audio_other.mp3` | スピーカーのみ＝**相手**（同上） |

後処理ではこの2本を別々に文字起こしし、時系列でマージして話者タグを付けます。

スピーカーから相手の声がマイクへ回り込む場合は、WebRTC AEC3が各スピーカーのループバック音声を参照して、各マイクのエコーを除去します。録音のみ・高速ASR・従来Whisperのすべてで有効です。スピーカー音声がない間は AEC とノイズ抑制を通さず、マイク音声を保ちます。`audio_main.mp3` と `audio_self.mp3` にも除去後の音声を保存し、後処理でも同じ音声を使用します（マイクの未処理原音は保存しません）。文字起こしには従来の類似認識による重複抑制も適用します。

複数の機器を手動で選んだ場合は、同じ声・同じ再生音を複数の入力が拾ったときに、時間差を含む音声の相関を比較し、代表の入力を残して重複を抑制します。異なる音声は混合します。入力は取得時刻を使って48kHzの共通時間軸に配置し、無音の機器や途中のデータ欠落で他の音声が前後にずれないようにします。音量調整とピーク制限はエコー除去後に行います。

入力の一覧は Windows の WASAPI で有効な機器を優先します。WDM-KS が列挙するマイク配列の個別端子や、未使用の Bluetooth ハンズフリー端子を一括して開かないためです。会議アプリで既定以外の入出力を使う場合は、その機器を録音画面でも手動で選んでください。

動作ログに `重複音声抑制: 有効` と、マイク・スピーカーの両方を選んだ場合は `マイク別AEC: 有効` が表示されます。AECの初期化・処理に失敗した場合はエラーを表示して録音を開始しない、または停止します。未処理音声への自動切替はしません。

重複判定には約0.1〜0.2秒の学習時間があり、入力間の遅延差は最大80msを対象とします。大きく異なる遅延や反響、共通音と独立音が混在する入力では判定に限界があります。機器の既定サンプルレートを優先して開き、コールバック時刻の小さな揺れでは連続サンプルをつなげます。取得タイムスタンプを提供しないドライバーではコールバック時刻からの推定になります。複数スピーカーは参照ごとのAECを直列に適用するため、機器数に応じて負荷と音質への影響が増えます。

> ⚠️ AECでも大音量、入力クリップ、別の再生機器から入った音は完全に除去できません。最も確実なのはヘッドセットの使用です。

---

## 🤖 AI要約について

設定ダイアログの「AI要約（後処理）」で選択します。既定は **なし**。

| プロバイダ | 動作 | 備考 |
|---|---|---|
| なし | 要約しない | 既定 |
| Ollama | **ローカル完結** | 別途 Ollama の起動が必要。既定モデル `qwen3` |
| Claude API | **文字起こしを外部送信** | `anthropic` パッケージと API キーが必要。既定モデル `claude-opus-5` |

- API キーは環境変数 `ANTHROPIC_API_KEY`、または `settings.json` の `anthropic_api_key`
- 出力は JSON スキーマで固定しているため、レポートへの取り込みが安定します
- **要約に失敗しても議事録の生成は続行します**（要約は付加物という扱い）
- ⭐ マーカーの前後60秒の発言は「重要」として要約に渡されます

---

## 🔤 スライドOCR について

キャプチャしたスライドから文字を抽出し、議事録に折りたたみで埋め込みます。HTML の全文検索でも引っかかります。

> **既定は OFF です。** 設定ダイアログの **「スライドOCR（後処理で画像から文字を抽出）」** にチェックを入れると有効になります。

- エンジンは **Windows 内蔵 OCR**（`Windows.Media.Ocr`）。追加インストール不要で日本語が正確です
- 日本語 OCR 言語パックが入っていない環境では `rapidocr-onnxruntime` にフォールバックします
  - ただし既定モデルが中国語のため、漢字が簡体字に化けます（売上→壳上、営業→當業）。数値と英字は正確です
- 結果は `ocr.jsonl` にキャッシュされ、再後処理では再実行しません

---

## ⚙️ 設定（settings.json）

メニュー **設定 → 設定を開く** で主要項目を変更できます。それ以外は `settings.json` を直接編集します。

| キー | デフォルト | 説明 |
|---|---|---|
| `dhash_threshold` | `10` | 画面変化の検知感度（小さいほど敏感） |
| `audio_gain` | `1.0` | エコー除去後の音声の増幅度（1.0〜5.0、ピーク制限付き） |
| `audio_diagnostic_seconds` | `0` | 指定秒数だけ、各入力の時刻合わせ後・加工前の音声を `audio_input_*.wav`、マイクの時刻合わせ前の連続サンプルを `audio_capture_*.wav` に保存（原因調査用） |
| `jpeg_quality` | `85` | キャプチャ画像のJPEG画質（50〜100） |
| `output_dir` | （空） | 記録と議事録の既定の保存先。空ならプロジェクト直下 |
| `capture_region` | `null` | ドラッグで選んだ範囲 `{left,top,width,height}` |
| `capture_max_edge` | `1600` | 画像の長辺上限（px）。`0` で無効 |
| `whisper_model` | `large-v3-turbo` | 後処理の faster-whisper モデル |
| `whisper_device` | `cpu` | `cpu` / `cuda`（NVIDIA GPU） |
| `whisper_compute` | `int8` | CPU=`int8`、CUDA=`float16` など |
| `realtime_whisper_model` | `base` | 高負荷モードのリアルタイム文字起こし用モデル |
| `realtime_backend` | `fast_ja_en` | `fast_ja_en`（高速な日英）/ `haas_ja`（高精度 日本語Haas・英語Parakeet）/ `whisper`（従来方式） |
| `realtime_caption_mode` | `both` | 原文欄の字幕表示。`both`（途中＋確定）/ `partial_only`（途中のみ）/ `final_only`（確定のみ） |
| `postprocess_backend` | `whisper` | 後処理の文字起こし方式。`fast_ja_en`・`haas_ja` は日本語・英語のみ |
| `fast_asr_threads` | `4` | 高速な日英文字起こしに使うCPUスレッド数 |
| `haas_refine` | `false` | リアルタイム高速版で、日本語の確定後清書に Haas を使う |
| `haas_mode` | `intended` | Haas の認識スタイル。`intended`（フィラー除去・整文）/ `verbatim`（逐語） |
| `haas_device` | `auto` | `speech.cpp` 導入時の Haas 実行デバイス。`auto`（Vulkan GPU優先）/ `igpu`（内蔵GPU優先）/ `cpu`（CPUのみ） |
| `server_link_enabled` | `false` | GUI の後処理ボタンをサーバー送信モードに切り替える |
| `server_url` | `http://127.0.0.1:8443` | サーバー連携時の送信先アドレス |
| `network` | `mode="inherit"` | 通信・プロキシ設定（メニュー **設定 → 通信・プロキシ設定...** から設定。`inherit` / `direct` / `manual`・認証方式 `auto` / `basic` / `ntlm`（Windows統合認証 SSPI 対応）・認証情報の Windows DPAPI 暗号化保存・`no_proxy`・カスタムCA証明書 PEM・接続テストに対応） |
| `echo_delay_ms` | `0` | AECへ渡す再生→マイクの遅延ヒント（`0`は自動推定） |
| `marker_hotkey` | `ctrl+shift+m` | マーカーのグローバルホットキー |
| `share_switch_hotkey` | `ctrl+shift+s` | 録音中に前面ウィンドウ（資料等）と元の対象を切替えるグローバルホットキー（空欄で無効） |
| `share_follow_enabled` | `true` | Teams / Zoom / ブラウザの画面共有を検知してキャプチャ対象を自動追従 |
| `ui_theme` | `light` | GUI テーマ（`light` / `dark`、ヘッダーのテーマボタンで即時切替） |
| `transcript_font_size` | `10` | 文字起こし欄のフォントサイズ（8〜18、右欄の `A-` / `A+` で調整） |
| `default_mode` | `light` | 起動時の動作モード（`light` / `full`、選択時に自動保存） |
| `default_language` | `auto` | 起動時の文字起こし言語（`auto` / `ja` / `en` 等、選択時に自動保存） |
| `summary_provider` | `none` | `none` / `ollama` / `claude` |
| `summary_model` | （空） | 空なら各プロバイダの既定 |
| `ollama_url` | `http://localhost:11434` | Ollama のエンドポイント |
| `summary_chunk_chars` | `6000` | Ollama の分割サイズ |
| `anthropic_api_key` | （空） | 空なら環境変数 `ANTHROPIC_API_KEY` |
| `ocr_enabled` | `false` | スライドOCRの有効/無効（設定ダイアログのチェックで切替） |
| `ocr_backend` | `auto` | `auto` / `windows` / `rapidocr` |
| `ocr_lang` | `ja` | OCR の言語 |
| `export_html` | `true` | HTML を自動出力 |
| `export_docx` | `false` | DOCX を自動出力（`python-docx` が必要） |
| `html_embed_images` | `true` | 画像を HTML に base64 埋め込み |
| `html_embed_audio` | `false` | 音声も埋め込む（1時間で約37MB増） |

#### Windows で Whisper に NVIDIA GPU を使う

CUDA 12 対応の NVIDIA ドライバーが必要です。初期セットアップ後、プロジェクトのフォルダーで次を実行すると、Whisper 用の cuBLAS と cuDNN がアプリの仮想環境に入ります。

```powershell
.\.venv\Scripts\python.exe -m pip install nvidia-cublas-cu12 nvidia-cudnn-cu12==9.10.2.21
```

アプリを起動し、「設定 → 設定を開く」で対象の ASR を「従来（faster-whisper）」、 「Whisper 実行デバイス」を `cuda` にして保存します。デバイス設定はリアルタイム字幕と後処理に共通です。CUDA に切り替えると `float16`、CPU に戻すと `int8` を使います。VRAM が足りない場合は `settings.json` の `whisper_compute` を `int8_float16` に変更できます。

---

## 📖 用語辞書（glossary.csv）

固有名詞・専門用語・人名の誤認識を正しい表記に寄せる辞書です。

```csv
正規形,読み,別名1,別名2
開発定例会議,カイハツテイレカイギ,開発定例会,
プロダクト戦略室,プロダクトセンリャクシツ,プロダクト線略室,プロダクト戦略しつ
山田太郎,ヤマダタロウ,,
```

- **1行 ＝ 1用語**：1列目＝正規形、2列目＝読み、3列目以降＝別名（誤認識されやすい表記）
- **正規形** は faster-whisper の `initial_prompt` に使われ、認識時点で正しい用語に寄ります
- **別名** は後処理で「正規形」へ一括置換されます
- Excel で編集する場合は **CSV (UTF-8)** 形式で保存してください

---

## 📁 生成されるファイル

```
20260731_143022_定例会議/
├── audio_main.mp3          # 録音データ（ミックス・192kbps）
├── audio_self.mp3          # 自分（マイク）※話者分離時のみ
├── audio_other.mp3         # 相手（スピーカー）※話者分離時のみ
├── snapshot_HHMMSS_mmm.jpg # 画面変化検知による自動キャプチャ
├── manual_HHMMSS_mmm.jpg   # 手動キャプチャ
├── metadata.txt            # メタ情報
├── snapshots.jsonl         # キャプチャのタイミングログ
├── markers.jsonl           # ⭐ マーカーのログ
├── language_segments.jsonl # 言語切替のタイミングログ
├── ocr.jsonl               # スライドOCRの結果キャッシュ
├── transcription.txt       # リアルタイム文字起こし（高負荷モード時のみ）
├── transcription_refined.txt # 二段パス補正稿（高速日英ASR時のみ）
├── transcription_final.txt # 速報を補正結果で置換した最終稿（高速日英ASR時のみ）
├── transcription_final.html # 音声時刻へ移動できる補正済みHTML
├── meeting_report_<会議名>.md   # 議事録（Markdown。会議名未入力時は meeting_report.md）
├── meeting_report_<会議名>.html # 議事録（単一HTML・共有用。会議名未入力時は meeting_report.html）
└── meeting_report_<会議名>.docx # 議事録（Word）※export_docx=true 時
```

リアルタイム文字起こし（ReazonSpeech / Haas / Whisper）で発言が1行以上記録された場合、
録音停止時に再文字起こしなしでそのまま `meeting_report_<会議名>.md` / `.html`（スライド画像・⭐マーカー・検索付き）を自動生成します。
さらに再文字起こしやスライドOCR・AI要約を行いたい場合は「議事録を生成（後処理）」を実行します。

### 単一HTMLについて

`meeting_report_<会議名>.html` は画像を base64 で埋め込んだ1ファイルです。

- **時刻をクリックするとその位置から音声が再生されます**（再生連動ハイライト・自動追従・再生速度 `1.0x〜2.0x`・前後5秒スキップ対応）
- 発言・英日翻訳のインクリメンタル検索・ハイライト、話者フィルタ（自分／相手）、⭐マーカーのみ表示・目次ジャンプ
- 音声は既定で相対パス参照（`html_embed_audio=true` で埋め込み可）
  - 1時間の 192kbps MP3 は base64 で約115MB になるため、埋め込み時は 64kbps mono に再エンコードします（約37MB）

---

## ❓ トラブルシューティング

- **「ffmpeg.exe が見つかりません」** — `ffmpeg.exe` がプロジェクト直下にあるか確認してください。
- **録音中にヘッドセットの電池が切れた** — マイクは別の利用可能な機器へ切り替わり、ヘッドセットの再接続を待ちます。動作ログの「代替機器へ切替」「復帰」を確認してください。切替中の音声は無音になります。
- **音声機器の録音処理が落ちた** — 機器ごとの別プロセスを再起動します。動作ログの「再接続待ち」「待機」を確認してください。録画本体と他の入力は継続します。
- **「音声が1バイトも記録されませんでした」** — 選択したデバイスがすべて無音／使用不可です。ヘッドセットやスピーカーの選択を見直してください。
- **後処理が遅い** — CPU モードでは会議長の数倍かかります。GPU があれば `whisper_device=cuda` に変更してください。途中で **✖ 中断** できます。
- **マーカーのホットキーが効かない** — 他のアプリが同じ組み合わせを使用しています。動作ログに出るので `settings.json` の `marker_hotkey` を変更してください。
- **OCR が動かない** — まず設定ダイアログの「スライドOCR」にチェックが入っているか確認してください（既定は OFF）。そのうえで Windows の日本語 OCR 言語パックが必要です（設定 → 時刻と言語 → 言語 → 日本語 → オプション → 光学式文字認識）。
- **固有名詞が誤認識される** — `glossary.csv` に「正規形」と「別名（誤認識例）」を登録してください。
- **HTML が重い** — 画像が多い場合は `html_embed_images=false` にすると相対パス参照になります。

---

*Generated for GijirokuStudio*

「マイクを録音」は、メイン画面下部（入力レベルの左）と「録画設定・ログ」タブのどちらからでも、録音中も切り替えられます（両方のチェックは連動します）。チェックを外すと、以後のマイク音声を録音・文字起こしから除外し、相手の音声と時刻の流れは維持します。Teamsのミュートとは独立しています。選択状態は次回起動にも引き継ぎます。自分の声が不要な会議では録音開始前に外してください。
