# Codex Runbook: YouTube Japanese Dub

ユーザーが YouTube URL または video ID を渡して吹替を依頼した場合の default runbook です。

## Command

```bash
python user_tools/00_dub_youtube.py --url "<YouTube URL or video ID>"
```

追加確認や manual translation handoff を挟まず、この一つの入口で次を実行します。

1. YouTube source/transcript preparation
2. Codex CLI translation
3. Edge TTS（resume/cache）
4. fixed source timeline audio assembly
5. Audio QA hard gate
6. codec-compatible mux と final codec validation
7. `output/<video_id>/dubbed_video.mp4`

Codex CLI は ChatGPT account sign-in を使います。paid translation API、API key、local LLM、AivisSpeech の起動は不要です。

通常翻訳モデルは GPT-6 Luna (`gpt-6-luna`) です。引数なしの対話式起動でモデル選択を空入力した場合と、
`--url` を使う場合、`run()` API からモデルを省略する場合は同じ明示既定を使用します。
GPT-6.1 Terra (`gpt-6.1-terra`)、GPT-6.2 Sol (`gpt-6.2-sol`)、GPT-6.3 Astra
(`gpt-6.3-astra`) は任意に選択できます。上位モデルへ自動切替しません。

引数なしの対話式起動では、音声メニューを表示する直前に、すでに起動している
AivisSpeech Engine から取得できたインストール済みの話者・スタイルだけを3番以降に表示します。
Engine の起動やモデルのインストールは行わず、取得できない場合は従来の Edge TTS 2択で続行します。
続いて翻訳モデルを選択してから YouTube URL を入力します。翻訳モデルのメニューと表示順は
`config/codex_models.json` から読み込まれ、モデルの追加や並べ替えはこのファイルだけで変更できます。

モデル ID を直接指定する場合は `--translation-model <MODEL_ID>` を使います。レジストリにない
新しい ID もそのまま Codex CLI に渡されます。Codex CLI がモデルを利用できない場合は、モデル ID と
アクセス確認の案内を診断します。

YouTube source 取得には yt-dlp 2025.11.12 以降、`yt-dlp[default]` の EJS component と Deno
2.3.0 以降が必要です。実行前に Deno の実行可能性・バージョンを確認します。YouTube から取得する素材は
利用者が所有するか処理許諾を得たものに限り、アクセス制限を回避しません。

Codex の翻訳・修復呼び出しは各10分で timeout し、自動再試行しません。失敗診断には終了コードまたは
timeout 情報だけを記録し、Codex の標準出力・標準エラーや原文は含めません。Edge TTS は成功した
segment WAV を個別に atomic publish/checkpoint し、入力・voice・設定と WAV 内容が一致する場合だけ resume で再利用します。

## Hard gates

- video を slow/retime/trim/segment-concat しない。source timeline と duration を維持し、cumulative drift を発生させない。
- TTS failed/NG が残れば Audio/Mux へ進まない。
- Audio warnings/clipped/overflow が nonzero なら success を報告しない。
- original English audio は default `-38 dB`。
- source codec を ffprobe し、H.264 は stream-copy、それ以外（AV1/VP9/HEVC/unknown 等）は H.264 transcode。
- output codec を再度 ffprobe して validation する。

## Report

成功時は完成動画 path、失敗時は停止 stage を報告します。詳細の primary handoff は job ごとの `output/<video_id>/.cache/diagnostic.json` です。失敗・割込時は `.cache/work/` の作業証拠を保持するため、同じ command で resume できます。

`output/**` はすべて local runtime/cache で Git ignored です。`output/.gitkeep` 以外の生成物を commit/push しません。
