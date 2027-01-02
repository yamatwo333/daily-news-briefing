from datetime import datetime, timezone
import unittest
from cloud_test.build import prepare_new_input
from cloud_test.daily_guard import classify_fetch_error


class RecoveryTests(unittest.TestCase):
    def test_query_outage_is_distinct_from_article_failure_and_denial(self):
        error = dict(kind="search_service", http_status=503)
        self.assertEqual(classify_fetch_error(error)["action"], "retry_search_after_wait")
        self.assertEqual(classify_fetch_error(dict(http_status=503))["action"], "exclude_article")
        self.assertEqual(classify_fetch_error(dict(error, tool_authorization="denied"))["action"], "stop_operation")

    def test_hosted_only_coverage_gates_new_input(self):
        now = datetime.now(timezone.utc)
        url = "https://example.org/today"
        text = "まずは、経済のニュースです。\n\n今日の発表です。\n" + "今日の新しい事実を伝えます。" * 8
        candidate = dict(id="a", source_urls=[url], body_verified=True, facts_verified=True, in_window=True, newsworthy=True)
        evidence = dict(candidates=[candidate], elapsed_seconds=1800)
        data = dict(schema_version=1, id=now.strftime("test-%Y%m%dT%H%M%SZ"), cutoff_at=now.isoformat(), written_at=now.isoformat(),
                    manuscript=text, edition=dict(kind="compact", story_count=1), sources=[dict(title="発表", url=url)], hosted_coverage=evidence)
        prepare_new_input(data)
        evidence["elapsed_seconds"] = 0
        with self.assertRaises(ValueError):
            prepare_new_input(data)
        evidence["elapsed_seconds"] = 1800
        candidate["source_urls"] = ["https://example.org/other"]
        with self.assertRaises(ValueError):
            prepare_new_input(data)
