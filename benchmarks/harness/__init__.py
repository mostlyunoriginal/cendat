"""Support code for the cendat benchmark harness (see ``benchmarks/run.py``).

Modules:

* ``fake_http``: intercepts HTTP at ``requests.adapters.HTTPAdapter.send``, serves
  canned Census API responses, counts requests by endpoint kind and blocks sockets.
* ``generate``: deterministic, API-shaped generated responses and data (and the
  few metadata entries the recordings lack, for the 1.0 side's inputs).
* ``measure``: timing, memory, thread sampling and output capture for one case.
* ``api``: chooses the adapter for the importable ``cendat``; ``api_0x`` and
  ``api_1x`` are the adapters (how 0.x and 1.0 build a client, plan, fetch,
  convert and tabulate).
* ``scenarios``: the offline scenarios, written once against the adapter.
* ``pairs``: which 1.0 case ``compare.py`` sets beside which 0.x case, and why.
* ``live``: the opt-in live scenarios, API key handling and output scrubbing.

Nothing here imports from ``tests/``; the only files read from the repository are
recorded *metadata* responses under ``tests/unit/fixtures/recorded/``.
"""
