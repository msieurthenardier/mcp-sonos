# Squawk 0011: Container image dependencies are not pinned

**Status**: deferred
**Type**: servicing
**Severity**: routine
**Reported**: 2026-12-22
**Completed**: —

## Report
The image resolves dependencies at build time from the ranges in
`pyproject.toml`, with no constraints or lock file. A rebuild after any code
change can change dependency versions unannounced, and the image can run
versions the test environment does not. Found in Mission 05 Flight 01 review.

## Evidence
- `Dockerfile` — "RUN pip install --no-cache-dir --disable-pip-version-check ."
  runs after the source is copied, so any source change resolves again.
- `pyproject.toml` — "fastmcp>=4.0,<5"
- 2026-12-22: the image installed fastmcp 4.2.11 while the development venv had
  4.1.0. The full suite (233 tests) passed on both.

## Disposition
**Deferred**: harmless today, since both versions pass — revisit when planning
Mission 05 Flight 02. Pin before its concurrency work starts, and bring the
development venv to the same versions.
