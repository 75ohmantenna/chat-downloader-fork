# SPDX-License-Identifier: MIT

"""Install one retrieval policy for a test and record what it reports."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

from chat_downloader.utils.retrieval_policy import (
    RetrievalLimits,
    RetrievalPolicy,
    install_policy,
)


@contextmanager
def bounded_retrieval(
    *,
    records=1_000,
    received_bytes=1_000_000,
    body_bytes=1_000_000,
    replay_bytes=1_000_000,
    **options,
):
    """Yield the installed policy with its stop reasons and live reports."""
    reasons, observed = [], []
    policy = RetrievalPolicy(
        RetrievalLimits(records, received_bytes, body_bytes, replay_bytes),
        stop=reasons.append,
        observing=observed.append,
        **options,
    )
    install_policy(policy)
    try:
        yield SimpleNamespace(policy=policy, reasons=reasons, observed=observed)
    finally:
        install_policy(None)
