"""Single-voice V4 narration (Eleven v4 or Eleven v4 Turbo) through ElevenLabs' REST API.

Eleven v4 runs through Text to Dialogue. Eleven v4 Turbo is asked for there too; if that
endpoint refuses the model on the first chunk, every chunk is read through Text to Speech
instead, with the same voice, settings and neighbouring text for continuity. The log says
which endpoint read the episode.

Keep the legacy TTS path available for explicit V3 configurations. REST avoids
requiring a newer ElevenLabs SDK just to use the new request schemas.
"""

import math
import shutil
import tempfile
from pathlib import Path

DIALOGUE_URL = "https://api.elevenlabs.io/v1/text-to-dialogue"
SPEECH_URL = "https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
# The V4 models, with the endpoints to try in order. Eleven v4 Turbo costs half the
# credits of Eleven v4 (0.5 a character on the account's plan, December 2026).
MODELS = {"eleven_v4": "Eleven v4", "eleven_v4_turbo": "Eleven v4 Turbo"}
ENDPOINTS = {"eleven_v4": ("Text to Dialogue",), "eleven_v4_turbo": ("Text to Dialogue", "Text to Speech")}
# The dialogue endpoint recommends <=2,000 characters per request even though
# the model advertises a larger limit. Leave room below that request boundary.
CHUNK_MAX_CHARS = 1900
# Statuses with which an endpoint refuses a request outright (not quota, network or server trouble).
REFUSED = (400, 404, 422)


class Refused(RuntimeError):
    """ElevenLabs refused the request (400, 404 or 422)."""


def _setting(config, name, default):
    value = float(config.get(name, default))
    if not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError(f"Eleven v4 {name} must be between 0 and 1.")
    return value


def request(endpoint, model, voice_id, chunk, settings, previous=None, following=None):
    """(URL, JSON body) reading one chunk through `endpoint`, with up to 100 characters of the
    neighbouring chunks for continuity."""
    if endpoint == "Text to Dialogue":
        body = {"model_id": model, "inputs": [{"text": chunk, "voice_id": voice_id}], "settings": settings}
        if previous:
            body["previous_text"] = previous
        if following:
            body["future_text"] = following
        return DIALOGUE_URL, body
    body = {"text": chunk, "model_id": model,
            "voice_settings": {"stability": settings["stability"], "similarity_boost": settings["similarity"]}}
    if previous:
        body["previous_text"] = previous
    if following:
        body["next_text"] = following
    return SPEECH_URL.format(voice_id=voice_id), body


def generate_voice_audio(text, voice_id, output_path, config, legacy):
    """Generate bounded chunks with one voice and clean up on every failure.

Use the existing quota classifier and bounded transient retry policy so V2's
Google fallback continues to work. Never send unsupported speed/style fields.
"""
    model = config.get("Model")
    if model not in MODELS:
        raise ValueError(f"The V4 generator requires Model to be one of {', '.join(MODELS)}.")
    name = MODELS[model]
    if not str(text).strip() or not voice_id:
        raise ValueError(f"{name} requires script text and a voice ID.")
    if not legacy.ELEVENLABS_API_KEY:
        raise ValueError("ELEVENLABS_API_KEY is not configured.")
    settings = {
        "stability": _setting(config, "Stability", 0.5),
        "similarity": _setting(config, "Similarity Boost", 0.7),
    }
    chunks = legacy.split_text_into_chunks(text, max_length=CHUNK_MAX_CHARS, preserve_words=True)
    if not chunks or any(not chunk.strip() or len(chunk) > CHUNK_MAX_CHARS for chunk in chunks):
        raise ValueError(f"{name} narration chunks are empty or exceed the request limit.")
    output_path = Path(output_path)
    headers = {"xi-api-key": legacy.ELEVENLABS_API_KEY,
               "Content-Type": "application/json", "Accept": "audio/mpeg"}
    endpoints = list(ENDPOINTS[model])
    print(f"  {name} narration: {len(chunks)} chunks, voice {voice_id}.")

    def post(url, body):
        response = legacy.requests.post(url, json=body, headers=headers,
                                        params={"output_format": "mp3_44100_128"}, timeout=(10, 180))
        try:
            if legacy.is_elevenlabs_credit_quota_error(
                    response.text if response.status_code != 200 else "", response.status_code):
                raise ValueError("ElevenLabs credit/quota error: using the configured Google fallback.")
            if response.status_code in REFUSED:
                raise Refused(f"{response.status_code}: {str(response.text)[:300]}")
            response.raise_for_status()
            if not response.content:
                raise RuntimeError(f"{name} returned empty audio.")
            return response.content
        finally:
            response.close()

    # Temporary files never become uploadable output until all chunks succeed.
    with tempfile.TemporaryDirectory(prefix="eleven_v4_", dir=output_path.parent) as directory:
        paths = []
        for index, chunk in enumerate(chunks):
            previous = chunks[index - 1][-100:] if index else None
            following = chunks[index + 1][:100] if index + 1 < len(chunks) else None
            while True:
                url, body = request(endpoints[0], model, voice_id, chunk, settings, previous, following)
                try:
                    audio = legacy.retry_transient(lambda: post(url, body), label=f"{name} audio")
                    break
                except Refused as error:
                    # Only the first chunk may move to another endpoint, so one endpoint reads the episode.
                    if index or len(endpoints) == 1:
                        raise
                    print(f"  {endpoints[0]} refused {model} ({error}); reading through {endpoints[1]} instead.")
                    endpoints.pop(0)
            path = Path(directory) / f"chunk_{index}.mp3"
            path.write_bytes(audio)
            paths.append(path)
        print(f"  {name} read {len(chunks)} chunk(s) through {endpoints[0]}.")
        if len(paths) == 1:
            shutil.copyfile(paths[0], output_path)
        else:
            if not legacy.merge_multiple_audio_files(paths, output_path):
                output_path.unlink(missing_ok=True)
                output_path.with_suffix(".wav").unlink(missing_ok=True)
                raise RuntimeError(f"{name} narration chunks could not be merged.")
    return output_path
