"""Shared pytest configuration.

Pin HOST_IP so constructing a SonosController never performs the
`speakers.lan_host_ip()` UDP route probe (a `connect()` toward 8.8.8.8).
That probe is non-deterministic in sandboxed/offline CI and intermittently
raises `RuntimeError("Could not determine LAN host IP")`, which surfaces as a
flaky fixture-setup error under randomized test ordering.

Controller-level tests don't depend on the real LAN IP: playlist URL
classification (worker-vs-native routing) is exercised through PlaylistManager
with an explicitly injected host_ip, never the controller's discovered value.
A fixed loopback address is therefore semantically inert here.

`setdefault` so a real HOST_IP in the environment (e.g. a hardware smoke run)
still wins.
"""

import os
import threading

import pytest

os.environ.setdefault("HOST_IP", "127.0.0.1")

# Never index the developer's own music folders from a test, nor touch saved
# state or speech.
_CLEARED = ("AUDIO_MEDIA_ROOT", "MCP_STATE_DIR", "SPEECH_DIR", "PIPER_VOICE")
for _name in [n for n in os.environ if n in _CLEARED or n.startswith("MEDIA_DIR")]:
    del os.environ[_name]


@pytest.fixture(autouse=True)
def _end_what_was_started(monkeypatch):
    """Playlist workers, recoveries, clip watchers, state writers and timers
    end with their test: left running they slow every test after it."""
    from mcp_sonos._store import Store
    from mcp_sonos.playlists import PlaylistManager

    made: list = []
    for cls in (PlaylistManager, Store):

        def init(self, *args, _init=cls.__init__, **kwargs):
            _init(self, *args, **kwargs)
            made.append(self)

        monkeypatch.setattr(cls, "__init__", init)
    yield
    managers = [m for m in made if isinstance(m, PlaylistManager)]
    for manager in managers:
        for uid in manager.volumes.uids():
            manager.volumes.drop(uid)  # ends the volume-restore thread
        for activity in manager._activities.live():
            manager._activities.end(activity)  # clip watchers and recoveries
        if manager.stable_timer:
            manager.stable_timer.cancel()
        for session in list(manager._sessions.values()):
            session.stop_event.set()
    for manager in managers:
        for session in list(manager._sessions.values()):
            if session.thread:
                session.thread.join(5)
    for store in made:
        if isinstance(store, Store):
            store.close()
