FROM python:3.12-slim

# Node.js + the Claude Code CLI. Buchling generates chapters by shelling out to
# `claude -p`, which runs on a Claude subscription via CLAUDE_CODE_OAUTH_TOKEN
# (subscription tokens are refused on the raw Messages API, so the CLI is the
# wrapper that makes them work). Without a token the app still runs offline.
RUN apt-get update \
    && apt-get install -y --no-install-recommends nodejs npm ca-certificates postgresql-client \
    && npm install -g @anthropic-ai/claude-code \
    && npm cache clean --force \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt requirements-dev.txt ./
RUN pip install --no-cache-dir -r requirements-dev.txt

COPY . /app

ENV FLASK_APP=app.py
# Keep the CLI non-interactive and lean inside the container.
ENV DISABLE_AUTOUPDATER=1 \
    DISABLE_TELEMETRY=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
EXPOSE 5050

CMD ["python", "app.py"]
