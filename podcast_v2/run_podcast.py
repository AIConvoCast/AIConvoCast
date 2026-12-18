"""Run AI Podcast V2: the episode workflow from podcast_v2/, with no Google Sheet.

Prompts, models and steps live in this folder (workflow.json, prompts/,
models.json). Model calls, voice generation, GCS storage and email reuse the
existing pipeline's helpers, so audio and text handling match V1.
"""

import argparse
import html
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

V2_DIR = Path(__file__).resolve().parent
REPO_ROOT = V2_DIR.parent
WORKFLOW_PATH = V2_DIR / "workflow.json"
TOPIC_WORKFLOW_PATH = V2_DIR / "topic_workflow.json"
MODELS_PATH = V2_DIR / "models.json"
PROMPTS_DIR = V2_DIR / "prompts"
VOICE_SAMPLE_PATH = V2_DIR / "voice_sample.txt"

STEP_TYPES = {"recent_episodes", "model", "save_text", "voice", "merge_audio"}
PART_PATTERN = re.compile(r"^(prompt|step|text|gcs_file|gcs_latest_text|gcs_latest_mp3):(.+)$", re.DOTALL)
# Models that run through news_research (one web-search call, optional Astra edit).
RESEARCH_MODELS = ("gpt-6.3-astra", "gpt-6-astra", "gpt-6.1-sol", "gpt-6-sol", "gpt-5.6-sol")
# Generated episodes are published the next morning; one this old that the feed
# lacks means the feed copy is stale, so it still counts as prior coverage.
PUBLISH_GRACE = timedelta(hours=8)
GENERATED_LOOKBACK = timedelta(days=4)
GENERATED_NAME = re.compile(r"(\d{8}_\d{6})_")
OLDEST = datetime.min.replace(tzinfo=timezone.utc)
TITLE_LINE = re.compile(r"(?im)^#*\s*Title\s*:")
DESCRIPTION_LINE = re.compile(r"(?im)^#*\s*Description\s*:")


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_prompt(prompt_id, prompts_dir=PROMPTS_DIR):
    return (Path(prompts_dir) / f"P{prompt_id}.txt").read_text(encoding="utf-8").rstrip("\n")


def load_script_tuning(prompts_dir=PROMPTS_DIR):
    """Claude script requirements appended to the script and title steps."""
    return (Path(prompts_dir) / "script_tuning.txt").read_text(encoding="utf-8").strip()


def _day(value):
    return f"{value:%A, %B} {value.day}"


def episode_timing(prompts_dir=PROMPTS_DIR, now=None):
    """prompts/episode_timing.txt with the recording time and the listeners' days filled in.

    Episodes are posted the morning after they are made, so the script must call
    the recording day "yesterday". A run after midnight Eastern still belongs to
    that same morning's episode.
    """
    recorded = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York"))
    today = (recorded - timedelta(hours=6)).date() + timedelta(days=1)
    fields = {
        "recorded": f"on {_day(recorded)}, {recorded.year} at {recorded.hour % 12 or 12}:{recorded:%M %p}",
        "published": f"{_day(today)}, {today.year}",
        "today": _day(today),
        "yesterday": _day(today - timedelta(days=1)),
        "tomorrow": _day(today + timedelta(days=1)),
    }
    text = (Path(prompts_dir) / "episode_timing.txt").read_text(encoding="utf-8").strip()
    for name, value in fields.items():
        text = text.replace("{" + name + "}", value)
    return text


def validate_workflow(workflow, models, prompts_dir=PROMPTS_DIR):
    """Return a list of configuration problems; empty means the workflow can run."""
    problems = []
    known = {m["name"]: m for m in models.get("models", [])}
    seen = set()
    for index, step in enumerate(workflow.get("steps", []), start=1):
        step_id = step.get("id") or f"#{index}"
        kind = step.get("type")
        if kind not in STEP_TYPES:
            problems.append(f"Step {step_id}: unknown type {kind!r}.")
            continue
        refs = list(step.get("parts", []))
        if "source" in step:
            refs.append(step["source"])
        for ref in refs:
            if ref in ("script_tuning", "episode_timing"):
                if not (Path(prompts_dir) / f"{ref}.txt").is_file():
                    problems.append(f"Step {step_id}: prompts/{ref}.txt does not exist.")
                continue
            if ref == "topic":
                continue
            match = PART_PATTERN.match(ref)
            if not match:
                problems.append(f"Step {step_id}: cannot read part {ref!r}.")
            elif match.group(1) == "prompt" and not (Path(prompts_dir) / f"P{match.group(2)}.txt").is_file():
                problems.append(f"Step {step_id}: prompts/P{match.group(2)}.txt does not exist.")
            elif match.group(1) == "step" and match.group(2) not in seen:
                problems.append(f"Step {step_id}: refers to step {match.group(2)!r} before it has run.")
        title_from = step.get("title_from")
        if title_from and title_from not in seen:
            problems.append(f"Step {step_id}: title_from {title_from!r} has not run yet.")
        if kind == "model":
            model = known.get(step.get("model"))
            if model is None:
                problems.append(
                    f"Step {step_id}: model {step.get('model')!r} is not in models.json. "
                    "Run the Update Models V2 action or fix the name."
                )
            elif not model.get("available", True):
                problems.append(f"Step {step_id}: model {model['name']!r} is no longer offered by its provider.")
            elif step.get("web_search") and not model.get("web_search"):
                problems.append(f"Step {step_id}: model {model['name']!r} does not support web search.")
            for key in ("research_instructions", "editor_instructions"):
                if key in step and not (Path(prompts_dir) / step[key]).is_file():
                    problems.append(f"Step {step_id}: prompts/{step[key]} does not exist.")
            if "research_instructions" in step and not (
                    str(step.get("model")).startswith(RESEARCH_MODELS) and step.get("web_search")):
                problems.append(f"Step {step_id}: research_instructions need a web-search "
                                f"{' or '.join(RESEARCH_MODELS)} model.")
        seen.add(step.get("id"))
    return problems


def _published(item):
    try:
        published = parsedate_to_datetime(item.findtext("pubDate", default=""))
    except (TypeError, ValueError):
        return None
    return published if published.tzinfo else published.replace(tzinfo=timezone.utc)


def feed_episodes(rss_xml):
    """Feed items newest first by pubDate, whatever order the feed lists them in."""
    channel = ET.fromstring(rss_xml).find("channel")
    items = channel.findall("item") if channel is not None else []
    episodes = []
    for item in items:
        title = html.unescape(item.findtext("title", default=""))
        description = re.sub(r"<.*?>", "", html.unescape(item.findtext("description", default="")))
        episodes.append({"title": title, "short": description.split("Help support")[0].strip(),
                         "published": _published(item)})
    return sorted(episodes, key=lambda e: e["published"] or OLDEST, reverse=True)


def format_episodes(episodes):
    return "\n\n".join(f"Title: {e['title']}\nDescription Short: {e['short']}" for e in episodes)


def format_recent_episodes(rss_xml, count):
    """Match V1's PPU + PPL# output: newest first, title and short description."""
    return format_episodes(feed_episodes(rss_xml)[:count])


def same_title(a, b):
    def key(text):
        return re.sub(r"[^a-z0-9]", "", (text or "").lower())
    return key(a) == key(b)


def newest_published(episodes):
    return max((e["published"] for e in episodes if e["published"]), default=None)


def extract_title(text):
    match = re.search(r"#?\s*Title:\s*(.+?)(?=\s*#?\s*Description:|$)", text or "", re.DOTALL | re.IGNORECASE)
    return re.sub(r"^#+\s*", "", match.group(1)).strip() if match else None


def clean_filename(title):
    if not title:
        return None
    title = re.sub(r"(?i)\bpodcast\b[_\-:\s]*", "", str(title))
    cleaned = re.sub(r"\s+", " ", re.sub(r"[^\w\s\-]", "", title)).replace(" ", "_").strip("_")
    return cleaned[:100] or None


def is_quota_error(legacy, error):
    return legacy.is_elevenlabs_credit_quota_error(str(error), None) or "credit/quota" in str(error).lower()


def narrate(legacy, text, eleven, output, fallback=True):
    """ElevenLabs narration with the configured model; returns (path, model used).

    Eleven v4 and Eleven v4 Turbo run through podcast_v2/eleven_v4.py. If the model
    fails for any reason other than credits/quota, the same voice is retried on
    Eleven v4 (after Turbo), then on Eleven v3, so the episode still ships; quota
    errors propagate to the Google fallback.
    """
    from podcast_v2.eleven_v4 import MODELS, generate_voice_audio

    model = eleven.get("Model")
    if model not in MODELS:
        return legacy.generate_voice_audio(text, eleven["voice_id"], output, eleven), model
    failed = []
    for attempt in dict.fromkeys([model, "eleven_v4"]):
        try:
            path = generate_voice_audio(text, eleven["voice_id"], output, dict(eleven, Model=attempt), legacy)
            return path, attempt + (f" (fallback after {failed[0]})" if failed else "")
        except Exception as error:
            if not fallback or is_quota_error(legacy, error):
                raise
            failed.append(f"{MODELS[attempt]} failed: {type(error).__name__}")
            print(f"  ⚠️ {MODELS[attempt]} narration failed ({type(error).__name__}: {error}); retrying with "
                  f"{'Eleven v4' if attempt != 'eleven_v4' else 'Eleven v3'} and the same voice.")
    return (legacy.generate_voice_audio(text, eleven["voice_id"], output, dict(eleven, Model="eleven_v3")),
            f"eleven_v3 (fallback after {'; '.join(failed)})")


def episode_clips(workflow):
    """The Cloud Storage files (intro, outro) the workflow's merge step puts around the narration."""
    step = next(step for step in workflow["steps"] if step["type"] == "merge_audio")
    files = [part.split(":", 1)[1] for part in step["parts"] if part.startswith("gcs_file:")]
    return files[0], files[-1]


def voice_sample(workflow, legacy, text_path=VOICE_SAMPLE_PATH, limit=None):
    """Narrate the sample text (or its opening, up to `limit` characters at a sentence
    end) with the workflow's ElevenLabs settings, with no fallback, upload or email,
    normalize it as an episode would, and report its pace and loudness next to the
    intro, outro and latest saved audio."""
    text = Path(text_path).read_text(encoding="utf-8").strip()
    if limit:
        from podcast_v2.voice_compare import passage

        text = passage(text, limit)
    eleven = next(step["elevenlabs"] for step in workflow["steps"] if step["type"] == "voice")
    output = Path(legacy.MP3_OUTPUT_DIR) / f"voice_sample_{eleven.get('Model', 'elevenlabs')}.mp3"
    path, model = narrate(legacy, text, eleven, output, fallback=False)
    if not path or not Path(path).is_file():
        raise RuntimeError("The voice sample produced no audio.")
    from podcast_v2.audio_polish import measure_loudness, normalize_loudness

    loudness = []

    def level(name, fetch):
        try:
            clip = fetch()
            if clip:
                stats = measure_loudness(clip)
                loudness.append(f"{name}: {float(stats['input_i']):.1f} LUFS, true peak "
                                f"{float(stats['input_tp']):.1f} dBTP.")
        except Exception as error:  # reference levels are informational
            loudness.append(f"{name}: unavailable ({error}).")

    intro = {}
    intro_file, outro_file = episode_clips(workflow)

    def fetch_intro():
        intro["path"] = legacy.download_mp3_file_from_gcs(intro_file)
        return intro["path"]

    def leveled():
        # Mirror the episode merge: the narration is leveled to the intro's loudness.
        from pydub import AudioSegment

        target = float(measure_loudness(intro["path"])["input_i"])
        wav = normalize_loudness(path, Path(path).with_suffix(".leveled.wav"), target)
        legacy.export_audio(AudioSegment.from_wav(wav), path, bitrate=legacy.DEFAULT_MP3_EXPORT_BITRATE)
        return path

    level("Sample as generated", lambda: path)
    level(f"Intro ({intro_file})", fetch_intro)
    level("Sample leveled to the intro (as in an episode)", leveled)
    level(f"Outro ({outro_file})", lambda: legacy.download_mp3_file_from_gcs(outro_file))
    level("Latest saved narration", lambda: legacy.download_latest_mp3_from_gcs("eleven-labs/"))
    level("Latest saved episode", lambda: legacy.download_latest_mp3_from_gcs("podcasts/"))
    lines = ["## Voice sample", "",
             f"{model}, voice {eleven['voice_id']}: {len(text):,} characters. "
             "Download the voice-sample artifact below to listen."]
    try:
        from pydub import AudioSegment

        seconds = AudioSegment.from_file(path).duration_seconds
        pace = len(text) / seconds
        lines.append(f"Length {seconds:.0f} seconds, {pace:.1f} characters per second; at this pace a "
                     f"6,300-character script runs about {6300 / pace / 60:.1f} minutes.")
    except Exception as error:  # the sample itself is what matters
        lines.append(f"Length unavailable ({error}).")
    lines += ["", "Loudness:", *[f"- {line}" for line in loudness]]
    print("\n".join(lines))
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    return path


# Gemini-TTS models to compare, newest first. The 3.8 models are read through Agent Platform,
# since Cloud Text-to-Speech does not offer them; a model the project cannot use is listed with
# Google's reason.
SAMPLE_MODELS = ("gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts", "gemini-3.1-flash-tts-preview",
                 "gemini-2.5-pro-tts", "gemini-2.5-flash-tts")


def brightness(path):
    """Loudness above 4 kHz relative to the whole clip, in dB: higher means brighter, more sibilant."""
    import json as _json
    import subprocess

    def measure(filters):
        err = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-i", str(path), "-af",
                              f"{filters}loudnorm=print_format=json", "-f", "null", "-"],
                             check=True, capture_output=True, text=True).stderr
        return float(_json.loads(re.findall(r"\{[^{}]*\}", err)[-1])["input_i"])

    return measure("highpass=f=4000,") - measure("")


def google_voice_sample(workflow, legacy, text_path=VOICE_SAMPLE_PATH, models=None, latest_script=False):
    """Read the same text with each Gemini-TTS model in the episode's Google voice, and with
    Chirp 3 HD. Each reading is leveled to the intro, as in an episode, and reported with its
    length, pace, the loudness of each part before leveling and its brightness. No upload or
    email. Returns how many of the models the workflow uses, plus Chirp 3 HD, failed."""
    from podcast_v2 import google_voice
    from podcast_v2.audio_polish import measure_loudness, normalize_loudness
    from pydub import AudioSegment

    if latest_script:
        text, source = (legacy.download_latest_text_file_from_gcs("scripts/") or ""), "the latest episode script"
    else:
        text, source = Path(text_path).read_text(encoding="utf-8"), Path(text_path).name
    text = text.strip()
    if not text:
        raise RuntimeError(f"No text to read from {source}.")
    step = next(step for step in workflow["steps"] if step["type"] == "voice")
    google = google_voice.settings(step)
    out = Path(legacy.MP3_OUTPUT_DIR)
    intro_file, _ = episode_clips(workflow)
    try:
        intro_lufs = float(measure_loudness(legacy.download_mp3_file_from_gcs(intro_file))["input_i"])
    except Exception as error:
        intro_lufs = None
        print(f"  Intro loudness unavailable ({error}); samples are not leveled.")
    lines = ["## Google voice samples", "",
             f"{len(text):,} characters of {source}, read in the {google['voice']} voice. Each sample is "
             + (f"leveled to the intro ({intro_lufs:.1f} LUFS), as in an episode. " if intro_lufs is not None else "")
             + "Download the voice-sample artifact below to listen.", ""]
    failures = 0
    used = set(google["models"])

    def finish(name, path, extra=""):
        audio_seconds = AudioSegment.from_file(path).duration_seconds
        if intro_lufs is not None:
            wav = normalize_loudness(path, Path(path).with_suffix(".leveled.wav"), intro_lufs)
            legacy.export_audio(AudioSegment.from_wav(wav), path, bitrate=legacy.DEFAULT_MP3_EXPORT_BITRATE)
        final = float(measure_loudness(path)["input_i"])
        lines.append(f"- {name}: {Path(path).name}, {audio_seconds:.0f} seconds ({len(text) / audio_seconds:.1f} "
                     f"characters per second){extra}, {final:.1f} LUFS after leveling, "
                     f"brightness {brightness(path):.1f} dB.")

    for model in list(dict.fromkeys(google["models"] + list(models or SAMPLE_MODELS))):
        report = {}
        tag = " (the episode setting)" if model in used else ""
        try:
            path, service = google_voice.read(legacy, text, google, out / f"voice_sample_google_{model}.mp3",
                                              model, report=report)
            parts = ", ".join(f"{value} LUFS" if value is not None else "?" for value in report.get("parts_lufs", []))
            via = " through Agent Platform" if service == "Agent Platform" else ""
            finish(f"{model}{tag}{via}", path, f"; {len(report.get('parts_lufs', []))} part(s) read at {parts} before leveling")
        except Exception as error:
            failures += model in used
            lines.append(f"- {model}{tag}: not used ({type(error).__name__}: {str(error)[:600]}).")
    chirp = legacy.get_google_chirp3_voice_name_by_id(step.get("google_fallback_voice_id", "1"))
    try:
        path = legacy.generate_google_voice_audio(text, chirp, out / f"voice_sample_google_chirp3_{chirp}.mp3")
        if not path or not Path(path).is_file():
            raise RuntimeError("no audio was produced")
        finish(f"Chirp 3 HD {chirp} (the backup, and the voice before Gemini)", path)
    except Exception as error:
        failures += 1
        lines.append(f"- Chirp 3 HD {chirp}: FAILED ({type(error).__name__}: {str(error)[:200]}).")
    lines += ["", f"Style prompt: {google['prompt']}"]
    print("\n".join(lines))
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    return failures


class Runner:
    def __init__(self, workflow, legacy, prompts_dir=PROMPTS_DIR, audio=None, topic=None, research=None):
        self.workflow = workflow
        self.legacy = legacy
        self.prompts_dir = prompts_dir
        self._audio = audio
        self.topic = (topic or "").strip()
        self._research = research
        self.outputs = {}
        self.records = []
        self.final_audio_path = None
        self.final_audio_filename = None
        self.final_description_text = None
        self.final_description_filename = None
        self.narration = None

    @property
    def research(self):
        if self._research is None:
            from news_research import research_news

            self._research = research_news
        return self._research

    @property
    def audio(self):
        if self._audio is None:
            from podcast_v2.audio_polish import AudioFinisher

            self._audio = AudioFinisher(self.legacy.export_audio, self.legacy.DEFAULT_MP3_EXPORT_BITRATE)
        return self._audio

    def filename(self, step, extension, fallback):
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        title = clean_filename(extract_title(self.outputs.get(step.get("title_from"), "")))
        return f"{timestamp}_{title or fallback}.{extension}"

    def resolve(self, ref):
        if ref == "script_tuning":
            return load_script_tuning(self.prompts_dir)
        if ref == "episode_timing":
            return episode_timing(self.prompts_dir)
        if ref == "topic":
            if not self.topic:
                raise RuntimeError("This workflow needs a custom topic.")
            return self.topic
        kind, value = PART_PATTERN.match(ref).groups()
        if kind == "text":
            return value
        if kind == "prompt":
            return load_prompt(value, self.prompts_dir)
        if kind == "step":
            return self.outputs.get(value) or ""
        if kind == "gcs_latest_text":
            return self.legacy.download_latest_text_file_from_gcs(value)
        if kind == "gcs_file":
            return self.legacy.download_mp3_file_from_gcs(value)
        return self.legacy.download_latest_mp3_from_gcs(value)

    def fetch_feed(self, feed_url, attempts=2):
        """Read the feed past any cache; keep the copy with the newest episode."""
        import requests

        best = None
        for attempt in range(attempts):
            separator = "&" if "?" in feed_url else "?"
            response = requests.get(f"{feed_url}{separator}nocache={int(time.time())}{attempt}",
                                    headers={"Cache-Control": "no-cache", "Pragma": "no-cache"},
                                    timeout=30)
            response.raise_for_status()
            episodes = feed_episodes(response.content)
            if best is None or (newest_published(episodes) or OLDEST) > (newest_published(best) or OLDEST):
                best = episodes
        return best

    def generated_missing_from_feed(self, episodes, folder="descriptions/", now=None):
        """Episodes this pipeline generated that should be published but the feed lacks."""
        list_files = getattr(self.legacy, "list_files_in_gcs_folder", None)
        if list_files is None:
            return []
        now = now or datetime.now(timezone.utc)
        missing = []
        try:
            for name in sorted(list_files(folder) or [], reverse=True):
                match = GENERATED_NAME.search(Path(name).name)
                if not match:
                    continue
                made = datetime.strptime(match.group(1), "%Y%m%d_%H%M%S").replace(tzinfo=timezone.utc)
                if not (now - GENERATED_LOOKBACK <= made <= now - PUBLISH_GRACE):
                    continue
                local = Path(self.legacy.MP3_OUTPUT_DIR) / f"prior_{Path(name).name}"
                if not self.legacy.download_file_from_gcs(name, local):
                    continue
                text = Path(local).read_text(encoding="utf-8", errors="replace")
                title = extract_title(text)
                if not title or any(same_title(title, e["title"]) for e in episodes + missing):
                    continue
                description = DESCRIPTION_LINE.split(text, maxsplit=1)[-1]
                short = description.split("Help support")[0].strip()
                print(f"  Feed lacks generated episode {title!r} ({made:%Y-%m-%d}); counting it as covered.")
                missing.append({"title": title, "short": short, "published": made})
        except Exception as error:  # GCS is a backstop; the feed alone still gates the run.
            print(f"  ⚠️ Could not check generated episodes in GCS: {error}")
        return missing

    def last_recorded(self, folder="descriptions/", now=None):
        """When the newest earlier episode was made, from its saved description's UTC timestamp.

        Episodes made within PUBLISH_GRACE (such as an earlier attempt today) do not count."""
        list_files = getattr(self.legacy, "list_files_in_gcs_folder", None)
        if list_files is None:
            return None
        now = now or datetime.now(timezone.utc)
        try:
            names = [Path(name).name for name in list_files(folder) or []]
        except Exception as error:  # informational; the run goes on without it
            print(f"  ⚠️ Could not read when the last episode was made: {error}")
            return None
        made = [datetime.strptime(match.group(1), "%Y%m%d_%H%M%S").replace(tzinfo=timezone.utc)
                for match in map(GENERATED_NAME.search, names) if match]
        return max((when for when in made if when <= now - PUBLISH_GRACE), default=None)

    def run_recent_episodes(self, step):
        episodes = self.fetch_feed(step["feed_url"])
        # Research must see prior coverage; never continue without it.
        if not episodes:
            raise RuntimeError(f"No episodes found in {step['feed_url']}; stopping before any paid calls.")
        newest = newest_published(episodes)
        print(f"  Feed: {len(episodes)} episodes, newest {episodes[0]['title']!r} "
              f"published {newest:%Y-%m-%d %H:%M UTC}" if newest else f"  Feed: {len(episodes)} episodes")
        missing = self.generated_missing_from_feed(episodes)
        combined = sorted(missing + episodes, key=lambda e: e["published"] or OLDEST, reverse=True)
        listed = format_episodes(combined[:int(step["count"]) + len(missing)])
        # Tells research where today's coverage window starts (Thursday's episode, on a Sunday).
        last = self.last_recorded()
        if not last:
            return listed
        eastern = last.astimezone(ZoneInfo("America/New_York"))
        print(f"  Most recent episode recorded {eastern:%Y-%m-%d %H:%M} ET.")
        return f"Most recent episode recorded: {eastern:%A, %B %d, %Y, %I:%M %p} ET\n\n{listed}"

    def run_model(self, step):
        texts = [self.resolve(part) for part in step["parts"]]
        if "script_tuning" in step["parts"]:
            # Skip the appendix when a prompt already carries it.
            tuning = self.resolve("script_tuning")
            if sum(tuning in text for text in texts) > 1:
                texts.pop(step["parts"].index("script_tuning"))
        prompt = "\n\n".join(texts)
        model, web_search = step["model"], bool(step.get("web_search"))
        print(f"  Model: {model}, Web Search: {web_search}")
        # Same sampling choice as V1; adaptive-thinking Claude models ignore it.
        temperature = 0.8 if web_search else 0.85
        if self.legacy.anthropic_model_uses_opus_adaptive_effort(model):
            temperature = 0.7
        if web_search and model.startswith(RESEARCH_MODELS):
            # The model searches itself (a Sol model or gpt-6.3-astra); gpt-6-astra instead
            # means "5.6 Sol search, then an Astra edit" (V1's setup).
            astra = model.startswith("gpt-6-astra")

            def text(key):
                return (Path(self.prompts_dir) / step[key]).read_text(encoding="utf-8") if step.get(key) else None

            response = self.research(
                self.legacy.client, prompt, use_astra=astra,
                output_directory=self.legacy.LOCAL_ARTIFACTS.directory / "research",
                instructions=text("research_instructions"),
                editor_instructions=text("editor_instructions"),
                search_model="gpt-5.6-sol" if astra else model)
        else:
            response = self.legacy.call_model(prompt, model, temperature=temperature, web_search=web_search)
        if isinstance(response, bytes):
            response = response.decode("utf-8")
        self.records.append({"step": step["id"], "model": model, "web_search": web_search,
                             "input": prompt, "output": str(response)})
        return str(response)

    def run_save_text(self, step):
        text = self.resolve(step["source"])
        text = self.legacy.force_clean_mojibake(self.legacy.fix_text_encoding(text))
        filename = self.filename(step, "txt", f"v2_{step['id']}")
        link = self.legacy.upload_text_to_gcs(text, f"{step['folder'].rstrip('/')}/{filename}")
        if not link:
            raise RuntimeError(f"Could not save {step['id']} to {step['folder']}.")
        print(f"  Saved: {link}")
        if TITLE_LINE.search(text) and DESCRIPTION_LINE.search(text):
            self.final_description_text = text
            self.final_description_filename = filename
        return text

    def run_voice(self, step):
        legacy = self.legacy
        text = self.resolve(step["source"])
        if not text:
            raise RuntimeError(f"No script text found for {step['id']}.")
        eleven = step["elevenlabs"]
        output = legacy.MP3_OUTPUT_DIR / f"v2_{step['id']}.mp3"
        voice_name = eleven.get("Voice", "ElevenLabs")
        try:
            audio_path, model = narrate(legacy, text, eleven, output)
            self.narration = f"ElevenLabs {model}, voice {eleven['voice_id']}"
        except Exception as error:
            if not is_quota_error(legacy, error):
                raise
            from podcast_v2 import google_voice

            voice_name = google_voice.settings(step)["voice"]
            print(f"  ElevenLabs credit/quota error; using the Google voice {voice_name}.")
            output = legacy.MP3_OUTPUT_DIR / f"v2_{step['id']}_google.mp3"
            audio_path, label = google_voice.narrate(legacy, text, step, output)
            self.narration = f"{label} (ElevenLabs credit/quota error)"
        if not audio_path:
            raise RuntimeError(f"Voice generation failed for {step['id']}.")
        # Loudness is matched to the intro when the episode is merged (audio_polish.join).
        filename = self.filename(step, "mp3", f"v2_{step['id']}_{voice_name}")
        link = legacy.upload_audio_to_gcs(audio_path, f"{step['folder'].rstrip('/')}/{filename}")
        print(f"  Audio saved: {link}")
        return str(audio_path)

    def run_merge_audio(self, step):
        paths = [self.resolve(part) for part in step["parts"]]
        if not all(paths):
            raise RuntimeError(f"Missing audio for {step['id']}: {paths}")
        output = self.legacy.MP3_OUTPUT_DIR / f"v2_{step['id']}.mp3"
        try:
            merged = self.audio.merge(paths, output)
        except Exception as error:
            print(f"  High-quality merge unavailable ({error}); using the standard merge.")
            merged = self.legacy.merge_multiple_audio_files(paths, output)
        if not merged:
            raise RuntimeError(f"Audio merge failed for {step['id']}.")
        filename = self.filename(step, "mp3", f"v2_{step['id']}")
        link = self.legacy.upload_audio_to_gcs(merged, f"{step['folder'].rstrip('/')}/{filename}")
        print(f"  Episode saved: {link}")
        self.final_audio_path = merged
        self.final_audio_filename = filename
        title_text = self.outputs.get(step.get("title_from"))
        if not self.final_description_text and title_text and TITLE_LINE.search(title_text):
            self.final_description_text = title_text
        return str(merged)

    def run(self, stop_after=None):
        """Run the steps in order; stop_after ends the run after that step id."""
        steps = self.workflow["steps"]
        for index, step in enumerate(steps, start=1):
            print(f"[V2] Step {index}/{len(steps)}: {step['id']} ({step['type']})")
            self.outputs[step["id"]] = getattr(self, f"run_{step['type']}")(step)
            preview = str(self.outputs[step["id"]])[:100]
            print(f"  Output (first 100): {preview}")
            if step["id"] == stop_after:
                break
        self.legacy.LOCAL_ARTIFACTS.write_json("v2_steps.json", self.records)
        self.write_summary()

    def write_summary(self, path=None):
        """Put the episode text on the GitHub run page so it can be reviewed there."""
        path = path or os.getenv("GITHUB_STEP_SUMMARY")
        if not path:
            return
        lines = self.summary_lines()
        with open(path, "a", encoding="utf-8") as summary:
            summary.write("\n".join(lines) + "\n")
        # Also in the job log (collapsed), which the Actions API can read.
        print("::group::Episode text")
        print("\n".join(lines))
        print("::endgroup::")

    def summary_lines(self):
        lines = ["## Episode", ""]
        if self.topic:
            lines += [f"**Custom topic:** {self.topic}", ""]
        if self.final_description_text:
            lines += ["```text", self.final_description_text.strip(), "```", ""]
        if self.narration:
            lines += [f"**Narration:** {self.narration}", ""]
        for step in self.workflow["steps"]:
            text = self.outputs.get(step["id"])
            if step["type"] != "model" or not text:
                continue
            lines += [f"<details><summary>{step['id']} ({step['model']}): {len(text):,} characters</summary>",
                      "", "```text", str(text).strip(), "```", "", "</details>", ""]
        return lines


def load_legacy():
    """Import the V1 module for its helpers; its Google Sheet code only runs as __main__."""
    sys.path.insert(0, str(REPO_ROOT))
    import ai_podcast_pipeline_for_cursor as legacy

    # V1 defines log_error inside its __main__ block; its API helpers call it.
    legacy.log_error = lambda message: print(f"[LOGGED ERROR] {message}")
    return legacy


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Validate the configuration and exit.")
    parser.add_argument("--no-email", action="store_true", help="Skip the final email.")
    parser.add_argument("--research-only", action="store_true",
                        help="Run only the prior-episode and research steps and show the brief "
                             "(no script, audio, uploads or email).")
    parser.add_argument("--voice-sample", action="store_true",
                        help="Narrate podcast_v2/voice_sample.txt (or its opening, up to $VOICE_SAMPLE_CHARS "
                             "characters) with the workflow's ElevenLabs settings (no fallback, upload or email).")
    parser.add_argument("--google-voice-sample", action="store_true",
                        help="Read podcast_v2/voice_sample.txt (or, with GOOGLE_VOICE_TEXT=latest_script, the "
                             "latest episode script) with each Gemini-TTS model and Chirp 3 HD to compare "
                             "them; GOOGLE_VOICE_MODELS lists the models (no upload or email).")
    parser.add_argument("--voice-comparison", action="store_true",
                        help="Read one passage with the episode's ElevenLabs voice (cut from the saved narration "
                             "in $VOICE_REFERENCE, plus the other V4 model if credits allow) and Google voice "
                             "options, report the ElevenLabs plan and credits, and email the MP3s "
                             "(no upload or episode).")
    parser.add_argument("--preview-script", action="store_true",
                        help="Run through the script and title/description and show them "
                             "(no audio, uploads or email).")
    parser.add_argument("--topic", default=os.getenv("CUSTOM_TOPIC", ""),
                        help="Make a single-topic episode instead of the daily news (default: $CUSTOM_TOPIC).")
    args = parser.parse_args(argv)
    topic = args.topic.strip()

    models = load_json(MODELS_PATH)
    # --check validates both workflows so a broken topic setup is caught before it is needed.
    selected = TOPIC_WORKFLOW_PATH if topic else WORKFLOW_PATH
    to_check = [WORKFLOW_PATH, TOPIC_WORKFLOW_PATH] if args.check else [selected]
    problems = []
    for path in to_check:
        workflow = load_json(path)
        found = validate_workflow(workflow, models)
        problems += [f"{path.name}: {problem}" for problem in found]
        if not found:
            print(f"✅ Workflow '{workflow['name']}' is valid ({len(workflow['steps'])} steps).")
            for step in workflow["steps"]:
                if step["type"] == "model":
                    print(f"   {step['id']}: {step['model']} (web search {'on' if step.get('web_search') else 'off'})")
    for problem in problems:
        print(f"❌ {problem}")
    if problems:
        return 1
    if args.check:
        return 0

    workflow = load_json(selected)
    if topic:
        print(f"🎯 Custom topic episode: {topic}")
    legacy = load_legacy()
    if args.voice_sample:
        limit = os.getenv("VOICE_SAMPLE_CHARS", "").strip()
        voice_sample(workflow, legacy, limit=int(limit) if limit else None)
        return 0
    if args.google_voice_sample:
        models = [m.strip() for m in os.getenv("GOOGLE_VOICE_MODELS", "").split(",") if m.strip()]
        latest = os.getenv("GOOGLE_VOICE_TEXT", "sample").strip() == "latest_script"
        return 1 if google_voice_sample(workflow, legacy, models=models or None, latest_script=latest) else 0
    if args.voice_comparison:
        from podcast_v2.voice_compare import compare

        reference = os.getenv("VOICE_REFERENCE", "").strip() or None
        email = os.getenv("EMAIL_SAMPLES", "true").strip().lower() != "false"
        return 0 if compare(workflow, legacy, reference=reference, email=email) else 1
    stop_after = "title" if args.preview_script else "research" if args.research_only else None
    # A preview must never reach the upload, audio or email steps.
    if stop_after and stop_after not in [step["id"] for step in workflow["steps"]]:
        raise RuntimeError(f"Workflow has no {stop_after!r} step to stop a preview after.")
    runner = Runner(workflow, legacy, topic=topic)
    runner.run(stop_after=stop_after)
    if args.preview_script:
        print("Script preview complete; no audio was made and nothing was uploaded or emailed.")
        return 0
    if args.research_only:
        print("Research preview complete; nothing was generated, uploaded or emailed.")
        return 0
    if not runner.final_audio_path:
        print("No final episode audio was produced; nothing to email.")
        return 0
    if not runner.final_description_text:
        raise RuntimeError("Episode audio was produced but no title/description text is available.")
    if args.no_email:
        print("Skipping email (--no-email).")
        return 0
    legacy.send_podcast_email(
        runner.final_audio_path,
        runner.final_description_text,
        workflow_id="V2 custom topic" if topic else "V2",
        audio_filename=runner.final_audio_filename,
        description_filename=runner.final_description_filename,
    )
    print("Final audio and description sent in one email.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
