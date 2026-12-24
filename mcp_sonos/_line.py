"""The line announcements wait in.

A pure leaf: no SoCo, nothing from this package. A ticket names the speakers
its announcement would touch, bystanders included (`None`: every speaker, as
for `say(["all"])`). It runs once no running ticket and no earlier waiting one
overlaps it, so overlapping announcements run in arrival order, others run in
parallel, `["all"]` cannot be starved, and two cannot wait on each other.
"""

from __future__ import annotations

import itertools
import threading
from dataclasses import dataclass, field
from typing import Iterable, Optional

MAX_ANNOUNCEMENTS = 8


class LineFull(RuntimeError):
    """Too many announcements are playing or waiting already."""


@dataclass(eq=False)
class Ticket:
    number: int
    speakers: Optional[frozenset]
    running: bool = False
    # What an earlier announcement left for this one to finish.
    carry: list = field(default_factory=list)

    def overlaps(self, other: "Ticket") -> bool:
        if self.speakers is None or other.speakers is None:
            return True
        return bool(self.speakers & other.speakers)


class AnnouncementLine:
    def __init__(self, limit: int = MAX_ANNOUNCEMENTS):
        self._limit = limit
        self._changed = threading.Condition()
        self._numbers = itertools.count(1)
        self._tickets: list[Ticket] = []  # in arrival order

    def check_room(self) -> None:
        with self._changed:
            self._check_room()

    def _check_room(self) -> None:
        if len(self._tickets) >= self._limit:
            raise LineFull(
                f"{self._limit} announcements are already playing or waiting; "
                "try again when one has finished"
            )

    def join(self, speakers: Optional[Iterable[str]]) -> Ticket:
        with self._changed:
            self._check_room()
            ticket = Ticket(
                next(self._numbers),
                None if speakers is None else frozenset(speakers),
            )
            self._tickets.append(ticket)
            return ticket

    def _blocked(self, ticket: Ticket, leaving: Optional[Ticket] = None) -> bool:
        return any(
            (other.running or other.number < ticket.number) and ticket.overlaps(other)
            for other in self._tickets
            if other is not ticket and other is not leaving
        )

    def wait_turn(self, ticket: Ticket) -> None:
        with self._changed:
            self._changed.wait_for(lambda: not self._blocked(ticket))
            ticket.running = True

    def widen(self, ticket: Ticket, speakers: Iterable[str]) -> bool:
        """At the start of a turn: the plan may touch more speakers by now.
        Returns False, with the ticket waiting again, if they are taken."""
        with self._changed:
            if ticket.speakers is not None:
                ticket.speakers |= frozenset(speakers)
            ticket.running = not self._blocked(ticket)
            self._changed.notify_all()
            return ticket.running

    def heir(self, ticket: Ticket, speaker: str) -> Optional[Ticket]:
        """The next announcement waiting for `speaker`, if it can start once
        the running `ticket`, which covers that speaker, leaves. None if
        something else would still hold it back."""
        with self._changed:
            found = next(
                (
                    other
                    for other in self._tickets  # in arrival order
                    if other is not ticket
                    and not other.running
                    and (other.speakers is None or speaker in other.speakers)
                ),
                None,
            )
            if found is None or self._blocked(found, leaving=ticket):
                return None
            return found

    def leave(self, ticket: Ticket) -> None:
        with self._changed:
            if ticket in self._tickets:
                self._tickets.remove(ticket)
            self._changed.notify_all()
