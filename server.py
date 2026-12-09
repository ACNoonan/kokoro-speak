"""Yapper TTS HTTP server.

Loads a KPipeline at startup so the first request is fast. Exposes:

  POST /speak         — synthesize full text, return a single WAV.
  POST /speak_stream  — length-prefixed WAV frames (big-endian u32 + WAV) per
                        Kokoro chunk as they're produced.

Both share an LRU cache keyed on (text, voice, speed, lang).
"""

from __future__ import annotations

import ctypes
import io
import logging
import os
import re
import socket
import struct
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from hashlib import sha256
from threading import Lock
from typing import Iterator

import numpy as np
import soundfile as sf
import torch
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("yapper-server")

SAMPLE_RATE = 24_000
DEFAULT_LANG = os.environ.get("YAPPER_LANG", "a")
DEFAULT_VOICE = os.environ.get("YAPPER_VOICE", "af_heart")
CACHE_MAX_ENTRIES = int(os.environ.get("YAPPER_CACHE_ENTRIES", "64"))

# Split on sentence-ending punctuation OR paragraph breaks so each pipeline
# chunk stays under Kokoro's ~30s-per-utterance ceiling and the stream endpoint
# flushes audio every sentence (low first-audio latency on long passages).
# Note: lone newlines are collapsed to spaces in normalize_text() *before* this
# runs, so only genuine paragraph breaks reach the splitter as newlines.
SPLIT_PATTERN = r"(?<=[.!?])\s+|\n+"

# Hard-wrapped source (e.g. an IDE) breaks lines mid-sentence. A lone newline
# there is not a sentence end, so collapse it to a space — otherwise Kokoro
# synthesizes each wrapped line as its own utterance and tacks on a
# sentence-final pause + falling intonation, which sounds wrong and adds delay.
# Blank lines (one or more) are kept as a single paragraph break.
_PARAGRAPH_BREAK = re.compile(r"\n[ \t]*\n[ \t\n]*")
_LONE_NEWLINE = re.compile(r"[ \t]*\n[ \t]*")


def normalize_text(text: str) -> str:
    """Join hard-wrapped lines; preserve blank-line paragraph breaks."""
    paragraphs = _PARAGRAPH_BREAK.split(text)
    joined = [_LONE_NEWLINE.sub(" ", p).strip() for p in paragraphs]
    return "\n".join(p for p in joined if p)

AMERICAN_ENGLISH_VOICES = [
    "af_heart", "af_bella", "af_nicole", "af_sarah", "af_sky",
    "am_adam", "am_michael",
]

pipelines: dict[str, "KPipeline"] = {}

_cache: "OrderedDict[str, list[np.ndarray]]" = OrderedDict()
_cache_lock = Lock()


def get_pipeline(lang_code: str):
    if lang_code not in pipelines:
        from kokoro import KPipeline

        log.info("loading KPipeline for lang_code=%s", lang_code)
        pipelines[lang_code] = KPipeline(lang_code=lang_code)
    return pipelines[lang_code]


def _cache_key(text: str, voice: str, speed: float, lang_code: str) -> str:
    h = sha256()
    h.update(f"{voice}\x00{speed}\x00{lang_code}\x00".encode())
    h.update(text.encode("utf-8"))
    return h.hexdigest()


def _cache_get(key: str) -> "list[np.ndarray] | None":
    with _cache_lock:
        chunks = _cache.get(key)
        if chunks is not None:
            _cache.move_to_end(key)
            return list(chunks)
    return None


def _cache_put(key: str, chunks: "list[np.ndarray]") -> None:
    with _cache_lock:
        _cache[key] = chunks
        _cache.move_to_end(key)
        while len(_cache) > CACHE_MAX_ENTRIES:
            _cache.popitem(last=False)


def _audio_to_wav(audio: np.ndarray) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, audio, SAMPLE_RATE, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def synth_audio_chunks(text: str, voice: str, speed: float, lang_code: str) -> Iterator[np.ndarray]:
    """Yield one int16 numpy array per Kokoro chunk. Cache-aware."""
    text = normalize_text(text)
    key = _cache_key(text, voice, speed, lang_code)
    cached = _cache_get(key)
    if cached is not None:
        log.info("cache hit (%d chunks)", len(cached))
        for arr in cached:
            yield arr
        return

    pipeline = get_pipeline(lang_code)
    collected: list[np.ndarray] = []
    for _, _, audio in pipeline(text, voice=voice, speed=speed, split_pattern=SPLIT_PATTERN):
        arr = audio.cpu().numpy() if hasattr(audio, "cpu") else np.asarray(audio)
        as_int16 = (np.clip(arr, -1.0, 1.0) * 32767.0).astype(np.int16)
        collected.append(as_int16)
        yield as_int16
    if collected:
        _cache_put(key, collected)


@asynccontextmanager
async def lifespan(app: FastAPI):
    if torch.backends.mps.is_available():
        log.info("MPS available (Apple Silicon GPU)")
    get_pipeline(DEFAULT_LANG)
    log.info("warm — ready on default lang=%s voice=%s", DEFAULT_LANG, DEFAULT_VOICE)
    yield


app = FastAPI(title="Yapper TTS", lifespan=lifespan)


# --- Idle exit -------------------------------------------------------------
# The loaded model holds about 1 GB. With YAPPER_IDLE_EXIT_S set, the server
# exits once no request has been in flight for that many seconds. Under launchd
# socket activation (a `Sockets` entry named "Listeners" in the plist) launchd
# keeps the port open and starts the server again on the next connection.
# Unset or 0 keeps the old behaviour: stay up forever.
IDLE_EXIT_S = float(os.environ.get("YAPPER_IDLE_EXIT_S", "0") or 0)
_activity_lock = Lock()
_in_flight = 0
_last_activity = 0.0  # monotonic; set when serving starts and on every request edge


def _touch(delta: int = 0) -> None:
    global _in_flight, _last_activity
    with _activity_lock:
        _in_flight += delta
        _last_activity = time.monotonic()


def idle_for() -> float:
    """Seconds since the last request edge; 0 while any request is in flight."""
    with _activity_lock:
        return 0.0 if _in_flight > 0 else time.monotonic() - _last_activity


class ActivityMiddleware:
    """Counts requests in flight. A streamed reply counts until its last byte."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.inner(scope, receive, send)
        _touch(+1)
        try:
            await self.inner(scope, receive, send)
        finally:
            _touch(-1)


app.add_middleware(ActivityMiddleware)


def launchd_socket(name: str = "Listeners") -> "socket.socket | None":
    """The listening socket launchd holds for this job, or None when not started by launchd."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        fds = ctypes.POINTER(ctypes.c_int)()
        count = ctypes.c_size_t()
        if libc.launch_activate_socket(name.encode(), ctypes.byref(fds), ctypes.byref(count)) != 0:
            return None
        if count.value < 1:
            return None
        fd = fds[0]
        libc.free(fds)
        return socket.socket(fileno=fd)
    except (OSError, AttributeError):
        return None


class SpeakRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=20_000)
    voice: str = DEFAULT_VOICE
    speed: float = Field(1.0, ge=0.5, le=2.0)
    lang_code: str = DEFAULT_LANG


@app.get("/health")
def health():
    return {
        "ok": True,
        "loaded_langs": list(pipelines.keys()),
        "cache_entries": len(_cache),
    }


@app.get("/voices")
def voices():
    return {"default": DEFAULT_VOICE, "american_english": AMERICAN_ENGLISH_VOICES}


@app.post("/speak")
def speak(req: SpeakRequest):
    try:
        chunks = list(synth_audio_chunks(req.text, req.voice, req.speed, req.lang_code))
        if not chunks:
            raise HTTPException(status_code=400, detail="no audio produced")
        full = np.concatenate(chunks)
        return Response(content=_audio_to_wav(full), media_type="audio/wav")
    except HTTPException:
        raise
    except Exception as e:
        log.exception("synthesis failed")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/speak_stream")
def speak_stream(req: SpeakRequest):
    def generate() -> Iterator[bytes]:
        try:
            for arr in synth_audio_chunks(req.text, req.voice, req.speed, req.lang_code):
                wav = _audio_to_wav(arr)
                yield struct.pack(">I", len(wav)) + wav
        except Exception:
            log.exception("stream synthesis failed")
            return

    return StreamingResponse(generate(), media_type="application/octet-stream")


if __name__ == "__main__":
    import asyncio

    import uvicorn

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=int(os.environ.get("YAPPER_PORT", "8765")),
        log_level="info",
    )
    server = uvicorn.Server(config)
    held = launchd_socket()
    if held is not None:
        log.info("serving on the socket launchd holds")

    async def idle_watch() -> None:
        while not server.started:  # loading the model is not idleness
            await asyncio.sleep(0.5)
        _touch()
        while not server.should_exit:
            await asyncio.sleep(min(30.0, max(1.0, IDLE_EXIT_S / 4)))
            if idle_for() >= IDLE_EXIT_S:
                log.info("idle for %.0fs — exiting to free the model", idle_for())
                server.should_exit = True

    async def main() -> None:
        _touch()
        watcher = asyncio.create_task(idle_watch()) if IDLE_EXIT_S > 0 else None
        await server.serve(sockets=[held] if held is not None else None)
        if watcher:
            watcher.cancel()

    asyncio.run(main())
