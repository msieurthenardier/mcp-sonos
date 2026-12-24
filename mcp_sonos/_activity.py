"""What this service is playing, per speaker, and which request came last.

A pure leaf: no SoCo, no sleeping, nothing from this package. One
`ActivityRegistry` per `SonosController`, with its own leaf lock, so `stop`
and `pause` can cancel without waiting for the control lock.

Two things live here:

- **Arrival numbers.** Every controlling call takes one on entry. A call that
  starts or halts something *claims* its speakers with it, and a starter that
  finds a newer claim on its speakers has been replaced. An announcement
  takes its number when its turn starts.
- **Activities**, in two layers. `MUSIC` is what a speaker is playing;
  `ANNOUNCEMENT` sits on top of it and never replaces it. A `held` music
  activity has at least one hold on it (an announcement, a grouping call),
  each with its own token; it stays held until all are released. A hold has a
  kind: `speech`, `group`, or `recover` (the speaker could not be reached;
  one per activity, so one owner).

`on_change` is called after every change, under the registry's lock, so it
must not wait or take a lock that can wait for this one.

Every state change raises the activity's `version`: a background thread that
read a speaker outside the lock compares it before acting on what it read.
"""

from __future__ import annotations

import itertools
import threading
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

# Activity states.
PLAYING = "playing"
HELD = "held"
PAUSED = "paused"
ENDED = "ended"

# Layers.
MUSIC = "music"
ANNOUNCEMENT = "announcement"

# Hold kinds.
SPEECH = "speech"
GROUP = "group"
RECOVER = "recover"  # also the token of the one recovery hold

# Claim kinds.
HALT = "halt"  # stop, pause
MUSIC_REQUEST = "music"  # play_stream, playlist_play
URL_REQUEST = "url"  # play_url, play_file
ALL_CLAIMS = (HALT, MUSIC_REQUEST, URL_REQUEST)

# Why an activity ended. An announcement ended by `REGROUPED` still gives the
# music back; one ended by the others does not.
HALTED = "halted"  # stop, pause
TAKEN = "taken"  # newer music
REGROUPED = "regrouped"  # a grouping call


class AnnouncementPlaying(RuntimeError):
    """`next`, `previous` and `resume` act on music, not on speech."""


@dataclass(eq=False)
class Activity:
    """One thing started on a group. `owner` is the coordinator's UID.

    `speaker` (the owner's device) and `data` (how to continue it: a worker
    session, a URL, a queue position) are opaque here.
    """

    kind: str
    owner: str
    members: set
    seq: int
    layer: str = MUSIC
    speaker: Any = None
    data: Any = None
    state: str = PLAYING
    version: int = 0
    # The group has been formed, so the members can be checked against the
    # live topology. A starting activity includes speakers not grouped yet.
    formed: bool = False
    # The speaker lost this paused music to speech: `resume` has to load it
    # again, at `resume_at`.
    displaced: bool = False
    resume_at: Optional[str] = None
    # Paused at some point: a clip does not hand its queue back then.
    no_return: bool = False
    # Announcements that have held this, ever: a starter that sees the number
    # rise leaves the rest to the announcement.
    interruptions: int = 0
    end_reason: Optional[str] = None
    # A `pause` that could not be sent: recovery sends it.
    unsent_pause: bool = False
    # A `resume` of recovering playlist music not carried out yet; a `pause`
    # withdraws it. (Anything else keeps its resume as `step`.)
    unsent_resume: bool = False
    # For recovery of anything but a playlist: when the outage started, and
    # the command still to send, if any.
    since: Optional[float] = None
    step: Any = None
    done: threading.Event = field(default_factory=threading.Event, repr=False)
    _under_hold: str = field(default=PLAYING, repr=False)
    _holds: dict = field(default_factory=dict, repr=False)  # token -> kind

    @property
    def ended(self) -> bool:
        return self.state == ENDED

    @property
    def speech_held(self) -> bool:
        return SPEECH in self._holds.values()

    @property
    def recovering(self) -> bool:
        return not self.ended and RECOVER in self._holds

    @property
    def only_recovering(self) -> bool:
        """Nothing else holds it, so recovery may act."""
        return not self.ended and set(self._holds) == {RECOVER}

    @property
    def paused_underneath(self) -> bool:
        """Paused, held or not."""
        return PAUSED == (self._under_hold if self.state == HELD else self.state)

    def _set(self, state: str) -> None:
        if self.state != state:
            self.state = state
            self.version += 1


class ActivityRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._numbers = itertools.count(1)
        self._claims: dict[tuple[str, str], int] = {}  # (uid, kind) -> seq
        self._activities: list[Activity] = []  # live ones only
        self.on_change = lambda: None

    # ---- arrival -----------------------------------------------------------

    def next_seq(self) -> int:
        with self._lock:
            return next(self._numbers)

    def claim(self, uids: Iterable[str], seq: int, kind: str) -> None:
        with self._lock:
            for uid in uids:
                if seq > self._claims.get((uid, kind), 0):
                    self._claims[(uid, kind)] = seq

    def superseded(
        self, uids: Iterable[str], seq: int, kinds: Iterable[str] = ALL_CLAIMS
    ) -> bool:
        """Whether a request newer than `seq` has claimed any of `uids`."""
        with self._lock:
            return self._superseded(uids, seq, kinds)

    def _superseded(self, uids, seq, kinds) -> bool:
        return any(self._claims.get((u, k), 0) > seq for u in uids for k in kinds)

    # ---- activities ----------------------------------------------------------

    def start(
        self,
        kind: str,
        owner: str,
        members: Iterable[str],
        seq: int,
        *,
        layer: str = MUSIC,
        speaker: Any = None,
        data: Any = None,
        paused: bool = False,
    ) -> Activity:
        """Register an activity, ending the others of its layer that share a
        speaker with it and are not newer. New music also ends an announcement
        there, whichever arrived first. The caller has already checked that it
        was not replaced.
        """
        new = Activity(kind, owner, {owner, *members}, seq, layer, speaker, data)
        if paused:
            new.state, new.no_return = PAUSED, True
        with self._lock:
            for old in list(self._activities):
                if not old.members & new.members:
                    continue
                if old.layer == layer and old.seq <= seq:
                    self._end(old, TAKEN)
                elif layer == MUSIC and old.layer == ANNOUNCEMENT:
                    self._end(old, TAKEN)
            self._activities.append(new)
            self.on_change()
        return new

    def cancel(
        self,
        uids: Iterable[str],
        seq: int,
        layer: Optional[str] = None,
        reason: str = HALTED,
    ) -> None:
        """End the activities older than `seq` that share a speaker."""
        uids = set(uids)
        with self._lock:
            for activity in list(self._activities):
                if (
                    activity.seq < seq
                    and activity.members & uids
                    and layer in (None, activity.layer)
                ):
                    self._end(activity, reason)

    def pause(self, uids: Iterable[str], seq: int) -> list[Activity]:
        """Pause the older music on `uids`, and end older announcements there.
        A paused announcement does not come back, and neither does the music
        it holds. Returns those paused."""
        uids = set(uids)
        paused = []
        with self._lock:
            for activity in list(self._activities):
                if activity.seq >= seq or not activity.members & uids:
                    continue
                activity.no_return = True
                activity.unsent_resume = False
                if activity.layer == ANNOUNCEMENT:
                    self._end(activity, HALTED)
                elif activity.state == PLAYING:
                    activity._set(PAUSED)
                    paused.append(activity)
                    self.on_change()
                elif activity.state == HELD:
                    if activity.speech_held and activity._under_hold == PLAYING:
                        self._end(activity, HALTED)
                    else:
                        if activity._under_hold == PLAYING:
                            paused.append(activity)
                        activity._under_hold = PAUSED
                        self.on_change()
        return paused

    def unpause(self, activity: Activity, version: Optional[int] = None) -> bool:
        """`paused` -> `playing`. With `version`, only if nothing changed."""
        with self._lock:
            if activity.state != PAUSED or version not in (None, activity.version):
                return False
            activity._set(PLAYING)
            self.on_change()
            return True

    def undo_pause(self, activity: Activity) -> None:
        """A `pause` the speaker refused: held or not, it plays again."""
        with self._lock:
            if activity.state == HELD:
                activity._under_hold = PLAYING
            elif activity.state == PAUSED:
                activity._set(PLAYING)
            else:
                return
            self.on_change()

    def hold(self, activity: Activity, token: object, *, speech: bool = False) -> None:
        with self._lock:
            if activity.state == ENDED:
                return
            self._hold(activity, token, SPEECH if speech else GROUP)
            if speech:
                activity.interruptions += 1
                activity.version += 1
            self.on_change()

    def _hold(self, activity: Activity, token: object, kind: str) -> None:
        if activity.state != HELD:
            activity._under_hold = activity.state
            activity._set(HELD)
        activity._holds[token] = kind

    def recover(self, activity: Activity) -> bool:
        """Hold `activity` as recovering. False if it has ended or already is,
        so only one caller gets to recover it."""
        with self._lock:
            if activity.state == ENDED or RECOVER in activity._holds:
                return False
            self._hold(activity, RECOVER, RECOVER)
            self.on_change()
            return True

    def recovered(self, activity: Activity) -> bool:
        """Release the recovery hold, unless another hold is still there."""
        with self._lock:
            if activity.state == ENDED or set(activity._holds) != {RECOVER}:
                return False
            activity._holds.clear()
            activity._set(activity._under_hold)
            self.on_change()
            return True

    def resume_held(self, activity: Activity) -> None:
        """`resume` of held music, which `unpause` leaves alone: it plays when
        the holds are gone, and an unsent pause is withdrawn."""
        with self._lock:
            if activity.state == HELD:
                activity._under_hold = PLAYING
                activity.unsent_pause = False
                activity.since = None  # the outage is counted from now
                activity.version += 1
                self.on_change()

    def release(self, activity: Activity, token: object) -> None:
        with self._lock:
            activity._holds.pop(token, None)
            if activity.state == HELD and not activity._holds:
                activity._set(activity._under_hold)
            self.on_change()

    def end(self, activity: Activity, reason: Optional[str] = None) -> None:
        with self._lock:
            self._end(activity, reason)

    def _end(self, activity: Activity, reason: Optional[str] = None) -> None:
        if activity.state != ENDED:
            activity.end_reason = reason
        activity._set(ENDED)
        activity.done.set()
        if activity in self._activities:
            self._activities.remove(activity)
            self.on_change()

    def set_members(self, activity: Activity, members: Iterable[str]) -> None:
        with self._lock:
            activity.members = {activity.owner, *members}
            self.on_change()

    def touch(self, activity: Activity) -> None:
        """Something was sent for it: an earlier read says nothing."""
        with self._lock:
            activity.version += 1

    def move(
        self, activity: Activity, owner: str, members: Iterable[str], speaker: Any
    ) -> None:
        """The music went to another coordinator."""
        with self._lock:
            activity.owner, activity.speaker = owner, speaker
            activity.members = {owner, *members}
            activity.version += 1
            self.on_change()

    def containing(self, uid: str) -> list[Activity]:
        """Every live activity, of either layer, that includes `uid`."""
        with self._lock:
            return [a for a in self._activities if uid in a.members]

    def live(self, layer: str = MUSIC) -> list[Activity]:
        with self._lock:
            return [a for a in self._activities if a.layer == layer]

    def on(self, uid: str, layer: str = MUSIC) -> Optional[Activity]:
        """The newest live activity of `layer` that includes `uid`."""
        with self._lock:
            found = [
                a for a in self._activities if a.layer == layer and uid in a.members
            ]
            return max(found, key=lambda a: a.seq, default=None)

    def members_with(self, uid: str) -> set:
        """`uid` and every speaker sharing a live activity with it."""
        with self._lock:
            members = {uid}
            for activity in self._activities:
                if uid in activity.members:
                    members |= activity.members
            return members

    def newer_than(self, uid: str, seq: int, layer: str = MUSIC) -> bool:
        """Whether something started after `seq` is live on `uid`."""
        activity = self.on(uid, layer)
        return activity is not None and activity.seq > seq
