"""test_health_router.py — Tests for Nova's health monitoring, intent routing, and core utilities.
Written by Jordan Koch."""

import io
import json
import os
import statistics
import sys
import tempfile
import time
import urllib.error
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, call, mock_open, patch

import pytest

# Ensure scripts directory is on sys.path (conftest also does this)
SCRIPTS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS_DIR))


# ---------------------------------------------------------------------------
# INTENT ROUTER — privacy enforcement, model routing, temperature, caching
# ---------------------------------------------------------------------------

class TestIntentRouterPrivacySets:
    """Verify the derived privacy sets match INTENT_MAP definitions exactly."""

    def test_cloud_intents_count_is_zero(self):
        """As of v4 (2026-04-28) ALL intents are local. Cloud count must be 0."""
        from nova_intent_router import CLOUD_INTENTS
        assert len(CLOUD_INTENTS) == 0, (
            f"Expected 0 cloud intents, found {len(CLOUD_INTENTS)}: {CLOUD_INTENTS}"
        )

    def test_private_intents_are_nonempty(self):
        from nova_intent_router import PRIVATE_INTENTS
        assert len(PRIVATE_INTENTS) >= 10, (
            f"Expected at least 10 private intents, found {len(PRIVATE_INTENTS)}"
        )

    def test_sensitive_intents_are_nonempty(self):
        from nova_intent_router import SENSITIVE_INTENTS
        assert len(SENSITIVE_INTENTS) >= 4

    def test_total_intent_count_at_least_67(self):
        from nova_intent_router import INTENT_MAP
        assert len(INTENT_MAP) >= 67, (
            f"Expected at least 67 intents, found {len(INTENT_MAP)}"
        )

    def test_private_intents_include_health(self):
        from nova_intent_router import PRIVATE_INTENTS
        health_private = {"health_query", "health_summary", "health_trend",
                          "health_alert", "health_ingest"}
        assert health_private.issubset(PRIVATE_INTENTS)

    def test_private_intents_include_memory(self):
        from nova_intent_router import PRIVATE_INTENTS
        memory_private = {"memory_recall", "memory_query", "memory_search",
                          "personal_memory", "memory_write", "memory_consolidation"}
        assert memory_private.issubset(PRIVATE_INTENTS)

    def test_private_intents_include_email(self):
        from nova_intent_router import PRIVATE_INTENTS
        email_private = {"email_recall", "email_memory", "email_reply",
                         "summarize_email_thread"}
        assert email_private.issubset(PRIVATE_INTENTS)

    def test_private_intents_include_face_imessage(self):
        from nova_intent_router import PRIVATE_INTENTS
        face_imsg = {"face_recognition", "face_identify",
                     "imessage_read", "imessage_compose"}
        assert face_imsg.issubset(PRIVATE_INTENTS)

    def test_sensitive_intents_set(self):
        from nova_intent_router import SENSITIVE_INTENTS
        expected = {"homekit_summary", "camera_analysis", "vision_analysis",
                    "slack_summary", "log_analysis", "relationship_tracker"}
        assert expected.issubset(SENSITIVE_INTENTS)

    def test_voice_intents_set(self):
        from nova_intent_router import VOICE_INTENTS
        expected = {"conversation", "realtime_chat", "slack_reply",
                    "slack_post", "herd_outreach"}
        assert VOICE_INTENTS == expected

    def test_all_intents_are_local_backend(self):
        """Every single intent must use Backend.LOCAL as of v4."""
        from nova_intent_router import INTENT_MAP, Backend
        for intent, (backend, _, _) in INTENT_MAP.items():
            assert backend == Backend.LOCAL, (
                f"Intent '{intent}' uses {backend}, expected LOCAL"
            )

    def test_no_cloud_privacy_level(self):
        """No intent should have privacy='cloud' in the current v4 config."""
        from nova_intent_router import INTENT_MAP
        for intent, (_, _, privacy) in INTENT_MAP.items():
            assert privacy != "cloud", (
                f"Intent '{intent}' has privacy='cloud' which violates v4 policy"
            )


# TestIntentRouterModelSelection: removed 2026-12-04 — nova_intent_router.py was retired (now a shim over nova_llm;
# its replacement is covered by tests/test_nova_llm.py and tests/test_nova_inference_router.py).

# TestIntentRouterTemperature: removed 2026-12-04 — nova_intent_router.py was retired (now a shim over nova_llm;
# its replacement is covered by tests/test_nova_llm.py and tests/test_nova_inference_router.py).

# TestIntentRouterRouteFunction: removed 2026-12-04 — nova_intent_router.py was retired (now a shim over nova_llm;
# its replacement is covered by tests/test_nova_llm.py and tests/test_nova_inference_router.py).

# TestIntentRouterCaching: removed 2026-12-04 — nova_intent_router.py was retired (now a shim over nova_llm;
# its replacement is covered by tests/test_nova_llm.py and tests/test_nova_inference_router.py).

# TestIntentRouterModels: removed 2026-12-04 — nova_intent_router.py was retired (now a shim over nova_llm;
# its replacement is covered by tests/test_nova_llm.py and tests/test_nova_inference_router.py).

# TestIntentRouterQueryLocal: removed 2026-12-04 — nova_intent_router.py was retired (now a shim over nova_llm;
# its replacement is covered by tests/test_nova_llm.py and tests/test_nova_inference_router.py).

# TestIntentRouterCLI: removed 2026-12-04 — nova_intent_router.py was retired (now a shim over nova_llm;
# its replacement is covered by tests/test_nova_llm.py and tests/test_nova_inference_router.py).

class TestMemoryFirstClassify:
    """Test classify_query() for all source rule pattern groups."""

    def _classify(self, query):
        from nova_memory_first import classify_query
        return classify_query(query)

    def test_imessage_pattern(self):
        sources, labels, _ = self._classify("show me iMessage from Sam")
        assert "imessage" in sources
        assert "iMessage" in labels

    def test_slack_pattern(self):
        sources, labels, _ = self._classify("what did he say in slack?")
        assert "slack_general" in sources

    def test_security_camera_pattern(self):
        sources, labels, _ = self._classify("check the front door camera")
        assert "security" in sources

    def test_calendar_pattern(self):
        sources, labels, _ = self._classify("what meetings do I have today?")
        assert "calendar" in sources

    def test_email_pattern(self):
        sources, labels, _ = self._classify("find the email from Jason")
        assert "email_archive" in sources

    def test_health_pattern(self):
        sources, labels, _ = self._classify("what was my blood pressure?")
        assert "apple_health" in sources

    def test_music_rave_pattern(self):
        sources, labels, _ = self._classify("tell me about the raves in 2002")
        assert "music" in sources or "socal_rave" in sources

    def test_code_project_pattern(self):
        sources, labels, _ = self._classify("what's new with MLXCode?")
        assert "project_docs" in sources

    def test_people_pattern_prefers_search(self):
        sources, labels, prefer = self._classify("who is Sam?")
        assert prefer is True

    def test_corvette_pattern(self):
        sources, labels, _ = self._classify("what torque does the C6 make?")
        assert "corvette_workshop_manual" in sources

    def test_horror_pattern(self):
        sources, labels, _ = self._classify("tell me about Jason Voorhees")
        assert "horror" in sources

    def test_cooking_pattern(self):
        sources, labels, _ = self._classify("do you have a cocktail recipe?")
        assert "cooking" in sources or "cocktails" in sources

    def test_infrastructure_pattern(self):
        sources, labels, _ = self._classify("is the NAS responding?")
        assert "infrastructure" in sources

    def test_demonology_pattern(self):
        sources, labels, _ = self._classify("tell me about the Goetia")
        assert "demonology" in sources

    def test_punk_hardcore_pattern(self):
        sources, labels, _ = self._classify("tell me about Black Flag")
        assert "hardcore_punk" in sources

    def test_sre_pattern(self):
        sources, labels, _ = self._classify("what are error budgets in SRE?")
        assert "sre" in sources

    def test_appviewx_pattern(self):
        sources, labels, _ = self._classify("what's the AppViewX migration status?")
        assert "work_knowledge" in sources

    def test_default_sources_when_no_match(self):
        sources, labels, _ = self._classify("xyzzy blorp zagnuts")
        from nova_memory_first import DEFAULT_SOURCES
        assert sources == DEFAULT_SOURCES
        assert "general" in labels

    def test_multiple_rules_merge_sources(self):
        """A query matching both email and health should merge sources."""
        sources, labels, _ = self._classify("email about blood pressure reading")
        assert "email_archive" in sources or "email" in sources
        assert "apple_health" in sources or "health" in sources
        assert len(labels) >= 2

    def test_reddit_pattern(self):
        sources, labels, _ = self._classify("what was on reddit about this?")
        assert "reddit" in sources

    def test_comics_pattern(self):
        sources, labels, _ = self._classify("who would win, Hulk vs Superman?")
        assert "comic_books" in sources

    def test_history_pattern(self):
        sources, labels, _ = self._classify("tell me about ancient civilizations")
        assert "history" in sources

    def test_home_repair_pattern(self):
        sources, labels, _ = self._classify("how do I fix plumbing?")
        assert "home_repair" in sources

    def test_drag_racing_pattern(self):
        sources, labels, _ = self._classify("what is a quarter mile time?")
        assert "drag_racing" in sources

    def test_comedy_pattern(self):
        sources, labels, _ = self._classify("tell me about Dave Chappelle's stand-up")
        assert "comedy" in sources

    def test_vehicles_pattern(self):
        sources, labels, _ = self._classify("engine swap on the race car build")
        assert "vehicles" in sources

    def test_trivia_pattern(self):
        sources, labels, _ = self._classify("trivia: who invented the telephone?")
        assert "trivia" in sources

    def test_religion_pattern(self):
        sources, labels, _ = self._classify("what do you know about Christian theology?")
        assert "religion" in sources

    def test_gardening_pattern(self):
        sources, labels, _ = self._classify("when should I plant tomato seeds?")
        assert "gardening" in sources

    def test_world_knowledge_pattern(self):
        sources, labels, _ = self._classify("what country has the highest GDP?")
        assert "world_factbook" in sources

    def test_local_knowledge_pattern(self):
        sources, labels, _ = self._classify("tell me about gang activity in LA")
        assert "local_knowledge" in sources or "gang_data" in sources

    def test_lyrics_pattern(self):
        sources, labels, _ = self._classify("what are the lyrics to that song?")
        assert "music_lyrics" in sources

    def test_devo_music_pattern(self):
        sources, labels, _ = self._classify("tell me about Devo and Booji Boy")
        assert "music" in sources


class TestMemoryFirstRecall:
    """Test recall() and search() HTTP calls."""

    @patch("nova_memory_first.urllib.request.urlopen")
    def test_recall_returns_list(self, mock_urlopen):
        from nova_memory_first import recall
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps(
            [{"text": "memory1", "source": "test"}]
        ).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = mock_response
        result = recall("test query")
        assert len(result) == 1
        assert result[0]["text"] == "memory1"

    @patch("nova_memory_first.urllib.request.urlopen")
    def test_recall_handles_dict_response(self, mock_urlopen):
        from nova_memory_first import recall
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps(
            {"memories": [{"text": "m1"}]}
        ).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = mock_response
        result = recall("test")
        assert len(result) == 1

    @patch("nova_memory_first.urllib.request.urlopen", side_effect=Exception("timeout"))
    def test_recall_returns_empty_on_error(self, mock_urlopen):
        from nova_memory_first import recall
        # recall() consults the Redis cache before the HTTP call; keep the test offline.
        with patch("nova_memory_first._cache_get", return_value=None), patch("nova_memory_first._cache_set"):
            mock_urlopen.side_effect = OSError("memory server down")
            result = recall("test")
        assert result == []

    @patch("nova_memory_first.urllib.request.urlopen")
    def test_search_returns_list(self, mock_urlopen):
        from nova_memory_first import search
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps(
            {"results": [{"text": "found", "source": "test"}]}
        ).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = mock_response
        result = search("test query")
        assert len(result) == 1

    @patch("nova_memory_first.urllib.request.urlopen", side_effect=Exception("err"))
    def test_search_returns_empty_on_error(self, mock_urlopen):
        from nova_memory_first import search
        assert search("test") == []


class TestMemoryFirstBatchRecall:
    """Test batch_recall() including fallback behavior."""

    @patch("nova_memory_first.urllib.request.urlopen")
    def test_batch_recall_success(self, mock_urlopen):
        from nova_memory_first import batch_recall
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps({
            "results": [
                {"query": "q1", "memories": [{"text": "m1"}]},
                {"query": "q2", "memories": [{"text": "m2"}]},
            ]
        }).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = mock_response
        results = batch_recall([{"q": "q1"}, {"q": "q2"}])
        assert len(results) == 2

    @patch("nova_memory_first.recall")
    @patch("nova_memory_first.urllib.request.urlopen", side_effect=Exception("err"))
    def test_batch_recall_fallback_to_individual(self, mock_urlopen, mock_recall):
        from nova_memory_first import batch_recall
        mock_recall.return_value = [{"text": "fallback"}]
        results = batch_recall([{"q": "q1"}])
        assert len(results) == 1
        assert results[0]["memories"] == [{"text": "fallback"}]
        mock_recall.assert_called_once()


class TestMemoryFirstFormatResult:
    """Test format_result() output formatting."""

    def test_format_result_basic(self):
        from nova_memory_first import format_result
        item = {"text": "Hello world", "source": "test", "score": 0.95}
        output = format_result(item, 1)
        assert "[1]" in output
        assert "(test" in output
        assert "0.95" in output
        assert "Hello world" in output

    def test_format_result_truncates_long_text(self):
        from nova_memory_first import format_result
        item = {"text": "x" * 500, "source": "test"}
        output = format_result(item, 1)
        # Text should be truncated to 400 chars
        text_part = output.split("\n", 1)[1]
        assert len(text_part) <= 400

    def test_format_result_no_score(self):
        from nova_memory_first import format_result
        item = {"text": "data", "source": "health"}
        output = format_result(item, 3)
        assert "[3]" in output
        assert "relevance" not in output

    def test_format_result_metadata_source_fallback(self):
        from nova_memory_first import format_result
        item = {"text": "data", "metadata": {"source": "email_archive"}}
        output = format_result(item, 1)
        assert "email_archive" in output


class TestMemoryFirstPipeline:
    """Test memory_lookup() full pipeline."""

    @patch("nova_memory_first.batch_recall")
    @patch("nova_memory_first.search")
    @patch("nova_memory_first.recall")
    def test_memory_lookup_returns_results(self, mock_recall, mock_search, mock_batch):
        from nova_memory_first import memory_lookup
        mock_batch.return_value = [
            {"query": "q", "memories": [{"text": "batch result", "source": "test"}]}
        ]
        mock_recall.return_value = [{"text": "broad result", "source": "general"}]
        mock_search.return_value = []
        results, sources_searched, labels = memory_lookup("hello world")
        assert len(results) >= 1

    @patch("nova_memory_first.batch_recall", return_value=[])
    @patch("nova_memory_first.search", return_value=[])
    @patch("nova_memory_first.recall", return_value=[])
    def test_memory_lookup_empty_results(self, mock_recall, mock_search, mock_batch):
        from nova_memory_first import memory_lookup
        results, sources_searched, labels = memory_lookup("xyzzy unknown thing")
        assert results == []


# ---------------------------------------------------------------------------
# NOVA CONFIG — keychain, constants, post_both
# ---------------------------------------------------------------------------

class TestNovaConfig:
    """Test nova_config.py functions and constants."""

    def test_slack_channel_constants_defined(self):
        import nova_config
        assert nova_config.SLACK_CHAN == "C0AMNQ5GX70"
        assert nova_config.SLACK_NOTIFY == "C0ATAF7NZG9"
        assert nova_config.JORDAN_DM == "D0AMPB3F4T0"

    def test_vector_url_defined(self):
        import nova_config
        assert nova_config.VECTOR_URL.startswith("http://")
        assert "18790" in nova_config.VECTOR_URL

    def test_discord_constants_defined(self):
        import nova_config
        assert nova_config.DISCORD_CHAT
        assert nova_config.DISCORD_NOTIFY

    def test_channel_map_maps_slack_to_discord(self):
        import nova_config
        assert nova_config.SLACK_CHAN in nova_config.CHANNEL_MAP
        assert nova_config.CHANNEL_MAP[nova_config.SLACK_CHAN] == nova_config.DISCORD_CHAT

    @patch("nova_config.subprocess.run")
    def test_keychain_returns_value_on_success(self, mock_run):
        import nova_config
        mock_run.return_value = MagicMock(returncode=0, stdout="test-secret\n")
        result = nova_config._keychain("test-service", "nova", required=False)
        assert result == "test-secret"

    @patch("nova_config.subprocess.run")
    def test_keychain_returns_empty_on_failure_non_required(self, mock_run):
        import nova_config
        mock_run.return_value = MagicMock(returncode=44, stdout="")
        result = nova_config._keychain("missing-service", "nova", required=False)
        assert result == ""

    @patch("nova_config.subprocess.run")
    def test_keychain_exits_on_failure_when_required(self, mock_run):
        import nova_config
        mock_run.return_value = MagicMock(returncode=44, stdout="")
        with pytest.raises(SystemExit):
            nova_config._keychain("missing-service", "nova", required=True)

    @patch("nova_config._keychain", return_value="xoxb-test")
    def test_slack_bot_token_from_keychain(self, mock_kc):
        import nova_config
        token = nova_config.slack_bot_token()
        assert token == "xoxb-test"

    @patch("nova_config._keychain", return_value="")
    def test_slack_bot_token_falls_back_to_env(self, mock_kc, monkeypatch):
        import nova_config
        monkeypatch.setenv("NOVA_SLACK_BOT_TOKEN", "xoxb-env-token")
        token = nova_config.slack_bot_token()
        assert token == "xoxb-env-token"

    @patch("nova_config._keychain", return_value="")
    def test_slack_bot_token_rejects_placeholder(self, mock_kc, monkeypatch):
        import nova_config
        monkeypatch.setenv("NOVA_SLACK_BOT_TOKEN", "${NOVA_SLACK_BOT_TOKEN}")
        token = nova_config.slack_bot_token()
        assert token == ""

    @patch("nova_config.post_discord")
    @patch("nova_config.slack_bot_token", return_value="xoxb-test")
    def test_post_both_calls_slack_and_discord(self, mock_token, mock_discord):
        import nova_config
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({"ok": True}).encode()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        with patch("urllib.request.urlopen", return_value=mock_resp) as mock_urlopen:
            nova_config.post_both("hello", slack_channel=nova_config.SLACK_CHAN)
            mock_urlopen.assert_called_once()
        mock_discord.assert_called_once()

    @patch("nova_config.post_discord")
    @patch("nova_config.slack_bot_token", return_value="")
    def test_post_both_skips_slack_without_token(self, mock_token, mock_discord):
        import nova_config
        nova_config.post_both("hello")
        # Discord should still be called
        mock_discord.assert_called_once()


# ---------------------------------------------------------------------------
# NOVA LOGGER — JSON-lines, rotation, level filtering
# ---------------------------------------------------------------------------

class TestNovaLogger:
    """Test nova_logger.py structured logging."""

    def test_log_writes_jsonl_format(self, tmp_path):
        import nova_logger
        orig_file = nova_logger.LOG_FILE
        orig_dir = nova_logger.LOG_DIR
        nova_logger.LOG_DIR = tmp_path
        nova_logger.LOG_FILE = tmp_path / "nova.jsonl"
        try:
            nova_logger.log("test message", level=nova_logger.LOG_INFO, source="test_suite")
            content = nova_logger.LOG_FILE.read_text()
            entry = json.loads(content.strip())
            assert entry["msg"] == "test message"
            assert entry["level"] == "info"
            assert entry["source"] == "test_suite"
            assert "ts" in entry
        finally:
            nova_logger.LOG_FILE = orig_file
            nova_logger.LOG_DIR = orig_dir

    def test_log_extra_dict_serialized(self, tmp_path):
        import nova_logger
        orig_file = nova_logger.LOG_FILE
        orig_dir = nova_logger.LOG_DIR
        nova_logger.LOG_DIR = tmp_path
        nova_logger.LOG_FILE = tmp_path / "nova.jsonl"
        try:
            nova_logger.log("with extra", source="test",
                            extra={"host": "localhost", "port": 5432})
            content = nova_logger.LOG_FILE.read_text()
            entry = json.loads(content.strip())
            assert entry["extra"]["host"] == "localhost"
            assert entry["extra"]["port"] == 5432
        finally:
            nova_logger.LOG_FILE = orig_file
            nova_logger.LOG_DIR = orig_dir

    def test_level_filtering_skips_debug_by_default(self, tmp_path):
        import nova_logger
        orig_file = nova_logger.LOG_FILE
        orig_dir = nova_logger.LOG_DIR
        orig_min = nova_logger.MIN_LEVEL
        nova_logger.LOG_DIR = tmp_path
        nova_logger.LOG_FILE = tmp_path / "nova.jsonl"
        nova_logger.MIN_LEVEL = nova_logger.LOG_INFO
        try:
            nova_logger.log("debug msg", level=nova_logger.LOG_DEBUG, source="test")
            if nova_logger.LOG_FILE.exists():
                content = nova_logger.LOG_FILE.read_text()
                assert content.strip() == ""
            # Debug messages should be filtered out
        finally:
            nova_logger.LOG_FILE = orig_file
            nova_logger.LOG_DIR = orig_dir
            nova_logger.MIN_LEVEL = orig_min

    def test_log_rotation_shifts_files(self, tmp_path):
        import nova_logger
        orig_file = nova_logger.LOG_FILE
        orig_dir = nova_logger.LOG_DIR
        orig_max = nova_logger.MAX_SIZE_BYTES
        nova_logger.LOG_DIR = tmp_path
        nova_logger.LOG_FILE = tmp_path / "nova.jsonl"
        nova_logger.MAX_SIZE_BYTES = 100  # tiny size to trigger rotation
        try:
            # Write enough to trigger rotation
            for i in range(20):
                nova_logger.log(f"message {i}" * 10, source="test")
            # Check that rotated file exists
            assert (tmp_path / "nova.jsonl.1").exists()
        finally:
            nova_logger.LOG_FILE = orig_file
            nova_logger.LOG_DIR = orig_dir
            nova_logger.MAX_SIZE_BYTES = orig_max

    def test_read_logs_returns_entries(self, tmp_path):
        import nova_logger
        orig_file = nova_logger.LOG_FILE
        orig_dir = nova_logger.LOG_DIR
        nova_logger.LOG_DIR = tmp_path
        nova_logger.LOG_FILE = tmp_path / "nova.jsonl"
        try:
            nova_logger.log("entry one", source="test", level=nova_logger.LOG_INFO)
            nova_logger.log("entry two", source="test", level=nova_logger.LOG_ERROR)
            entries = nova_logger.read_logs(n=10)
            assert len(entries) == 2
            # Newest first
            assert entries[0]["msg"] == "entry two"
        finally:
            nova_logger.LOG_FILE = orig_file
            nova_logger.LOG_DIR = orig_dir

    def test_read_logs_filters_by_level(self, tmp_path):
        import nova_logger
        orig_file = nova_logger.LOG_FILE
        orig_dir = nova_logger.LOG_DIR
        nova_logger.LOG_DIR = tmp_path
        nova_logger.LOG_FILE = tmp_path / "nova.jsonl"
        try:
            nova_logger.log("info msg", source="t", level=nova_logger.LOG_INFO)
            nova_logger.log("error msg", source="t", level=nova_logger.LOG_ERROR)
            entries = nova_logger.read_logs(n=10, level=nova_logger.LOG_ERROR)
            assert len(entries) == 1
            assert entries[0]["level"] == "error"
        finally:
            nova_logger.LOG_FILE = orig_file
            nova_logger.LOG_DIR = orig_dir

    def test_read_logs_filters_by_source(self, tmp_path):
        import nova_logger
        orig_file = nova_logger.LOG_FILE
        orig_dir = nova_logger.LOG_DIR
        nova_logger.LOG_DIR = tmp_path
        nova_logger.LOG_FILE = tmp_path / "nova.jsonl"
        try:
            nova_logger.log("a", source="alpha", level=nova_logger.LOG_INFO)
            nova_logger.log("b", source="beta", level=nova_logger.LOG_INFO)
            entries = nova_logger.read_logs(n=10, source="alpha")
            assert len(entries) == 1
            assert entries[0]["source"] == "alpha"
        finally:
            nova_logger.LOG_FILE = orig_file
            nova_logger.LOG_DIR = orig_dir


# ---------------------------------------------------------------------------
# HEALTH CHECK — job auditing, message formatting, slack delivery audit
# ---------------------------------------------------------------------------

class TestHealthCheck:
    """Test nova_health_check.py audit logic and message formatting."""

    def test_format_message_no_issues(self):
        from nova_health_check import format_message
        msg = format_message([])
        assert "All cron jobs running normally" in msg

    def test_format_message_with_errors(self):
        from nova_health_check import format_message
        issues = [
            {"severity": "error", "name": "broken_job", "reason": "5 failures"},
        ]
        msg = format_message(issues)
        assert "error" in msg.lower() or "broken_job" in msg

    def test_format_message_with_warnings(self):
        from nova_health_check import format_message
        issues = [
            {"severity": "warning", "name": "slow_job", "reason": "stale"},
        ]
        msg = format_message(issues)
        assert "warning" in msg.lower() or "slow_job" in msg

    def test_format_message_mixed_issues(self):
        from nova_health_check import format_message
        issues = [
            {"severity": "error", "name": "crash", "reason": "segfault"},
            {"severity": "warning", "name": "slow", "reason": "took 2h"},
            {"severity": "critical", "name": "db_down", "reason": "pg gone"},
        ]
        msg = format_message(issues)
        assert "crash" in msg
        assert "slow" in msg
        assert "db_down" in msg

    @patch("nova_health_check.urllib.request.urlopen")
    def test_audit_jobs_from_scheduler_api(self, mock_urlopen):
        from nova_health_check import audit_jobs
        now = datetime.now().timestamp()
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps({
            "healthy_task": {
                "enabled": True, "consecutive_failures": 0,
                "last_run": now - 3600, "last_duration": 5.0,
                "last_exit_code": 0, "schedule": "cron: */4 * * * *"
            },
            "broken_task": {
                "enabled": True, "consecutive_failures": 5,
                "last_run": now - 7200, "last_duration": 0.5,
                "last_exit_code": 1, "schedule": "cron: 0 8 * * *"
            },
        }).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = mock_response
        issues = audit_jobs()
        error_names = [i["name"] for i in issues if i["severity"] == "error"]
        assert "broken_task" in error_names

    @patch("nova_health_check.urllib.request.urlopen")
    def test_audit_jobs_detects_fast_runs(self, mock_urlopen):
        from nova_health_check import audit_jobs
        now = datetime.now().timestamp()
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps({
            "empty_promise_task": {
                "enabled": True, "consecutive_failures": 0,
                "last_run": now - 3600, "last_duration": 0.05,
                "last_exit_code": 0, "schedule": "cron: */4 * * * *"
            },
        }).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = mock_response
        issues = audit_jobs()
        assert any("empty promise" in i["reason"] for i in issues)


# ---------------------------------------------------------------------------
# HEALTH MONITOR — data reading, summarization, alerting
# ---------------------------------------------------------------------------

class TestHealthMonitor:
    """Test nova_health_monitor.py metric parsing, thresholds, and summaries."""

    def test_summarize_readings_basic(self):
        from nova_health_monitor import summarize_readings
        readings = {
            "heart_rate": [
                {"value": 72, "unit": "bpm"},
                {"value": 68, "unit": "bpm"},
                {"value": 75, "unit": "bpm"},
            ]
        }
        summaries = summarize_readings(readings)
        assert len(summaries) == 1
        assert "Heart Rate" in summaries[0]
        assert "75" in summaries[0]  # latest

    def test_summarize_readings_sleep(self):
        from nova_health_monitor import summarize_readings
        readings = {
            "sleep": [
                {"stage": "deep", "duration_min": 90},
                {"stage": "rem", "duration_min": 60},
                {"stage": "core", "duration_min": 180},
                {"stage": "awake", "duration_min": 30},
            ]
        }
        summaries = summarize_readings(readings)
        assert len(summaries) == 1
        assert "Sleep" in summaries[0]
        # Total should be 330 min = 5.5 hours (excluding awake)
        assert "5.5" in summaries[0]

    def test_summarize_readings_single_value(self):
        from nova_health_monitor import summarize_readings
        readings = {
            "blood_oxygen": [{"value": 97, "unit": "%"}]
        }
        summaries = summarize_readings(readings)
        assert "97" in summaries[0]
        assert "avg" not in summaries[0]  # single value, no average

    def test_check_alerts_high_bp(self):
        from nova_health_monitor import check_alerts
        readings = {
            "blood_pressure_sys": [{"value": 145, "unit": "mmHg"}]
        }
        alerts = check_alerts(readings)
        assert len(alerts) == 1
        assert "HIGH" in alerts[0]

    def test_check_alerts_low_oxygen(self):
        from nova_health_monitor import check_alerts
        readings = {
            "blood_oxygen": [{"value": 90, "unit": "%"}]
        }
        alerts = check_alerts(readings)
        assert len(alerts) == 1
        assert "LOW" in alerts[0]

    def test_check_alerts_normal_values(self):
        from nova_health_monitor import check_alerts
        readings = {
            "heart_rate": [{"value": 72, "unit": "bpm"}],
            "blood_oxygen": [{"value": 97, "unit": "%"}],
        }
        alerts = check_alerts(readings)
        assert len(alerts) == 0

    def test_check_alerts_high_heart_rate(self):
        from nova_health_monitor import check_alerts
        readings = {
            "heart_rate": [{"value": 125, "unit": "bpm"}]
        }
        alerts = check_alerts(readings)
        assert any("HIGH" in a for a in alerts)

    def test_check_alerts_low_heart_rate(self):
        from nova_health_monitor import check_alerts
        readings = {
            "heart_rate": [{"value": 45, "unit": "bpm"}]
        }
        alerts = check_alerts(readings)
        assert any("LOW" in a for a in alerts)

    def test_alert_thresholds_defined(self):
        from nova_health_monitor import ALERT_THRESHOLDS
        expected_keys = {"blood_pressure_sys", "blood_pressure_dia", "heart_rate",
                         "blood_oxygen", "blood_glucose", "resting_heart_rate",
                         "body_temperature"}
        assert expected_keys == set(ALERT_THRESHOLDS.keys())

    def test_state_load_default(self, tmp_path):
        from nova_health_monitor import load_state
        # Patch STATE_FILE to nonexistent
        with patch("nova_health_monitor.STATE_FILE", tmp_path / "missing.json"):
            state = load_state()
        assert state == {"last_ingest": "", "last_alert_date": ""}

    def test_state_save_and_load(self, tmp_path):
        import nova_health_monitor
        state_file = tmp_path / "state.json"
        with patch("nova_health_monitor.STATE_FILE", state_file):
            nova_health_monitor.save_state({"last_ingest": "2026-05-01", "last_alert_date": "2026-05-01"})
            state = nova_health_monitor.load_state()
        assert state["last_ingest"] == "2026-05-01"


# ---------------------------------------------------------------------------
# HEALTH INTELLIGENCE — trend detection, cross-referencing
# ---------------------------------------------------------------------------

class TestHealthIntelligence:
    """Test nova_health_intelligence.py trend detection and analysis."""

    def test_daily_averages_computation(self):
        from nova_health_intelligence import daily_averages
        daily_data = {
            "2026-04-28": {"heart_rate": [70, 72, 74]},
            "2026-04-29": {"heart_rate": [80, 82]},
        }
        avgs = daily_averages(daily_data, "heart_rate")
        assert abs(avgs["2026-04-28"] - 72.0) < 0.01
        assert abs(avgs["2026-04-29"] - 81.0) < 0.01

    def test_daily_averages_missing_type(self):
        from nova_health_intelligence import daily_averages
        daily_data = {"2026-04-28": {"steps": [5000]}}
        avgs = daily_averages(daily_data, "heart_rate")
        assert avgs == {}

    def test_detect_trends_rising_heart_rate(self):
        from nova_health_intelligence import detect_trends
        # Create 5 days of steadily rising resting HR
        daily_data = {}
        base_date = date(2026, 4, 24)
        for i in range(5):
            d = (base_date + timedelta(days=i)).isoformat()
            daily_data[d] = {"resting_heart_rate": [60 + i * 3]}  # 60, 63, 66, 69, 72 -- change=12 over threshold of 8
        alerts = detect_trends(daily_data)
        rising_alerts = [a for a in alerts if a["type"] == "resting_heart_rate" and a["pattern"] == "rising"]
        assert len(rising_alerts) >= 1

    def test_detect_trends_stable_values(self):
        from nova_health_intelligence import detect_trends
        daily_data = {}
        base_date = date(2026, 4, 24)
        for i in range(5):
            d = (base_date + timedelta(days=i)).isoformat()
            daily_data[d] = {"resting_heart_rate": [70]}  # stable
        alerts = detect_trends(daily_data)
        hr_alerts = [a for a in alerts if a["type"] == "resting_heart_rate"]
        rising_or_falling = [a for a in hr_alerts if a["pattern"] in ("rising", "falling")]
        assert len(rising_or_falling) == 0

    def test_detect_trends_sustained_high(self):
        from nova_health_intelligence import detect_trends
        daily_data = {}
        base_date = date(2026, 4, 24)
        for i in range(5):
            d = (base_date + timedelta(days=i)).isoformat()
            daily_data[d] = {"resting_heart_rate": [90]}  # above 85 threshold
        alerts = detect_trends(daily_data)
        sustained = [a for a in alerts if a["pattern"] == "sustained_high"]
        assert len(sustained) >= 1

    def test_detect_trends_falling_hrv(self):
        from nova_health_intelligence import detect_trends
        daily_data = {}
        base_date = date(2026, 4, 24)
        for i in range(5):
            d = (base_date + timedelta(days=i)).isoformat()
            daily_data[d] = {"hrv": [50 - i * 4]}  # 50, 46, 42, 38, 34 -- dropping
        alerts = detect_trends(daily_data)
        falling = [a for a in alerts if a["type"] == "hrv" and a["pattern"] == "falling"]
        assert len(falling) >= 1

    def test_detect_trends_insufficient_data(self):
        from nova_health_intelligence import detect_trends
        daily_data = {"2026-04-28": {"resting_heart_rate": [70]}}
        alerts = detect_trends(daily_data)
        assert len(alerts) == 0

    def test_trend_alerts_config_completeness(self):
        from nova_health_intelligence import TREND_ALERTS
        expected = {"resting_heart_rate", "blood_pressure_sys", "blood_pressure_dia",
                    "heart_rate", "hrv", "blood_oxygen", "weight"}
        assert set(TREND_ALERTS.keys()) == expected
        for key, cfg in TREND_ALERTS.items():
            assert "window_days" in cfg
            assert "label" in cfg
            assert "unit" in cfg
            assert "advice" in cfg


# ---------------------------------------------------------------------------
# HEALTH CORRELATION — cross-reference health with activity
# ---------------------------------------------------------------------------

class TestHealthCorrelation:
    """Test nova_health_correlation.py correlation functions."""

    def test_safe_avg_empty(self):
        from nova_health_correlation import _safe_avg
        assert _safe_avg([]) == 0.0

    def test_safe_avg_values(self):
        from nova_health_correlation import _safe_avg
        assert _safe_avg([10, 20, 30]) == 20.0

    def test_classify_day_weekday(self):
        from nova_health_correlation import _classify_day
        # 2026-05-01 is a Friday (weekday)
        assert _classify_day("2026-05-01") == "weekday"

    def test_classify_day_weekend(self):
        from nova_health_correlation import _classify_day
        # 2026-05-02 is a Saturday
        assert _classify_day("2026-05-02") == "weekend"

    def test_correlate_sleep_vs_meetings_significant_diff(self):
        from nova_health_correlation import correlate_sleep_vs_meetings
        health = {
            "2026-04-28": {"sleep_hours": 5.0},   # meeting-heavy day
            "2026-04-29": {"sleep_hours": 5.5},   # meeting-heavy day
            "2026-04-30": {"sleep_hours": 8.0},   # light day
            "2026-05-01": {"sleep_hours": 7.5},   # light day
        }
        calendar = {
            "2026-04-28": 5, "2026-04-29": 4,     # heavy
            "2026-04-30": 1, "2026-05-01": 1,     # light
        }
        result = correlate_sleep_vs_meetings(health, calendar)
        assert result is not None
        assert "Sleep" in result["title"]
        assert abs(result["diff_hours"]) > 0.3

    def test_correlate_sleep_vs_meetings_no_calendar(self):
        from nova_health_correlation import correlate_sleep_vs_meetings
        health = {"2026-04-28": {"sleep_hours": 7.0}}
        result = correlate_sleep_vs_meetings(health, {})
        assert result is None

    def test_correlate_hr_vs_meetings(self):
        from nova_health_correlation import correlate_hr_vs_meetings
        health = {
            "2026-04-28": {"resting_heart_rate": 75},
            "2026-04-29": {"resting_heart_rate": 78},
            "2026-04-30": {"resting_heart_rate": 65},
            "2026-05-01": {"resting_heart_rate": 63},
        }
        calendar = {"2026-04-28": 3, "2026-04-29": 4}  # only these days have meetings
        result = correlate_hr_vs_meetings(health, calendar)
        assert result is not None
        assert result["diff_bpm"] > 2.0

    def test_correlate_hrv_weekday_weekend(self):
        from nova_health_correlation import correlate_hrv_weekday_weekend
        health = {
            "2026-04-27": {"hrv": 45},   # Sunday (weekend)
            "2026-04-28": {"hrv": 30},   # Monday (weekday)
            "2026-05-02": {"hrv": 50},   # Saturday (weekend)
            "2026-05-01": {"hrv": 32},   # Friday (weekday)
        }
        result = correlate_hrv_weekday_weekend(health)
        assert result is not None
        assert "Weekend" in result["title"]
        assert result["diff_ms"] > 2.0

    def test_correlate_steps_vs_coding(self):
        from nova_health_correlation import correlate_steps_vs_coding
        health = {
            "2026-04-28": {"steps": 3000},
            "2026-04-29": {"steps": 2500},
            "2026-04-30": {"steps": 8000},
            "2026-05-01": {"steps": 9000},
        }
        coding = {"2026-04-28": 5, "2026-04-29": 3}  # only these are coding days
        result = correlate_steps_vs_coding(health, coding)
        assert result is not None
        assert "Steps" in result["title"]
        assert result["diff_steps"] < -500  # fewer steps on coding days

    def test_correlate_steps_vs_coding_no_diff(self):
        from nova_health_correlation import correlate_steps_vs_coding
        health = {
            "2026-04-28": {"steps": 5000},
            "2026-04-29": {"steps": 5100},
        }
        coding = {"2026-04-28": 1}
        result = correlate_steps_vs_coding(health, coding)
        # Diff is less than 500 so should be None
        assert result is None

    def test_compute_summaries(self):
        from nova_health_correlation import compute_summaries
        health = {
            "2026-04-28": {"sleep_hours": 7.0, "steps": 6000},
            "2026-04-29": {"sleep_hours": 6.5, "steps": 8000},
            "2026-04-30": {"sleep_hours": 7.5, "steps": 5000},
            "2026-05-01": {"sleep_hours": 8.0, "steps": 7000},
        }
        summaries = compute_summaries(health)
        assert len(summaries) == 2  # sleep_hours and steps
        text = " ".join(summaries)
        assert "Sleep Hours" in text
        assert "Steps" in text

    def test_load_health_data_missing_dir(self, tmp_path):
        from nova_health_correlation import load_health_data
        with patch("nova_health_correlation.HEALTH_DIR", tmp_path / "nonexistent"):
            result = load_health_data(7)
        assert result == {}

    def test_load_health_data_reads_json_files(self, tmp_path):
        from nova_health_correlation import load_health_data
        # Create a test health file
        today = date.today().isoformat()
        health_file = tmp_path / f"{today}.json"
        health_file.write_text(json.dumps({
            "sleep_hours": 7.5,
            "resting_heart_rate": 62,
            "steps": 8000,
        }))
        with patch("nova_health_correlation.HEALTH_DIR", tmp_path):
            result = load_health_data(7)
        assert today in result
        assert result[today]["sleep_hours"] == 7.5


# ---------------------------------------------------------------------------
# HEALTHKIT RECEIVER — HTTP handler logic
# ---------------------------------------------------------------------------

class TestHealthKitReceiver:
    """Test nova_healthkit_receiver.py handler logic."""

    def test_handler_rejects_non_health_path(self):
        """HealthHandler.do_POST sends 404 for non-/health paths."""
        from nova_healthkit_receiver import HealthHandler
        handler = MagicMock(spec=HealthHandler)
        handler.path = "/wrong"
        HealthHandler.do_POST(handler)
        handler.send_error.assert_called_with(404)

    def test_handler_rejects_invalid_json(self):
        from nova_healthkit_receiver import HealthHandler
        handler = MagicMock(spec=HealthHandler)
        handler.path = "/health"
        handler.headers = {"Content-Length": "11"}
        handler.rfile = io.BytesIO(b"not json!!!")
        HealthHandler.do_POST(handler)
        handler.send_error.assert_called()

    def test_handler_get_returns_no_data(self, tmp_path):
        from nova_healthkit_receiver import HealthHandler
        handler = MagicMock(spec=HealthHandler)
        handler.path = "/health"
        handler.wfile = io.BytesIO()
        with patch("nova_healthkit_receiver.HEALTH_DIR", tmp_path):
            HealthHandler.do_GET(handler)
        handler.send_response.assert_called_with(200)


# ---------------------------------------------------------------------------
# HEALTHKIT EXPORT — path and permission setup
# ---------------------------------------------------------------------------

class TestHealthKitExport:
    """Test nova_healthkit_export.py configuration."""

    def test_health_dir_path(self):
        from nova_healthkit_export import HEALTH_DIR
        assert ".openclaw/private/health" in str(HEALTH_DIR)

    def test_output_path(self):
        from nova_healthkit_export import OUTPUT_PATH
        assert OUTPUT_PATH.name == "latest.json"


# ---------------------------------------------------------------------------
# INTEGRATION TESTS (require live services)
# ---------------------------------------------------------------------------

@pytest.mark.integration
# TestIntentRouterIntegration: removed 2026-12-04 — nova_intent_router.py was retired (now a shim over nova_llm;
# its replacement is covered by tests/test_nova_llm.py and tests/test_nova_inference_router.py).

class TestMemoryFirstIntegration:
    """Integration tests that require the memory server (port 18790)."""

    def test_vector_server_reachable(self):
        import urllib.request
        try:
            urllib.request.urlopen("http://127.0.0.1:18790/health", timeout=3)
        except Exception:
            pytest.skip("Vector memory server not running")

    def test_recall_real(self):
        from nova_memory_first import recall
        try:
            results = recall("test query", n=1)
        except Exception:
            pytest.skip("Memory server not available")
        assert isinstance(results, list)


# ---------------------------------------------------------------------------
# FUNCTIONAL TESTS (end-to-end workflows)
# ---------------------------------------------------------------------------

@pytest.mark.functional
class TestHealthMonitoringWorkflow:
    """End-to-end health monitoring workflow tests."""

    @patch("nova_health_monitor.slack_dm")
    @patch("nova_health_monitor.vector_remember")
    @patch("nova_health_monitor.vector_remember_async")
    @patch("nova_health_monitor.read_health_data")
    def test_ingest_workflow_stores_and_alerts(self, mock_read, mock_async, mock_remember, mock_dm):
        from nova_health_monitor import ingest
        mock_read.return_value = {
            "period_hours": 24,
            "start": "2026-05-01",
            "end": "2026-05-02",
            "readings": {
                "heart_rate": [
                    {"value": 72, "unit": "bpm"},
                    {"value": 130, "unit": "bpm"},  # HIGH alert
                ],
                "blood_oxygen": [{"value": 97, "unit": "%"}],
            }
        }
        with patch("nova_health_monitor.load_state", return_value={"last_ingest": "", "last_alert_date": ""}):
            with patch("nova_health_monitor.save_state"):
                ingest(hours=24)
        # Should store in vector memory
        mock_remember.assert_called_once()
        # Should alert on high heart rate
        mock_dm.assert_called_once()
        alert_text = mock_dm.call_args[0][0]
        assert "HIGH" in alert_text


@pytest.mark.functional
# TestIntentRouterWorkflow: removed 2026-12-04 — nova_intent_router.py was retired (now a shim over nova_llm;
# its replacement is covered by tests/test_nova_llm.py and tests/test_nova_inference_router.py).

class TestOutputFormatting:
    """Verify output formatting for CLI and Slack delivery."""

    def test_health_check_message_includes_date(self):
        from nova_health_check import format_message
        msg = format_message([])
        # Should include the day name
        today_name = datetime.now().strftime("%A")
        assert today_name in msg

    def test_health_check_error_count_label(self):
        from nova_health_check import format_message
        issues = [{"severity": "error", "name": "j1", "reason": "fail"}]
        msg = format_message(issues)
        assert "1 error" in msg
        # Plural check
        issues2 = [
            {"severity": "error", "name": "j1", "reason": "fail"},
            {"severity": "error", "name": "j2", "reason": "fail"},
        ]
        msg2 = format_message(issues2)
        assert "2 errors" in msg2

    def test_intent_router_shim_has_zero_cloud(self):
        import nova_intent_router                      # retired 2026-12-04: a shim over nova_llm, still zero cloud
        assert nova_intent_router.CLOUD_INTENTS == frozenset()

    def test_memory_first_format_result_indexing(self):
        from nova_memory_first import format_result
        for i in range(1, 5):
            output = format_result({"text": f"item{i}", "source": "test"}, i)
            assert f"[{i}]" in output

    def test_health_monitor_summary_format(self):
        from nova_health_monitor import summarize_readings
        readings = {
            "blood_pressure_sys": [
                {"value": 120, "unit": "mmHg"},
                {"value": 125, "unit": "mmHg"},
                {"value": 118, "unit": "mmHg"},
            ]
        }
        summaries = summarize_readings(readings)
        assert len(summaries) == 1
        summary = summaries[0]
        assert "Blood Pressure Sys" in summary
        assert "118" in summary  # latest
        assert "120-125" in summary or "118-125" in summary  # range
