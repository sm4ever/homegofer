FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 HF_HOME=/models/hf
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Modèles téléchargés à la construction : le service tourne ensuite sans accès Internet.
ARG WHISPER_MODEL=small
ARG PIPER_VOICE=fr_FR-siwis-medium
ENV WHISPER_MODEL=${WHISPER_MODEL} PIPER_VOICE=${PIPER_VOICE} VOICES_DIR=/models/piper
RUN mkdir -p /models/piper && python -m piper.download_voices ${PIPER_VOICE} --data-dir /models/piper \
 && python -c "from faster_whisper import WhisperModel; WhisperModel('${WHISPER_MODEL}', device='cpu', compute_type='int8')"
ENV HF_HUB_OFFLINE=1
COPY server.py .
RUN useradd -m -u 1000 -g voice voice && chown -R voice /models
USER voice
EXPOSE 8000
CMD ["python", "server.py"]
