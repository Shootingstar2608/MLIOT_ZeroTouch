FROM --platform=linux/amd64 python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/work

COPY requirements.txt /tmp/requirements.txt
RUN python -m pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

WORKDIR /harness
COPY team_agent /harness/team_agent

# Harbor imports the harness as an unprivileged user. Source files remain
# readable because Docker copies them with normal 0644/0755 permissions.
USER 65534:65534
