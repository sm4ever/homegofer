FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py .
# 99:100 : même propriétaire que pcbridge_token, mcp_token, ntfy_token_nodbridge et ntfy_reply_topic
USER 99:100
EXPOSE 8080
CMD ["python", "server.py"]
