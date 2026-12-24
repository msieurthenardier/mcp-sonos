FROM python:3.12-slim-bookworm

# Default 1000 so the service can read an owner-only token file that belongs
# to a typical first user on the host.
ARG UID=1000
RUN useradd --create-home --non-unique --uid "${UID}" app

WORKDIR /app
# Dependencies first, from the hashed lock, so a source change reuses this layer.
COPY requirements.lock ./
RUN pip install --no-cache-dir --disable-pip-version-check --require-hashes -r requirements.lock

COPY pyproject.toml README.md ./
COPY mcp_sonos ./mcp_sonos
# Nothing is resolved or downloaded here: the build backend is in the lock too.
RUN pip install --no-cache-dir --disable-pip-version-check --no-deps --no-build-isolation .

# A new named volume copies this directory's ownership.
RUN mkdir -p /data/voices /data/state /data/speech && chown -R app /data && chmod 700 /data/state

USER app
ENV PYTHONUNBUFFERED=1
CMD ["mcp-sonos"]
