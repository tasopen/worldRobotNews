"""@voice: 音声合成エージェント

Gemini TTS (config の tts_model、既定 gemini-3.8-flash-lite-tts) を使って台本テキストを MP3/WAV に変換する。

出力フォーマット: PCM → WAV → MP3 (wave + ffmpeg subprocess)
"""
from __future__ import annotations

import hashlib
import io
import os
import random
import re
import subprocess
import tempfile
import time
import uuid
import wave

import yaml
from google import genai
from google.genai import types

_RUBY_PATTERN = re.compile(
    r"(?<![A-Za-z0-9\u30a0-\u30ff\u3400-\u9fff\u00C0-\u024F])"
    r"([A-Za-z0-9\u00C0-\u024F.\-_+]+"
    r"(?:\s+[A-Za-z0-9\u00C0-\u024F.\-_+]+)*"
    r"|[\u30a0-\u30ff々ヶー]*[\u3400-\u9fff][\u3040-\u30ff\u3400-\u9fff々ヶー.\-_]*"
    r"|[\u30a0-\u30ff々ヶー]+)"
    r"[（(]([\u3040-\u309f\u30a0-\u30ffー・\s]+)[）)]"
)

# リトライ対象のHTTPステータスコード
_RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}

# 恒久的エラーとして即時失敗するステータスコード
_PERMANENT_STATUS_CODES = {401, 403, 404}

# 400 INVALID_ARGUMENT のうち、API 側の一時的な入力検証拒否とみなして
# リトライ対象にするメッセージ。無効なモデル名・ボイス名などの恒久的な
# 400 は message が具体的なので、引き続き即時失敗させる。
_RETRYABLE_400_MESSAGE_KEYWORDS = ("request contains an invalid argument",)


def _error_message(e: Exception) -> str:
    """APIError の message / details を文字列で取り出す。"""
    message = getattr(e, "message", None)
    if message:
        return str(message)
    details = getattr(e, "details", None)
    if details:
        return str(details)
    return str(e)


def _is_retryable_exception(e: Exception) -> bool:
    """例外がリトライ可能か判定する。

    gemini-*-tts-preview はドキュメント上「ごく一部のリクエストでランダムに
    失敗する」ため、汎用メッセージの 400 INVALID_ARGUMENT は一時的な失敗と
    みなして限定的にリトライする。
    """
    status_code = getattr(e, "code", None) or getattr(e, "status_code", None)
    if status_code == 400:
        message = _error_message(e).lower()
        return any(keyword in message for keyword in _RETRYABLE_400_MESSAGE_KEYWORDS)
    if status_code is not None:
        if status_code in _PERMANENT_STATUS_CODES:
            return False
        if status_code in _RETRYABLE_STATUS_CODES:
            return True
        if 400 <= status_code < 500:
            return False
        if status_code >= 500:
            return True
    exc_name = type(e).__name__
    return any(x in exc_name for x in ("Timeout", "Deadline", "Connection", "Retry"))


def _get_status_code(e: Exception) -> int | None:
    return getattr(e, "code", None) or getattr(e, "status_code", None)


def _load_meta(meta_path: str = "config/podcast_meta.yml") -> dict:
    with open(meta_path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _pcm_to_wav_bytes(pcm_data: bytes, channels: int = 1, rate: int = 24000, sample_width: int = 2) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sample_width)
        wf.setframerate(rate)
        wf.writeframes(pcm_data)
    return buf.getvalue()


def _wav_duration_sec(wav_bytes: bytes) -> int:
    """WAV バイト列から再生時間（秒）を計算する。"""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        return int(wf.getnframes() / wf.getframerate())


def _wav_exact_duration_ms(wav_bytes: bytes) -> int:
    """WAV バイト列から再生時間（ミリ秒）を正確に計算する。"""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        return int((wf.getnframes() / wf.getframerate()) * 1000)


def _convert_wav_to_mp3(wav_bytes: bytes, output_path: str, bitrate: str = "128k") -> None:
    """WAV バイト列を ffmpeg で MP3 に変換して output_path に保存する。"""
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        tmp.write(wav_bytes)
        tmp_path = tmp.name
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", tmp_path, "-b:a", bitrate, output_path],
            check=True,
            capture_output=True,
        )
    finally:
        os.unlink(tmp_path)


def _extract_audio_data(response) -> bytes | None:
    if not response or not response.candidates:
        return None

    candidate = response.candidates[0]
    if not candidate.content or not candidate.content.parts:
        return None

    for part in candidate.content.parts:
        inline_data = getattr(part, "inline_data", None)
        if inline_data and inline_data.data:
            return inline_data.data

    return None

def _is_wav_data(data: bytes) -> bool:
    """バイナリが WAV (RIFF) ヘッダを持つか判定する。

    gemini-3.8 系 TTS は WAV (audio/wav) を返し、旧プレビュー TTS は
    生PCM (audio/l16) を返す。ヘッダ有無で使い分ける。
    """
    return len(data) > 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"

def _clean_text_for_tts(text: str) -> str:
    """TTS向けに「名称（かなのよみ）」を読みだけへ置換する。

    括弧内がひらがな・カタカナだけの場合に限定し、説明や注釈の括弧書きを
    読みとして誤って消さない。英字名の記号（例: ``C++``）と、漢字に続く
    ひらがなを含む名称も扱う。通常文のひらがな部分を名称として飲み込まない
    よう、和語の名称は漢字またはカタカナから始まるものに限定する。
    """

    def replace(match: re.Match[str]) -> str:
        reading = match.group(2).strip()
        return reading

    return _RUBY_PATTERN.sub(replace, text)


def _tts_input_diagnostics(text: str) -> str:
    """API送信テキストを露出せずに比較できる診断情報を返す。"""
    encoded = text.encode("utf-8")
    controls = sum(ord(char) < 32 and char not in "\n\r\t" for char in text)
    non_bmp = sum(ord(char) > 0xFFFF for char in text)
    digest = hashlib.sha256(encoded).hexdigest()[:12]
    return (
        f"chars={len(text)}, utf8_bytes={len(encoded)}, control_chars={controls}, "
        f"non_bmp_chars={non_bmp}, sha256={digest}"
    )


def _sanitize_text_for_tts(text: str) -> str:
    """TTS送信前に不正な文字を除去する防御的サニタイズ。

    U+FFFD（置換文字）や制御文字などを取り除いてから API に送る。
    通常の日本語テキストは内容を変えずにそのまま通す。
    """
    text = text.replace("\ufffd", "")
    text = "".join(char for char in text if char.isprintable() or char in "\n\t ")
    return " ".join(text.split())


def _prepare_tts_script(script: str, meta: dict) -> str:
    """設定に従ってふりがなを変換し、音声合成用の台本を整える。"""
    if meta.get("furigana_conversion", True):
        script = _clean_text_for_tts(script)
    return _sanitize_text_for_tts(script)


def _build_tts_contents(clean_script: str, tts_style: str) -> list[types.Part]:
    """台本だけを text に渡し、ペルソナは speech_metadata.style で指定する。"""
    return [
        types.Part(
            text=clean_script,
            speech_metadata=types.SpeechMetadata(style=tts_style),
        )
    ]


def _load_tts_style(meta: dict) -> str:
    """config から tts_style を読み出す。空なら明確に失敗させる。"""
    tts_style = str(meta.get("tts_style", "") or "").strip()
    if not tts_style:
        raise ValueError(
            "config/podcast_meta.yml に tts_style が設定されていません。"
            " ペルソナ指示は speech_metadata.style で渡すため必須です。"
        )
    return tts_style


def _format_tts_prompt_block(script_text: str, request_id: str) -> str:
    """コンソール出力用に、送信台本をそのまま囲んだブロックを組み立てる。

    TTS の不具合を後から追跡できるよう、実際に API へ送った文字列を
    加工せずに出力する（区切り行のみ付加する）。
    """
    return (
        f"[voice] TTS prompt (request_id={request_id}, chars={len(script_text)}):\n"
        "----- TTS PROMPT BEGIN -----\n"
        f"{script_text}\n"
        "----- TTS PROMPT END -----"
    )


def synthesize(script: str, output_path: str, meta_path: str = "config/podcast_meta.yml", debug: bool = False, output_format: str = "mp3") -> str:
    """台本テキストを音声合成して音声ファイルに保存する。output_formatでmp3/wav選択可。output_path を返す。debug=True でPCMも保存。"""
    meta = _load_meta(meta_path)
    tts_model = meta.get("tts_model", "gemini-3.8-flash-lite-tts")
    voice_name = meta.get("voice", "Kore")
    log_tts_input = bool(meta.get("log_tts_input", False))
    tts_style = _load_tts_style(meta)
    api_key = os.environ["GEMINI_API_KEY"]

    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=120_000,  # 120秒（ミリ秒）
            # google-genai 3.x 以降、Gemini Developer API の既定は v1 になった。
            # TTS モデルと speech_config は v1beta でのみ提供されるため明示する。
            api_version="v1beta",
        ),
    )

    clean_script = _prepare_tts_script(script, meta)
    input_diagnostics = _tts_input_diagnostics(clean_script)
    print(f"[voice] TTS input: {input_diagnostics}", flush=True)
    debug_script_path: str | None = None
    if debug:
        debug_script_path = output_path + ".tts.txt"
        with open(debug_script_path, "w", encoding="utf-8") as f:
            f.write(clean_script)
        print(f"[voice][debug] TTS script saved: {debug_script_path}")

    max_retries = 3
    pcm_data = None
    last_exception: Exception | None = None
    last_request_id = ""
    request_id = ""
    total_retries = 0

    for attempt in range(1, max_retries + 1):
        attempt_started = time.perf_counter()
        print(f"[voice] API START attempt={attempt}", flush=True)
        try:
            # request_id はログ相関用にローカル生成するだけ（text には入れない）。
            # 台本は逐語の text、話し方の指示は speech_metadata.style で渡す。
            request_id = uuid.uuid4().hex[:12]
            last_request_id = request_id
            contents = _build_tts_contents(clean_script, tts_style)
            # 実際に送信する台本をそのままコンソールへ出す（TTS 不具合の事後調査用）
            # config/podcast_meta.yml の log_tts_input: true のときのみ出力する
            if log_tts_input:
                print(
                    f"[voice] TTS style (request_id={request_id}, chars={len(tts_style)}): {tts_style}",
                    flush=True,
                )
                print(_format_tts_prompt_block(clean_script, request_id), flush=True)
            if debug:
                # 実際に送信される style と台本をファイルに保存する（試行ごと）
                debug_prompt_path = output_path + ".tts_prompt.txt"
                with open(debug_prompt_path, "w", encoding="utf-8") as f:
                    f.write(f"style: {tts_style}\n{clean_script}")
                print(
                    f"[voice][debug] Full TTS prompt saved: {debug_prompt_path} "
                    f"(request_id={request_id})",
                    flush=True,
                )
            response = client.models.generate_content(
                model=tts_model,
                contents=contents,
                config=types.GenerateContentConfig(
                    response_modalities=["AUDIO"],
                    safety_settings=[
                        types.SafetySetting(
                            category=types.HarmCategory.HARM_CATEGORY_HARASSMENT,
                            threshold=types.HarmBlockThreshold.BLOCK_ONLY_HIGH,
                        ),
                        types.SafetySetting(
                            category=types.HarmCategory.HARM_CATEGORY_HATE_SPEECH,
                            threshold=types.HarmBlockThreshold.BLOCK_ONLY_HIGH,
                        ),
                        types.SafetySetting(
                            category=types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
                            threshold=types.HarmBlockThreshold.BLOCK_ONLY_HIGH,
                        ),
                        types.SafetySetting(
                            category=types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
                            threshold=types.HarmBlockThreshold.BLOCK_ONLY_HIGH,
                        ),
                        types.SafetySetting(
                            category=types.HarmCategory.HARM_CATEGORY_CIVIC_INTEGRITY,
                            threshold=types.HarmBlockThreshold.BLOCK_NONE,
                        ),
                    ],
                    speech_config=types.SpeechConfig(
                        voice_config=types.VoiceConfig(
                            prebuilt_voice_config=types.PrebuiltVoiceConfig(
                                voice_name=voice_name,
                            )
                        )
                    ),
                ),
            )
            elapsed = time.perf_counter() - attempt_started
            print(f"[voice] API END attempt={attempt} elapsed={elapsed:.1f}s", flush=True)

            pcm_data = _extract_audio_data(response)
            if response.candidates and response.candidates[0].content and pcm_data:
                break  # 成功

            reason = response.candidates[0].finish_reason if response.candidates else "No candidates"
            print(
                f"[voice] API ERROR attempt={attempt} elapsed={elapsed:.1f}s "
                f"finish_reason={reason} request_id={request_id} {input_diagnostics}",
                flush=True,
            )

        except Exception as e:
            elapsed = time.perf_counter() - attempt_started
            last_exception = e
            status_code = _get_status_code(e)
            status_str = f" status_code={status_code}" if status_code else ""
            print(
                f"[voice] API ERROR attempt={attempt} elapsed={elapsed:.1f}s{status_str} "
                f"{type(e).__name__} request_id={request_id} {input_diagnostics}",
                flush=True,
            )

            if not _is_retryable_exception(e):
                print("[voice] Non-retryable error, aborting.", flush=True)
                raise

        # リトライ処理
        if attempt < max_retries:
            total_retries += 1
            if attempt == 1:
                wait = 2.0 + random.uniform(0, 1.0)
            else:
                wait = 5.0 + random.uniform(0, 1.0)
            print(f"[voice] retrying attempt={attempt + 1} wait={wait:.1f}s", flush=True)
            time.sleep(wait)

    # PCM バイナリを取得
    # 極めて慎重に階層をチェック
    if not pcm_data:

        reason = response.candidates[0].finish_reason if (response and response.candidates and len(response.candidates) > 0) else "Unknown"
        print(f"[voice] ERROR: TTS failed to return valid audio data after {max_retries} attempts.")
        if last_exception:
            print(f"[voice] Last exception: {last_exception}")
        print(f"[voice] Script segment: \"{script[:100]}...\"")
        print(f"[voice] Clean TTS input diagnostics: {input_diagnostics}")
        print(f"[voice] Last request_id: {last_request_id}")
        if debug and debug_script_path:
            print(f"[voice][debug] Full clean TTS input: {debug_script_path}")
        print(f"[voice] Finish reason: {reason}")
        if response:
            print(f"[voice] Full Response: {response}")
            if response.candidates and response.candidates[0].safety_ratings:
                print(f"[voice] Safety ratings: {response.candidates[0].safety_ratings}")

        raise RuntimeError(f"TTS API returned no audio data. Reason: {reason}. Exception: {last_exception}")

    if debug:
        ext = ".wav" if _is_wav_data(pcm_data) else ".pcm"
        pcm_path = output_path + ext
        with open(pcm_path, "wb") as f:
            f.write(pcm_data)
        print(f"[voice][debug] Audio payload saved: {pcm_path} ({len(pcm_data)} bytes)")

    # PCM → WAV or MP3
    # gemini-3.8 系 TTS は WAV (RIFF) を返すため二重ヘッダを避け、
    # 旧プレビュー TTS の生PCM (audio/l16) のみ従来通りヘッダを付与する。
    wav_bytes = pcm_data if _is_wav_data(pcm_data) else _pcm_to_wav_bytes(pcm_data)
    if output_format == "wav":
        with open(output_path, "wb") as f:
            f.write(wav_bytes)
        size_kb = os.path.getsize(output_path) // 1024
        duration_sec = _wav_duration_sec(wav_bytes)
        print(f"[voice] Saved {output_path} ({size_kb} KB, {duration_sec}s)")
        return output_path
    else:
        _convert_wav_to_mp3(wav_bytes, output_path)
        size_kb = os.path.getsize(output_path) // 1024
        duration_sec = _wav_duration_sec(wav_bytes)
        print(f"[voice] Saved {output_path} ({size_kb} KB, {duration_sec}s)")
        return output_path


def get_audio_duration(mp3_path: str) -> int:
    """ffprobe で MP3 ファイルの長さを秒で返す。"""
    result = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            mp3_path,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return int(float(result.stdout.strip()))


if __name__ == "__main__":
    import sys
    script = sys.argv[1] if len(sys.argv) > 1 else "こんにちは、テストです。"
    debug = "--debug" in sys.argv
    synthesize(script, "docs/episodes/test.mp3", debug=debug)