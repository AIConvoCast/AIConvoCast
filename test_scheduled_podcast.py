"""Regression checks for the 4 p.m. Eastern automatic podcast and backups."""

import contextlib
from datetime import datetime, timedelta, timezone
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import check_scheduled_podcast as schedule

V2_STEP = "Run AI Podcast V2"


def manual_run(created_at, **changes):
    return {
        "id": 123, "workflow_id": 10, "event": "workflow_dispatch",
        "created_at": created_at, "status": "completed", "conclusion": "success",
        "html_url": "https://github.com/example/podcast/actions/runs/123",
        **changes,
    }


class ScheduledPodcastTests(unittest.TestCase):
    def evaluate(self, runs, scheduled_at="2026-09-13T20:30:00Z", now=None,
                 jobs=None, allow_early=False):
        def response(path, params=None):
            if path.endswith("/actions/runs/456"):
                return {"workflow_id": 10, "created_at": scheduled_at}
            if path.endswith("/jobs"):
                return {"jobs": jobs or []}
            return {"workflow_runs": runs}
        api = Mock(side_effect=response)
        result = schedule.evaluate_run(
            "schedule", "example/podcast", 456, api_get=api,
            now=now or schedule.parse_timestamp(scheduled_at),
            allow_early=allow_early,
        )
        return result, api

    def test_manual_dispatch_always_runs_without_history_request(self):
        api = Mock(side_effect=AssertionError("Manual runs must bypass the API"))
        allowed, _ = schedule.evaluate_run("workflow_dispatch", "example/podcast", 456, api_get=api)
        self.assertTrue(allowed)
        api.assert_not_called()

    def test_no_manual_run_allows_schedule(self):
        (allowed, _), api = self.evaluate([])
        self.assertTrue(allowed)
        path, params = api.call_args.args
        self.assertEqual(path, "/repos/example/podcast/actions/workflows/10/runs")
        self.assertNotIn("event", params)
        self.assertNotIn("status", params)
        self.assertNotIn("branch", params)

    def test_any_manual_trigger_counts_regardless_of_outcome(self):
        for state, conclusion in [
            ("queued", None), ("in_progress", None), ("completed", "success"),
            ("completed", "failure"), ("completed", "cancelled"),
        ]:
            with self.subTest(state=state, conclusion=conclusion):
                (allowed, explanation), _ = self.evaluate([
                    manual_run("2026-09-13T15:00:00Z", status=state, conclusion=conclusion)
                ])
                self.assertFalse(allowed)
                self.assertIn("manual run 123", explanation)

    def test_midnight_boundaries_use_eastern_not_utc(self):
        for scheduled_at, previous_day, same_day in [
            ("2026-01-15T21:30:00Z", "2026-01-15T04:59:59Z", "2026-01-15T05:00:00Z"),
            ("2026-07-15T20:30:00Z", "2026-07-15T03:59:59Z", "2026-07-15T04:00:00Z"),
        ]:
            with self.subTest(scheduled_at=scheduled_at):
                self.assertTrue(self.evaluate([manual_run(previous_day)], scheduled_at)[0][0])
                self.assertFalse(self.evaluate([manual_run(same_day)], scheduled_at)[0][0])

    def test_daylight_saving_transition_days_use_correct_midnight(self):
        for scheduled_at, now, expected in [
            ("2026-03-08T20:30:00Z", "2026-03-08T20:30:00Z", "2026-03-08T05:00:00+00:00..2026-03-08T20:30:00+00:00"),
            ("2026-11-01T21:30:00Z", "2026-11-01T21:30:00Z", "2026-11-01T04:00:00+00:00..2026-11-01T21:30:00+00:00"),
        ]:
            with self.subTest(scheduled_at=scheduled_at):
                (_, _), api = self.evaluate([], scheduled_at, schedule.parse_timestamp(now))
                self.assertEqual(api.call_args.args[1]["created"], expected)

    def test_unrelated_workflow_nonmanual_or_future_run_does_not_skip(self):
        (allowed, _), _ = self.evaluate([
            manual_run("2026-09-13T15:00:00Z", workflow_id=99),
            manual_run("2026-09-13T15:00:00Z", event="schedule"),
            manual_run("2026-09-13T21:00:00Z"),
        ])
        self.assertTrue(allowed)

    def test_manual_run_during_scheduled_queue_delay_counts(self):
        result, _ = self.evaluate(
            [manual_run("2026-09-13T20:35:00Z")],
            now=datetime(2026, 9, 13, 20, 40, tzinfo=timezone.utc),
        )
        self.assertFalse(result[0])

    def test_scheduled_generation_never_starts_before_four_in_either_season(self):
        for early, due in [
            ("2026-07-15T19:59:59Z", "2026-07-15T20:00:00Z"),
            ("2026-01-15T20:59:59Z", "2026-01-15T21:00:00Z"),
        ]:
            with self.subTest(early=early):
                self.assertFalse(self.evaluate([], early)[0][0])
                self.assertTrue(self.evaluate([], due)[0][0])

    def test_warmup_allowed_from_noon_only(self):
        self.assertFalse(self.evaluate([], "2026-09-13T15:59:59Z", allow_early=True)[0][0])
        self.assertTrue(self.evaluate([], "2026-09-13T16:00:00Z", allow_early=True)[0][0])
        self.assertFalse(self.evaluate([], "2026-09-13T16:00:00Z")[0][0])

    def test_only_sunday_through_thursday_are_automatic(self):
        for day in range(13, 20):  # Sunday through Saturday, September 2026.
            with self.subTest(day=day):
                self.assertEqual(self.evaluate([], f"2026-09-{day}T20:00:00Z")[0][0], day < 18)

    def test_stale_run_from_previous_eastern_day_is_skipped(self):
        (allowed, _), _ = self.evaluate([], "2026-09-13T20:00:00Z",
                                        now=schedule.parse_timestamp("2026-09-14T20:00:00Z"))
        self.assertFalse(allowed)

    def test_manual_run_bypasses_weekend_and_time_gates(self):
        api = Mock(side_effect=AssertionError("No API needed for a manual run"))
        self.assertTrue(schedule.evaluate_run("workflow_dispatch", "example/podcast", 456,
                                             api_get=api, now=schedule.parse_timestamp("2026-09-19T13:00:00Z"))[0])

    def test_backup_skips_after_automatic_generation_even_if_it_failed(self):
        for name, state, conclusion in [
            (V2_STEP, "in_progress", None), (V2_STEP, "completed", "success"),
            (V2_STEP, "completed", "failure"), (V2_STEP, "completed", "cancelled"),
            ("Run AI Podcast Pipeline", "completed", "success"),
        ]:
            with self.subTest(name=name, state=state, conclusion=conclusion):
                prior = manual_run("2026-09-13T20:00:00Z", event="schedule")
                jobs = [{"steps": [{"name": name, "status": state,
                                     "conclusion": conclusion}]}]
                (allowed, explanation), _ = self.evaluate([prior], jobs=jobs)
                self.assertFalse(allowed)
                self.assertIn("already started generation", explanation)

    def test_backup_can_run_after_skipped_guard_or_failed_preflight(self):
        for steps in [[], [{"name": V2_STEP, "status": "completed", "conclusion": "skipped"}],
                      [{"name": "Verify email authorization before paid generation", "status": "completed", "conclusion": "failure"}],
                      [{"name": V2_STEP, "status": "queued", "conclusion": None}]]:
            with self.subTest(steps=steps):
                prior = manual_run("2026-09-13T20:00:00Z", event="schedule")
                self.assertTrue(self.evaluate([prior], jobs=[{"steps": steps}])[0][0])

    def test_current_run_is_excluded_from_duplicate_check(self):
        current = manual_run("2026-09-13T20:00:00Z", id=456, event="schedule")
        (allowed, _), api = self.evaluate([current])
        self.assertTrue(allowed)
        self.assertFalse(any(call.args[0].endswith("/jobs") for call in api.call_args_list))

    def test_generation_from_earlier_attempt_or_job_page_counts(self):
        api = Mock(side_effect=[{"jobs": [{"steps": []}] * 100}, {"jobs": [{"steps": [
            {"name": V2_STEP, "status": "completed", "conclusion": "success"}
        ]}]}])
        self.assertTrue(schedule.generation_started("example/podcast", {"id": 123}, api))
        self.assertEqual(api.call_args.args[1], {"filter": "all", "per_page": 100, "page": 2})

    def test_wait_uses_four_pm_eastern_across_daylight_saving(self):
        for start, end in [("2026-03-08T19:59:00Z", "2026-03-08T20:00:00Z"),
                           ("2026-11-01T20:59:00Z", "2026-11-01T21:00:00Z")]:
            with self.subTest(start=start), contextlib.redirect_stdout(io.StringIO()):
                now = Mock(side_effect=[schedule.parse_timestamp(start), schedule.parse_timestamp(end)])
                sleeper = Mock()
                schedule.wait_until_target(now_fn=now, sleep_fn=sleeper)
                sleeper.assert_called_once_with(60)

    def test_wait_does_not_delay_late_runner(self):
        sleeper = Mock()
        with contextlib.redirect_stdout(io.StringIO()):
            schedule.wait_until_target(now_fn=lambda: schedule.parse_timestamp("2026-09-13T20:17:00Z"),
                                       sleep_fn=sleeper)
        sleeper.assert_not_called()

    def test_wait_fails_closed_if_runner_resumes_next_day(self):
        now = Mock(side_effect=[schedule.parse_timestamp("2026-09-13T19:59:00Z"),
                                schedule.parse_timestamp("2026-09-14T20:00:00Z")])
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(RuntimeError):
            schedule.wait_until_target(now_fn=now, sleep_fn=Mock())

    def test_all_history_pages_are_checked(self):
        api = Mock(side_effect=[
            {"workflow_id": 10, "created_at": "2026-09-13T20:30:00Z"},
            {"workflow_runs": [manual_run("2026-09-12T15:00:00Z")] * 100},
            {"workflow_runs": [manual_run("2026-09-13T15:00:00Z")]},
        ])
        allowed, _ = schedule.evaluate_run(
            "schedule", "example/podcast", 456, api_get=api,
            now=schedule.parse_timestamp("2026-09-13T20:30:00Z"),
        )
        self.assertFalse(allowed)
        self.assertEqual(api.call_args.args[1]["page"], 2)

    def test_api_failure_never_outputs_permission_to_run(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            environment = {
                "GITHUB_EVENT_NAME": "schedule", "GITHUB_REPOSITORY": "example/podcast",
                "GITHUB_RUN_ID": "456", "GITHUB_OUTPUT": str(output),
            }
            with patch.dict(os.environ, environment), patch.object(
                schedule, "evaluate_run", side_effect=RuntimeError("API unavailable")
            ), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(schedule.main(), 1)
            self.assertFalse(output.exists())

    def test_skip_output_and_summary_are_written_for_actions(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            summary = Path(directory) / "summary"
            environment = {
                "GITHUB_EVENT_NAME": "schedule", "GITHUB_REPOSITORY": "example/podcast",
                "GITHUB_RUN_ID": "456", "GITHUB_OUTPUT": str(output),
                "GITHUB_STEP_SUMMARY": str(summary),
            }
            with patch.dict(os.environ, environment), patch.object(
                schedule, "evaluate_run", return_value=(False, "Manual run found today.")
            ), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(schedule.main(), 0)
            self.assertEqual(output.read_text(), "should_run=false\n")
            self.assertIn("Manual run found today.", summary.read_text())

    def test_manual_trigger_during_wait_prevents_output_permission(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            environment = {"GITHUB_EVENT_NAME": "schedule", "GITHUB_REPOSITORY": "example/podcast",
                           "GITHUB_RUN_ID": "456", "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": ""}
            with patch.dict(os.environ, environment), patch.object(schedule, "evaluate_run", side_effect=[
                (True, "Ready to wait."), (False, "Manual run triggered during wait.")
            ]) as evaluate, patch.object(schedule, "wait_until_target") as wait, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(schedule.main(wait=True), 0)
            wait.assert_called_once()
            self.assertTrue(evaluate.call_args_list[0].kwargs["allow_early"])
            self.assertNotIn("allow_early", evaluate.call_args_list[1].kwargs)
            self.assertEqual(output.read_text(), "should_run=false\n")

    def test_manual_dispatch_never_waits(self):
        with tempfile.TemporaryDirectory() as directory:
            environment = {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REPOSITORY": "example/podcast",
                           "GITHUB_RUN_ID": "456", "GITHUB_OUTPUT": str(Path(directory) / "output"),
                           "GITHUB_STEP_SUMMARY": ""}
            with patch.dict(os.environ, environment), patch.object(schedule, "wait_until_target") as wait, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(schedule.main(wait=True), 0)
            wait.assert_not_called()



def scheduled_run(created_at, **changes):
    return {
        "id": 456, "workflow_id": 10, "event": "schedule",
        "created_at": created_at, "status": "completed", "conclusion": "success",
        "html_url": "https://github.com/example/podcast/actions/runs/456",
        **changes,
    }


class BackupCheckTests(unittest.TestCase):
    """The backup outside GitHub's scheduler starts the episode only when no run made it."""

    MONDAY_EVENING = schedule.parse_timestamp("2026-11-30T21:37:00Z")  # 4:37 p.m. Eastern
    GENERATED = [{"name": V2_STEP, "status": "completed", "conclusion": "success"}]

    @staticmethod
    def api(runs, steps=()):
        """A GitHub API whose history and job steps are given per call (the last one repeats)."""
        runs, steps = list(runs), list(steps) or [[]]

        def response(path, params=None):
            if path.endswith("/jobs"):
                return {"jobs": [{"steps": steps.pop(0) if len(steps) > 1 else steps[0]}]}
            return {"workflow_runs": runs.pop(0) if len(runs) > 1 else runs[0]}
        return Mock(side_effect=response)

    def decide(self, runs, steps=None, now=None):
        api = self.api([runs], [steps or []])
        return schedule.backup_decision("example/podcast", api, now or self.MONDAY_EVENING)

    def backup(self, runs, steps=(), dispatch=True):
        now = [self.MONDAY_EVENING]

        def sleep(seconds):
            now[0] += timedelta(seconds=seconds)
        start = Mock()
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = schedule.backup(dispatch=dispatch, repository="example/podcast", api_get=self.api(runs, steps),
                                   start=start, now_fn=lambda: now[0], sleep_fn=sleep)
        return code, start, output.getvalue()

    def test_no_run_today_starts_the_episode(self):
        action, explanation = self.decide([])
        self.assertEqual(action, "start")
        self.assertIn("2026-11-30", explanation)

    def test_todays_runs_are_searched_from_eastern_midnight(self):
        api = self.api([[]])
        schedule.backup_decision("example/podcast", api, self.MONDAY_EVENING)
        path, params = api.call_args.args
        self.assertEqual(path, "/repos/example/podcast/actions/workflows/ai_podcast_pipeline_v2.yml/runs")
        self.assertEqual(params["created"], "2026-11-30T05:00:00Z..2026-11-30T21:37:00Z")

    def test_a_manual_run_today_means_nothing_more_is_started_whatever_its_outcome(self):
        for status, conclusion, action in (("queued", None, "done"), ("completed", "success", "done"),
                                           ("completed", "failure", "failed"), ("completed", "cancelled", "failed")):
            with self.subTest(status=status, conclusion=conclusion):
                decided, explanation = self.decide([manual_run("2026-11-30T15:00:00Z", status=status,
                                                               conclusion=conclusion)])
                self.assertEqual(decided, action)
                self.assertIn("triggered by hand", explanation)

    def test_an_automatic_run_that_started_generation_counts_even_if_it_failed(self):
        steps = [{"name": V2_STEP, "status": "completed", "conclusion": "failure"}]
        action, explanation = self.decide([scheduled_run("2026-11-30T21:04:00Z", conclusion="failure")], steps)
        self.assertEqual(action, "failed")
        self.assertIn("started 2026-11-30's episode (failure)", explanation)
        self.assertEqual(self.decide([scheduled_run("2026-11-30T21:04:00Z")], self.GENERATED)[0], "done")

    def test_a_failed_run_today_is_reported_and_not_retried(self):
        steps = [{"name": V2_STEP, "status": "completed", "conclusion": "failure"}]
        code, start, output = self.backup([[scheduled_run("2026-11-30T21:04:00Z", conclusion="failure")]], [steps])
        self.assertEqual(code, 1)
        start.assert_not_called()
        self.assertIn("Recovery is manual, so nothing was started.", output)

    def test_a_running_automatic_run_is_waited_for_but_queued_or_skipped_ones_are_not(self):
        skipped = [{"name": V2_STEP, "status": "completed", "conclusion": "skipped"}]
        self.assertEqual(self.decide([scheduled_run("2026-11-30T21:30:00Z", status="in_progress",
                                                    conclusion=None)])[0], "wait")
        self.assertEqual(self.decide([scheduled_run("2026-11-30T21:35:00Z", status="queued",
                                                    conclusion=None)])[0], "start")
        self.assertEqual(self.decide([scheduled_run("2026-11-30T21:04:00Z")], skipped)[0], "start")

    def test_nothing_is_started_before_four_or_on_friday_and_saturday(self):
        for now in ("2026-11-30T20:59:00Z", "2026-12-04T22:00:00Z", "2026-12-05T22:00:00Z"):
            with self.subTest(now=now):
                api = Mock(side_effect=AssertionError("no history is needed"))
                action, _ = schedule.backup_decision("example/podcast", api, schedule.parse_timestamp(now))
                self.assertEqual(action, "done")

    def test_backup_starts_the_episode_and_reports_how_it_finished(self):
        started = manual_run("2026-11-30T21:37:05Z", status="in_progress", conclusion=None)
        code, start, output = self.backup([[], [started], [dict(started, status="completed", conclusion="success")]])
        self.assertEqual(code, 0)
        start.assert_called_once_with("example/podcast")
        self.assertIn("Started the episode by hand.", output)
        self.assertIn("Episode run 123 finished: success.", output)

    def test_a_failed_episode_run_is_reported_as_a_failure(self):
        started = manual_run("2026-11-30T21:37:05Z", conclusion="failure")
        code, _, output = self.backup([[], [started]])
        self.assertEqual(code, 1)
        self.assertIn("finished: failure", output)

    def test_without_dispatch_the_backup_only_reports(self):
        code, start, output = self.backup([[]], dispatch=False)
        self.assertEqual(code, 0)
        start.assert_not_called()
        self.assertIn("Would start the episode by hand", output)

    def test_backup_waits_for_a_running_automatic_run_and_then_leaves_it(self):
        running = scheduled_run("2026-11-30T21:30:00Z", status="in_progress", conclusion=None)
        code, start, output = self.backup([[running]], steps=[[], self.GENERATED])
        self.assertEqual(code, 0)
        start.assert_not_called()
        self.assertIn("is still running", output)
        self.assertIn("started 2026-11-30's episode", output)

    def test_a_run_still_going_after_the_wait_is_left_alone(self):
        running = scheduled_run("2026-11-30T21:30:00Z", status="in_progress", conclusion=None)
        code, start, output = self.backup([[running]])
        self.assertEqual(code, 1)
        start.assert_not_called()
        self.assertIn("Still running after 45 minutes", output)

    def test_backup_command_reports_gh_failures_and_starts_nothing(self):
        failure = schedule.subprocess.CalledProcessError(1, ["gh", "api"], stderr="HTTP 401: Bad credentials")
        errors = io.StringIO()
        with patch.object(schedule.subprocess, "run", side_effect=failure) as run, \
                contextlib.redirect_stderr(errors), contextlib.redirect_stdout(io.StringIO()):
            code = schedule.backup_main(dispatch=True, repository="example/podcast",
                                        now_fn=lambda: self.MONDAY_EVENING, sleep_fn=lambda seconds: None)
        self.assertEqual(code, 1)
        self.assertIn("Backup check failed", errors.getvalue())
        self.assertIn("HTTP 401: Bad credentials", errors.getvalue())
        command = run.call_args.args[0]
        self.assertEqual(command[:4], ["gh", "api", "-X", "GET"])  # it failed reading, before any dispatch


if __name__ == "__main__":
    unittest.main()
