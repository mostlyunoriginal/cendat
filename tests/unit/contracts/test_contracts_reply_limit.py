"""One limit on one reply: the ceiling a send's context has by default is
the run's default budget for one reply, from one place."""

from cendat.contracts import Budgets, RunSettings
from cendat.contracts.settings import DEFAULT_REPLY_BYTES
from cendat.contracts.transport import SendContext


def test_a_sends_default_ceiling_is_the_default_budget_for_one_reply():
    assert SendContext().max_reply_bytes == Budgets().reply_bytes == DEFAULT_REPLY_BYTES == 64 * 1024 * 1024
    assert SendContext.for_run(RunSettings()).max_reply_bytes == SendContext().max_reply_bytes
