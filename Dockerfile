FROM python:3.12-slim-bookworm

# Default 1000 so the service can read an owner-only token file that belongs
# to a typical first user on the host.
ARG UID=1000
RUN useradd --create-home --non-unique --uid "${UID}" app

WORKDIR /app
COPY pyproject.toml README.md ./
COPY mcp_sonos ./mcp_sonos
RUN pip install --no-cache-dir --disable-pip-version-check .

# A new named volume copies this directory's ownership.
RUN mkdir -p /data/voices && chown -R app /data

USER app
ENV PYTHONUNBUFFERED=1
CMD ["mcp-sonos"]
