# SPDX-License-Identifier: MIT

"""Optional process-wide ceilings and observations for one bounded retrieval.

The CLI and the Python API never install a policy, and every helper here then
leaves provider behavior unchanged. A process that must bound a whole retrieval
installs one before it creates a downloader. The policy is process-wide because
providers read from threads that do not inherit context variables.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from threading import Lock, RLock
from typing import TYPE_CHECKING
from weakref import WeakSet

from chat_downloader.utils.timed_generator import _PollingCancelled

if TYPE_CHECKING:
    from collections.abc import Callable, Generator


@dataclass(frozen=True, slots=True)
class RetrievalLimits:
    """Ceilings for one retrieval, counted before filtering or deduplication."""

    records: int
    received_bytes: int
    body_bytes: int
    replay_bytes: int


class RetrievalPolicy:
    """Bound provider work and report what the provider has observed.

    ``stop`` receives a fixed reason and must arrange cancellation. A ceiling
    also unwinds the calling thread, so a provider cannot outrun its owner.

    A ceiling and the owner's stop both end the retrieval. What the policy
    reports then stays as it is: provider threads learn of the stop at different
    times, and what they still drop must not look like delivered or lost input.

    An owner whose time is over may not know it yet. ``before_change`` runs before
    each change that a provider reports or counts itself, on the provider's thread
    and without a lock of the policy. The owner can then keep the state in which
    its time ended.
    """

    def __init__(
        self,
        limits: RetrievalLimits,
        *,
        stop: Callable[[str], None],
        live_only: bool = False,
        monitor_statuses: frozenset[str] | None = None,
        observing: Callable[[bool], None] | None = None,
        before_change: Callable[[], None] | None = None,
    ) -> None:
        """Start with no charges, no outstanding work and no known loss."""
        self.limits = limits
        self.live_only = live_only
        self.monitor_statuses = monitor_statuses
        self.records = 0
        self.received_bytes = 0
        self.record_loss = False
        # Whether what the owner receives now belongs to a confirmed live source.
        self.delivering = False
        self._stop = stop
        self._observing = observing
        self._before_change = before_change
        self._outstanding = 0
        self._ended = False
        self._lock = Lock()
        self._observed = False
        self._source: object = None
        self._delivery_source: object = None
        self._lost_sources: WeakSet[object] = WeakSet()
        # The owner may end the retrieval from its ``observing`` function.
        self._source_lock = RLock()

    def changing(self) -> None:
        """Let the owner read the state that a provider is about to change."""
        if self._before_change is not None:
            self._before_change()

    def charge(self, *, records: int = 0, received: int = 0) -> None:
        """Count provider input; stop and unwind when a ceiling is passed."""
        self.changing()
        with self._lock:
            self.records += records
            self.received_bytes += received
            exceeded = (
                self.records > self.limits.records
                or self.received_bytes > self.limits.received_bytes
            )
        if exceeded:
            self.abort("resource_limit")

    def abort(self, reason: str) -> None:
        """Report a fixed reason and unwind the calling provider."""
        # Nothing delivers the input that the provider was working on.
        self.hold()
        self.end()
        self._stop(reason)
        raise _PollingCancelled

    def end(self) -> None:
        """Keep what the policy reports now, whatever its provider still does."""
        with self._source_lock, self._lock:
            self._ended = True

    def observe(
        self, *, active: bool, source: object = None, delivered: bool = True
    ) -> bool:
        """Report a change in whether the provider receives its live source.

        A provider whose threads learn of a lost connection at different times
        names the connection. A confirmation that is still queued from a lost
        connection changes nothing, nor does a late loss of a replaced one.
        If messages from before a loss still wait, ``delivered`` is false. The
        provider then reports the loss again when it has passed them on. That
        ends the delivery unless another connection has been confirmed since.
        Return whether this report agrees with the state that now holds.
        """
        self.changing()
        with self._source_lock:
            if self._ended:
                return False
            if (
                not active
                and delivered
                and (source is None or source is self._delivery_source)
            ):
                self.delivering = False
                self._delivery_source = None
            if source is not None and not active:
                self._lost_sources.add(source)
            stale = (
                source is not None and source in self._lost_sources
                if active
                else source is not self._source
            )
            if stale:
                return False
            self._source = source if active else None
            if active:
                self.delivering = True
                self._delivery_source = source
            if active != self._observed:
                self._observed = active
                if self._observing is not None:
                    self._observing(active)
            return True

    def hold(self, count: int = 1) -> None:
        """Add accepted input whose delivery has not been decided."""
        self.changing()
        with self._lock:
            if not self._ended:
                self._outstanding += count

    def release(self, count: int = 1) -> None:
        """Remove input after the consumer has come back for more."""
        self.changing()
        with self._lock:
            if not self._ended:
                self._outstanding -= count

    def lose(self) -> None:
        """Remember that input was dropped and cannot be recovered."""
        self.changing()
        with self._lock:
            self.record_loss = self.record_loss or not self._ended

    @property
    def caught_up(self) -> bool:
        """Whether every accepted input has reached its delivery decision."""
        with self._lock:
            return self._outstanding == 0


_active: RetrievalPolicy | None = None


def install_policy(policy: RetrievalPolicy | None) -> None:
    """Select the policy for this process; None restores ordinary behavior."""
    global _active  # noqa: PLW0603 — provider threads must share one policy
    _active = policy


def active_policy() -> RetrievalPolicy | None:
    """Return the installed policy, if any."""
    return _active


def charge(*, records: int = 0, received: int = 0) -> None:
    """Charge provider input when a policy is installed."""
    if _active is not None:
        _active.charge(records=records, received=received)


class BodyMeter:
    """Charge one HTTP response at the larger of its received and decoded sizes.

    What arrives is charged before anything can reject it, so a response that
    fails or takes too long counts as well. It also has a ceiling of its own.
    """

    def __init__(self) -> None:
        """Start without a charge."""
        self._policy = _active
        self._received = self._decoded = self._charged = 0

    def add(self, *, received: int = 0, decoded: int = 0) -> None:
        """Charge what this part adds to the size of the response."""
        policy = self._policy
        if policy is None:
            return
        self._received += received
        self._decoded += decoded
        due = max(self._received, self._decoded) - self._charged
        self._charged += due
        policy.charge(received=due)
        if self._charged > policy.limits.body_bytes:
            policy.abort("resource_limit")


def stop_at_limit() -> None:
    """Treat a provider's own resource limit like a ceiling of the policy.

    Without a policy this returns, and the provider raises its error. That error
    can lead to a fallback or a reconnect, which would hide the limit.
    """
    if _active is not None:
        _active.abort("resource_limit")


def live_only() -> bool:
    """Whether history from before the live source must not be emitted."""
    return _active is not None and _active.live_only


def counting() -> None:
    """Call this before one of the provider's own live counters changes.

    The owner may read them as well, for example to find missed messages.
    """
    if _active is not None:
        _active.changing()


def report_loss() -> None:
    """Record that provider input was dropped and cannot be recovered."""
    if _active is not None:
        _active.lose()


def end_retrieval() -> None:
    """Keep the present report; call this before any thread can see the stop."""
    if _active is not None:
        _active.end()


def loss_reporter() -> Callable[[], None] | None:
    """Return ``report_loss``, or None if no policy makes a check worthwhile."""
    return None if _active is None else report_loss


def observe_live(
    *, active: bool, source: object = None, delivered: bool = True
) -> bool:
    """Report the state of the provider's live source, if a policy accepts it."""
    return _active is not None and _active.observe(
        active=active, source=source, delivered=delivered
    )


def hold_delivery(count: int = 1) -> None:
    """Mark accepted input as outstanding."""
    if _active is not None:
        _active.hold(count)


def release_delivery(count: int = 1) -> None:
    """Mark outstanding input as decided."""
    if _active is not None:
        _active.release(count)


@contextmanager
def outstanding_delivery(*, accepted: bool = True) -> Generator[None]:
    """Keep one batch of a live source outstanding until its consumer comes back.

    A provider error ends the source and loses the rest of an accepted batch. A
    batch that is only requested is outstanding too, but cannot be lost. If the
    owner stops the consumer, the batch stays outstanding.
    """
    hold_delivery()
    try:
        yield
    except Exception:
        observe_live(active=False)
        if accepted:
            report_loss()
        release_delivery()
        raise
    release_delivery()


class DeliveryHold:
    """The input of one source, outstanding until any owning thread settles it.

    Input can end inside a message. It then stays outstanding until the rest of
    the message arrives, or until its connection is abandoned.
    """

    def __init__(self) -> None:
        """Start without a held input."""
        self._held = self._input = self._unfinished = self._ending = False
        self._lock = Lock()

    def take(self, *, unfinished: bool = False) -> None:
        """Hold arriving input, unless an earlier part of it is already held."""
        with self._lock:
            self._input, self._unfinished = True, unfinished
            self._hold()

    def take_end(self) -> None:
        """Hold the end of the source until the source is abandoned.

        It completes no unfinished message, and can itself arrive in parts.
        """
        with self._lock:
            self._ending = True
            self._hold()

    def _hold(self) -> None:
        if not self._held:
            self._held = True
            hold_delivery()

    def adopt(self) -> None:
        """Take over an input that another owner already counted."""
        with self._lock:
            self._held = self._input = True

    def settle(self) -> None:
        """Release held input that is complete and was not released before."""
        with self._lock:
            self._input = self._unfinished
            settled = self._held and not (self._unfinished or self._ending)
            if settled:
                self._held = False
        if settled:
            release_delivery()

    def abandon(self, *, failed: bool = False) -> None:
        """Release the input of a source that ended.

        A lost connection loses an unfinished message. ``failed`` means that an
        error interrupted the delivery, which loses complete input as well. The
        end of a source is no input that could be lost.
        """
        with self._lock:
            lost = self._unfinished or (self._input and failed)
            self._unfinished = self._ending = False
        if lost:
            report_loss()
        self.settle()


def replay_byte_limit(default: int) -> int:
    """Return the replay buffer ceiling for this process."""
    return default if _active is None else min(default, _active.limits.replay_bytes)


def stream_resolved(status: str | None) -> None:
    """Stop when a discovered stream cannot be monitored."""
    if (
        _active is not None
        and _active.monitor_statuses is not None
        and status not in _active.monitor_statuses
    ):
        _active.abort("not_live")
