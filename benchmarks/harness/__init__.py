"""Support code for the cendat benchmark harness (see ``benchmarks/run.py``).

Modules:

* ``fake_http``: intercepts HTTP at ``requests.adapters.HTTPAdapter.send``, serves
  canned Census API responses, counts requests by endpoint kind and blocks sockets.
* ``generate``: deterministic, API-shaped generated responses and data.
* ``measure``: timing, memory, thread sampling and output capture for one case.
* ``scenarios``: the offline scenarios.
* ``live``: the opt-in live scenarios, API key handling and output scrubbing.

Nothing here imports from ``tests/``; the only files read from the repository are
recorded *metadata* responses under ``tests/unit/fixtures/recorded/``.
"""
