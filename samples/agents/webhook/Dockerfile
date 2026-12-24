# The marketplace's sample webhook agent. The base image is pinned by its index digest, python:3.13-slim of 28 Nov
# 2026, and every package by its version and hashes in requirements.txt, so a later build fetches only what the owner
# approved.
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

WORKDIR /agent
COPY requirements.txt .
# --no-deps installs exactly the pinned set, and pip check then proves that the set is complete.
RUN pip install --no-cache-dir --disable-pip-version-check --no-deps --require-hashes -r requirements.txt \
    && pip check --disable-pip-version-check
COPY agent.py .
# A file that only its owner could read would stay unreadable for the user below.
RUN chmod a+r agent.py

USER 1000
EXPOSE 8080
# -I ignores the environment's PYTHON* variables and keeps the script's folder out of the import path. -u writes each
# log line at once, which PYTHONUNBUFFERED can't do under -I.
CMD ["python", "-I", "-u", "agent.py"]
