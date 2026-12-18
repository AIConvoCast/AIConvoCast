import contextlib
import ast
import copy
import io
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from podcast_v2 import eleven_v4, google_voice, intro_outro, run_podcast, sync_from_sheet, update_models, voice_compare

_SUMMARY_ENV = mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": ""})


def setUpModule():
    # These tests run inside the real V2 Action; keep their fake episodes off its run page.
    _SUMMARY_ENV.start()


def tearDownModule():
    _SUMMARY_ENV.stop()

RSS = b"""<rss><channel>
<item><title>Newest &amp; best</title><description>&lt;p&gt;Short one.&lt;/p&gt; Help support us</description></item>
<item><title>Older</title><description>Short two.</description></item>
<item><title>Oldest</title><description>Short three.</description></item>
</channel></rss>"""


TUNING = "Additional script requirements for this run:\n- keep it tight\n"


class FakeLegacy:

    def __init__(self, directory):
        self.MP3_OUTPUT_DIR = Path(directory)
        self.LOCAL_ARTIFACTS = SimpleNamespace(write_json=mock.Mock())
        self.calls = []
        self.uploads = []
        self.saved_text = {}
        self.ELEVENLABS_API_KEY = "test-key"
        self.split_text_into_chunks = mock.Mock(side_effect=lambda text, **kwargs: [text])
        self.retry_transient = lambda operation, **kwargs: operation()
        self.requests = SimpleNamespace(post=mock.Mock(return_value=SimpleNamespace(
            status_code=402, text="quota_exceeded", content=b"", close=lambda: None,
            raise_for_status=lambda: None,
        )))

    def anthropic_model_uses_opus_adaptive_effort(self, model):
        return model.startswith("claude-opus-5")

    def call_model(self, prompt, model, temperature, web_search):
        self.calls.append((prompt, model, temperature, web_search))
        if "P12 text" in prompt:
            return "Title: Opus 5.5 Arrives\n\nDescription: In this episode, we discuss Opus."
        return f"{model} output"

    def fix_text_encoding(self, text):
        return text

    def force_clean_mojibake(self, text):
        return text

    def upload_text_to_gcs(self, text, blob):
        self.saved_text[blob.split("/")[0] + "/"] = text
        self.uploads.append(blob)
        return f"https://storage/{blob}"

    def download_latest_text_file_from_gcs(self, folder):
        return self.saved_text.get(folder)

    def generate_voice_audio(self, text, voice_id, output, config):
        raise RuntimeError("ElevenLabs credit/quota error: quota_exceeded")

    def is_elevenlabs_credit_quota_error(self, message, status):
        return "quota" in message

    def get_google_chirp3_voice_name_by_id(self, voice_id):
        return "Alnilam"

    def generate_google_voice_audio(self, text, voice, output):
        Path(output).write_bytes(b"audio")
        return output

    def upload_audio_to_gcs(self, path, blob):
        self.uploads.append(blob)
        return f"https://storage/{blob}"

    def download_mp3_file_from_gcs(self, blob):
        return self.MP3_OUTPUT_DIR / blob

    def download_latest_mp3_from_gcs(self, folder):
        return self.MP3_OUTPUT_DIR / "latest.wav"

    def merge_multiple_audio_files(self, paths, output):
        self.merged = list(paths)
        return output


class FakeAudio:
    def __init__(self):
        self.merged = None

    def merge(self, paths, output):
        self.merged = list(paths)
        return output


class PodcastV2ConfigTests(unittest.TestCase):
    def test_repo_workflow_is_valid_and_uses_opus_5_5(self):
        workflow = run_podcast.load_json(run_podcast.WORKFLOW_PATH)
        models = run_podcast.load_json(run_podcast.MODELS_PATH)
        self.assertEqual(run_podcast.validate_workflow(workflow, models), [])
        claude_steps = {s["id"]: s for s in workflow["steps"] if s.get("model", "").startswith("claude-")}
        self.assertEqual(claude_steps["script"]["model"], "claude-opus-5-5")
        self.assertTrue(claude_steps["script"]["web_search"])
        self.assertEqual(claude_steps["title"]["model"], "claude-opus-5-5")
        self.assertFalse(claude_steps["title"]["web_search"])

    def test_validation_reports_unknown_model_and_bad_references(self):
        workflow = {"steps": [
            {"id": "a", "type": "model", "model": "claude-opus-9", "parts": ["prompt:999", "step:later"]},
        ]}
        problems = run_podcast.validate_workflow(workflow, {"models": []})
        self.assertEqual(len(problems), 3)

    def test_validation_rejects_web_search_on_unsupported_model(self):
        workflow = {"steps": [{"id": "a", "type": "model", "model": "m", "web_search": True, "parts": []}]}
        models = {"models": [{"name": "m", "web_search": False, "available": True}]}
        self.assertIn("does not support web search", run_podcast.validate_workflow(workflow, models)[0])

    def test_prompts_ask_for_model_feedback_and_a_reception_round_up(self):
        import news_research

        prompts = run_podcast.V2_DIR / "prompts"
        research = [(prompts / "P10.txt").read_text(), (prompts / "P8.txt").read_text(),
                    news_research.RESEARCH_INSTRUCTIONS.replace("\n", " ")]
        for text in research:
            self.assertIn("reception round-up", text)
            self.assertIn("not only the last 24 hours", text)
        self.assertIn("reception of any frontier model released in the past week", research[0])
        self.assertIn("first on any new or upgraded model release", research[0])
        for name in ("P4.txt", "script_tuning.txt"):
            self.assertIn("what early users, developers or researchers say it is strong at",
                          (prompts / name).read_text())

    def test_prompts_watch_politics_and_upcoming_releases(self):
        import news_research

        prompts = run_podcast.V2_DIR / "prompts"
        research = [(prompts / "P10.txt").read_text(), news_research.RESEARCH_INSTRUCTIONS.replace("\n", " ")]
        for text in research:
            self.assertIn("Look ahead as well as back.", text)
            self.assertIn("election results", text)
            self.assertIn("credible reports of upcoming frontier models", text)
            self.assertIn("report politics neutrally, without taking sides", text)
        for text in research:
            self.assertIn("next flagship model is close", text)
            self.assertIn("a major election or other political shift", text)
        self.assertIn("then check the political landscape", research[0])
        self.assertIn("Use at most twelve search/open tool calls", research[1])
        for name in ("P4.txt", "script_tuning.txt"):
            self.assertIn("what is reported, expected or analysis", (prompts / name).read_text())

    def test_prompts_cover_big_events_on_the_day_the_episode_is_published(self):
        # The November 18 episode missed Anthropic's IPO, which began trading the morning it was posted.
        import news_research

        prompts = run_podcast.V2_DIR / "prompts"
        for text in [(prompts / "P10.txt").read_text(), news_research.RESEARCH_INSTRUCTIONS.replace("\n", " ")]:
            self.assertIn("So must (4) a major event set for the day this episode is published", text)
            self.assertIn("such as an IPO or first day of trading", text)
            self.assertIn("even when earlier episodes covered the plans; it can lead", text)
            self.assertIn("an IPO, listing or major acquisition involving a frontier lab or major AI company is not routine", text)
            self.assertIn("starting with what is set for tomorrow, the publication day", text)
        self.assertIn("major event happening on the day listeners hear the episode", (prompts / "P4.txt").read_text())
        tuning = (prompts / "script_tuning.txt").read_text()
        self.assertIn("major event happening on the day listeners hear the episode", tuning)
        self.assertIn("never describe how it went", tuning)
        timing = run_podcast.episode_timing(now=run_podcast.datetime.fromisoformat("2026-11-18T22:00:00+00:00"))
        self.assertIn("Anything set for Thursday, November 19, such as an IPO, launch event or vote, had not happened "
                      "when the episode was recorded.", timing)

    def test_prompts_put_ai_leaders_first_and_handle_allegations_with_care(self):
        import news_research

        prompts = run_podcast.V2_DIR / "prompts"
        research = [(prompts / "P10.txt").read_text(), news_research.RESEARCH_INSTRUCTIONS.replace("\n", " ")]
        for text in research:
            self.assertRegex(text, r"\(?2[.)] [Mm]ajor news about the leaders of AI technology companies")
            self.assertIn("a major story about the leader of a frontier lab or big AI technology company", text)
            self.assertIn("since the most recent episode was recorded", text)
            self.assertIn("leave out salacious detail", text)
            self.assertIn("public leaders such as heads of government and lawmakers", text)
            self.assertIn("a sharp market reaction to major news belongs in that story", text)
        self.assertIn("most-covered AI and technology-company headlines in major outlets", research[0])
        for text in research:
            self.assertIn("what public leaders", text)
        for name in ("P4.txt", "script_tuning.txt"):
            text = (prompts / name).read_text()
            self.assertIn("major story about a leader of a frontier lab or big AI technology company", text)
            self.assertIn("leave out salacious detail", text)
        self.assertIn("major stories about AI company leaders", (prompts / "P8.txt").read_text())

    def test_prior_coverage_says_when_the_last_episode_was_recorded(self):
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)
        thursday = now - timedelta(days=3)
        names = [f"descriptions/{(now - timedelta(hours=2)):%Y%m%d_%H%M%S}_Earlier_Attempt_Today.txt",
                 f"descriptions/{thursday:%Y%m%d_%H%M%S}_Thursday_Episode.txt",
                 f"descriptions/{(now - timedelta(days=4)):%Y%m%d_%H%M%S}_Wednesday_Episode.txt",
                 "descriptions/notes.txt"]
        with tempfile.TemporaryDirectory() as directory:
            legacy = FakeLegacy(directory)
            legacy.list_files_in_gcs_folder = lambda folder: names
            runner = run_podcast.Runner({"steps": []}, legacy)
            self.assertEqual(runner.last_recorded(now=now), thursday.replace(microsecond=0))
            feed = [{"title": "Thursday Episode", "short": "Short.", "published": now - timedelta(days=2)}]
            with mock.patch.object(runner, "fetch_feed", return_value=feed), \
                    mock.patch.object(runner, "generated_missing_from_feed", return_value=[]), \
                    contextlib.redirect_stdout(io.StringIO()):
                text = runner.run_recent_episodes({"feed_url": "https://feed", "count": 5})
        eastern = thursday.astimezone(run_podcast.ZoneInfo("America/New_York"))
        self.assertTrue(text.startswith(f"Most recent episode recorded: {eastern:%A, %B %d, %Y, %I:%M %p} ET\n\n"
                                        "Title: Thursday Episode\nDescription Short: Short."), text)
        legacy.list_files_in_gcs_folder = mock.Mock(side_effect=RuntimeError("no creds"))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(runner.last_recorded())

    def test_recent_episodes_match_v1_format(self):
        text = run_podcast.format_recent_episodes(RSS, 2)
        self.assertEqual(text, "Title: Newest & best\nDescription Short: Short one.\n\n"
                               "Title: Older\nDescription Short: Short two.")


class PodcastV2RunnerTests(unittest.TestCase):
    def test_full_workflow_without_google_sheet(self):
        workflow = copy.deepcopy(run_podcast.load_json(run_podcast.WORKFLOW_PATH))
        with tempfile.TemporaryDirectory() as directory:
            prompts = Path(directory) / "prompts"
            prompts.mkdir()
            for pid in ("4", "8", "10", "12"):
                (prompts / f"P{pid}.txt").write_text(f"P{pid} text\n")
            (prompts / "script_tuning.txt").write_text(TUNING)
            (prompts / "episode_timing.txt").write_text("Heard on {today}.\n")
            legacy = FakeLegacy(directory)
            audio = FakeAudio()
            research_calls = []

            def fake_research(client, prompt, **options):
                research_calls.append((prompt, options))
                return "gpt-6.3-astra output"

            legacy.client = object()
            legacy.LOCAL_ARTIFACTS.directory = Path(directory)
            runner = run_podcast.Runner(workflow, legacy, prompts_dir=prompts, audio=audio, research=fake_research)
            with mock.patch("requests.get") as get:
                get.return_value = SimpleNamespace(content=RSS, raise_for_status=lambda: None)
                runner.run()

        (research_prompt, options), = research_calls
        self.assertEqual((options["search_model"], options["use_astra"]), ("gpt-6.3-astra", False))
        self.assertIsNone(options["instructions"])  # daily research keeps the default instructions
        self.assertTrue(research_prompt.startswith("P10 text\n\nP8 text\n\nTitle: Newest & best"))
        script, title = legacy.calls
        self.assertEqual(script[1:], ("claude-opus-5-5", 0.7, True))
        # The timing comes after the requirements and before the research brief.
        self.assertRegex(script[0], r"^P4 text\n\nAdditional script requirements for this run:\n"
                                    r"- keep it tight\n\nHeard on \w+day, \w+ \d+\.\n\ngpt-6\.3-astra output\n\nRecent episodes")
        # The script writer sees prior coverage so follow-ups add only new details.
        self.assertTrue(script[0].endswith("Title: Oldest\nDescription Short: Short three."))
        self.assertEqual(title[1:], ("claude-opus-5-5", 0.7, False))
        self.assertTrue(title[0].startswith("P12 text\n\nclaude-opus-5-5 output\n\nAdditional"))

        folders = [blob.split("/")[0] for blob in legacy.uploads]
        self.assertEqual(folders, ["descriptions", "scripts", "eleven-labs", "podcasts"])
        self.assertTrue(all("Opus_55_Arrives" in blob for blob in legacy.uploads))
        self.assertEqual([Path(p).name for p in audio.merged],
                         ["Intro_v4_original_music.mp3", "latest.wav", "Outro_v4_original_music.mp3"])
        self.assertIn("Description:", runner.final_description_text)
        self.assertTrue(runner.final_audio_filename.endswith("_Opus_55_Arrives.mp3"))


class UpdateModelsV2Tests(unittest.TestCase):
    def test_merge_adds_new_models_and_marks_missing_ones(self):
        existing = {"models": [
            {"name": "claude-opus-5", "provider": "anthropic", "web_search": True, "available": True},
            {"name": "gpt-old", "provider": "openai", "web_search": False, "available": True},
            {"name": "gemini-x", "provider": "google", "web_search": False, "available": True},
        ]}
        fetched = [
            {"id": "claude-opus-5", "provider": "anthropic", "web_search": True},
            {"id": "claude-opus-5-5", "provider": "anthropic", "web_search": True},
            {"id": "gpt-new", "provider": "openai", "web_search": True},
        ]
        registry, added, removed = update_models.merge_models(existing, fetched, "now")
        self.assertEqual(added, ["claude-opus-5-5", "gpt-new"])
        self.assertEqual(removed, ["gpt-old"])
        by_name = {m["name"]: m for m in registry["models"]}
        self.assertTrue(by_name["claude-opus-5-5"]["web_search"])
        self.assertFalse(by_name["gpt-old"]["available"])
        # Google returned nothing, so its models are left alone.
        self.assertTrue(by_name["gemini-x"]["available"])


class OpenAIKeyTypeTests(unittest.TestCase):
    def test_key_types_come_from_the_prefix_only(self):
        from podcast_v2.update_models import openai_key_type

        self.assertTrue(openai_key_type("sk-proj-abc").startswith("project key"))
        self.assertTrue(openai_key_type("sk-svcacct-abc").startswith("service account key"))
        self.assertTrue(openai_key_type("sk-abc123").startswith("legacy user key"))
        self.assertEqual(openai_key_type(""), "missing or unrecognized")
        self.assertNotIn("abc", openai_key_type("sk-proj-abc"))


class PodcastV2GuardTests(unittest.TestCase):
    def test_empty_feed_stops_the_run(self):
        runner = run_podcast.Runner({"steps": []}, FakeLegacy(tempfile.gettempdir()))
        step = {"id": "recent_episodes", "count": 15, "feed_url": "https://feed"}
        with mock.patch("requests.get") as get:
            get.return_value = SimpleNamespace(content=b"<rss><channel></channel></rss>",
                                               raise_for_status=lambda: None)
            with self.assertRaises(RuntimeError):
                runner.run_recent_episodes(step)

    def test_feed_is_sorted_by_publish_date_and_cache_busted(self):
        feed = b"""<rss><channel>
<item><title>Older</title><description>Two.</description><pubDate>Tue, 29 Sep 2026 09:00:00 GMT</pubDate></item>
<item><title>Newest</title><description>One.</description><pubDate>Thu, 01 Oct 2026 09:00:00 GMT</pubDate></item>
</channel></rss>"""
        stale = b"""<rss><channel>
<item><title>Older</title><description>Two.</description><pubDate>Tue, 29 Sep 2026 09:00:00 GMT</pubDate></item>
</channel></rss>"""
        runner = run_podcast.Runner({"steps": []}, FakeLegacy(tempfile.gettempdir()))
        with mock.patch("requests.get") as get:
            get.side_effect = [SimpleNamespace(content=stale, raise_for_status=lambda: None),
                               SimpleNamespace(content=feed, raise_for_status=lambda: None)]
            text = runner.run_recent_episodes({"count": 15, "feed_url": "https://feed"})
        self.assertTrue(text.startswith("Title: Newest\n"))
        self.assertIn("nocache=", get.call_args.args[0])
        self.assertEqual(get.call_args.kwargs["headers"]["Cache-Control"], "no-cache")

    def test_generated_episode_missing_from_feed_counts_as_covered(self):
        with tempfile.TemporaryDirectory() as directory:
            legacy = FakeLegacy(directory)
            files = {
                "descriptions/20260930_200500_FTC_Probes_OpenAI.txt":
                    "Title:\nFTC Probes OpenAI\n\nDescription:\nThe FTC story. Help support us",
                "descriptions/20260929_200500_Already_In_Feed.txt":
                    "Title:\nAlready In Feed\n\nDescription:\nOld.",
                "descriptions/20261001_150000_Made_An_Hour_Ago.txt":
                    "Title:\nMade An Hour Ago\n\nDescription:\nToo new.",
            }
            legacy.list_files_in_gcs_folder = lambda folder: list(files)

            def download(name, local):
                Path(local).write_text(files[name], encoding="utf-8")
                return local
            legacy.download_file_from_gcs = download
            runner = run_podcast.Runner({"steps": []}, legacy)
            feed = [{"title": "Already in feed", "short": "", "published": None}]
            now = run_podcast.datetime(2026, 10, 1, 16, tzinfo=run_podcast.timezone.utc)
            missing = runner.generated_missing_from_feed(feed, now=now)
        self.assertEqual([(e["title"], e["short"]) for e in missing], [("FTC Probes OpenAI", "The FTC story.")])

    def test_gcs_failure_does_not_stop_the_run(self):
        legacy = FakeLegacy(tempfile.gettempdir())
        legacy.list_files_in_gcs_folder = mock.Mock(side_effect=RuntimeError("no creds"))
        runner = run_podcast.Runner({"steps": []}, legacy)
        self.assertEqual(runner.generated_missing_from_feed([]), [])

    def test_script_tuning_is_not_added_twice(self):
        legacy = FakeLegacy(tempfile.gettempdir())
        runner = run_podcast.Runner({"steps": []}, legacy)
        runner.outputs["research"] = "brief"
        with tempfile.TemporaryDirectory() as directory:
            appendix = TUNING.strip()
            Path(directory, "P4.txt").write_text(f"P4 text\n\n{appendix}\n")
            Path(directory, "script_tuning.txt").write_text(TUNING)
            runner.prompts_dir = Path(directory)
            runner.run_model({"id": "script", "model": "claude-opus-5-5", "web_search": True,
                              "parts": ["prompt:4", "script_tuning", "step:research"]})
        self.assertEqual(legacy.calls[0][0].count("Additional script requirements"), 1)


class EpisodeTimingTests(unittest.TestCase):
    """Episodes are posted the morning after they are made."""

    def timing(self, utc):
        return run_podcast.episode_timing(now=run_podcast.datetime.fromisoformat(utc))

    def test_script_is_written_for_the_next_morning(self):
        text = self.timing("2026-11-17T21:35:00+00:00")  # Tuesday, 4:35 PM Eastern
        self.assertIn("recorded on Tuesday, November 17, 2026 at 4:35 PM ET and published on the "
                      "morning of Wednesday, November 18, 2026", text)
        self.assertIn('"Today" (and "tonight") means Wednesday, November 18, "yesterday" means '
                      'Tuesday, November 17 and "tomorrow" means Thursday, November 19.', text)
        self.assertIn("research brief were written when the episode was recorded", text)
        self.assertNotIn("{", text)

    def test_listeners_days_across_the_week_daylight_time_and_after_midnight(self):
        cases = {
            "2026-11-19T21:30:00+00:00": ("Friday, November 20", "Thursday, November 19"),  # Thursday's episode
            "2026-11-22T21:30:00+00:00": ("Monday, November 23", "Sunday, November 22"),  # Sunday's episode
            "2026-07-14T20:00:00+00:00": ("Wednesday, July 15", "Tuesday, July 14"),  # 4 PM daylight time
            "2026-11-18T05:30:00+00:00": ("Wednesday, November 18", "Tuesday, November 17"),  # 12:30 AM run
        }
        for utc, (today, yesterday) in cases.items():
            with self.subTest(utc=utc):
                self.assertIn(f'"Today" (and "tonight") means {today}, "yesterday" means {yesterday}',
                              self.timing(utc))

    def test_both_script_steps_read_the_timing_before_the_research(self):
        for path in (run_podcast.WORKFLOW_PATH, run_podcast.TOPIC_WORKFLOW_PATH):
            with self.subTest(path=path.name):
                steps = {s["id"]: s for s in run_podcast.load_json(path)["steps"]}
                parts = steps["script"]["parts"]
                self.assertLess(parts.index("episode_timing"), parts.index("step:research"))

    def test_script_prompt_carries_the_filled_in_timing(self):
        legacy = FakeLegacy(tempfile.gettempdir())
        runner = run_podcast.Runner({"steps": []}, legacy)
        runner.outputs["research"] = "brief"
        runner.run_model({"id": "script", "model": "claude-opus-5-5", "web_search": True,
                          "parts": ["episode_timing", "step:research"]})
        prompt = legacy.calls[0][0]
        self.assertTrue(prompt.startswith("Episode timing: this episode is recorded on "))
        self.assertTrue(prompt.endswith("\n\nbrief"))
        self.assertNotIn("{", prompt)

    def test_missing_timing_prompt_is_reported(self):
        workflow = {"steps": [{"id": "s", "type": "model", "model": "m", "parts": ["episode_timing"]}]}
        models = {"models": [{"name": "m", "web_search": False, "available": True}]}
        with tempfile.TemporaryDirectory() as directory:
            problems = run_podcast.validate_workflow(workflow, models, prompts_dir=directory)
        self.assertEqual(problems, ["Step s: prompts/episode_timing.txt does not exist."])

    def test_research_and_description_prompts_know_about_the_next_morning(self):
        research = run_podcast.load_prompt("10")
        self.assertIn("published the morning after this research runs", research)
        self.assertIn("say when one falls on that publication day", research)
        description = run_podcast.load_prompt("12")
        self.assertIn("published the morning after it is made", description)


class GoogleVoiceTests(unittest.TestCase):
    """The Google fallback: the newest Gemini-TTS model that works, each part leveled, Chirp 3 HD behind it."""

    def setUp(self):
        # Leveling and loudness need ffmpeg; their effect is checked in the audio-finishing tests.
        self.leveled = []
        patcher = mock.patch.object(google_voice, "level", side_effect=self.fake_level)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(google_voice, "loudness", side_effect=lambda path: -20.0 - len(self.leveled))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.softened = []
        patcher = mock.patch.object(google_voice, "soften", side_effect=self.fake_soften)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.quiet = contextlib.redirect_stdout(io.StringIO())
        self.quiet.__enter__()
        self.addCleanup(self.quiet.__exit__, None, None, None)

    def fake_level(self, path, destination, target=google_voice.PART_LUFS):
        self.leveled.append((Path(path).name, target))
        return path

    def fake_soften(self, path, destination, cut_db):
        self.softened.append((Path(path).name, cut_db))
        return path

    @staticmethod
    def wav(seconds=0.6):
        import wave

        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(24000)
            out.writeframes(b"\0\0" * int(24000 * seconds))
        return buffer.getvalue()

    def legacy(self, directory, chunks, client):
        legacy = FakeLegacy(directory)
        legacy.split_text_into_chunks = mock.Mock(return_value=chunks)
        legacy.google_tts_client = client
        legacy.texttospeech = SimpleNamespace(
            VoiceSelectionParams=lambda **kwargs: ("voice", kwargs), AudioConfig=lambda **kwargs: ("config", kwargs),
            SynthesisInput=lambda **kwargs: ("input", kwargs), AudioEncoding=SimpleNamespace(LINEAR16="LINEAR16"))
        legacy.DEFAULT_MP3_EXPORT_BITRATE = "192k"

        def merge(paths, output):
            legacy.merged = [Path(path).read_bytes() for path in paths]
            Path(output).write_bytes(b"joined")
            return output
        legacy.merge_multiple_audio_files = merge
        legacy.export_audio = lambda audio, output, bitrate: Path(output).write_bytes(b"one part")
        legacy.generate_google_voice_audio = mock.Mock(
            side_effect=lambda text, voice, output: Path(output).write_bytes(b"chirp") and output)
        return legacy

    def test_settings_list_models_newest_first_over_the_defaults(self):
        settings = google_voice.settings({"google_voice": {"voice": "Charon"}})
        self.assertEqual((settings["models"], settings["voice"]), (google_voice.DEFAULTS["models"], "Charon"))
        self.assertIn("host of a daily AI news podcast", settings["prompt"])
        self.assertIn("without long pauses", settings["prompt"])
        self.assertEqual((settings["voice"], google_voice.DEFAULTS["voice"]), ("Charon", "Alnilam"))
        self.assertEqual(settings["treble_cut_db"], 5)
        self.assertEqual(google_voice.settings({"google_voice": {"model": "gemini-x-tts"}})["models"], ["gemini-x-tts"])
        self.assertEqual(google_voice.settings({"google_voice": {"model": ""}})["models"], [])
        self.assertNotIn("model", settings)
        for path in (run_podcast.WORKFLOW_PATH, run_podcast.TOPIC_WORKFLOW_PATH):
            step = next(s for s in run_podcast.load_json(path)["steps"] if s["type"] == "voice")
            self.assertEqual(google_voice.settings(step), google_voice.DEFAULTS)
        # The model the November 19 episode found worse than Chirp 3 HD is not a fallback.
        self.assertNotIn("gemini-2.5-pro-tts", google_voice.DEFAULTS["models"])

    def test_each_part_is_read_with_the_prompt_leveled_and_joined(self):
        client = mock.Mock()
        client.synthesize_speech.return_value = SimpleNamespace(audio_content=self.wav())
        model = google_voice.DEFAULTS["models"][0]
        with tempfile.TemporaryDirectory() as directory:
            legacy = self.legacy(directory, ["Part one.", "Part two."], client)
            path, label = google_voice.narrate(legacy, "Part one. Part two.", {}, Path(directory) / "out.mp3")
            self.assertEqual(Path(path).read_bytes(), b"joined")
        self.assertEqual(label, f"Google Alnilam ({model})")
        legacy.split_text_into_chunks.assert_called_once_with("Part one. Part two.", max_length=3000, preserve_words=True)
        first, second = client.synthesize_speech.call_args_list
        self.assertEqual(first.kwargs["input"][1]["text"], "Part one.")
        self.assertEqual(second.kwargs["input"][1]["text"], "Part two.")
        self.assertIn("same tone and volume from start to finish", first.kwargs["input"][1]["prompt"])
        self.assertEqual(first.kwargs["voice"][1], {"language_code": "en-US", "name": "Alnilam", "model_name": model})
        self.assertEqual(first.kwargs["audio_config"][1], {"audio_encoding": "LINEAR16", "sample_rate_hertz": 24000})
        self.assertEqual(self.leveled, [("part_1.wav", -21.0), ("part_2.wav", -21.0)])
        self.assertEqual(self.softened, [("part_1.wav", 5.0), ("part_2.wav", 5.0)])  # treble down before leveling
        self.assertEqual(len(legacy.merged), 2)
        legacy.generate_google_voice_audio.assert_not_called()

    def test_a_part_read_off_the_shows_pace_is_read_again_and_the_nearer_reading_kept(self):
        chunk = "x" * 160  # 10 seconds at the show's 16 characters a second

        def run(paces):
            reads = []

            def read_part(text):
                reads.append(text)
                return self.spoken(text, paces[len(reads) - 1])
            with tempfile.TemporaryDirectory() as directory:
                legacy = self.legacy(directory, [chunk], mock.Mock())
                legacy.export_audio = lambda audio, output, bitrate: Path(output).write_bytes(
                    str(round(len(chunk) / audio.duration_seconds, 1)).encode())
                path = google_voice.gemini(legacy, chunk, google_voice.settings({}), Path(directory) / "out.mp3",
                                           model="gemini-x-tts", reader=read_part)
                return float(Path(path).read_bytes()), len(reads)

        self.assertEqual(run([16.5]), (16.5, 1))  # on pace: read once
        self.assertEqual(run([10.3, 16.0]), (16.0, 2))  # dragged: read again
        self.assertEqual(run([12.0, 11.0]), (12.0, 2))  # both slow: the nearer one is kept
        self.assertEqual(run([5.8, 15.0]), (15.0, 2))  # far too slow, then fine
        with self.assertRaisesRegex(RuntimeError, "outside normal speech"):
            run([5.8, 6.0])  # never normal speech: the next model reads the script

    def test_treble_cut_zero_leaves_the_treble_as_read(self):
        client = mock.Mock()
        client.synthesize_speech.return_value = SimpleNamespace(audio_content=self.wav())
        with tempfile.TemporaryDirectory() as directory:
            legacy = self.legacy(directory, ["Part one."], client)
            google_voice.gemini(legacy, "Part one.", dict(google_voice.settings({}), treble_cut_db=0),
                                Path(directory) / "out.mp3", model="gemini-x-tts")
        self.assertEqual(self.softened, [])

    def test_a_single_part_is_exported_as_it_is(self):
        client = mock.Mock()
        client.synthesize_speech.return_value = SimpleNamespace(audio_content=self.wav())
        with tempfile.TemporaryDirectory() as directory:
            legacy = self.legacy(directory, ["Only part."], client)
            path, _ = google_voice.narrate(legacy, "Only part.", {}, Path(directory) / "out.mp3")
            self.assertEqual(Path(path).read_bytes(), b"one part")

    def test_a_model_that_fails_hands_the_whole_script_to_the_next_one(self):
        client = mock.Mock()
        client.synthesize_speech.side_effect = [SimpleNamespace(audio_content=self.wav()), RuntimeError("404 model"),
                                                SimpleNamespace(audio_content=self.wav()),
                                                SimpleNamespace(audio_content=self.wav())]
        step = {"google_voice": {"models": ["gemini-new-tts", "gemini-older-tts"]}}
        with tempfile.TemporaryDirectory() as directory:
            legacy = self.legacy(directory, ["Part one.", "Part two."], client)
            path, label = google_voice.narrate(legacy, "Part one. Part two.", step, Path(directory) / "out.mp3")
        self.assertEqual(label, "Google Alnilam (gemini-older-tts)")
        models = [call.kwargs["voice"][1]["model_name"] for call in client.synthesize_speech.call_args_list]
        self.assertEqual(models, ["gemini-new-tts", "gemini-new-tts", "gemini-older-tts", "gemini-older-tts"])

    def test_when_no_model_works_chirp_3_reads_the_whole_script(self):
        client = mock.Mock()
        client.synthesize_speech.side_effect = RuntimeError("PERMISSION_DENIED")
        with tempfile.TemporaryDirectory() as directory:
            legacy = self.legacy(directory, ["Part one.", "Part two."], client)
            path, label = google_voice.narrate(legacy, "Part one. Part two.", {"google_fallback_voice_id": "1"},
                                               Path(directory) / "out.mp3")
            self.assertEqual(Path(path).read_bytes(), b"chirp")
        self.assertEqual(label, "Google Alnilam (Chirp 3 HD)")
        self.assertEqual(legacy.generate_google_voice_audio.call_args.args[:2], ("Part one. Part two.", "Alnilam"))

    def test_a_part_read_far_too_fast_or_slow_goes_to_chirp_3(self):
        for seconds in (0.05, 30.0):  # 17 characters: 340 or 0.6 characters a second
            with self.subTest(seconds=seconds), tempfile.TemporaryDirectory() as directory:
                client = mock.Mock()
                client.synthesize_speech.return_value = SimpleNamespace(audio_content=self.wav(seconds))
                legacy = self.legacy(directory, ["Seventeen chars.."], client)
                _, label = google_voice.narrate(legacy, "Seventeen chars..", {}, Path(directory) / "out.mp3")
                self.assertEqual(label, "Google Alnilam (Chirp 3 HD)")

    def test_an_empty_model_list_uses_chirp_3_only(self):
        client = mock.Mock()
        with tempfile.TemporaryDirectory() as directory:
            legacy = self.legacy(directory, ["Part one."], client)
            _, label = google_voice.narrate(legacy, "Part one.", {"google_voice": {"models": []}}, Path(directory) / "out.mp3")
        client.synthesize_speech.assert_not_called()
        self.assertEqual(label, "Google Alnilam (Chirp 3 HD)")

    def test_an_elevenlabs_quota_error_reads_the_episode_with_gemini(self):
        client = mock.Mock()
        client.synthesize_speech.return_value = SimpleNamespace(audio_content=self.wav(1.0))  # 15 characters
        with tempfile.TemporaryDirectory() as directory:
            legacy = self.legacy(directory, ["A short script."], client)
            runner = run_podcast.Runner({"steps": []}, legacy, audio=FakeAudio())
            step = next(s for s in run_podcast.load_json(run_podcast.WORKFLOW_PATH)["steps"] if s["type"] == "voice")
            with mock.patch.object(runner, "resolve", return_value="A short script."):
                result = runner.run_voice(step)
            self.assertTrue(result.endswith("v2_narration_google.mp3"))
        model = google_voice.DEFAULTS["models"][0]
        self.assertEqual(runner.narration, f"Google Alnilam ({model}) (ElevenLabs credit/quota error)")
        legacy.generate_google_voice_audio.assert_not_called()

    def test_part_loudness_is_reported_before_leveling(self):
        client = mock.Mock()
        client.synthesize_speech.return_value = SimpleNamespace(audio_content=self.wav())
        report = {}
        with tempfile.TemporaryDirectory() as directory:
            legacy = self.legacy(directory, ["Part one.", "Part two."], client)
            google_voice.gemini(legacy, "Part one. Part two.", google_voice.settings({}), Path(directory) / "out.mp3",
                                model="gemini-x-tts", report=report)
        self.assertEqual(report["parts_lufs"], [-20.0, -21.0])

    @staticmethod
    def response(status, payload):
        return SimpleNamespace(status_code=status, json=lambda: payload, text=json.dumps(payload))

    def test_a_model_cloud_tts_does_not_offer_is_read_through_agent_platform(self):
        client = mock.Mock()
        client.synthesize_speech.side_effect = RuntimeError("400 The model 'gemini-3.8-flash-tts' is not supported.")
        readers = []

        def reader(google, model, credentials_file):
            readers.append((model, credentials_file))
            return lambda chunk: self.wav()
        step = {"google_voice": {"models": ["gemini-3.8-flash-tts"]}}
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(google_voice, "agent_platform_reader", side_effect=reader):
            legacy = self.legacy(directory, ["Part one.", "Part two."], client)
            path, label = google_voice.narrate(legacy, "Part one. Part two.", step, Path(directory) / "out.mp3")
            self.assertEqual(Path(path).read_bytes(), b"joined")
        self.assertEqual(label, "Google Alnilam (gemini-3.8-flash-tts)")
        self.assertEqual(readers, [("gemini-3.8-flash-tts", "jmio-google-api.json")])
        self.assertEqual(client.synthesize_speech.call_count, 1)  # refused on the first part
        self.assertEqual(self.leveled, [("part_1.wav", -21.0), ("part_2.wav", -21.0)])
        legacy.generate_google_voice_audio.assert_not_called()

    def test_agent_platform_sends_the_voice_and_style_and_keeps_the_form_google_accepts(self):
        import base64
        import wave

        audio = {"inlineData": {"mimeType": "audio/L16;codec=pcm;rate=24000",
                                "data": base64.b64encode(b"\x01\x00" * 2400).decode()}}
        accepted = {"candidates": [{"content": {"parts": [audio]}}]}
        session = mock.Mock()
        session.post.side_effect = [
            self.response(400, {"error": {"status": "INVALID_ARGUMENT", "message": 'Unknown name "voice"'}}),
            self.response(200, accepted), self.response(200, accepted)]
        read_part = google_voice.agent_platform_reader(google_voice.settings({}), "gemini-3.8-flash-tts",
                                                       session=session, project="demo")
        first = read_part("Part one.")
        read_part("Part two.")
        with wave.open(io.BytesIO(first)) as wav:
            self.assertEqual((wav.getframerate(), wav.getnchannels(), wav.getnframes()), (24000, 1, 2400))
        url = ("https://aiplatform.googleapis.com/v1/projects/demo/locations/global/publishers/google/models/"
               "gemini-3.8-flash-tts:generateContent")
        self.assertEqual([call.args[0] for call in session.post.call_args_list], [url] * 3)
        bodies = [call.kwargs["json"] for call in session.post.call_args_list]
        self.assertEqual(bodies[0]["generationConfig"]["speechConfig"]["voiceConfig"], {"voice": "Alnilam"})
        self.assertEqual(bodies[1]["generationConfig"]["speechConfig"]["voiceConfig"],
                         {"prebuiltVoiceConfig": {"voiceName": "Alnilam"}})
        self.assertEqual(bodies[2]["generationConfig"], bodies[1]["generationConfig"])  # the accepted form is kept
        self.assertEqual(bodies[2]["generationConfig"]["responseModalities"], ["AUDIO"])
        part = bodies[2]["contents"][0]["parts"][0]
        self.assertEqual(part["text"], "Part two.")
        self.assertIn("host of a daily AI news podcast", part["speechMetadata"]["style"])

    def test_agent_platform_access_refusals_are_raised_with_googles_reason(self):
        session = mock.Mock()
        session.post.return_value = self.response(403, {"error": {
            "status": "PERMISSION_DENIED", "message": "Vertex AI API has not been used in project 1 before or it is disabled."}})
        read_part = google_voice.agent_platform_reader(google_voice.settings({}), "gemini-3.8-flash-tts",
                                                       session=session, project="1")
        with self.assertRaises(RuntimeError) as raised:
            read_part("Part one.")
        self.assertIn("v1: 403 PERMISSION_DENIED: Vertex AI API has not been used", str(raised.exception))
        self.assertEqual(session.post.call_count, 1)  # no other request form is tried
        with self.assertRaisesRegex(RuntimeError, "no audio"):
            google_voice.wav_from_response({"candidates": [{"finishReason": "SAFETY", "content": {"parts": []}}]})

    @staticmethod
    def spoken(text, pace=16.0):
        """A silent WAV as long as `text` takes to read at `pace` characters a second."""
        import wave

        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(100)
            out.writeframes(b"\0\0" * int(100 * len(text) / pace))
        return buffer.getvalue()

    def read_long_script(self, read_part):
        """google_voice.read on a script longer than one Cloud Text-to-Speech part, for a model
        only Agent Platform offers. Returns (script, path bytes, service, legacy, reader models)."""
        sentence = "Agent Platform reads the whole episode in one request. "
        script = sentence * (google_voice.CHUNK_CHARS // len(sentence) + 2)
        client = mock.Mock()
        client.synthesize_speech.side_effect = RuntimeError("400 The model 'gemini-3.8-flash-tts' is not supported.")
        readers = []

        def reader(google, model, credentials_file):
            readers.append(model)
            return read_part

        def split(text, max_length, preserve_words):
            return [text] if len(text) <= max_length else [text[:len(text) // 2], text[len(text) // 2:]]
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(google_voice, "agent_platform_reader", side_effect=reader):
            legacy = self.legacy(directory, [], client)
            legacy.split_text_into_chunks = mock.Mock(side_effect=split)
            path, service = google_voice.read(legacy, script, google_voice.settings({}),
                                              Path(directory) / "out.mp3", "gemini-3.8-flash-tts")
            audio = Path(path).read_bytes()
        return script, audio, service, legacy, readers

    def test_agent_platform_reads_a_long_script_in_one_request(self):
        requests = []

        def read_part(chunk):
            requests.append(chunk)
            return self.spoken(chunk)
        script, audio, service, legacy, readers = self.read_long_script(read_part)
        self.assertEqual((audio, service), (b"one part", "Agent Platform"))
        self.assertEqual(requests, [script])
        self.assertEqual([call.kwargs["max_length"] for call in legacy.split_text_into_chunks.call_args_list],
                         [google_voice.CHUNK_CHARS, google_voice.ONE_PASS_CHARS])  # Cloud TTS first, then one pass
        self.assertEqual(self.leveled, [("part_1.wav", -21.0)])

    def test_a_one_pass_read_that_fails_is_read_again_in_parts(self):
        requests = []

        def read_part(chunk):
            requests.append(chunk)
            if len(requests) == 1:
                raise RuntimeError("The audio stopped at the output limit (MAX_TOKENS) before the text ended.")
            return self.spoken(chunk)
        script, audio, service, legacy, readers = self.read_long_script(read_part)
        self.assertEqual((audio, service), (b"joined", "Agent Platform"))
        half = len(script) // 2
        self.assertEqual(requests, [script, script[:half], script[half:]])
        self.assertEqual(readers, ["gemini-3.8-flash-tts"])  # one reader keeps the request form Google accepted
        self.assertEqual(self.leveled, [("part_1.wav", -21.0), ("part_2.wav", -21.0)])

    def test_one_pass_fits_googles_output_limit_and_cut_off_audio_is_refused(self):
        import base64

        _, body = next(google_voice.agent_platform_requests("Part one.", google_voice.settings({})))
        # Agent Platform refused maxOutputTokens for Gemini 3.8 Flash TTS (400 INVALID_ARGUMENT).
        self.assertNotIn("maxOutputTokens", body["generationConfig"])
        # One pass fits in Google's 16,384 audio-token output limit (25 a second) even at a slow
        # 14 characters a second.
        self.assertLess(google_voice.ONE_PASS_CHARS / 14 * 25, 16384)
        wav = self.wav()
        audio = {"inlineData": {"mimeType": "audio/L16;codec=pcm;rate=24000", "data": base64.b64encode(wav).decode()}}
        with self.assertRaisesRegex(RuntimeError, "MAX_TOKENS"):
            google_voice.wav_from_response({"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [audio]}}]})
        # Audio that is already a WAV file is kept as it is, not wrapped in a second header.
        self.assertEqual(google_voice.wav_from_response(
            {"candidates": [{"finishReason": "STOP", "content": {"parts": [audio]}}]}), wav)

    def test_google_voice_sample_counts_only_the_models_in_use_and_chirp_3(self):
        client = mock.Mock()
        client.synthesize_speech.side_effect = RuntimeError("NOT_FOUND")
        with tempfile.TemporaryDirectory() as directory:
            sample = Path(directory) / "sample.txt"
            sample.write_text("A short sample.")
            legacy = self.legacy(directory, ["A short sample."], client)
            legacy.generate_google_voice_audio = mock.Mock(return_value=None)
            workflow = run_podcast.load_json(run_podcast.WORKFLOW_PATH)
            with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(Path(directory) / "summary.md")}), \
                    mock.patch("podcast_v2.audio_polish.measure_loudness", side_effect=RuntimeError("no ffmpeg")):
                failures = run_podcast.google_voice_sample(workflow, legacy, text_path=sample,
                                                           models=["gemini-x-tts", "gemini-y-tts"])
            summary = (Path(directory) / "summary.md").read_text()
        self.assertEqual(failures, len(google_voice.DEFAULTS["models"]) + 1)  # the models in use and Chirp 3 HD
        self.assertIn(f"- {google_voice.DEFAULTS['models'][0]} (the episode setting): not used (RuntimeError: NOT_FOUND)", summary)
        self.assertIn("- gemini-x-tts: not used (RuntimeError: NOT_FOUND)", summary)
        self.assertIn("- Chirp 3 HD Alnilam: FAILED", summary)


class GoogleTrebleTests(unittest.TestCase):
    """Gemini sounds brighter than the ElevenLabs voice; its treble is turned down before leveling."""

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    def test_soften_turns_down_the_treble_and_leaves_the_voice_range(self):
        import struct
        import wave

        def level_db(path):
            with wave.open(str(path)) as audio:
                frames = audio.readframes(audio.getnframes())
            samples = struct.unpack(f"<{len(frames) // 2}h", frames)[2400:-2400]  # skip the filter's settling
            return 20 * math.log10(math.sqrt(sum(value * value for value in samples) / len(samples)))

        with tempfile.TemporaryDirectory() as directory:
            for frequency, low, high in ((8000, -5.5, -4.0), (500, -0.3, 0.3)):
                tone = Path(directory) / f"tone_{frequency}.wav"
                with wave.open(str(tone), "wb") as out:
                    out.setnchannels(1)
                    out.setsampwidth(2)
                    out.setframerate(24000)
                    out.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * frequency * i / 24000)))
                                             for i in range(24000)))
                softer = google_voice.soften(tone, Path(directory) / f"softer_{frequency}.wav", 5)
                self.assertEqual(softer, Path(directory) / f"softer_{frequency}.wav")
                change = level_db(softer) - level_db(tone)
                self.assertTrue(low <= change <= high, (frequency, change))

    def test_a_part_that_cannot_be_filtered_is_kept_as_read(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()), \
                mock.patch("subprocess.run", side_effect=FileNotFoundError("ffmpeg")):
            part = Path(directory) / "part_1.wav"
            self.assertEqual(google_voice.soften(part, Path(directory) / "softer.wav", 5), part)


class VoiceComparisonTests(unittest.TestCase):
    """One passage read by the ElevenLabs reference and Google options, leveled and emailed together."""

    def test_the_passage_ends_at_the_last_sentence_within_the_limit(self):
        script = "First sentence here. Second one follows! A third? " + "Long " * 400
        self.assertEqual(voice_compare.passage(script, limit=60), "First sentence here. Second one follows! A third?")
        self.assertEqual(voice_compare.passage("Short script.", limit=60), "Short script.")
        self.assertEqual(voice_compare.passage("word " * 30, limit=23), "word word word word")  # no sentence end

    def test_the_script_is_the_newest_with_the_narrations_title_saved_before_it(self):
        scripts = ["scripts/20261214_214253_OpenAI_Skydive.txt", "scripts/20261214_214400_OpenAI_Skydive.txt",
                   "scripts/20261214_214500_OpenAI_Skydive.txt", "scripts/20261214_214300_Other_Story.txt",
                   "scripts/20261214_214410_OpenAI_Skydive.mp3"]
        self.assertEqual(voice_compare.matching_script("eleven-labs/20261214_214415_OpenAI_Skydive.mp3", scripts),
                         "scripts/20261214_214400_OpenAI_Skydive.txt")
        self.assertIsNone(voice_compare.matching_script("eleven-labs/20261214_214415_Missing.mp3", scripts))
        self.assertEqual(voice_compare.episode_label("eleven-labs/20261214_214415_OpenAI_Skydive_Runs.mp3"),
                         'the December 14 episode "OpenAI Skydive Runs"')

    def test_the_reference_is_cut_in_the_pause_nearest_the_passages_end(self):
        self.assertEqual(voice_compare.cut_point(10.0, [(3.0, 3.4), (9.0, 9.4), (11.4, 12.0)]), 9.2)
        self.assertEqual(voice_compare.cut_point(10.0, [(20.0, 20.5)]), 10.0)  # no pause nearby: the estimate

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    def test_pauses_are_found_and_the_reference_is_cut_with_ffmpeg(self):
        import struct
        import wave

        with tempfile.TemporaryDirectory() as directory:
            narration = Path(directory) / "narration.wav"
            rate = 8000
            with wave.open(str(narration), "wb") as out:
                out.setnchannels(1)
                out.setsampwidth(2)
                out.setframerate(rate)
                out.writeframes(b"".join(
                    struct.pack("<h", 0 if 2.0 <= i / rate < 2.6 else int(9000 * math.sin(2 * math.pi * 220 * i / rate)))
                    for i in range(int(rate * 4.6))))
            (start, end), = voice_compare.silences(narration)
            self.assertAlmostEqual(start, 2.0, delta=0.05)
            self.assertAlmostEqual(end, 2.6, delta=0.05)
            # The passage is half the script, so the cut is estimated at 2.3 seconds: the pause's middle.
            clip = voice_compare.reference_excerpt(narration, "x" * 100, "x" * 50, Path(directory) / "clip.wav")
            self.assertAlmostEqual(voice_compare.duration(clip), 2.3, delta=0.05)
            # The report gives the length, pace and the pauses a listener would hear.
            line = voice_compare.describe(narration, "x" * 46, "Test tone")
            self.assertTrue(line.startswith("narration.wav: Test tone. 5 seconds, 10.0 characters a second, "
                                            "1 pause over 0.35 seconds (longest 0.6, 1 seconds in all), "
                                            "brightness "), line)

    def test_the_account_report_names_the_plan_credits_reset_and_v4_costs(self):
        responses = {
            "/user/subscription": {"tier": "creator", "character_count": 120500, "character_limit": 121000,
                                   "next_character_count_reset_unix": 1798761600, "can_extend_character_limit": True},
            "/models": [{"model_id": "eleven_v4", "model_rates": {"character_cost_multiplier": 1.0}},
                        {"model_id": "eleven_v4_turbo", "model_rates": {"character_cost_multiplier": 0.5},
                         "can_do_text_to_speech": True},
                        {"model_id": "eleven_multilingual_v2", "token_cost_factor": 1.0}],
            "/voices/V": {"name": "Liam"},
        }

        def get(url, headers, timeout):
            self.assertEqual(headers, {"xi-api-key": "key"})
            return SimpleNamespace(status_code=200, json=lambda: responses[url.split("/v1", 1)[1]], text="")
        legacy = SimpleNamespace(ELEVENLABS_API_KEY="key", requests=SimpleNamespace(get=get))
        lines, left, costs, name = voice_compare.eleven_account(legacy, "V")
        self.assertEqual((left, costs, name), (500, {"eleven_v4": 1.0, "eleven_v4_turbo": 0.5}, "Liam"))
        self.assertEqual(lines, [
            "Plan: creator; 120,500 of 121,000 credits used this period, 500 left; credits reset January 1, 2027.",
            "Usage-based billing past the monthly credits: available on this plan.",
            "V4 models: eleven_v4 (1 credit per character), eleven_v4_turbo (0.5 credit per character)."])

    def test_turbo_is_read_with_text_to_speech_or_dialogue_if_that_endpoint_refuses_it(self):
        calls = []

        def post(url, json, headers, params, timeout):
            calls.append((url, json))
            if "text-to-speech" in url:
                return SimpleNamespace(status_code=400, content=b"", text='{"detail": "unsupported model"}')
            return SimpleNamespace(status_code=200, content=b"mp3 audio", text="")
        legacy = SimpleNamespace(ELEVENLABS_API_KEY="key", requests=SimpleNamespace(post=post))
        eleven = {"voice_id": "V", "Stability": 0.39, "Similarity Boost": 0.7}
        with tempfile.TemporaryDirectory() as directory:
            path = voice_compare.eleven_read(legacy, "Hello there.", eleven, "eleven_v4_turbo",
                                             Path(directory) / "turbo.mp3")
            self.assertEqual(path.read_bytes(), b"mp3 audio")
        (first_url, first), (second_url, second) = calls
        self.assertTrue(first_url.endswith("/text-to-speech/V"))
        self.assertEqual((first["model_id"], first["voice_settings"]),
                         ("eleven_v4_turbo", {"stability": 0.39, "similarity_boost": 0.7}))
        self.assertTrue(second_url.endswith("/text-to-dialogue"))
        self.assertEqual(second["inputs"], [{"text": "Hello there.", "voice_id": "V"}])

    def test_every_option_reads_the_episodes_opening_and_all_samples_go_in_one_email(self):
        script = "Today we look at three stories. " * 60
        reference = "eleven-labs/20261214_214415_OpenAI_Skydive.mp3"
        reads, finished, emails = [], [], []

        def read(legacy, text, google, output, model, report=None):
            reads.append((text, google["voice"], google["prompt"], google["treble_cut_db"], model))
            Path(output).write_bytes(b"raw")
            return Path(output), "Agent Platform"

        def finish(legacy, source, output, intro_lufs):
            finished.append((Path(source).name, Path(output).name, intro_lufs))
            Path(output).write_bytes(b"mp3")
            return Path(output)

        with tempfile.TemporaryDirectory() as directory:
            def download_file(name, local):
                Path(local).write_text(script, encoding="utf-8")
                return local
            legacy = SimpleNamespace(
                MP3_OUTPUT_DIR=Path(directory),
                download_mp3_file_from_gcs=lambda name: Path(directory) / Path(name).name,
                list_files_in_gcs_folder=lambda prefix: ["scripts/20261214_214253_OpenAI_Skydive.txt"],
                download_file_from_gcs=download_file)
            account = (["Plan: creator; 121,000 of 121,000 credits used this period, 0 left."], 0,
                       {"eleven_v4": 1.0, "eleven_v4_turbo": 0.5}, "Liam")
            with mock.patch.object(voice_compare, "eleven_account", return_value=account), \
                    mock.patch.object(voice_compare, "reference_excerpt",
                                      side_effect=lambda narration, script, text, output: output), \
                    mock.patch.object(voice_compare, "finish", side_effect=finish), \
                    mock.patch.object(voice_compare, "describe",
                                      side_effect=lambda path, text, label: f"{Path(path).name}: {label}."), \
                    mock.patch.object(google_voice, "read", side_effect=read), \
                    mock.patch("podcast_v2.audio_polish.measure_loudness", return_value={"input_i": "-21.5"}), \
                    mock.patch("podcast_email.send_files",
                               side_effect=lambda subject, body, files: emails.append((subject, body, files))), \
                    mock.patch.dict(os.environ, {}, clear=True), \
                    contextlib.redirect_stdout(io.StringIO()):
                files = voice_compare.compare(run_podcast.load_json(run_podcast.WORKFLOW_PATH), legacy,
                                              reference=reference)
            names = [path.name for path in files]

        self.assertEqual(names, ["1_ElevenLabs_Liam_from_20261214_episode.mp3", "3_Google_Alnilam_current.mp3",
                                 "4_Google_Alnilam_before_Dec_18.mp3", "5_Google_Puck.mp3", "6_Google_Charon.mp3",
                                 "7_Google_Achird.mp3"])
        text = voice_compare.passage(script)
        self.assertTrue(text.startswith("Today we look at three stories.") and len(text) <= voice_compare.PASSAGE_CHARS)
        episode_prompt, cut = google_voice.DEFAULTS["prompt"], google_voice.DEFAULTS["treble_cut_db"]
        self.assertEqual(reads, [
            (text, "Alnilam", episode_prompt, cut, "gemini-3.8-flash-tts"),
            (text, "Alnilam", voice_compare.NEWSREADER_PROMPT, 0, "gemini-3.8-flash-tts"),  # as before December 18
            *[(text, voice, episode_prompt, cut, "gemini-3.8-flash-tts") for voice in ("Puck", "Charon", "Achird")]])
        self.assertEqual({entry[2] for entry in finished}, {-21.5})  # every sample is leveled to the intro
        (subject, body, attached), = emails
        self.assertEqual([path.name for path in attached], names)
        # Episodes use Turbo, so the second ElevenLabs sample would be Eleven v4, at a credit a character.
        self.assertIn(f"No Eleven v4 sample: the account has 0 credits left and the passage needs {len(text):,}.",
                      body)
        self.assertIn("Plan: creator; 121,000 of 121,000 credits used this period, 0 left.", body)
        self.assertIn('the opening of the December 14 episode "OpenAI Skydive"', body)
        self.assertIn(text, body)


class SyncFromSheetTests(unittest.TestCase):
    def test_sync_copies_active_workflow_prompts_and_eleven_settings(self):
        tabs = {
            "Workflows": [
                {"Workflow ID": 47, "Workflow Code": "PPU,PPL15,P10&P8&R2M221,P4&R3M223,P12&R4M220,"
                                                     "R5SL10T5,R4SL7T5,L8E1SL4T5,L1&L9&L2SL3T5", "Active": "Y"},
                {"Workflow ID": 23, "Workflow Code": "P1M1", "Active": "N"},
            ],
            "Prompts": [
                {"Prompt ID": 1, "Prompt Name": "Old", "Prompt Description": "unused"},
                {"Prompt ID": 4, "Prompt Name": "Script", "Prompt Description":
                    "Script prompt\n\nAdditional script requirements for this run:\n- a\n- b"},
                {"Prompt ID": 8, "Prompt Name": "Prior", "Prompt Description": "Prior coverage"},
                {"Prompt ID": 10, "Prompt Name": "Search", "Prompt Description": "Search"},
                {"Prompt ID": 12, "Prompt Name": "Title", "Prompt Description": "Title prompt"},
            ],
            "Models": [{"Model ID": 223, "Model Name": "claude-opus-5"}, {"Model ID": 1, "Model Name": "x"}],
            "Locations": [{"Location ID": 8, "Location": "scripts/"}, {"Location ID": 5, "Location": "p/"}],
            "Eleven": [{"Eleven ID": 1, "Voice": "Liam", "Model": "eleven_v3", "Stability": 0.4,
                        "Similarity Boost": 0.7, "Style": 0, "Speed": 1.1}],
        }
        workflow = run_podcast.load_json(run_podcast.WORKFLOW_PATH)
        prompts, updated, snapshot = sync_from_sheet.build_sync(tabs, workflow)
        self.assertEqual(sorted(prompts, key=int), ["4", "8", "10", "12"])
        self.assertEqual(prompts["4"], "Script prompt\n")
        voice = next(s for s in updated["steps"] if s["type"] == "voice")
        self.assertEqual(voice["elevenlabs"]["Stability"], 0.4)
        self.assertEqual(voice["elevenlabs"]["voice_id"], "TX3LPaxmHKxFdv7VOQHJ")
        self.assertEqual([m["Model ID"] for m in snapshot["models"]], [223])
        self.assertEqual([l["Location ID"] for l in snapshot["locations"]], [8])
        # Model choices in workflow.json are never taken from the sheet.
        self.assertEqual(updated["steps"][2]["model"], "claude-opus-5-5")

    def test_sync_requires_an_active_workflow(self):
        with self.assertRaises(RuntimeError):
            sync_from_sheet.build_sync({"Workflows": [], "Prompts": []}, {"steps": []})




class TopicEpisodeTests(unittest.TestCase):
    def test_repo_topic_workflow_is_valid(self):
        workflow = run_podcast.load_json(run_podcast.TOPIC_WORKFLOW_PATH)
        models = run_podcast.load_json(run_podcast.MODELS_PATH)
        self.assertEqual(run_podcast.validate_workflow(workflow, models), [])
        by_id = {s["id"]: s for s in workflow["steps"]}
        self.assertEqual(by_id["script"]["model"], "claude-opus-5-5")
        self.assertIn("topic", by_id["research"]["parts"])
        self.assertNotIn("prompt:10", by_id["research"]["parts"])

    def test_topic_episode_uses_topic_research_and_single_topic_script(self):
        workflow = copy.deepcopy(run_podcast.load_json(run_podcast.TOPIC_WORKFLOW_PATH))
        research_calls = []

        def fake_research(client, prompt, *, use_astra, output_directory, instructions,
                          editor_instructions, search_model):
            research_calls.append((prompt, use_astra, instructions, editor_instructions, search_model))
            return "topic brief"

        with tempfile.TemporaryDirectory() as directory:
            prompts = Path(directory) / "prompts"
            prompts.mkdir()
            for name in ("P12", "P20", "P21"):
                (prompts / f"{name}.txt").write_text(f"{name} text\n")
            (prompts / "topic_research_system.txt").write_text("TOPIC RESEARCH")
            (prompts / "topic_editor_system.txt").write_text("TOPIC EDITOR")
            (prompts / "episode_timing.txt").write_text("Heard on {today}.\n")
            legacy = FakeLegacy(directory)
            legacy.client = object()
            legacy.LOCAL_ARTIFACTS.directory = Path(directory)
            audio = FakeAudio()
            runner = run_podcast.Runner(workflow, legacy, prompts_dir=prompts, audio=audio,
                                        topic="Meta Muse new AI tool and adoption", research=fake_research)
            with mock.patch("requests.get") as get:
                get.return_value = SimpleNamespace(content=RSS, raise_for_status=lambda: None)
                runner.run()

        (prompt, use_astra, instructions, editor, search_model), = research_calls
        self.assertEqual((use_astra, search_model), (False, "gpt-6.3-astra"))
        self.assertEqual((instructions, editor), ("TOPIC RESEARCH", "TOPIC EDITOR"))
        self.assertIn("Topic for this episode:\n\nMeta Muse new AI tool and adoption", prompt)
        self.assertIn("Title: Newest & best", prompt)  # prior episodes still inform the research
        (script, *script_settings), (title, *_) = legacy.calls
        self.assertEqual(script_settings, ["claude-opus-5-5", 0.7, True])
        self.assertRegex(script, r"^P21 text\n\nHeard on \w+day, \w+ \d+\.\n\nTopic for this episode:\n\nMeta Muse")
        self.assertTrue(script.endswith("topic brief"))
        self.assertNotIn("Additional script requirements", script + title)
        self.assertEqual([b.split("/")[0] for b in legacy.uploads],
                         ["descriptions", "scripts", "eleven-labs", "podcasts"])
        self.assertIn("Description:", runner.final_description_text)

    def test_topic_workflow_without_topic_stops(self):
        runner = run_podcast.Runner({"steps": []}, FakeLegacy(tempfile.gettempdir()))
        with self.assertRaises(RuntimeError):
            runner.resolve("topic")

    def test_run_summary_lists_description_and_model_outputs(self):
        workflow = {"steps": [{"id": "script", "type": "model", "model": "claude-opus-5-5"},
                              {"id": "save", "type": "save_text"}]}
        runner = run_podcast.Runner(workflow, FakeLegacy(tempfile.gettempdir()), topic="Meta Muse")
        runner.outputs = {"script": "Today we will be...", "save": "ignored"}
        runner.final_description_text = "Title:\nMuse\n\nDescription:\nAbout Muse"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "summary.md"
            with contextlib.redirect_stdout(io.StringIO()) as log:
                runner.write_summary(path)
            summary = path.read_text()
        self.assertIn("::group::Episode text", log.getvalue())
        self.assertIn("**Custom topic:** Meta Muse", summary)
        self.assertIn("Description:\nAbout Muse", summary)
        self.assertIn("script (claude-opus-5-5): 19 characters", summary)
        self.assertNotIn("ignored", summary)

    def test_research_only_run_stops_after_research(self):
        workflow = copy.deepcopy(run_podcast.load_json(run_podcast.WORKFLOW_PATH))
        with tempfile.TemporaryDirectory() as directory:
            prompts = Path(directory) / "prompts"
            prompts.mkdir()
            for pid in ("4", "8", "10", "12"):
                (prompts / f"P{pid}.txt").write_text(f"P{pid} text\n")
            legacy = FakeLegacy(directory)
            legacy.client = object()
            legacy.LOCAL_ARTIFACTS.directory = Path(directory)
            audio = FakeAudio()
            runner = run_podcast.Runner(workflow, legacy, prompts_dir=prompts, audio=audio,
                                        research=lambda client, prompt, **options: "brief")
            with mock.patch("requests.get") as get:
                get.return_value = SimpleNamespace(content=RSS, raise_for_status=lambda: None)
                runner.run(stop_after="research")
        self.assertEqual(list(runner.outputs), ["recent_episodes", "research"])
        self.assertEqual((legacy.calls, legacy.uploads, audio.merged), ([], [], None))

    def test_script_preview_stops_before_uploads_and_audio(self):
        for path in (run_podcast.WORKFLOW_PATH, run_podcast.TOPIC_WORKFLOW_PATH):
            workflow = copy.deepcopy(run_podcast.load_json(path))
            ids = [step["id"] for step in workflow["steps"]]
            # Everything after the title step saves, voices or merges, so a preview must stop there.
            after = {step["type"] for step in workflow["steps"][ids.index("title") + 1:]}
            self.assertEqual(after, {"save_text", "voice", "merge_audio"})
            self.assertTrue(all(step["type"] in ("recent_episodes", "model")
                                for step in workflow["steps"][:ids.index("title") + 1]))

    def test_text_parts_are_literal(self):
        runner = run_podcast.Runner({"steps": []}, FakeLegacy(tempfile.gettempdir()))
        self.assertEqual(runner.resolve("text:Topic for this episode:"), "Topic for this episode:")


class AudioFallbackTests(unittest.TestCase):
    def test_merge_falls_back_to_standard_merge(self):
        legacy = FakeLegacy(tempfile.gettempdir())
        broken = SimpleNamespace(merge=mock.Mock(side_effect=RuntimeError("no ffmpeg")))
        runner = run_podcast.Runner({"steps": []}, legacy, audio=broken)
        runner.run_merge_audio({"id": "episode", "parts": ["gcs_file:Intro.mp3"], "folder": "podcasts/"})
        self.assertEqual([Path(p).name for p in legacy.merged], ["Intro.mp3"])


class ElevenV4Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.legacy = FakeLegacy(self.temp.name)
        # Exercise the real sentence/word-aware splitter without initializing
        # the legacy publishing clients or reading credentials.
        source = Path(__file__).with_name("ai_podcast_pipeline_for_cursor.py")
        node = next(n for n in ast.parse(source.read_text()).body
                    if isinstance(n, ast.FunctionDef) and n.name == "split_text_into_chunks")
        namespace = {"ELEVENLABS_CHUNK_MAX_CHARS": 2900}
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(source), "exec"), namespace)
        self.legacy.split_text_into_chunks = namespace["split_text_into_chunks"]
        self.config = next(s["elevenlabs"] for s in run_podcast.load_json(run_podcast.WORKFLOW_PATH)["steps"]
                           if s["type"] == "voice")
        self.output = Path(self.temp.name) / "narration.mp3"
        self.responses = []

        def respond(*args, **kwargs):
            response = mock.Mock(status_code=200, text="", content=b"audio")
            self.responses.append(response)
            return response

        self.legacy.requests.post.side_effect = respond
        self.legacy.merge_multiple_audio_files = mock.Mock(side_effect=self.merge)
        self.quiet = contextlib.redirect_stdout(io.StringIO())
        self.quiet.__enter__()
        self.addCleanup(self.quiet.__exit__, None, None, None)

    def merge(self, paths, output):
        Path(output).write_bytes(b"".join(Path(p).read_bytes() for p in paths))
        return output

    def generate(self, text="A short script.", config=None):
        return eleven_v4.generate_voice_audio(text, self.config["voice_id"], self.output,
                                              config or self.config, self.legacy)

    def test_both_workflows_use_v4_turbo_and_the_existing_voice(self):
        for path in (run_podcast.WORKFLOW_PATH, run_podcast.TOPIC_WORKFLOW_PATH):
            config = next(s["elevenlabs"] for s in run_podcast.load_json(path)["steps"] if s["type"] == "voice")
            self.assertEqual(config["Model"], "eleven_v4_turbo")  # half the credits of Eleven v4
            self.assertEqual(config["voice_id"], "TX3LPaxmHKxFdv7VOQHJ")
            self.assertNotIn("Speed", config)
            self.assertNotIn("Style", config)

    def test_dialogue_request_keeps_voice_and_supported_settings_only(self):
        config = dict(self.config, Speed=1.06, Style=0.5)
        self.assertEqual(self.generate(config=config), self.output)
        call = self.legacy.requests.post.call_args
        self.assertEqual(call.args, ("https://api.elevenlabs.io/v1/text-to-dialogue",))
        self.assertEqual(call.kwargs["json"], {
            "model_id": "eleven_v4_turbo",
            "inputs": [{"text": "A short script.", "voice_id": self.config["voice_id"]}],
            "settings": {"stability": 0.39, "similarity": 0.7},
        })
        self.assertEqual(call.kwargs["params"], {"output_format": "mp3_44100_128"})
        self.assertEqual(call.kwargs["headers"]["xi-api-key"], "test-key")
        self.assertEqual(self.output.read_bytes(), b"audio")
        self.legacy.merge_multiple_audio_files.assert_not_called()
        self.responses[0].close.assert_called_once()

    def test_turbo_reads_through_text_to_speech_when_dialogue_refuses_it(self):
        refused = mock.Mock(status_code=422, text='{"detail": "model eleven_v4_turbo is not supported"}', content=b"")
        ok = mock.Mock(status_code=200, text="", content=b"audio")
        self.legacy.requests.post.side_effect = [refused] + [ok] * 10
        text = " ".join(f"Story {i} brings a new development." for i in range(120))
        self.generate(text)
        calls = self.legacy.requests.post.call_args_list
        self.assertEqual(calls[0].args, ("https://api.elevenlabs.io/v1/text-to-dialogue",))
        speech = calls[1:]
        self.assertGreater(len(speech), 1)
        self.assertEqual({call.args for call in speech},
                         {("https://api.elevenlabs.io/v1/text-to-speech/TX3LPaxmHKxFdv7VOQHJ",)})
        bodies = [call.kwargs["json"] for call in speech]
        chunks = [body["text"] for body in bodies]
        self.assertEqual(" ".join(chunks), text)
        self.assertEqual(bodies[0]["model_id"], "eleven_v4_turbo")
        self.assertEqual(bodies[0]["voice_settings"], {"stability": 0.39, "similarity_boost": 0.7})
        self.assertEqual(bodies[0]["next_text"], chunks[1][:100])
        self.assertNotIn("previous_text", bodies[0])
        self.assertEqual(bodies[1]["previous_text"], chunks[0][-100:])
        self.assertEqual(self.output.read_bytes(), b"audio" * len(chunks))

    def test_eleven_v4_refused_by_dialogue_is_not_sent_elsewhere(self):
        refused = mock.Mock(status_code=422, text="unsupported parameter", content=b"")
        self.legacy.requests.post.side_effect = None
        self.legacy.requests.post.return_value = refused
        with self.assertRaisesRegex(eleven_v4.Refused, "422: unsupported parameter"):
            self.generate(config=dict(self.config, Model="eleven_v4"))
        self.assertEqual(self.legacy.requests.post.call_count, 1)
        self.assertFalse(self.output.exists())

    def test_long_script_keeps_words_order_and_bounded_continuity(self):
        text = " ".join(f"Story {i} brings a new development." for i in range(230))
        self.generate(text)
        payloads = [c.kwargs["json"] for c in self.legacy.requests.post.call_args_list]
        chunks = [p["inputs"][0]["text"] for p in payloads]
        self.assertGreater(len(chunks), 3)
        self.assertEqual(" ".join(chunks), text)
        self.assertTrue(all(len(c) <= 2000 for c in chunks))
        for index, payload in enumerate(payloads):
            if index:
                self.assertEqual(payload["previous_text"], chunks[index - 1][-100:])
            else:
                self.assertNotIn("previous_text", payload)
            if index + 1 < len(chunks):
                self.assertEqual(payload["future_text"], chunks[index + 1][:100])
            else:
                self.assertNotIn("future_text", payload)
            self.assertEqual(payload["inputs"][0]["voice_id"], self.config["voice_id"])
        self.assertEqual(self.output.read_bytes(), b"audio" * len(chunks))
        self.assertFalse(list(Path(self.temp.name).glob("eleven_v4_*")))

    def test_sentence_longer_than_limit_splits_at_words(self):
        text = "word " * 1000
        self.generate(text)
        chunks = [c.kwargs["json"]["inputs"][0]["text"] for c in self.legacy.requests.post.call_args_list]
        self.assertEqual(" ".join(chunks).split(), text.split())
        self.assertTrue(all(len(c) <= 2000 for c in chunks))

    def test_failed_later_chunk_leaves_no_partial_output(self):
        ok = mock.Mock(status_code=200, text="", content=b"audio")
        failed = mock.Mock(status_code=422, text="voice unavailable", content=b"")
        failed.raise_for_status.side_effect = RuntimeError("voice unavailable")
        self.legacy.requests.post.side_effect = [ok, failed]
        with self.assertRaisesRegex(RuntimeError, "voice unavailable"):
            self.generate("A full sentence. " * 400)
        self.assertFalse(self.output.exists())
        self.assertFalse(list(Path(self.temp.name).glob("eleven_v4_*")))
        self.legacy.merge_multiple_audio_files.assert_not_called()
        failed.close.assert_called_once()

    def test_empty_audio_is_rejected_before_upload(self):
        self.legacy.requests.post.side_effect = None
        self.legacy.requests.post.return_value = mock.Mock(status_code=200, content=b"")
        with self.assertRaisesRegex(RuntimeError, "empty audio"):
            self.generate()
        self.assertFalse(self.output.exists())

    def test_invalid_setting_stops_before_paid_request(self):
        with self.assertRaises(ValueError):
            self.generate(config=dict(self.config, Stability=float("nan")))
        self.legacy.requests.post.assert_not_called()

    def test_v4_quota_error_still_uses_google_fallback(self):
        self.legacy.requests.post.side_effect = None
        self.legacy.requests.post.return_value = mock.Mock(status_code=402, text="quota_exceeded")
        audio = FakeAudio()
        runner = run_podcast.Runner({"steps": []}, self.legacy, audio=audio)
        step = next(s for s in run_podcast.load_json(run_podcast.WORKFLOW_PATH)["steps"] if s["type"] == "voice")
        with mock.patch.object(runner, "resolve", return_value="A short script."):
            result = runner.run_voice(step)
        self.assertTrue(result.endswith("v2_narration_google.mp3"))
        self.assertEqual(len(self.legacy.uploads), 1)

    def test_v4_success_is_uploaded_without_changing_voice(self):
        runner = run_podcast.Runner({"steps": []}, self.legacy, audio=FakeAudio())
        step = next(s for s in run_podcast.load_json(run_podcast.WORKFLOW_PATH)["steps"] if s["type"] == "voice")
        with mock.patch.object(runner, "resolve", return_value="A short script."), \
                mock.patch.object(self.legacy, "generate_voice_audio") as old_tts:
            result = runner.run_voice(step)
        old_tts.assert_not_called()
        self.assertTrue(result.endswith("v2_narration.mp3"))
        self.assertEqual(len(self.legacy.uploads), 1)

    def test_explicit_v3_keeps_existing_tts_path(self):
        runner = run_podcast.Runner({"steps": []}, self.legacy, audio=FakeAudio())
        step = copy.deepcopy(next(s for s in run_podcast.load_json(run_podcast.WORKFLOW_PATH)["steps"]
                                  if s["type"] == "voice"))
        step["elevenlabs"]["Model"] = "eleven_v3"
        with mock.patch.object(runner, "resolve", return_value="A short script."), \
                mock.patch.object(self.legacy, "generate_voice_audio", return_value=self.output) as old_tts:
            runner.run_voice(step)
        old_tts.assert_called_once()
        self.legacy.requests.post.assert_not_called()

    def test_v4_narration_is_named_on_the_run_page(self):
        runner = run_podcast.Runner({"steps": []}, self.legacy, audio=FakeAudio())
        step = next(s for s in run_podcast.load_json(run_podcast.WORKFLOW_PATH)["steps"] if s["type"] == "voice")
        with mock.patch.object(runner, "resolve", return_value="A short script."):
            runner.run_voice(step)
        self.assertEqual(runner.narration, "ElevenLabs eleven_v4_turbo, voice TX3LPaxmHKxFdv7VOQHJ")
        self.assertIn("**Narration:** ElevenLabs eleven_v4_turbo", "\n".join(runner.summary_lines()))

    def test_v4_api_error_retries_the_same_voice_on_v3(self):
        failed = mock.Mock(status_code=422, text="unsupported parameter", content=b"")
        failed.raise_for_status.side_effect = RuntimeError("422 unsupported parameter")
        self.legacy.requests.post.side_effect = None
        self.legacy.requests.post.return_value = failed
        runner = run_podcast.Runner({"steps": []}, self.legacy, audio=FakeAudio())
        step = next(s for s in run_podcast.load_json(run_podcast.WORKFLOW_PATH)["steps"] if s["type"] == "voice")
        with mock.patch.object(runner, "resolve", return_value="A short script."), \
                mock.patch.object(self.legacy, "generate_voice_audio", return_value=self.output, create=True) as v3:
            result = runner.run_voice(step)
        self.assertEqual(result, str(self.output))
        config = v3.call_args.args[3]
        self.assertEqual((config["Model"], config["voice_id"], config["Stability"]),
                         ("eleven_v3", "TX3LPaxmHKxFdv7VOQHJ", 0.39))
        # Turbo is refused on both endpoints, then Eleven v4 on Text to Dialogue, then v3 reads it.
        calls = self.legacy.requests.post.call_args_list
        self.assertEqual([(call.args[0].rsplit("/", 2)[-2:], call.kwargs["json"]["model_id"]) for call in calls], [
            (["v1", "text-to-dialogue"], "eleven_v4_turbo"),
            (["text-to-speech", "TX3LPaxmHKxFdv7VOQHJ"], "eleven_v4_turbo"),
            (["v1", "text-to-dialogue"], "eleven_v4")])
        self.assertEqual(runner.narration, "ElevenLabs eleven_v3 (fallback after Eleven v4 Turbo failed: Refused; "
                                           "Eleven v4 failed: Refused), voice TX3LPaxmHKxFdv7VOQHJ")
        self.assertEqual(len(self.legacy.uploads), 1)

    def test_a_turbo_failure_retries_the_same_voice_on_eleven_v4(self):
        refused = mock.Mock(status_code=422, text="unsupported model", content=b"")
        ok = mock.Mock(status_code=200, text="", content=b"audio")
        self.legacy.requests.post.side_effect = [refused, refused, ok]
        runner = run_podcast.Runner({"steps": []}, self.legacy, audio=FakeAudio())
        step = next(s for s in run_podcast.load_json(run_podcast.WORKFLOW_PATH)["steps"] if s["type"] == "voice")
        with mock.patch.object(runner, "resolve", return_value="A short script."), \
                mock.patch.object(self.legacy, "generate_voice_audio", create=True) as v3:
            runner.run_voice(step)
        v3.assert_not_called()
        self.assertEqual(self.legacy.requests.post.call_args.kwargs["json"]["model_id"], "eleven_v4")
        self.assertEqual(runner.narration, "ElevenLabs eleven_v4 (fallback after Eleven v4 Turbo failed: Refused), "
                                           "voice TX3LPaxmHKxFdv7VOQHJ")

    def test_v4_quota_error_skips_v3_and_uses_google(self):
        self.legacy.requests.post.side_effect = None
        self.legacy.requests.post.return_value = mock.Mock(status_code=402, text="quota_exceeded")
        runner = run_podcast.Runner({"steps": []}, self.legacy, audio=FakeAudio())
        step = next(s for s in run_podcast.load_json(run_podcast.WORKFLOW_PATH)["steps"] if s["type"] == "voice")
        with mock.patch.object(runner, "resolve", return_value="A short script."), \
                mock.patch.object(self.legacy, "generate_voice_audio", create=True) as v3:
            runner.run_voice(step)
        v3.assert_not_called()
        self.assertTrue(runner.narration.startswith("Google Alnilam"))

    def test_voice_sample_uses_v4_without_fallback_or_upload(self):
        sample = Path(self.temp.name) / "sample.txt"
        sample.write_text("A short sample.")
        workflow = run_podcast.load_json(run_podcast.WORKFLOW_PATH)
        path = run_podcast.voice_sample(workflow, self.legacy, text_path=sample)
        self.assertEqual(Path(path).name, "voice_sample_eleven_v4_turbo.mp3")
        self.assertEqual(self.legacy.requests.post.call_args.kwargs["json"]["model_id"], "eleven_v4_turbo")
        self.assertEqual(self.legacy.uploads, [])
        # A short sample reads only the opening, ending at a sentence: a cheap check of the voice.
        sample.write_text("First sentence of the sample. Second sentence goes on for a while longer.")
        run_podcast.voice_sample(workflow, self.legacy, text_path=sample, limit=40)
        self.assertEqual(self.legacy.requests.post.call_args.kwargs["json"]["inputs"][0]["text"],
                         "First sentence of the sample.")
        failed = mock.Mock(status_code=500, text="boom", content=b"")
        failed.raise_for_status.side_effect = RuntimeError("500 boom")
        self.legacy.requests.post.side_effect = None
        self.legacy.requests.post.return_value = failed
        with mock.patch.object(self.legacy, "generate_voice_audio", create=True) as v3:
            with self.assertRaisesRegex(RuntimeError, "boom"):
                run_podcast.voice_sample(workflow, self.legacy, text_path=sample)
        v3.assert_not_called()

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is not installed")
    def test_measure_loudness_reports_lufs_and_peak(self):
        from podcast_v2 import audio_polish

        tone = Path(self.temp.name) / "tone.wav"
        subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-y", "-f", "lavfi", "-i",
                        "sine=frequency=440:duration=2", "-af", "volume=-20dB", str(tone)],
                       check=True, capture_output=True)
        stats = audio_polish.measure_loudness(tone)
        self.assertLess(float(stats["input_i"]), -20)
        self.assertLess(float(stats["input_tp"]), -15)

    def test_shipped_voice_sample_needs_two_requests(self):
        text = run_podcast.VOICE_SAMPLE_PATH.read_text(encoding="utf-8").strip()
        self.assertGreater(len(text), eleven_v4.CHUNK_MAX_CHARS)
        self.assertLess(len(text), 2 * eleven_v4.CHUNK_MAX_CHARS)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg is not installed")
def importable(name):
    try:
        __import__(name)
        return True
    except Exception:
        return False
    except BaseException as error:  # e.g. a Rust extension panicking while it loads
        if isinstance(error, (KeyboardInterrupt, SystemExit)):
            raise
        return False


@unittest.skipUnless(shutil.which("ffmpeg") and importable("podcast_email"), "needs ffmpeg and the email libraries")
class ResendEpisodeTests(unittest.TestCase):
    EPISODE = "podcasts/20261018_200653_New_Title.mp3"
    DESCRIPTION = "Title:\nNew Title\n\nDescription:\nIn this episode, we discuss things."

    def setUp(self):
        from podcast_v2 import resend_episode

        self.resend_episode = resend_episode
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=70", "-ac", "2",
                        "-ar", "48000", "-b:a", "192k", str(self.dir / "episode.mp3")], check=True)
        self.files = {
            "podcasts/": ["podcasts/20261015_200101_Old_Title.mp3", self.EPISODE, "podcasts/notes.txt"],
            "descriptions/": ["descriptions/20261015_195959_Old_Title.txt",
                              "descriptions/20261018_200451_New_Title.txt"],
        }
        self.legacy = SimpleNamespace(
            MP3_OUTPUT_DIR=self.dir, send_podcast_email=mock.Mock(),
            list_files_in_gcs_folder=lambda prefix: self.files[prefix],
            download_mp3_file_from_gcs=lambda name: self.dir / "episode.mp3" if name == self.EPISODE else None,
            download_file_from_gcs=self.download_text)
        self.quiet = contextlib.redirect_stdout(io.StringIO())
        self.quiet.__enter__()
        self.addCleanup(self.quiet.__exit__, None, None, None)

    def download_text(self, blob, path):
        if blob != "descriptions/20261018_200451_New_Title.txt":
            return None
        Path(path).write_text(self.DESCRIPTION, encoding="utf-8")
        return path

    def damage(self, keep=None):
        data = bytearray((self.dir / "episode.mp3").read_bytes())
        if keep:
            data = data[:keep]
        else:
            data[len(data) // 2:len(data) // 2 + 4000] = bytes([0x55]) * 4000
        (self.dir / "episode.mp3").write_bytes(bytes(data))

    def test_a_sound_episode_is_checked_and_sent_again_with_its_names(self):
        lines, problems = self.resend_episode.resend(self.legacy)
        text = "\n".join(lines)
        self.assertEqual(problems, [])
        self.assertIn(f"Episode: {self.EPISODE}", text)
        self.assertIn("Description: descriptions/20261018_200451_New_Title.txt", text)
        self.assertRegex(text, r"Format: mp3, codec mp3, 48000 Hz, 2 channel\(s\), 192 kbps, 70\.0 s reported")
        self.assertRegex(text, r"Full decode: 70\.0 s of audio, 0 decoder error\(s\)")
        self.assertIn("audio/mpeg, base64, named '20261018_200653_New_Title.mp3'; identical to the episode file", text)
        self.assertTrue(text.endswith("All checks passed, and the episode email was sent again."))
        args, kwargs = self.legacy.send_podcast_email.call_args
        self.assertEqual((Path(args[0]).name, args[1]), ("episode.mp3", self.DESCRIPTION))
        self.assertEqual((kwargs["audio_filename"], kwargs["description_filename"]),
                         ("20261018_200653_New_Title.mp3", "20261018_200451_New_Title.txt"))

    def test_check_only_sends_nothing(self):
        lines, problems = self.resend_episode.resend(self.legacy, check_only=True)
        self.assertEqual(problems, [])
        self.assertIn("Check only, so nothing was emailed.", lines[-1])
        self.legacy.send_podcast_email.assert_not_called()

    def test_a_damaged_or_cut_short_episode_is_not_sent(self):
        self.damage()
        lines, problems = self.resend_episode.resend(self.legacy)
        self.assertTrue(any("decoder error(s), first:" in p for p in problems), problems)
        self.assertIn("The episode was not emailed again.", lines[-1])
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=70", "-ac", "2",
                        "-ar", "48000", "-b:a", "192k", str(self.dir / "episode.mp3")], check=True)
        self.damage(keep=len((self.dir / "episode.mp3").read_bytes()) // 2)
        lines, problems = self.resend_episode.resend(self.legacy)
        self.assertTrue(any("does not match the reported 70.0 s" in p for p in problems), problems)
        self.legacy.send_podcast_email.assert_not_called()

    def test_an_episode_without_a_matching_description_is_not_sent(self):
        self.files["descriptions/"] = ["descriptions/20261015_195959_Old_Title.txt"]
        lines, problems = self.resend_episode.resend(self.legacy)
        self.assertIn("no description text for this episode", problems)
        self.legacy.send_podcast_email.assert_not_called()
        self.assertEqual(self.resend_episode.pick_episode(self.legacy, "podcasts/20261015_200101_Old_Title.mp3"),
                         ("podcasts/20261015_200101_Old_Title.mp3", "descriptions/20261015_195959_Old_Title.txt"))


class AudioPolishTests(unittest.TestCase):
    def setUp(self):
        from pydub.generators import Sine
        from podcast_v2 import audio_polish
        self.polish = audio_polish
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        # Google-style 24 kHz mono tone, quiet, and a 44.1 kHz stereo intro.
        Sine(9000, sample_rate=24000).to_audio_segment(duration=1500).apply_gain(-30).export(
            self.dir / "speech.wav", format="wav")
        Sine(440, sample_rate=44100).to_audio_segment(duration=300).set_channels(2).export(
            self.dir / "intro.wav", format="wav")

    def test_join_uses_clean_resampling(self):
        import numpy as np
        combined = self.polish.join([self.dir / "intro.wav", self.dir / "speech.wav"], self.dir)
        self.assertEqual((combined.frame_rate, combined.channels), (44100, 2))
        samples = np.array(combined.get_array_of_samples(), dtype=float)[::2][int(0.5 * 44100):]
        spectrum = np.abs(np.fft.rfft(samples * np.hanning(len(samples))))
        freqs = np.fft.rfftfreq(len(samples), 1 / 44100)
        tone = spectrum[np.abs(freqs - 9000) < 50].max()
        image = spectrum[np.abs(freqs - 15000) < 50].max()
        # Linear interpolation leaves an image about 9 dB down; soxr removes it.
        self.assertLess(20 * np.log10(image / tone), -60)

    def loudness(self, path):
        return float(self.polish.measure_loudness(path)["input_i"])

    def test_quiet_narration_is_leveled_to_the_intro(self):
        from pydub.generators import Sine
        # A -21 LUFS-ish intro, a much quieter narration, and an outro within tolerance.
        Sine(440, sample_rate=44100).to_audio_segment(duration=3000).apply_gain(-18).export(
            self.dir / "intro_music.wav", format="wav")
        Sine(300, sample_rate=44100).to_audio_segment(duration=4000).apply_gain(-28).export(
            self.dir / "narration.wav", format="wav")
        Sine(500, sample_rate=44100).to_audio_segment(duration=3000).apply_gain(-18.2).export(
            self.dir / "outro_music.wav", format="wav")
        paths = [self.dir / "intro_music.wav", self.dir / "narration.wav", self.dir / "outro_music.wav"]
        with contextlib.redirect_stdout(io.StringIO()) as log:
            leveled = self.polish.level_to_first(paths, self.dir)
        intro = self.loudness(paths[0])
        self.assertAlmostEqual(self.loudness(leveled[1]), intro, delta=1.0)
        self.assertEqual(leveled[0], paths[0])
        self.assertEqual(leveled[2], paths[2])  # within tolerance: untouched
        self.assertIn("Clip 2 leveled", log.getvalue())
        self.assertEqual(self.polish.probe(leveled[1]), (44100, 1))

    def test_narration_a_little_quieter_than_the_intro_is_matched_too(self):
        # Chirp 3 HD narration sat about 1.3 LU under the intro and used to be left there.
        from pydub.generators import Sine
        Sine(440, sample_rate=44100).to_audio_segment(duration=3000).apply_gain(-18).export(
            self.dir / "intro_music.wav", format="wav")
        Sine(440, sample_rate=44100).to_audio_segment(duration=3000).apply_gain(-19.3).export(
            self.dir / "narration.wav", format="wav")
        paths = [self.dir / "intro_music.wav", self.dir / "narration.wav"]
        with contextlib.redirect_stdout(io.StringIO()) as log:
            leveled = self.polish.level_to_first(paths, self.dir)
        self.assertIn("Clip 2 leveled", log.getvalue())
        self.assertAlmostEqual(self.loudness(leveled[1]), self.loudness(paths[0]), delta=0.3)

    def test_leveling_problems_keep_the_clip(self):
        with contextlib.redirect_stdout(io.StringIO()):
            parts = self.polish.level_to_first([self.dir / "intro.wav", self.dir / "missing.wav"], self.dir)
        self.assertEqual(parts, [self.dir / "intro.wav", self.dir / "missing.wav"])

    def test_speech_is_normalized_to_podcast_loudness(self):
        out = self.polish.normalize_loudness(self.dir / "speech.wav", self.dir / "loud.wav")
        self.assertEqual(self.polish.probe(out), (24000, 1))
        report = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostdin", "-i", str(out), "-af", "loudnorm=print_format=json",
             "-f", "null", "-"], capture_output=True, text=True, check=True).stderr
        measured = float(json.loads(re.findall(r"\{[^{}]*\}", report)[-1])["input_i"])
        self.assertAlmostEqual(measured, self.polish.TARGET_LUFS, delta=1.5)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg is not installed")
class IntroOutroTests(unittest.TestCase):
    def setUp(self):
        from pydub.generators import Sine
        from audio_mastering import export_audio

        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        tone = Sine(440, sample_rate=44100).to_audio_segment
        # Intro/outro-like references about 15 dB louder than the "raw narration".
        tone(duration=3000).apply_gain(-15).export(self.dir / "Intro.mp3", format="mp3")
        tone(duration=3000).apply_gain(-16).export(self.dir / "Outro.mp3", format="mp3")
        tone(duration=2000).apply_gain(-30).export(self.dir / "quiet.wav", format="wav")
        self.uploads = []
        self.stored = {"Intro.mp3", "Outro.mp3"}
        self.legacy = SimpleNamespace(
            ELEVENLABS_API_KEY="test-key", DEFAULT_MP3_EXPORT_BITRATE="192k", MP3_OUTPUT_DIR=self.dir,
            export_audio=export_audio, send_podcast_email=mock.Mock(),
            is_elevenlabs_credit_quota_error=lambda text, status=None: status == 402,
            download_mp3_file_from_gcs=lambda name: self.dir / name if name in self.stored else None,
            upload_audio_to_gcs=self.upload,
            requests=SimpleNamespace(post=mock.Mock(), get=mock.Mock()),
        )
        self.workflow = run_podcast.load_json(run_podcast.WORKFLOW_PATH)
        self.config = {
            "music": {"file": "Bed.mp3", "prompt": "light synth", "lead_in_seconds": 1.0,
                      "tail_seconds": 1.5, "below_voice_lu": 15},
            "clips": {
                "intro": {"source": "Intro.mp3", "file": "Intro_v4.mp3", "music_file": "Intro_v4_music.mp3",
                          "text": "Welcome to AI Convo Cast."},
                "outro": {"source": "Outro.mp3", "file": "Outro_v4.mp3", "music_file": "Outro_v4_music.mp3",
                          "text": "Thanks for listening."}}}
        self.quiet = contextlib.redirect_stdout(io.StringIO())
        self.quiet.__enter__()
        self.addCleanup(self.quiet.__exit__, None, None, None)

    def upload(self, path, blob):
        self.uploads.append(blob)
        if Path(path) != self.dir / blob:
            shutil.copyfile(path, self.dir / blob)
        self.stored.add(blob)
        return f"https://gcs/{blob}"

    def fake_narrate(self, legacy, text, eleven, output, fallback=True):
        shutil.copyfile(self.dir / "quiet.wav", Path(output).with_suffix(".wav"))
        return Path(output).with_suffix(".wav"), eleven["Model"]

    def fake_music(self, legacy, music, seconds, work, link=None):
        from pydub.generators import Sine
        output = Path(work) / f"bed_{seconds:.1f}.mp3"
        Sine(220, sample_rate=44100).to_audio_segment(duration=int(seconds * 1000)).apply_gain(-20).export(
            output, format="mp3")
        return output

    def record(self, **kwargs):
        with mock.patch.object(run_podcast, "narrate", side_effect=self.fake_narrate), \
                mock.patch.object(intro_outro, "make_music_bed", side_effect=self.fake_music) as compose:
            lines = intro_outro.record(self.legacy, self.config, self.workflow, self.dir / "out", **kwargs)
        return lines, compose

    def test_synth_bed_is_smooth_stereo_and_long_enough(self):
        from podcast_v2 import synth_bed
        import numpy as np

        bed = synth_bed.light_synth_bed(6.0)
        self.assertEqual(bed.shape, (6 * synth_bed.RATE, 2))
        self.assertAlmostEqual(float(np.max(np.abs(bed))), 0.5, places=3)
        self.assertLess(float(np.max(np.abs(np.diff(bed, axis=0)))), 0.1)  # no clicks
        self.assertLess(float(np.max(np.abs(bed[:100]))), 1e-3)  # fades in from silence
        self.assertTrue(np.array_equal(bed, synth_bed.light_synth_bed(6.0)))  # deterministic
        path = synth_bed.compose(6.0, self.dir / "bed.wav")
        self.assertEqual(intro_outro.probe(path), (48000, 2))

    def test_upbeat_bed_differs_and_has_a_beat(self):
        from podcast_v2 import synth_bed
        import numpy as np

        upbeat = synth_bed.light_synth_bed(6.0, style="upbeat")
        self.assertEqual(upbeat.shape, (6 * synth_bed.RATE, 2))
        self.assertAlmostEqual(float(np.max(np.abs(upbeat))), 0.5, places=3)
        self.assertLess(float(np.max(np.abs(upbeat[:50]))), 1e-3)
        self.assertFalse(np.allclose(upbeat, synth_bed.light_synth_bed(6.0)))
        # A kick on beats 1 and 3: low-frequency energy peaks every half bar (about 1.07 s at 112 BPM).
        low = np.abs(np.fft.irfft(np.fft.rfft(upbeat.mean(axis=1)) * (np.fft.rfftfreq(len(upbeat), 1 / 48000) < 120)))
        frames = low[: 5 * 48000].reshape(-1, 480).max(axis=1)
        period = 60 / synth_bed.UPBEAT_TEMPO * 2
        autocorr = np.correlate(frames - frames.mean(), frames - frames.mean(), "full")[len(frames) - 1:]
        lag = int(round(period * 100))
        self.assertGreater(autocorr[lag], autocorr[lag // 2])
        with self.assertRaisesRegex(ValueError, "Unknown synth style"):
            synth_bed.light_synth_bed(1.0, style="loud")

    def test_music_bed_source_picks_synth_or_eleven(self):
        with mock.patch("podcast_v2.synth_bed.compose", return_value=self.dir / "synth.wav") as synth, \
                mock.patch.object(intro_outro, "compose_music", return_value=self.dir / "eleven.mp3") as eleven:
            self.assertEqual(intro_outro.make_music_bed(self.legacy, {"seed": 3, "style": "upbeat"}, 9, self.dir),
                             self.dir / "synth.wav")
            synth.assert_called_once_with(9, self.dir / "music_bed.wav", seed=3, style="upbeat")
            intro_outro.make_music_bed(self.legacy, {"source": "eleven", "prompt": "p"}, 9, self.dir)
            eleven.assert_called_once()

    def test_shipped_config_names_new_files(self):
        config = intro_outro.load_config()
        self.assertEqual({name: (c["source"], c["file"], c["music_file"]) for name, c in config["clips"].items()},
                         {"intro": ("Intro_v4_original_music.mp3", "Intro_candidate.mp3", "Intro_candidate_music.mp3"),
                          "outro": ("Outro_v4_original_music.mp3", "Outro_candidate.mp3", "Outro_candidate_music.mp3")})
        # Both episode workflows use the approved clips, and record may never overwrite them.
        for path in (run_podcast.WORKFLOW_PATH, run_podcast.TOPIC_WORKFLOW_PATH):
            self.assertEqual(run_podcast.episode_clips(run_podcast.load_json(path)),
                             ("Intro_v4_original_music.mp3", "Outro_v4_original_music.mp3"))
        self.assertTrue(all(c["text"].strip() for c in config["clips"].values()))
        intro_outro.check_config(config)

    def test_silences_tell_speech_pauses_from_a_continuous_bed(self):
        from pydub import AudioSegment
        from pydub.generators import Sine

        tone = Sine(440, sample_rate=44100).to_audio_segment(duration=1000).apply_gain(-10)
        (tone + AudioSegment.silent(600, frame_rate=44100) + tone).export(self.dir / "speech.wav", format="wav")
        (tone + tone + tone).export(self.dir / "bed.wav", format="wav")
        self.assertEqual(len(intro_outro.silences(self.dir / "speech.wav")), 1)
        self.assertEqual(intro_outro.silences(self.dir / "bed.wav"), [])

    def test_background_level_tells_a_music_bed_from_silence(self):
        from pydub import AudioSegment
        from pydub.generators import Sine

        voice = Sine(300, sample_rate=44100).to_audio_segment(duration=1000).apply_gain(-12)
        gap = AudioSegment.silent(800, frame_rate=44100)
        (gap + voice + gap + voice + gap).export(self.dir / "dry.wav", format="wav")
        bed = Sine(150, sample_rate=44100).to_audio_segment(duration=4400).apply_gain(-30)
        bed.overlay(gap + voice + gap + voice + gap).export(self.dir / "bed.wav", format="wav")
        words = [{"type": "word", "text": "one", "start": 0.8, "end": 1.8},
                 {"type": "word", "text": "two", "start": 2.6, "end": 3.6}]
        dry = intro_outro.background_levels(self.dir / "dry.wav", words, 4.4)
        music = intro_outro.background_levels(self.dir / "bed.wav", words, 4.4)
        self.assertEqual(set(dry), {"before the first word", "after the last word", "pauses between words"})
        self.assertTrue(all(level < -80 for level in dry.values()))
        self.assertTrue(all(-40 < level < -25 for level in music.values()))

    def test_quiet_spans_and_flatness_tell_music_from_noise(self):
        import numpy as np
        from pydub.generators import Sine, WhiteNoise

        words = [{"type": "word", "start": 1.0, "end": 2.0}, {"type": "word", "start": 2.2, "end": 3.0},
                 {"type": "word", "start": 4.0, "end": 5.0}]
        self.assertEqual([(round(a, 2), round(b, 2)) for a, b in intro_outro.quiet_spans(words, 6.0)],
                         [(0.05, 0.95), (3.05, 3.95), (5.05, 5.95)])
        Sine(440, sample_rate=44100).to_audio_segment(duration=1000).apply_gain(-20).export(
            self.dir / "tone.wav", format="wav")
        WhiteNoise(sample_rate=44100).to_audio_segment(duration=1000).apply_gain(-20).export(
            self.dir / "noise.wav", format="wav")
        self.assertLess(intro_outro.spectral_flatness(self.dir / "tone.wav", 0, 1), 0.05)
        self.assertGreater(intro_outro.spectral_flatness(self.dir / "noise.wav", 0, 1), 0.4)
        self.assertIn("likely music", intro_outro.describe_background(self.dir / "tone.wav", [], 1.0))

    def test_episode_samples_spread_over_older_episodes(self):
        from datetime import datetime, timezone

        names = [f"podcasts/2026{m:02d}01_160000_Episode.mp3" for m in range(1, 11)] + ["podcasts/notes.txt"]
        self.legacy.list_files_in_gcs_folder = lambda prefix: names
        picked = intro_outro.episode_samples(self.legacy, datetime(2026, 4, 26, tzinfo=timezone.utc), count=3)
        self.assertEqual([Path(p).name[:8] for p in picked], ["20260101", "20260301", "20260401"])

    def test_bucket_listing_shows_only_top_level_files(self):
        from datetime import datetime, timezone

        bucket = mock.Mock()
        bucket.list_blobs.return_value = [
            SimpleNamespace(name="Intro.mp3", size=500000, updated=datetime(2025, 3, 1, tzinfo=timezone.utc)),
            SimpleNamespace(name="IntroMusic.wav", size=2000000, updated=datetime(2025, 2, 1, tzinfo=timezone.utc))]
        self.legacy.get_gcs_client = lambda: SimpleNamespace(bucket=lambda name: bucket)
        self.legacy.GCS_BUCKET_NAME = "jmio-podcast-storage"
        files = intro_outro.bucket_root_files(self.legacy)
        self.assertEqual([f[0] for f in files], ["Intro.mp3", "IntroMusic.wav"])
        bucket.list_blobs.assert_called_once_with(delimiter="/")

    def test_inspect_reports_transcript_events_and_history(self):
        self.legacy.requests.post.return_value = mock.Mock(json=lambda: {
            "text": "Welcome to AI Convo Cast.",
            "words": [{"text": "(music)", "type": "audio_event"}, {"text": "Welcome", "type": "word"}]})
        self.legacy.requests.get.return_value = mock.Mock(json=lambda: {"history": [{
            "history_item_id": "h1", "voice_name": "Narrator", "voice_id": "v1", "model_id": "eleven_multilingual_v2",
            "date_unix": 1735689600, "settings": {"stability": 0.4}, "text": "Welcome to AI Convo Cast."}]})
        config = {"clips": {"intro": self.config["clips"]["intro"]}}
        lines = "\n".join(intro_outro.inspect(self.legacy, config))
        self.assertIn("> Welcome to AI Convo Cast.", lines)
        self.assertIn("Audio events: (music).", lines)
        self.assertIn("2025-01-01: voice Narrator (v1), model eleven_multilingual_v2", lines)
        params = self.legacy.requests.get.call_args.kwargs["params"]
        self.assertEqual((params["search"], params["source"]), ("Welcome to AI Convo Cast", "TTS"))
        self.assertEqual(self.legacy.requests.post.call_args.kwargs["data"]["model_id"], "scribe_v2")

    def test_mix_over_music_adds_lead_in_and_tail(self):
        music = self.fake_music(self.legacy, self.config["music"], 8, self.dir)
        mixed = intro_outro.mix_over_music(self.dir / "quiet.wav", music, self.dir / "mix.wav", self.config["music"])
        self.assertAlmostEqual(intro_outro.duration_seconds(mixed), 1.0 + 2.0 + 1.5, delta=0.05)
        self.assertEqual(intro_outro.probe(mixed), (48000, 2))
        # A track that runs out plays once and fades; the clip ends half a second after the voice.
        short = self.fake_music(self.legacy, self.config["music"], 2.5, self.dir)
        mixed = intro_outro.mix_over_music(self.dir / "quiet.wav", short, self.dir / "mix2.wav", self.config["music"])
        self.assertAlmostEqual(intro_outro.duration_seconds(mixed), 1.0 + 2.0 + 0.5, delta=0.05)
        self.assertLess(intro_outro.segment_level(mixed, 3.05, 3.5), -70)
        with self.assertRaisesRegex(RuntimeError, "only 1.5 seconds left after 6.5 s"):
            intro_outro.mix_over_music(self.dir / "quiet.wav", music, self.dir / "mix3.wav",
                                       dict(self.config["music"], start_seconds=6.5))

    def test_mix_can_start_partway_into_a_long_track(self):
        music = self.fake_music(self.legacy, self.config["music"], 10, self.dir)
        settings = dict(self.config["music"], start_seconds=3)
        mixed = intro_outro.mix_over_music(self.dir / "quiet.wav", music, self.dir / "mix.wav", settings)
        self.assertAlmostEqual(intro_outro.duration_seconds(mixed), 4.5, delta=0.05)
        with self.assertRaisesRegex(RuntimeError, "seconds left after 9 s"):
            intro_outro.mix_over_music(self.dir / "quiet.wav", music, self.dir / "mix2.wav",
                                       dict(settings, start_seconds=9))

    def test_fetch_music_from_a_link_or_a_song_page(self):
        audio = SimpleNamespace(headers={"Content-Type": "audio/mpeg"}, content=b"ID3 song", text="",
                                raise_for_status=lambda: None)
        page = SimpleNamespace(headers={"Content-Type": "text/html"}, content=b"<html>",
                               raise_for_status=lambda: None,
                               text='<meta property="og:audio" content="https://cdn1.suno.ai/abc.mp3?x=1&amp;y=2">')
        self.legacy.requests.get = mock.Mock(side_effect=[page, audio])
        path = intro_outro.fetch_music(self.legacy, "https://suno.com/song/abc", self.dir)
        self.assertEqual(path.read_bytes(), b"ID3 song")
        self.assertEqual(self.legacy.requests.get.call_args_list[1].args[0], "https://cdn1.suno.ai/abc.mp3?x=1&y=2")
        self.legacy.requests.get = mock.Mock(return_value=SimpleNamespace(
            headers={"Content-Type": "text/html"}, text="<html>no audio</html>", content=b"x",
            raise_for_status=lambda: None))
        with self.assertRaisesRegex(RuntimeError, "does not name an audio file"):
            intro_outro.fetch_music(self.legacy, "https://example.com/page", self.dir)
        self.assertEqual(intro_outro.music_description({"source": "url"}), "the show's own music track")

    def test_google_drive_links_download_directly(self):
        direct = "https://drive.usercontent.google.com/download?id=1AbCdEfGhIjKlMnOp&export=download&confirm=t"
        for link in ("https://drive.google.com/file/d/1AbCdEfGhIjKlMnOp/view?usp=sharing",
                     "https://drive.google.com/open?id=1AbCdEfGhIjKlMnOp",
                     "https://drive.google.com/uc?export=download&id=1AbCdEfGhIjKlMnOp"):
            self.assertEqual(intro_outro.direct_link(link), direct)
        self.assertEqual(intro_outro.direct_link("https://example.com/a.mp3"), "https://example.com/a.mp3")
        wav = SimpleNamespace(headers={"Content-Type": "application/octet-stream",
                                       "Content-Disposition": 'attachment; filename="Music Bed.wav"'},
                              content=b"RIFF....WAVE", text="", raise_for_status=lambda: None)
        self.legacy.requests.get = mock.Mock(return_value=wav)
        path = intro_outro.fetch_music(self.legacy, "https://drive.google.com/file/d/1AbCdEfGhIjKlMnOp/view",
                                       self.dir)
        self.assertEqual((path.name, path.read_bytes()), ("music_source.wav", b"RIFF....WAVE"))
        self.assertEqual(self.legacy.requests.get.call_args.args[0], direct)
        signin = SimpleNamespace(headers={"Content-Type": "text/html; charset=utf-8"}, content=b"<html>",
                                 text="<html>Sign in</html>", raise_for_status=lambda: None)
        self.legacy.requests.get = mock.Mock(return_value=signin)
        with self.assertRaisesRegex(RuntimeError, "Anyone with the link"):
            intro_outro.fetch_music(self.legacy, "https://drive.google.com/file/d/1AbCdEfGhIjKlMnOp/view", self.dir)

    def stereo_wav(self, path, left, right, rate=16000):
        import wave
        import numpy as np

        frames = (np.clip(np.stack([left, right], axis=1), -1, 1) * 32767).astype("<i2")
        with wave.open(str(path), "wb") as out:
            out.setnchannels(2)
            out.setsampwidth(2)
            out.setframerate(rate)
            out.writeframes(frames.tobytes())
        return Path(path)

    def old_clip(self, rate=16000):
        """A 30 s stereo "track", and a clip with a centred voice over the track from 7.5 s, 30 dB
        down, where the music stops after 6 s."""
        import numpy as np

        noise = np.random.default_rng(1).normal(0, 0.1, (2, 30 * rate))
        track = self.stereo_wav(self.dir / "track.wav", noise[0], noise[1])
        music = noise[:, int(7.5 * rate):int(7.5 * rate) + 9 * rate] * 10 ** (-30 / 20)
        music[:, 6 * rate:] = 0
        voice = 0.25 * np.sin(2 * np.pi * 300 * np.arange(9 * rate) / rate)
        return track, self.stereo_wav(self.dir / "clip.wav", voice + music[0], voice + music[1])

    def test_line_up_finds_where_the_clip_music_starts_and_its_level(self):
        track, clip = self.old_clip()
        found = intro_outro.line_up(track, clip)
        self.assertAlmostEqual(found["offset"], 7.5, delta=0.001)
        self.assertGreater(found["match"], 0.7)
        self.assertLess(found["next"], 0.2)
        self.assertTrue(all(abs(gain + 30) < 1 for gain in found["gains"][:6]))
        self.assertTrue(all(gain < -45 for gain in found["gains"][6:]))
        # Voice power 0.25²/2 against the music's 0.001 × 0.1²/2 in the mid channel is about 38 dB; the
        # 8 kHz analysis keeps half of the white-noise "music", so 41 dB.
        self.assertAlmostEqual(found["under_voice"], 41.0, delta=1.5)

    def test_inspect_describes_the_own_track_and_where_the_old_clips_sit_in_it(self):
        track, clip = self.old_clip()
        shutil.copyfile(track, self.dir / "Own.wav")
        self.stored |= {"Own.wav", "clip.wav"}
        config = {"music": {"source": "url", "file": "Own.wav", "name": "Music Bed.wav"},
                  "clips": {"intro": {"source": "clip.wav"}}}
        lines = "\n".join(intro_outro.describe_track(self.legacy, config, self.dir / "music"))
        self.assertIn("### Music track: Music Bed.wav", lines)
        self.assertIn("0:30.0 long (the copy saved as Own.wav), 16000 Hz, 2 channel(s)", lines)
        self.assertEqual(len(re.search(r"Level every 1 s \(dBFS\): (.*)", lines).group(1).split(", ")), 30)
        self.assertIn("- clip.wav: best match with the track from 0:07.5 (match 0.8", lines)
        self.assertRegex(lines, r"the music sat about 4[0-2] dB under the voice")
        self.legacy.requests.get.assert_not_called()

    def test_record_takes_the_own_track_from_the_link_then_reuses_the_saved_copy(self):
        import numpy as np

        noise = np.random.default_rng(2).normal(0, 0.1, (2, 12 * 16000))
        song = self.stereo_wav(self.dir / "song.wav", noise[0], noise[1]).read_bytes()
        self.legacy.requests.get = mock.Mock(return_value=SimpleNamespace(
            headers={"Content-Type": "audio/wav", "Content-Disposition": 'attachment; filename="Music Bed.wav"'},
            content=song, text="", raise_for_status=lambda: None))
        config = copy.deepcopy(self.config)
        config["music"].update(source="url", name="Music Bed.wav", file="Own.mp3")
        config["clips"]["outro"]["music"] = {"start_seconds": 4}
        link = "https://drive.google.com/file/d/1AbCdEfGhIjKlMnOp/view?usp=sharing"
        with mock.patch.object(run_podcast, "narrate", side_effect=self.fake_narrate):
            lines = "\n".join(intro_outro.record(self.legacy, config, self.workflow, self.dir / "out", link=link))
        self.assertEqual(self.uploads, ["Own.mp3", "Intro_v4.mp3", "Intro_v4_music.mp3",
                                        "Outro_v4.mp3", "Outro_v4_music.mp3"])
        self.assertIn("Music: downloaded the show's own music track (Music Bed.wav), 0:12.0 long, "
                      "and saved it as Own.mp3.", lines)
        self.assertIn("- Intro over music from 0:00.0: Intro_v4_music.mp3", lines)
        self.assertIn("- Outro over music from 0:04.0: Outro_v4_music.mp3", lines)
        self.assertIn("New intro over Music Bed.wav (Intro_v4_music.mp3)", lines)
        self.assertNotIn("1AbCdEfGhIjKlMnOp", lines)
        # Later runs reuse the saved copy without the link.
        self.legacy.requests.get.reset_mock()
        self.uploads.clear()
        with mock.patch.object(run_podcast, "narrate", side_effect=self.fake_narrate):
            lines = "\n".join(intro_outro.record(self.legacy, config, self.workflow, self.dir / "again"))
        self.legacy.requests.get.assert_not_called()
        self.assertIn("Music: reusing Own.mp3 from Cloud Storage (the show's own music track (Music Bed.wav)", lines)
        self.assertNotIn("Own.mp3", self.uploads)
        # With no saved copy and no link, the voice-only candidates still come out.
        config["music"]["file"] = "Missing.mp3"
        with mock.patch.object(run_podcast, "narrate", side_effect=self.fake_narrate):
            lines = "\n".join(intro_outro.record(self.legacy, config, self.workflow, self.dir / "third"))
        self.assertIn("Missing.mp3 is not in Cloud Storage yet; run the action with music_link set", lines)

    def test_bucket_copy_lifts_only_a_quiet_track(self):
        import numpy as np

        noise = np.random.default_rng(4).normal(0, 1, (2, 5 * 16000))
        quiet = self.stereo_wav(self.dir / "quiet_song.wav", 0.001 * noise[0], 0.001 * noise[1])
        loud = self.stereo_wav(self.dir / "loud_song.wav", 0.2 * noise[0], 0.2 * noise[1])
        for path, raised in ((quiet, True), (loud, False)):
            before = float(intro_outro.measure_loudness(path)["input_i"])
            saved = intro_outro.bucket_copy(path, path.with_suffix(".mp3"), "192k")
            after = float(intro_outro.measure_loudness(saved)["input_i"])
            self.assertAlmostEqual(after, -20.0 if raised else before, delta=1.0)

    def test_music_link_errors_never_show_the_link(self):
        import requests

        link = "https://drive.google.com/file/d/1SecretFileId1234567/view"

        def forbidden():
            raise requests.HTTPError("403 Client Error: Forbidden for url: https://drive.usercontent.google.com/"
                                     "download?id=1SecretFileId1234567", response=SimpleNamespace(status_code=403))

        self.legacy.requests.get = mock.Mock(return_value=SimpleNamespace(headers={}, raise_for_status=forbidden))
        with self.assertRaises(RuntimeError) as caught:
            intro_outro.fetch_music(self.legacy, link, self.dir)
        self.assertEqual(str(caught.exception), "downloading the music failed (HTTP 403)")
        self.assertIsNone(caught.exception.__cause__)
        self.legacy.requests.get = mock.Mock(side_effect=requests.ConnectionError(f"Max retries with url: {link}"))
        with self.assertRaises(RuntimeError) as caught:
            intro_outro.fetch_music(self.legacy, link, self.dir)
        self.assertEqual(str(caught.exception), "downloading the music failed (ConnectionError)")

    def test_check_joins_each_workflows_intro_narration_and_outro(self):
        for name in ("Intro", "Outro"):
            shutil.copyfile(self.dir / f"{name}.mp3", self.dir / f"{name}_v4_original_music.mp3")
            self.stored.add(f"{name}_v4_original_music.mp3")
        self.legacy.download_latest_mp3_from_gcs = lambda folder: self.dir / "quiet.wav"
        lines, problems = intro_outro.check_episode(self.legacy, self.dir / "check")
        text = "\n".join(lines)
        self.assertEqual(problems, [])
        self.assertIn("### workflow.json: gcs_file:Intro_v4_original_music.mp3 + gcs_latest_mp3:eleven-labs/ + "
                      "gcs_file:Outro_v4_original_music.mp3", text)
        self.assertIn("### topic_workflow.json:", text)
        self.assertRegex(text, r"- Joined: 8\.\d s, .*; the parts add up to 8\.\d s\.")
        self.assertTrue(text.endswith("All checks passed."))
        self.assertEqual(sorted(p.name for p in (self.dir / "check").glob("*.mp3")),
                         ["topic_workflow_ending.mp3", "topic_workflow_opening.mp3",
                          "workflow_ending.mp3", "workflow_opening.mp3"])
        self.assertEqual(self.uploads, [])
        self.legacy.send_podcast_email.assert_not_called()
        self.stored.discard("Outro_v4_original_music.mp3")
        lines, problems = intro_outro.check_episode(self.legacy, self.dir / "check2")
        self.assertEqual(problems, ["workflow.json is missing gcs_file:Outro_v4_original_music.mp3",
                                    "topic_workflow.json is missing gcs_file:Outro_v4_original_music.mp3"])

    def test_record_saves_both_candidates_and_a_review_file(self):
        lines, compose = self.record(email=True)
        compose.assert_called_once()
        self.assertEqual(self.uploads, ["Bed.mp3", "Intro_v4.mp3", "Intro_v4_music.mp3",
                                        "Outro_v4.mp3", "Outro_v4_music.mp3"])
        reference = float(intro_outro.measure_loudness(self.dir / "Intro.mp3")["input_i"])
        for name in ("Intro_v4.mp3", "Intro_v4_music.mp3", "Outro_v4.mp3", "Outro_v4_music.mp3"):
            level = float(intro_outro.measure_loudness(self.dir / "out" / name)["input_i"])
            self.assertAlmostEqual(level, reference, delta=1.0)
        # Current intro, two candidates, current outro, two candidates, with 1.5 s gaps.
        review = self.dir / "out" / "Intro_Outro_review.mp3"
        self.assertGreater(intro_outro.duration_seconds(review), 3 + 2 + 4.5 + 3 + 2 + 4.5 + 5 * 1.5 - 0.5)
        text = "\n".join(lines)
        self.assertIn("0:00  Current intro (Intro.mp3)", text)
        self.assertIn("New outro over light synth music (Outro_v4_music.mp3)", text)
        audio, description = self.legacy.send_podcast_email.call_args.args
        self.assertEqual(Path(audio).name, "Intro_Outro_review.mp3")
        self.assertTrue(description.startswith("Title: New AI Convo Cast intro and outro samples to approve"))
        self.assertEqual(sorted(p.name for p in (self.dir / "out").glob("*.mp3")),
                         ["Intro_Outro_review.mp3", "Intro_v4.mp3", "Intro_v4_music.mp3",
                          "Outro_v4.mp3", "Outro_v4_music.mp3"])

    def test_record_without_music_still_reviews_the_voice_only_candidates(self):
        def refused(*args, **kwargs):
            raise RuntimeError("Eleven Music refused the request (HTTP 401): missing_permissions")

        with mock.patch.object(run_podcast, "narrate", side_effect=self.fake_narrate), \
                mock.patch.object(intro_outro, "make_music_bed", side_effect=refused):
            lines = intro_outro.record(self.legacy, self.config, self.workflow, self.dir / "out", email=True)
        self.assertEqual(self.uploads, ["Intro_v4.mp3", "Outro_v4.mp3"])
        self.assertIn("Music: unavailable, so only voice-only candidates were made", "\n".join(lines))
        description = self.legacy.send_podcast_email.call_args.args[1]
        self.assertIn("could not be made", description)
        self.assertNotIn("over light synth music (", description)
        self.assertEqual(sorted(p.name for p in (self.dir / "out").glob("*.mp3")),
                         ["Intro_Outro_review.mp3", "Intro_v4.mp3", "Outro_v4.mp3"])

    def test_record_reuses_a_saved_music_bed(self):
        shutil.copyfile(self.fake_music(self.legacy, self.config["music"], 10, self.dir), self.dir / "Bed.mp3")
        self.stored.add("Bed.mp3")
        lines, compose = self.record()
        compose.assert_not_called()
        self.assertNotIn("Bed.mp3", self.uploads)
        self.assertIn("Music: reusing Bed.mp3", "\n".join(lines))
        self.legacy.send_podcast_email.assert_not_called()

    def test_record_checks_text_and_names_before_any_request(self):
        def broken(**changes):
            config = copy.deepcopy(self.config)
            config["clips"]["outro"].update(changes)
            return config

        for config, message in ((broken(text=""), "no text for the outro"),
                                (broken(music_file="Outro.mp3"), "must not overwrite Outro.mp3"),
                                (broken(music_file="Outro_v4_original_music.mp3"),
                                 "must not overwrite Outro_v4_original_music.mp3, which episodes use"),
                                (broken(music_file="Intro_v4_music.mp3"), "its own file name")):
            with self.assertRaisesRegex(RuntimeError, message):
                intro_outro.record(self.legacy, config, self.workflow, self.dir / "out")
        self.assertEqual(self.uploads, [])


if __name__ == "__main__":
    unittest.main()
