"""Clients des services locaux : voix (conteneur « voice ») et modèle local (Ollama)."""
import os

import aiohttp

VOICE_URL = os.environ.get("VOICE_URL", "http://voice:8000")
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
LOCAL_MODEL = os.environ.get("LOCAL_MODEL", "qwen2.5:14b")
TIMEOUT = aiohttp.ClientTimeout(total=180)


async def transcribe(audio: bytes) -> str:
    async with aiohttp.ClientSession(timeout=TIMEOUT) as http:
        async with http.post(f"{VOICE_URL}/stt", data=audio) as resp:
            data = await resp.json()
            if resp.status != 200:
                raise RuntimeError(data.get("error", f"service voix {resp.status}"))
            return data["text"]


async def speak(text: str) -> bytes:
    async with aiohttp.ClientSession(timeout=TIMEOUT) as http:
        async with http.post(f"{VOICE_URL}/tts", json={"text": text}) as resp:
            if resp.status != 200:
                raise RuntimeError(f"synthèse impossible ({resp.status})")
            return await resp.read()


async def ask_local(question: str) -> str:
    """Question directe au modèle local, sans outils ni historique : rapide, gratuit, rien ne sort de chez toi."""
    payload = {"model": LOCAL_MODEL, "stream": False, "messages": [
        {"role": "system", "content": "Tu es HomeGofer en mode local. Réponds en français, brièvement."},
        {"role": "user", "content": question}]}
    async with aiohttp.ClientSession(timeout=TIMEOUT) as http:
        async with http.post(f"{OLLAMA_URL}/api/chat", json=payload) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Ollama {resp.status} : {(await resp.text())[:200]}")
            return (await resp.json())["message"]["content"].strip()
