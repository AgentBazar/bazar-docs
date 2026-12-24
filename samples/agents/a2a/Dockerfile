# The A2A sample agent of the Agentic Marketplace. The base image and every Python package are pinned, so a later build
# fetches only what was approved (review L-23).
# python:3.13-slim of 28 Nov 2026, pinned by its index digest.
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

# --no-deps with --require-hashes installs exactly the pinned set and nothing that a package might pull in besides.
COPY requirements.txt .
RUN pip install --no-cache-dir --disable-pip-version-check --no-deps --require-hashes -r requirements.txt \
    && pip check

COPY *.py ./
# Files that only their owner could read would stay unreadable for the user below.
RUN chmod a+r *.py

# The agent needs no rights in the image, so it runs as a user that can't change its own code.
USER 1000
EXPOSE 8080
CMD ["python", "agent.py"]
