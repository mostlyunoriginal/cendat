"""Fixtures that keep the unit suite fast and offline.

Autouse, for every test under ``tests/unit``:

* ``no_network``: any attempt to open a real internet socket (or to resolve a
  host name: ``getaddrinfo``, ``gethostbyname`` and the other lookups, and
  ``create_connection``) fails the test with a clear message, even if
  cendat's broad error handlers swallow the exception.
* ``no_proxy_settings``: no proxy or certificate-bundle variable from the
  environment, and ``NO_PROXY`` naming the two service hosts.

A test that needs the Census services gives the engine a fake transport:
the fake services of ``cendat.testing`` (see ``tests/unit/helper/conftest.py``)
or the recorded real replies (``tests/unit/helper/recorded.py``).
"""

import socket

import pytest


class NetworkAccessError(BaseException):
    """Raised on a real socket attempt.

    It derives from ``BaseException`` so that ``except Exception`` and
    ``except OSError`` blocks in the code under test cannot swallow it.
    """


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Fail the test on any internet connection or DNS lookup attempt."""
    attempts = []

    def refuse(what):
        attempts.append(what)
        raise NetworkAccessError(
            f"Unit tests must not use the network (attempted {what}). "
            "Give the engine a fake transport (cendat.testing, or the recorded replies)."
        )

    def guarded_connect(sock, address, *args, **kwargs):
        if sock.family == getattr(socket, "AF_UNIX", None):
            return original_connect(sock, address, *args, **kwargs)
        refuse(f"connect to {address!r}")

    def guarded_connect_ex(sock, address, *args, **kwargs):
        if sock.family == getattr(socket, "AF_UNIX", None):
            return original_connect_ex(sock, address, *args, **kwargs)
        refuse(f"connect to {address!r}")

    def guarded_lookup(name):
        def lookup(host, *args, **kwargs):
            refuse(f"DNS lookup of {host!r} ({name})")

        return lookup

    def guarded_create_connection(address, *args, **kwargs):
        refuse(f"connection to {address!r} (create_connection)")

    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    # Every way the standard library resolves a name, on every platform:
    # some resolve without getaddrinfo (on macOS, the proxy-bypass check
    # calls gethostbyname).
    for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr", "getnameinfo"):
        monkeypatch.setattr(socket, name, guarded_lookup(name))
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    yield attempts
    if attempts:
        pytest.fail(f"Network access attempted during the test: {attempts}")


#: The hosts the library sends to: no proxy is used for them in a test.
SERVICE_HOSTS = "api.census.gov,tigerweb.geo.census.gov"
#: The environment variables that would route a request through a proxy or
#: change its certificate checks.
PROXY_AND_BUNDLE_VARIABLES = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy",
                              "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE")


@pytest.fixture(autouse=True)
def no_proxy_settings(monkeypatch):
    """The machine's proxy and certificate settings are not the test's: no
    proxy and no certificate bundle from the environment, and the two
    service hosts bypass any proxy, so ``requests`` never asks the system
    about them (which can resolve a name). A test that sets a proxy or a
    bundle on purpose does so itself."""
    for name in PROXY_AND_BUNDLE_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", SERVICE_HOSTS)
    monkeypatch.setenv("no_proxy", SERVICE_HOSTS)
