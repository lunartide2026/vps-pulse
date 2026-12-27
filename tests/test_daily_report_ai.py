"""Unit tests for optional AI daily report summarization and automatic fallback."""

import unittest
from unittest.mock import MagicMock, patch

from app.config import settings
from app.services.daily_report import _resolve_chat_completions_url, summarize_daily_report_with_ai


class DailyReportAISummaryTests(unittest.TestCase):
    def test_resolve_url_variants(self) -> None:
        self.assertEqual(
            _resolve_chat_completions_url("https://api.deepseek.com/v1"),
            "https://api.deepseek.com/v1/chat/completions",
        )
        self.assertEqual(
            _resolve_chat_completions_url("https://dashscope.aliyuncs.com/compatible-mode/v1/"),
            "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
        )
        self.assertEqual(
            _resolve_chat_completions_url("https://example.com/v1/chat/completions"),
            "https://example.com/v1/chat/completions",
        )

    def test_skip_when_api_key_empty(self) -> None:
        with patch.object(settings, "daily_report_ai_enabled", True), patch.object(settings, "llm_api_key", ""):
            body, ai_used, reason = summarize_daily_report_with_ai("Test Title", "raw-metrics")
        self.assertEqual(body, "raw-metrics")
        self.assertFalse(ai_used)
        self.assertIsNone(reason)

    def test_success_returns_ai_summary(self) -> None:
        mock_resp = MagicMock()
        mock_resp.is_success = True
        mock_resp.json.return_value = {
            "choices": [{"message": {"content": "整体正常\n- tencent-bj: CPU 5%, 内存 13%"}}]
        }
        with (
            patch.object(settings, "daily_report_ai_enabled", True),
            patch.object(settings, "llm_api_key", "sk-test"),
            patch.object(settings, "llm_api_base_url", "https://api.deepseek.com/v1"),
            patch.object(settings, "llm_model", "deepseek-chat"),
            patch("app.services.daily_report.httpx.post", return_value=mock_resp) as mock_post,
        ):
            body, ai_used, reason = summarize_daily_report_with_ai("Test Title", "raw-metrics")

        self.assertTrue(ai_used)
        self.assertIsNone(reason)
        self.assertIn("整体正常", body)
        self.assertEqual(mock_post.call_args.args[0], "https://api.deepseek.com/v1/chat/completions")

    def test_http_error_falls_back_to_raw_body(self) -> None:
        mock_resp = MagicMock()
        mock_resp.is_success = False
        mock_resp.status_code = 502
        mock_resp.text = "Bad Gateway"
        with (
            patch.object(settings, "daily_report_ai_enabled", True),
            patch.object(settings, "llm_api_key", "sk-test"),
            patch("app.services.daily_report.httpx.post", return_value=mock_resp),
        ):
            body, ai_used, reason = summarize_daily_report_with_ai("Test Title", "raw-metrics")

        self.assertEqual(body, "raw-metrics")
        self.assertFalse(ai_used)
        self.assertIn("HTTP 502", reason or "")

    def test_exception_falls_back_to_raw_body(self) -> None:
        with (
            patch.object(settings, "daily_report_ai_enabled", True),
            patch.object(settings, "llm_api_key", "sk-test"),
            patch("app.services.daily_report.httpx.post", side_effect=TimeoutError("timed out")),
        ):
            body, ai_used, reason = summarize_daily_report_with_ai("Test Title", "raw-metrics")

        self.assertEqual(body, "raw-metrics")
        self.assertFalse(ai_used)
        self.assertIn("TimeoutError", reason or "")


if __name__ == "__main__":
    unittest.main()
