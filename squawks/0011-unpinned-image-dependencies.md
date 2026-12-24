# Squawk 0011: Container image dependencies are not pinned

**Status**: completed
**Type**: servicing
**Severity**: routine
**Reported**: 2026-12-22
**Completed**: 2026-12-23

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

## Corrective Action
Mission 05 Flight 02, leg 1. Added hashed `requirements.lock` (image) and
`requirements-dev.lock` (venv), pinned to what the live image ran, with
hatchling listed in `requirements-build.in`. The image installs the lock with
`--require-hashes`, then the package with `--no-deps --no-build-isolation`.
`tests/test_lock_files.py` fails when `pyproject.toml` outgrows the locks.
Base images keep floating tags.

The development `.venv` was synced from `requirements-dev.lock` once the old
stdio server running from it was stopped.

## Verification
Test image `pip freeze` matches the lock and the live freeze; the dependency
layer is cached after a source change; 376 tests pass in a venv synced from
`requirements-dev.lock`; `pip-audit` reports no known vulnerabilities. After the sync, `.venv` holds nothing outside the lock and the full suite passes in it (426 tests).

## Disposition
**Deferred**: harmless today, since both versions pass — revisit when planning
Mission 05 Flight 02. Pin before its concurrency work starts, and bring the
development venv to the same versions.

## Sign-Off
Independent Reviewer: `[HANDOFF:confirmed]` on 2026-12-23, as part of the Flight 02 review.
Commit: branch `flight/02-shared-control` (see its PR).
