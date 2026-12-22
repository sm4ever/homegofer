"""Service voix HomeGofer : transcription (faster-whisper) et synthèse (Piper). Aucune clé, aucun accès sortant requis.

POST /stt  corps = audio brut (ogg/opus de Telegram, mp3, wav…)  -> {"text": "...", "seconds": 3.2}
POST /tts  {"text": "..."}                                        -> audio/ogg (Opus, prêt pour un vocal Telegram)
"""
import asyncio
import io
import logging
import os
import subprocess
import time
import wave
from pathlib import Path

import aiohttp
from aiohttp import web
from faster_whisper import WhisperModel
from piper import PiperVoice

logging.basicConfig(level=logging.INFO, format="%(asctime)s voice %(levelname)s %(message)s")
log = logging.getLogger("voice")

WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "small")
LANGUAGE = os.environ.get("WHISPER_LANGUAGE", "fr")
THREADS = int(os.environ.get("VOICE_THREADS", "4"))
VOICE_PATH = Path(os.environ.get("VOICES_DIR", "/models/piper")) / f"{os.environ.get('PIPER_VOICE', 'fr_FR-siwis-medium')}.onnx"
MAX_TTS_CHARS = int(os.environ.get("MAX_TTS_CHARS", "1500"))
# Transcription déportée sur une machine avec GPU (whisper.cpp server). Vide = toujours sur le processeur du serveur.
REMOTE_WHISPER_URL = os.environ.get("REMOTE_WHISPER_URL", "").rstrip("/")

stt_model = None
tts_voice = None
lock = asyncio.Lock()  # un traitement à la fois : le processeur du serveur n'est pas extensible


def transcribe(audio: bytes) -> dict:
    start = time.time()
    segments, info = stt_model.transcribe(io.BytesIO(audio), language=LANGUAGE or None, vad_filter=True, beam_size=5)
    text = " ".join(s.text.strip() for s in segments).strip()
    return {"text": text, "seconds": round(info.duration, 1), "took": round(time.time() - start, 1)}


def to_wav16k(audio: bytes) -> bytes:
    """whisper.cpp attend du WAV 16 kHz mono : on convertit l'OGG de Telegram avec ffmpeg."""
    proc = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", "pipe:0", "-ar", "16000", "-ac", "1",
                           "-c:a", "pcm_s16le", "-f", "wav", "pipe:1"], input=audio, capture_output=True, check=True)
    return proc.stdout


async def transcribe_remote(audio: bytes) -> dict:
    start = time.time()
    wav = await asyncio.to_thread(to_wav16k, audio)
    form = aiohttp.FormData()
    form.add_field("file", wav, filename="audio.wav", content_type="audio/wav")
    form.add_field("response_format", "json")
    form.add_field("language", LANGUAGE or "auto")
    form.add_field("temperature", "0.0")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60, sock_connect=3)) as http:
        async with http.post(f"{REMOTE_WHISPER_URL}/inference", data=form) as resp:
            if resp.status != 200:
                raise RuntimeError(f"whisper distant {resp.status}")
            data = await resp.json(content_type=None)
    seconds = (len(wav) - 44) / 32000  # 16 kHz, 16 bits, mono
    return {"text": data.get("text", "").strip(), "seconds": round(seconds, 1),
            "took": round(time.time() - start, 1), "where": "gpu"}


def synthesize(text: str) -> bytes:
    wav_buf = io.BytesIO()
    with wave.open(wav_buf, "wb") as wav:
        tts_voice.synthesize_wav(text[:MAX_TTS_CHARS], wav)
    # WAV -> OGG/Opus, le format des messages vocaux Telegram.
    proc = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", "pipe:0", "-c:a", "libopus", "-b:a", "32k",
                           "-f", "ogg", "pipe:1"], input=wav_buf.getvalue(), capture_output=True, check=True)
    return proc.stdout


async def stt(request: web.Request) -> web.Response:
    audio = await request.read()
    if not audio:
        return web.json_response({"error": "audio vide"}, status=400)
    result = None
    if REMOTE_WHISPER_URL:
        try:
            result = await transcribe_remote(audio)
        except Exception as exc:  # machine GPU éteinte ou service arrêté : repli sur le processeur
            log.warning("whisper distant indisponible (%s), repli sur le processeur", exc)
    if result is None:
        async with lock:
            result = await asyncio.to_thread(transcribe, audio)
            result["where"] = "cpu"
    log.info("stt %.1fs d'audio en %.1fs (%s)", result["seconds"], result["took"], result["where"])
    return web.json_response(result)


async def tts(request: web.Request) -> web.Response:
    text = (await request.json()).get("text", "").strip()
    if not text:
        return web.json_response({"error": "texte vide"}, status=400)
    async with lock:
        start = time.time()
        ogg = await asyncio.to_thread(synthesize, text)
    log.info("tts %d caractères en %.1fs", len(text), time.time() - start)
    return web.Response(body=ogg, content_type="audio/ogg")


async def health(_: web.Request) -> web.Response:
    return web.json_response({"ok": True, "whisper": WHISPER_MODEL, "voice": VOICE_PATH.stem})


def main() -> None:
    global stt_model, tts_voice
    log.info("chargement de whisper %s et de la voix %s", WHISPER_MODEL, VOICE_PATH.stem)
    stt_model = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8", cpu_threads=THREADS)
    tts_voice = PiperVoice.load(str(VOICE_PATH))
    app = web.Application(client_max_size=25 * 1024 * 1024)
    app.router.add_post("/stt", stt)
    app.router.add_post("/tts", tts)
    app.router.add_get("/health", health)
    log.info("service voix prêt")
    web.run_app(app, host="0.0.0.0", port=8000)


if __name__ == "__main__":
    main()
