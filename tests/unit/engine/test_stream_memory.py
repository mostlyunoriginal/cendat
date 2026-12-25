"""What a reply holds while it is read as it arrives: a window, and its staged
rows, whatever its length. The table is made piece by piece and never whole."""

import gc
import tracemalloc

from cendat.contracts import Budgets, Reply, RunSettings
from cendat.contracts.transport import UNTHROTTLED
from cendat.engine import Credential
from cendat.engine import attempts as A
from cendat.engine import store as S
from cendat.engine.budget import READ_WINDOW
from cendat.testing import TEST_KEY, ReferenceEngine, Scenario

from .big_tables import header_of, shape

MiB = 1024 * 1024
#: What reading, checking, staging and sealing may take beyond the staged rows,
#: whatever the length of the reply.
WORKING = 4 * MiB


class Flowing:
    """Answers the data request with a table of ``rows`` rows made as it is
    taken in. ``last``: the row it ends with, if any other."""

    def __init__(self, write, rows, last=b""):
        self.write, self.rows, self.last, self.sent = write, rows, last, 0

    def pieces(self, header):
        body, _ = self.write(header, rows=0)
        buf = bytearray(body[:-1])
        for at in range(0, self.rows, 1000):
            some, _ = self.write(header, rows=1000)
            buf += some[some.index(b"]") + 1:-1]
            while len(buf) >= A.PIECE:
                yield bytes(buf[:A.PIECE])
                del buf[:A.PIECE]
        yield bytes(buf + self.last + b"]")

    def send(self, request, context):
        if request.endpoint != "data":
            return Reply(outcome="document", status=200, document={"fips": []})
        receiver = context.decoding.receive(200, ())
        for piece in self.pieces(header_of(request)):
            self.sent += len(piece)
            assert receiver.take(piece) is None
        assert context.decoding.arrived(self.sent)
        return receiver.finish(0.0)

    def on_throttle(self, callback):
        return lambda: None

    def throttle(self, host):
        return UNTHROTTLED

    def close(self):
        pass


def test_a_long_reply_takes_a_window_and_its_rows(monkeypatch):
    beyond = {}
    case, write = shape("short")
    for name, rows in (("small", 60_000), ("large", 240_000)):
        transport = Flowing(write, rows, b',["1"]')
        engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY), transport=transport)
        case.layouts = (None,)
        seen, add = {"most": 0, "held": 0}, S.ProvisionalStore.add

        def adding(self, batch):
            now, peak = tracemalloc.get_traced_memory()
            seen["most"] = max(seen["most"], peak - self.nbytes)
            tracemalloc.reset_peak()
            out = add(self, batch)
            seen["held"] = max(seen["held"], self.nbytes)
            return out

        monkeypatch.setattr(S.ProvisionalStore, "add", adding)
        try:
            plan = engine.plan(case.query)
            gc.collect()
            tracemalloc.start()
            base = tracemalloc.get_traced_memory()[0]
            settings = RunSettings(retries=0, budgets=Budgets(bytes_in_flight=12 * MiB))
            with engine.start(plan, settings=settings).result(timeout=300) as got:
                tracemalloc.stop()
                assert got._account.outstanding() == {}
                assert got[0].n_rows == 0  # its last row is bad, and that is known at its end
                assert transport.sent > rows * 15
            beyond[name] = seen["most"] - base - 8 * rows  # eight bytes a place, until the verdict
            assert seen["held"] > rows, "its rows were staged"
        finally:
            if tracemalloc.is_tracing():
                tracemalloc.stop()
            monkeypatch.undo()
            engine.close()
    assert max(beyond.values()) < WORKING + READ_WINDOW, {k: v / MiB for k, v in beyond.items()}
    assert abs(beyond["large"] - beyond["small"]) < 2 * MiB, {k: v / MiB for k, v in beyond.items()}
