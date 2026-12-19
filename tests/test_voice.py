"""フリガナ展開がTTS入力を壊さないための回帰テスト。"""
from __future__ import annotations

import unittest

from google.genai import errors

from agents.voice import (
    _build_tts_contents,
    _clean_text_for_tts,
    _format_tts_prompt_block,
    _is_retryable_exception,
    _load_tts_style,
    _prepare_tts_script,
    _sanitize_text_for_tts,
    _tts_input_diagnostics,
)


class CleanTextForTtsTests(unittest.TestCase):
    def test_expands_supported_ruby_notation(self) -> None:
        cases = {
            "漢字（かんじ）": "かんじ",
            "OpenAI（オープンエーアイ）": "オープンエーアイ",
            "C++（シープラスプラス）": "シープラスプラス",
            "取り扱い（とりあつかい）": "とりあつかい",
            "株式会社（かぶしきがいしゃ）": "かぶしきがいしゃ",
            "これは東京都（とうきょうと）の発表です。": "これはとうきょうとの発表です。",
        }

        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(_clean_text_for_tts(source), expected)

    def test_preserves_parentheses_that_are_not_kana_readings(self) -> None:
        cases = (
            "名称（よみ：Reading）",
            "設定（Version 2）",
            "（注）漢字（かんじ）",
        )

        for source in cases:
            with self.subTest(source=source):
                expected = "（注）かんじ" if source.startswith("（注）") else source
                self.assertEqual(_clean_text_for_tts(source), expected)

    def test_tts_input_diagnostics_reports_non_content_metadata(self) -> None:
        diagnostics = _tts_input_diagnostics("AI\n東京")

        self.assertIn("chars=5", diagnostics)
        self.assertIn("utf8_bytes=9", diagnostics)
        self.assertIn("control_chars=0", diagnostics)
        self.assertIn("non_bmp_chars=0", diagnostics)
        self.assertRegex(diagnostics, r"sha256=[0-9a-f]{12}")


class SanitizeTextForTtsTests(unittest.TestCase):
    def test_removes_unicode_replacement_character(self) -> None:
        self.assertEqual(_sanitize_text_for_tts("研究\ufffd機関"), "研究機関")

    def test_removes_control_characters(self) -> None:
        self.assertEqual(_sanitize_text_for_tts("a\x00b\x07c"), "abc")

    def test_collapses_whitespace(self) -> None:
        self.assertEqual(
            _sanitize_text_for_tts("  AI\nニュース\tです。 "),
            "AI ニュース です。",
        )

    def test_leaves_normal_text_unchanged(self) -> None:
        source = "こんにちは、テストです。"
        self.assertEqual(_sanitize_text_for_tts(source), source)


class RetryableExceptionTests(unittest.TestCase):
    @staticmethod
    def _client_error(message: str, code: int = 400) -> errors.ClientError:
        return errors.ClientError(
            code,
            {"error": {"code": code, "message": message, "status": "INVALID_ARGUMENT"}},
        )

    def test_generic_invalid_argument_400_is_retryable(self) -> None:
        error = self._client_error("Request contains an invalid argument.")
        self.assertTrue(_is_retryable_exception(error))

    def test_specific_400_is_not_retryable(self) -> None:
        error = self._client_error("Voice Zephyr is not supported.")
        self.assertFalse(_is_retryable_exception(error))

    def test_401_403_404_are_not_retryable(self) -> None:
        for code in (401, 403, 404):
            with self.subTest(code=code):
                self.assertFalse(
                    _is_retryable_exception(self._client_error("nope", code=code))
                )

    def test_429_and_5xx_are_retryable(self) -> None:
        for code in (408, 429, 500, 502, 503, 504):
            with self.subTest(code=code):
                self.assertTrue(
                    _is_retryable_exception(self._client_error("temporary", code=code))
                )

    def test_plain_exception_is_not_retryable(self) -> None:
        self.assertFalse(_is_retryable_exception(RuntimeError("boom")))


class PrepareTtsScriptTests(unittest.TestCase):
    def test_disabled_conversion_preserves_description_and_reading(self) -> None:
        script = "ソフトウェア開発を手掛ける開普雲（カイプーユン）が、四川省の国有投資プラットフォームである四川発展（しせんはってん）と連携し、"
        self.assertEqual(_prepare_tts_script(script, {"furigana_conversion": False}), script)

    def test_enabled_or_missing_setting_keeps_existing_conversion(self) -> None:
        for meta in ({"furigana_conversion": True}, {}):
            with self.subTest(meta=meta):
                self.assertEqual(_prepare_tts_script("開普雲（カイプーユン）", meta), "カイプーユン")


class BuildTtsContentsTests(unittest.TestCase):
    def test_returns_single_part_with_script_and_style(self) -> None:
        contents = _build_tts_contents("今日のニュースです。", "落ち着いた、やや速め")

        self.assertEqual(len(contents), 1)
        self.assertEqual(contents[0].text, "今日のニュースです。")
        self.assertIsNotNone(contents[0].speech_metadata)
        assert contents[0].speech_metadata is not None
        self.assertEqual(contents[0].speech_metadata.style, "落ち着いた、やや速め")

    def test_text_does_not_contain_instruction_markers(self) -> None:
        contents = _build_tts_contents("今日のニュースです。", "明るい女性パーソナリティ")
        text = contents[0].text
        self.assertIsNotNone(text)
        assert text is not None

        for marker in ("#指示", "指示内容", "request_id"):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, text)

    def test_prompt_block_embeds_script_verbatim(self) -> None:
        script = "今日のニュースです。"
        block = _format_tts_prompt_block(script, "abc123")

        self.assertIn("request_id=abc123", block)
        self.assertIn(f"chars={len(script)}", block)
        self.assertIn("----- TTS PROMPT BEGIN -----", block)
        self.assertIn("----- TTS PROMPT END -----", block)
        # 台本は加工されずにそのまま含まれる
        self.assertIn(script, block)


class LoadTtsStyleTests(unittest.TestCase):
    def test_returns_stripped_style(self) -> None:
        self.assertEqual(_load_tts_style({"tts_style": "  明るい  "}), "明るい")

    def test_missing_or_blank_style_raises(self) -> None:
        for meta in ({}, {"tts_style": ""}, {"tts_style": "   "}, {"tts_style": None}):
            with self.subTest(meta=meta), self.assertRaises(ValueError):
                _load_tts_style(meta)


if __name__ == "__main__":
    unittest.main()