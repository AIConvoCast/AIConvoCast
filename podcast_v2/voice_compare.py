"""Voice comparison: one passage read by the episode's ElevenLabs voice and by Google
voice options, leveled like an episode and emailed as MP3s with a short report.

The ElevenLabs reference is cut from a saved episode narration, so it needs no
credits, and the passage is the opening of that episode's script, so every sample
reads the same words. When the ElevenLabs account has credits to spare, the passage
is also read with the other V4 model (Eleven v4 Turbo when episodes use Eleven v4,
and the reverse). The Google samples are read exactly as an episode's Google voice
would be (see google_voice.py), plus Alnilam as episodes used it before December 18,
2026. The report lists the ElevenLabs plan, credits and the cost of each V4 model.
Nothing is uploaded and no episode is made.
"""

import math
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

ELEVEN_API = "https://api.elevenlabs.io/v1"
# About 75-90 seconds of speech: long enough to judge a voice, small enough to email.
PASSAGE_CHARS = 1300
GOOGLE_MODEL = "gemini-3.8-flash-tts"
# The style prompt Google episodes used until December 18, 2026, with the treble left as read.
NEWSREADER_PROMPT = (
    "Read this news script as a professional podcast newsreader: clear, natural and even, "
    "at a steady conversational pace, with the same tone and volume from start to finish. "
    "Say NVIDIA as en-VID-ee-uh, OpenAI as Open A I, and xAI as X A I."
)
# (file name, description, voice, settings over the episode's google_voice settings)
GOOGLE_OPTIONS = (
    ("3_Google_Alnilam_current", "Google Alnilam, as episodes use it now", "Alnilam", {}),
    ("4_Google_Alnilam_before_Dec_18",
     "Google Alnilam as episodes used it until December 18, 2026 (newsreader prompt, treble as read)",
     "Alnilam", {"prompt": NEWSREADER_PROMPT, "treble_cut_db": 0}),
    ("5_Google_Puck", "Google Puck (upbeat), with the episode's prompt and treble", "Puck", {}),
    ("6_Google_Charon", "Google Charon (informative), with the episode's prompt and treble", "Charon", {}),
    ("7_Google_Achird", "Google Achird (friendly), with the episode's prompt and treble", "Achird", {}),
)
# The second ElevenLabs sample: the V4 model episodes do not use.
OTHER_V4 = {"eleven_v4": "eleven_v4_turbo", "eleven_v4_turbo": "eleven_v4"}
# Gmail takes 25 MB per message, attachments included, and base64 adds a third.
MAX_ATTACHMENT_BYTES = 17_000_000
# Speech MP3s at this rate sound the same as at the episode's 192k and keep eight samples
# well inside one email.
SAMPLE_BITRATE = "160k"


def passage(script, limit=PASSAGE_CHARS):
    """The script's opening, ending at the last sentence end within `limit` characters."""
    text = script.strip()
    if len(text) <= limit:
        return text
    head = text[:limit]
    ends = [match.end() for match in re.finditer(r"[.!?][\"'\u201d\u2019)]*(?=\s)", head)]
    if ends and ends[-1] >= limit // 2:
        return head[:ends[-1]].strip()
    return head.rsplit(" ", 1)[0].strip()


def _stamp(name):
    match = re.match(r"(\d{8}_\d{6})_", Path(name).name)
    return match.group(1) if match else ""


def _title(name):
    return re.sub(r"^\d{8}_\d{6}_", "", Path(name).stem)


def episode_label(name):
    """'the December 14 episode "OpenAI Skydive Runs Your Mac"' for a saved file's name."""
    stamp, title = _stamp(name), _title(name).replace("_", " ")
    if not stamp:
        return f'the episode "{title}"'
    day = datetime.strptime(stamp, "%Y%m%d_%H%M%S")
    return f'the {day:%B} {day.day} episode "{title}"'


def matching_script(narration, scripts):
    """The newest script with the narration's title saved no later than the narration."""
    title, when = _title(narration), _stamp(narration)
    same = [name for name in scripts
            if name.endswith(".txt") and _title(name) == title and _stamp(name) and _stamp(name) <= when]
    return max(same, key=_stamp) if same else None


def silences(path, noise="-35dB", minimum=0.2):
    """(start, end) of each pause in an audio file, in seconds."""
    err = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-i", str(path), "-af",
                          f"silencedetect=noise={noise}:d={minimum}", "-f", "null", "-"],
                         check=True, capture_output=True, text=True).stderr
    starts = [float(value) for value in re.findall(r"silence_start: (-?[\d.]+)", err)]
    ends = [float(value) for value in re.findall(r"silence_end: ([\d.]+)", err)]
    return list(zip(starts, ends))


def cut_point(estimate, pauses, window=4.0):
    """The middle of the pause nearest `estimate` (within `window` seconds), else `estimate`."""
    middles = [(start + end) / 2 for start, end in pauses if abs((start + end) / 2 - estimate) <= window]
    return min(middles, key=lambda middle: abs(middle - estimate)) if middles else estimate


def duration(path):
    result = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
                            check=True, capture_output=True, text=True)
    return float(result.stdout.strip())


def _ffmpeg(*args):
    subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-y", *map(str, args)],
                   check=True, capture_output=True, text=True)


def reference_excerpt(narration, script, text, output):
    """The part of a saved narration that reads `text` (the script's opening), as a WAV.

    The end is estimated from the narration's overall pace and moved to the nearest pause."""
    end = cut_point(duration(narration) * len(text) / len(script), silences(narration))
    _ffmpeg("-i", narration, "-t", f"{end:.2f}", "-af", f"afade=t=out:st={max(0.0, end - 0.25):.2f}:d=0.25",
            "-c:a", "pcm_s16le", output)
    return Path(output)


def finish(legacy, source, output, intro_lufs):
    """`source` leveled to the intro, as an episode would be, as an MP3."""
    from podcast_v2.audio_polish import normalize_loudness
    from pydub import AudioSegment

    output = Path(output)
    if intro_lufs is not None:
        source = normalize_loudness(source, output.with_suffix(".leveled.wav"), intro_lufs)
    legacy.export_audio(AudioSegment.from_file(source), output, bitrate=SAMPLE_BITRATE)
    return output


def _get(legacy, path):
    response = legacy.requests.get(f"{ELEVEN_API}{path}", headers={"xi-api-key": legacy.ELEVENLABS_API_KEY},
                                   timeout=30)
    if response.status_code != 200:
        raise RuntimeError(f"{response.status_code}: {response.text[:200]}")
    return response.json()


def _cost(model):
    rates = model.get("model_rates") or {}
    value = rates.get("character_cost_multiplier", model.get("token_cost_factor"))
    return float(value) if isinstance(value, (int, float)) else None


def eleven_account(legacy, voice_id):
    """(report lines, credits left or None, {V4 model id: credits per character or None}, voice name)."""
    lines, left, costs, name = [], None, {}, None
    try:
        plan = _get(legacy, "/user/subscription")
        used, limit = plan.get("character_count"), plan.get("character_limit")
        if isinstance(used, int) and isinstance(limit, int):
            left = max(0, limit - used)
        reset = plan.get("next_character_count_reset_unix")
        if isinstance(reset, (int, float)):
            day = datetime.fromtimestamp(reset, timezone.utc)
            reset = f"{day:%B} {day.day}, {day.year}"
        else:
            reset = "unknown"
        extend = plan.get("can_extend_character_limit")
        lines.append(f"Plan: {plan.get('tier', 'unknown')}; {used:,} of {limit:,} credits used this period, "
                     f"{left:,} left; credits reset {reset}." if left is not None else
                     f"Plan: {plan.get('tier', 'unknown')}; credit counts unavailable; reset {reset}.")
        if extend is not None:
            lines.append("Usage-based billing past the monthly credits: "
                         + ("available on this plan." if extend else "not available on this plan."))
    except Exception as error:  # the account report is informational
        lines.append(f"Plan and credits unavailable ({error}).")
    try:
        models = [model for model in _get(legacy, "/models") if "v4" in str(model.get("model_id", ""))]
        described = []
        for model in models:
            cost = _cost(model)
            described.append(f"{model['model_id']}" + (f" ({cost:g} credit per character)" if cost is not None else ""))
            if model.get("can_do_text_to_speech", True):
                costs[model["model_id"]] = cost
        lines.append("V4 models: " + (", ".join(described) if described else "none listed") + ".")
    except Exception as error:
        lines.append(f"Model list unavailable ({error}).")
    try:
        name = _get(legacy, f"/voices/{voice_id}").get("name")
    except Exception:
        pass
    return lines, left, costs, name


def eleven_read(legacy, text, eleven, model, output):
    """Read `text` with an ElevenLabs model and the episode voice: Text to Speech, else Text to Dialogue."""
    headers = {"xi-api-key": legacy.ELEVENLABS_API_KEY, "Content-Type": "application/json",
               "Accept": "audio/mpeg"}
    stability, similarity = float(eleven.get("Stability", 0.5)), float(eleven.get("Similarity Boost", 0.7))
    attempts = (
        ("Text to Speech", f"{ELEVEN_API}/text-to-speech/{eleven['voice_id']}",
         {"text": text, "model_id": model,
          "voice_settings": {"stability": stability, "similarity_boost": similarity}}),
        ("Text to Dialogue", f"{ELEVEN_API}/text-to-dialogue",
         {"model_id": model, "inputs": [{"text": text, "voice_id": eleven["voice_id"]}],
          "settings": {"stability": stability, "similarity": similarity}}),
    )
    errors = []
    for name, url, body in attempts:
        response = legacy.requests.post(url, json=body, headers=headers, params={"output_format": "mp3_44100_128"},
                                        timeout=(10, 180))
        if response.status_code == 200 and response.content:
            Path(output).write_bytes(response.content)
            return Path(output)
        errors.append(f"{name}: {response.status_code} {response.text[:200]}")
        if response.status_code not in (400, 404, 422):  # only a request the endpoint rejects tries the other
            break
    raise RuntimeError(" | ".join(errors))


def describe(path, text, label):
    """One report line: length, pace, pauses and brightness."""
    from podcast_v2.run_podcast import brightness

    seconds = duration(path)
    pauses = [end - start for start, end in silences(path, noise="-40dB", minimum=0.35)]
    gaps = (f"{len(pauses)} pause{'' if len(pauses) == 1 else 's'} over 0.35 seconds"
            + (f" (longest {max(pauses):.1f}, {sum(pauses):.0f} seconds in all)" if pauses else ""))
    return (f"{Path(path).name}: {label}. {seconds:.0f} seconds, {len(text) / seconds:.1f} characters a second, "
            f"{gaps}, brightness {brightness(path):.1f} dB.")


def compare(workflow, legacy, reference=None, email=True):
    """Make, report and (by default) email the samples. Returns the sample paths."""
    from podcast_v2 import google_voice
    from podcast_v2.audio_polish import measure_loudness
    from podcast_v2.run_podcast import episode_clips

    out = Path(legacy.MP3_OUTPUT_DIR) / "voice_comparison"
    out.mkdir(parents=True, exist_ok=True)
    step = next(step for step in workflow["steps"] if step["type"] == "voice")
    eleven = step["elevenlabs"]
    notes, samples = [], []

    script = narration = None
    if reference:
        narration = legacy.download_mp3_file_from_gcs(reference)
        script_name = matching_script(reference, legacy.list_files_in_gcs_folder("scripts/"))
        if narration and script_name:
            local = out / Path(script_name).name
            if legacy.download_file_from_gcs(script_name, local):
                script = Path(local).read_text(encoding="utf-8")
        if not (narration and script):
            notes.append(f"The reference narration {reference} or its script could not be fetched; "
                         "using the latest script with no ElevenLabs reference.")
            narration = None
    if not script:
        script = legacy.download_latest_text_file_from_gcs("scripts/") or ""
    text = passage(script)
    if not text:
        raise RuntimeError("No script text to read.")

    intro_file, _ = episode_clips(workflow)
    try:
        intro_lufs = float(measure_loudness(legacy.download_mp3_file_from_gcs(intro_file))["input_i"])
    except Exception as error:
        intro_lufs = None
        notes.append(f"Intro loudness unavailable ({error}); samples are not leveled.")

    from podcast_v2.eleven_v4 import MODELS

    account, left, costs, voice_name = eleven_account(legacy, eleven["voice_id"])
    voice_name = (voice_name or "episode voice").split(" - ")[0]
    safe = re.sub(r"\W+", "_", voice_name).strip("_")
    if narration:
        try:
            clip = reference_excerpt(narration, script, text, out / "reference.wav")
            path = finish(legacy, clip, out / f"1_ElevenLabs_{safe}_from_{Path(reference).stem[:8]}_episode.mp3",
                          intro_lufs)
            samples.append(describe(path, text, f"ElevenLabs, {voice_name}: the episode's own narration"))
        except Exception as error:
            notes.append(f"ElevenLabs reference failed ({type(error).__name__}: {str(error)[:200]}).")
    other = OTHER_V4.get(eleven.get("Model"))
    name = MODELS.get(other, other)
    needed = math.ceil(len(text) * (costs.get(other) if costs.get(other) is not None else 1.0))
    if not other:
        notes.append("Episodes do not use a V4 model, so there is no second ElevenLabs sample.")
    elif other not in costs:
        notes.append(f"{name} is not listed for this account, so there is no {name} sample.")
    elif left is not None and left >= needed:
        try:
            raw = eleven_read(legacy, text, eleven, other, out / "raw_eleven.mp3")
            path = finish(legacy, raw, out / f"2_ElevenLabs_{name.replace(' ', '_')}_{safe}.mp3", intro_lufs)
            samples.append(describe(path, text, f"ElevenLabs {other}, {voice_name}, the episode's voice settings"))
        except Exception as error:
            notes.append(f"{name} sample failed ({type(error).__name__}: {str(error)[:300]}).")
    else:
        notes.append(f"No {name} sample: the account has "
                     f"{f'{left:,}' if left is not None else 'an unknown number of'} credits left "
                     f"and the passage needs {needed:,}.")

    base = google_voice.settings(step)
    for stem, label, voice, changes in GOOGLE_OPTIONS:
        google = dict(base, voice=voice, **changes)
        try:
            raw, _ = google_voice.read(legacy, text, google, out / f"raw_{stem}.mp3", GOOGLE_MODEL)
            path = finish(legacy, raw, out / f"{stem}.mp3", intro_lufs)
            samples.append(describe(path, text, f"{label} ({GOOGLE_MODEL})"))
        except Exception as error:
            notes.append(f"{label} failed ({type(error).__name__}: {str(error)[:400]}).")

    files = sorted(out.glob("[0-9]_*.mp3"))
    lines = ["## Voice comparison", "",
             f"Every sample reads the same {len(text):,} characters: the opening of "
             + (f"{episode_label(reference)} (the ElevenLabs reference is that episode's own narration)."
                if narration else "the latest episode script.")
             + (f" Each is leveled to the intro ({intro_lufs:.1f} LUFS), as in an episode."
                if intro_lufs is not None else ""),
             "Brightness is the loudness above 4 kHz relative to the whole; higher sounds brighter or harsher.",
             "", *[f"- {sample}" for sample in samples], "",
             "ElevenLabs account:", *[f"- {line}" for line in account]]
    if notes:
        lines += ["", "Notes:", *[f"- {note}" for note in notes]]
    lines += ["", f"The episode's Google style prompt: {base['prompt']}",
              f"Treble turned down {float(base.get('treble_cut_db') or 0):g} dB above 4.5 kHz, as in episodes; "
              f"a reading off the show's pace is read once more, as in episodes.", "", "Passage:", "", text]
    report = "\n".join(lines)
    print(report)
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(report + "\n")
    if email and files:
        from podcast_email import send_files

        attached, total = [], 0
        for path in files:
            if total + path.stat().st_size > MAX_ATTACHMENT_BYTES:
                break
            attached.append(path)
            total += path.stat().st_size
        left_out = [path.name for path in files if path not in attached]
        body = report.replace("## Voice comparison", "AI Convo Cast voice comparison", 1)
        if left_out:
            body += "\n\nToo large to attach (they are on the GitHub run page): " + ", ".join(left_out)
        send_files("AI Convo Cast voice comparison samples", body, attached)
        print(f"Emailed {len(attached)} sample(s).")
    return files
