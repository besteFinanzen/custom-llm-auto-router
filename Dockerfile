FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    ROUTER_HOST=0.0.0.0 \
    PORT=4141 \
    ROUTER_STATE_DIR=/data

WORKDIR /app
RUN useradd --uid 10001 --create-home router && mkdir /data && chown router:router /data
# Mount targets for the master key. Creating them in the image makes a file bind
# mount deterministic; the key itself still lives on the host, never in the image.
RUN mkdir -p /run/secrets /etc/llm-auto-router && chmod 0755 /run/secrets /etc/llm-auto-router
COPY requirements.txt ./
RUN pip install -r requirements.txt
COPY --chown=router:router *.py *.html *.yaml ./
# The tracker ships its own package (routes, store, UI) and the git/OpenCode
# integrations; copy both trees so APP_MODE=all|tracker works out of the box.
COPY --chown=router:router worktracker/ ./worktracker/
# The setup skill is part of the registry by default; keep the checkout copy in
# sync with the image so seeding does not depend on a mounted repository.
COPY --chown=router:router .opencode/skills/worktracker-setup \
    ./worktracker/builtin_skills/worktracker-setup
COPY --chown=router:router integrations/ ./integrations/

USER router
VOLUME ["/data"]
EXPOSE 4141
HEALTHCHECK --interval=30s --timeout=5s --retries=3 --start-period=20s \
  CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '4141') + '/healthz', timeout=3)" || exit 1
CMD ["sh", "-c", "exec uvicorn gateway:app --host \"${ROUTER_HOST:-0.0.0.0}\" --port \"${PORT:-4141}\""]
