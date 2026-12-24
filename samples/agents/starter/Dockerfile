# The starter agent. The base image is pinned by its index digest, python:3.13-slim of 28 Nov 2026, and every package by
# its version in requirements.txt.
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /agent
COPY requirements.txt .
RUN pip install --no-cache-dir --disable-pip-version-check -r requirements.txt
# The agent runs as the user 1000, who must be able to read files that are private to their owner.
COPY --chown=1000 *.py ./
# The agent keeps its jobs here. A volume mounted on it keeps them when the container is replaced.
RUN mkdir state && chown 1000 state

USER 1000
CMD ["python", "agent.py"]
