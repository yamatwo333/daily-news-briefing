import unittest
from http.client import IncompleteRead
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from cloud_test import build, verify_publication
from cloud_test.daily_guard import recovery_decision
from scripts import news_public_sources as sources


class Checkpoints(unittest.TestCase):
    now = "2026-12-23T08:00:00+09:00"
    old = "2026-12-22T07:05:00+09:00"
    current = "2026-12-22T22:05:00Z"
    sample_run = dict(name="NEWS delivery", status="completed", conclusion="success",
               run_id=123, input_commit="abc", head_sha="abc", branch_head="abc",
               run_attempt=1, denied=False)

    def test_missed_start_and_unknown_read_are_distinct(self):
        result = recovery_decision(self.now, self.old, "2026-12-22")
        self.assertEqual(result["action"], "start_research")
        self.assertEqual(recovery_decision(self.now, self.old)["action"], "inspect_source_request")
        self.assertEqual(recovery_decision(self.now, None)["action"], "stop_and_report")
        self.assertEqual(recovery_decision(self.now, self.old, "2026-12-24")["action"], "stop_and_report")

    def test_resume_from_source_job_without_second_collection(self):
        run = dict(self.sample_run, name="NEWS article sources")
        result = recovery_decision(self.now, self.old, "2026-12-23", run)
        self.assertEqual(result["action"], "reuse_sources")
        self.assertFalse(result["write_input"])

    def test_require_all_four_jobs_on_correct_input(self):
        jobs = dict.fromkeys(("checks", "build", "deploy", "verify-publication"), "success")
        run = dict(self.sample_run, jobs=jobs)
        for change, expected in [
            ({}, "already_verified"),
            ({"jobs": dict(jobs, deploy="skipped")}, "inspect_matching_run"),
            ({"head_sha": "different"}, "inspect_matching_run"),
            ({"status": "queued"}, "monitor_existing_pipeline"),
        ]:
            decision = recovery_decision(self.now, self.current, pipeline={**run, **change})
            self.assertEqual(decision["action"], expected)
            self.assertFalse(decision["write_input"])

    def test_retry_only_a_known_transient_failure_once(self):
        run = dict(self.sample_run, conclusion="failure", failure_kind="timeout")
        result = recovery_decision(self.now, self.current, pipeline=run)
        self.assertEqual(result, dict(action="retry_failed_jobs_once", run_id=123, write_input=False))
        for change in (dict(run_attempt=2), dict(branch_head="new"), dict(denied=True),
                       dict(denied=None), dict(failure_kind="bad_input"), dict(conclusion="cancelled")):
            result = recovery_decision(self.now, self.current, pipeline={**run, **change})
            self.assertEqual(result["action"], "stop_and_report")
        for flag in ("blocked", "write_uncertain"):
            result = recovery_decision(self.now, self.old, "2026-12-22", **{flag: True})
            self.assertEqual(result["action"], "stop_and_report")


class TransportTests(unittest.TestCase):
    def test_publisher_exception_does_not_hide_other_sources(self):
        def fetch(feed):
            if feed[0] == "broken":
                raise RuntimeError("unexpected parser failure")
            return [{"publisher": "ok", "body_excerpt": "verified"}]
        with patch.object(sources, "collect", side_effect=fetch):
            groups = sources.collect_publishers([("broken",), ("ok",)])
        rows = {group[0]["publisher"]: group[0] for group in groups}
        self.assertEqual(rows["broken"]["feed_error"], "RuntimeError")
        self.assertEqual(rows["ok"]["body_excerpt"], "verified")

    def test_no_publication_from_empty_feeds(self):
        with patch.object(sources, "collect_publishers", return_value=[[]]), patch("builtins.print"):
            with self.assertRaises(SystemExit):
                sources.main()

    @patch("cloud_test.build.time.sleep")
    @patch("cloud_test.build.urllib.request.urlopen")
    def test_voice_retries_interrupted_response_only(self, open_url, sleep):
        reply = MagicMock()
        reply.__enter__.return_value.read.side_effect = [IncompleteRead(b"part"), b"whole"]
        open_url.return_value = reply
        self.assertEqual(build.request("http://127.0.0.1:50021", "/synthesis"), b"whole")
        sleep.assert_called_once_with(2)
        open_url.side_effect = TimeoutError()
        open_url.reset_mock()
        with self.assertRaises(TimeoutError):
            build.request("http://127.0.0.1:50021", "/version")
        self.assertEqual(open_url.call_count, 3)
        open_url.reset_mock()
        open_url.side_effect = HTTPError("http://localhost", 403, "denied", {}, None)
        with self.assertRaises(HTTPError):
            build.request("http://127.0.0.1:50021", "/version")
        self.assertEqual(open_url.call_count, 1)

    @patch("cloud_test.verify_publication.urllib.request.build_opener")
    def test_publication_rechecks_incomplete_read(self, opener):
        opener.return_value.open.return_value.__enter__.return_value.read.side_effect = IncompleteRead(b"part")
        with self.assertRaises(verify_publication.PublicationPending):
            verify_publication.fetch_file("audio.mp3", "edition", verify_publication.time.monotonic() + 15)
