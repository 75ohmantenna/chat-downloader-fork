# SPDX-License-Identifier: MIT

"""Process-wide retrieval ceilings and their inactive defaults."""

from __future__ import annotations

from threading import Thread

import pytest

from chat_downloader.sites._live_iterator import LiveIterator
from chat_downloader.utils import retrieval_policy as rp
from chat_downloader.utils.timed_generator import _PollingCancelled
from tests.policy_helpers import bounded_retrieval


def test_helpers_change_nothing_without_a_policy():
    assert rp.active_policy() is None
    rp.charge(records=10**9, received=10**12)
    rp.report_loss()
    assert not rp.observe_live(active=True)
    rp.stream_resolved("post_live")
    hold = rp.DeliveryHold()
    hold.take()
    hold.settle()
    with rp.outstanding_delivery():
        rp.BodyMeter().add(received=10**12, decoded=10**12)
    rp.stop_at_limit()
    assert not rp.live_only()
    assert rp.replay_byte_limit(7) == 7


@pytest.mark.parametrize("kind", ["records", "received"])
def test_passing_a_ceiling_reports_once_per_call_and_unwinds(kind):
    with bounded_retrieval(records=5, received_bytes=5) as bounded:
        rp.charge(**{kind: 5})
        assert bounded.reasons == []
        with pytest.raises(_PollingCancelled):
            rp.charge(**{kind: 1})
        assert bounded.reasons == ["resource_limit"]


def test_charges_from_several_threads_are_exact():
    with bounded_retrieval(records=10**6, received_bytes=10**6) as bounded:

        def work():
            for _ in range(2_000):
                rp.charge(records=1, received=3)

        threads = [Thread(target=work) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert bounded.policy.records == 16_000
        assert bounded.policy.received_bytes == 48_000


def test_one_body_has_its_own_ceiling():
    with bounded_retrieval(body_bytes=4) as bounded:
        rp.BodyMeter().add(received=4)
        meter = rp.BodyMeter()
        meter.add(decoded=4)
        with pytest.raises(_PollingCancelled):
            meter.add(decoded=1)
        assert bounded.policy.received_bytes == 9
        assert bounded.reasons == ["resource_limit"]


def test_a_body_counts_at_the_larger_of_its_two_sizes():
    with bounded_retrieval() as bounded:
        meter = rp.BodyMeter()
        charged = []
        for part in ({"received": 5}, {"decoded": 3}, {"decoded": 9}, {"received": 6}):
            meter.add(**part)
            charged.append(bounded.policy.received_bytes)
        assert charged == [5, 5, 12, 12]


def test_a_limit_of_the_provider_ends_the_retrieval_like_a_ceiling():
    with bounded_retrieval() as bounded:
        with pytest.raises(_PollingCancelled):
            rp.stop_at_limit()
        assert bounded.reasons == ["resource_limit"]
        assert not bounded.policy.caught_up


def test_the_end_of_a_source_stays_outstanding_until_it_is_abandoned():
    with bounded_retrieval() as bounded:
        policy, hold = bounded.policy, rp.DeliveryHold()
        for unfinished in (False, True):
            if unfinished:
                hold.take(unfinished=True)
            hold.take_end()
            hold.settle()
            assert not policy.caught_up
            hold.abandon()
            assert policy.caught_up
            assert policy.record_loss is unfinished
        # The next source starts afresh.
        hold.take()
        hold.settle()
        assert policy.caught_up


def test_outstanding_input_settles_once_from_any_owner():
    with bounded_retrieval() as bounded:
        policy, hold = bounded.policy, rp.DeliveryHold()
        assert policy.caught_up
        hold.take()
        assert not policy.caught_up
        hold.settle()
        hold.settle()
        assert policy.caught_up
        rp.hold_delivery()
        hold.adopt()
        assert not policy.caught_up
        hold.settle()
        assert policy.caught_up
        with rp.outstanding_delivery():
            assert not policy.caught_up
        assert policy.caught_up


@pytest.mark.parametrize("status", ["live", "upcoming"])
def test_a_discovered_stream_with_open_chat_continues(status):
    with bounded_retrieval(monitor_statuses=frozenset({"live", "upcoming"})) as bounded:
        rp.stream_resolved(status)
        assert bounded.reasons == []


@pytest.mark.parametrize("status", ["post_live", "past", None])
def test_a_discovered_stream_without_open_chat_stops(status):
    with (
        bounded_retrieval(monitor_statuses=frozenset({"live"})) as bounded,
        pytest.raises(_PollingCancelled),
    ):
        rp.stream_resolved(status)
    assert bounded.reasons == ["not_live"]


def test_live_reports_and_limits_reach_the_owner():
    with bounded_retrieval(replay_bytes=10, live_only=True) as bounded:
        rp.observe_live(active=True)
        rp.observe_live(active=False)
        rp.report_loss()
        assert bounded.observed == [True, False]
        assert bounded.policy.record_loss
        assert rp.live_only()
        assert rp.replay_byte_limit(100) == 10
        assert rp.replay_byte_limit(3) == 3
    with bounded_retrieval() as bounded:
        rp.stream_resolved("past")
        assert bounded.reasons == []


def test_observation_follows_the_connection_that_provides_it():
    class Connection:
        pass

    old, new = Connection(), Connection()
    with bounded_retrieval() as bounded:
        rp.observe_live(active=False, source=old)
        assert not rp.observe_live(active=True, source=old)
        assert bounded.observed == []
        for _ in range(2):
            assert rp.observe_live(active=True, source=new)
        rp.observe_live(active=False, source=old)
        assert bounded.observed == [True]
        rp.observe_live(active=False, source=new)
        rp.observe_live(active=True, source=new)
        assert bounded.observed == [True, False]
        newer, newest = Connection(), Connection()
        rp.observe_live(active=True, source=newer)
        rp.observe_live(active=True, source=newest)
        rp.observe_live(active=False, source=newer)
        assert bounded.observed == [True, False, True]
        rp.observe_live(active=False, source=newest)
        bounded.observed.clear()
        # Providers with a single thread need not name a connection.
        rp.observe_live(active=True)
        rp.observe_live(active=False)
        assert bounded.observed == [True, False]


def test_messages_belong_to_a_source_until_its_loss_was_delivered():
    class Connection:
        pass

    old, new = Connection(), Connection()
    with bounded_retrieval() as bounded:
        policy = bounded.policy
        assert not policy.delivering
        rp.observe_live(active=True, source=old)
        assert policy.delivering
        # A reader knows of the loss before the consumer has taken all messages.
        rp.observe_live(active=False, source=old, delivered=False)
        assert bounded.observed == [True, False]
        assert policy.delivering
        rp.observe_live(active=False, source=old)
        assert not policy.delivering
        rp.observe_live(active=True, source=old)
        assert not policy.delivering
        rp.observe_live(active=True, source=new)
        # A reader of the old connection can be late.
        rp.observe_live(active=False, source=old, delivered=False)
        assert policy.delivering
        assert bounded.observed == [True, False, True]
        # So can its owner. The messages come from the new connection now.
        assert not rp.observe_live(active=False, source=old)
        assert policy.delivering
        newest = Connection()
        rp.observe_live(active=True, source=newest)
        assert not rp.observe_live(active=False, source=new)
        assert policy.delivering
        assert bounded.observed == [True, False, True]
        rp.observe_live(active=False, source=newest, delivered=False)
        assert policy.delivering
        rp.observe_live(active=False, source=newest)
        assert not policy.delivering
        # A provider error ends whatever source there is.
        last = Connection()
        rp.observe_live(active=True, source=last)
        rp.observe_live(active=False)
        assert not policy.delivering
        new = Connection()
        rp.observe_live(active=True, source=new)
        policy.end()
        rp.observe_live(active=False, source=new)
        assert policy.delivering


def test_a_failed_batch_is_lost_but_a_stopped_one_stays_outstanding():
    with bounded_retrieval() as bounded:
        with pytest.raises(ValueError, match="broken"), rp.outstanding_delivery():
            raise ValueError("broken")
        assert bounded.policy.caught_up
        assert bounded.policy.record_loss
        bounded.policy.record_loss = False
        with (
            pytest.raises(ValueError, match="refused"),
            rp.outstanding_delivery(accepted=False),
        ):
            assert not bounded.policy.caught_up
            raise ValueError("refused")
        assert bounded.policy.caught_up
        assert not bounded.policy.record_loss
    for stop in (_PollingCancelled, GeneratorExit):
        with bounded_retrieval() as bounded:
            with pytest.raises(stop), rp.outstanding_delivery():
                raise stop
            assert not bounded.policy.caught_up
            assert not bounded.policy.record_loss


def test_an_unfinished_message_stays_outstanding_until_it_is_abandoned():
    with bounded_retrieval() as bounded:
        policy, hold = bounded.policy, rp.DeliveryHold()
        for _ in range(2):
            hold.take(unfinished=True)
            hold.settle()
            assert not policy.caught_up
        hold.take()
        hold.settle()
        assert policy.caught_up
        hold.take()
        hold.abandon()
        assert policy.caught_up
        assert not policy.record_loss
        hold.take(unfinished=True)
        hold.abandon()
        assert policy.caught_up
        assert policy.record_loss


def test_a_failed_delivery_loses_complete_input():
    with bounded_retrieval() as bounded:
        hold = rp.DeliveryHold()
        hold.abandon(failed=True)
        assert not bounded.policy.record_loss
        hold.take()
        hold.abandon(failed=True)
        assert bounded.policy.caught_up
        assert bounded.policy.record_loss


@pytest.mark.parametrize("outstanding", [0, 1])
@pytest.mark.parametrize("lost", [False, True])
def test_nothing_changes_the_report_after_the_end(outstanding, lost):
    with bounded_retrieval() as bounded:
        policy = bounded.policy
        rp.observe_live(active=True)
        rp.hold_delivery(outstanding)
        if lost:
            rp.report_loss()
        rp.end_retrieval()
        rp.hold_delivery()
        rp.release_delivery(outstanding)
        rp.report_loss()
        assert not rp.observe_live(active=False)
        assert bounded.observed == [True]
        assert policy.caught_up is not bool(outstanding)
        assert policy.record_loss is lost


@pytest.mark.parametrize(
    "change",
    [
        lambda: rp.charge(records=1),
        rp.hold_delivery,
        rp.release_delivery,
        rp.report_loss,
        lambda: rp.observe_live(active=True),
    ],
)
def test_the_owner_sees_the_state_before_each_change(change):
    """No lock is held, so the owner's other threads can go on meanwhile."""
    states = []

    def read():
        with policy._source_lock:
            states.append(
                (
                    policy.records,
                    policy.caught_up,
                    policy.record_loss,
                    policy.delivering,
                )
            )

    def before_change():
        reader = Thread(target=read, daemon=True)
        reader.start()
        reader.join(5)

    with bounded_retrieval(before_change=before_change) as bounded:
        policy = bounded.policy
        change()
        assert states == [(0, True, False, False)]
        read()
        assert states[1] != states[0]


def test_a_ceiling_ends_the_retrieval_with_outstanding_input():
    with bounded_retrieval(records=1) as bounded:
        states = []
        bounded.policy._stop = lambda _reason: states.append(bounded.policy.caught_up)
        for _ in range(2):
            with pytest.raises(_PollingCancelled):
                rp.charge(records=2)
        rp.release_delivery()
        assert states == [False, False]
        assert not bounded.policy.caught_up
        assert not bounded.policy.record_loss


def test_ending_a_retrieval_without_a_policy_does_nothing():
    rp.end_retrieval()
    assert rp.active_policy() is None


@pytest.mark.parametrize("stops", [LiveIterator.request_stop, None])
def test_the_owner_can_stop_while_it_learns_of_an_observation(stops):
    """Another thread reports the source, and the owner's answer ends all of it."""
    accepted = []

    def observing(_active):
        stops(messages) if stops else policy.end()

    messages = LiveIterator()
    policy = rp.RetrievalPolicy(
        rp.RetrievalLimits(1, 1, 1, 1), stop=print, observing=observing
    )
    rp.install_policy(policy)
    try:
        report = Thread(
            target=lambda: accepted.append(policy.observe(active=True)), daemon=True
        )
        report.start()
        report.join(5)
        assert not report.is_alive()
        assert accepted == [True]
        assert not policy.observe(active=False)
    finally:
        rp.install_policy(None)


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("delivered", [False, True])
def test_the_end_of_a_source_is_no_input(failed, delivered):
    with bounded_retrieval() as bounded:
        hold = rp.DeliveryHold()
        hold.take()
        hold.take_end()
        if delivered:
            hold.settle()
        assert not bounded.policy.caught_up
        hold.abandon(failed=failed)
        assert bounded.policy.caught_up
        assert bounded.policy.record_loss is (failed and not delivered)


def test_observation_reports_are_optional():
    policy = rp.RetrievalPolicy(rp.RetrievalLimits(1, 1, 1, 1), stop=print)
    policy.observe(active=True)
