"""``settings.json``: the app's settings. No Qt imports.

Limits on requests and tries, appearance, what opens at start, the library
location, thresholds, and data and map defaults. Every member is optional
in the file (a missing one takes its default); a member of the wrong type
or out of range takes its default too, and is reported
(:class:`SettingsRead`), so one bad value does not lose the rest; members
this version does not know are ignored. The whole file is refused only when
it cannot be parsed, is too large, is from a newer version of the app, or
carries the member described next.

**No setting can turn off certificate checking.** There is no such member,
and a file that carries a member whose name speaks of certificates,
TLS/SSL, verification or insecurity, at any depth, is refused: such a
member could only have been put there to weaken the connection, and the
app does not guess what was meant.
"""

from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass, field
from typing import Any

from . import atomic
from .guard import KeyGuard
from .jsonfile import Fields, StoreError, check_schema, encode, read_document

SCHEMA = 1
MAX_BYTES = 64 * 1024
_FORBIDDEN = re.compile(r"cert|ssl|tls|verif|insecure|ca_?bundle", re.IGNORECASE)

APPEARANCES = ("system", "light", "dark")
STARTS = ("session", "home")
HEADERS = ("labels", "identifiers")
CLASSIFICATIONS = ("quantiles", "equal", "natural", "manual")
BASEMAPS = ("on", "off", "muted")
LEGENDS = ("right", "left", "top", "bottom", "none")


@dataclass(frozen=True)
class MapDefaults:
    classification: str = "quantiles"
    classes: int = 5
    ramp: str = "blues"
    shared_breaks: bool = True
    labels: bool = False
    basemap: str = "muted"
    legend: str = "right"

    def __post_init__(self) -> None:
        _check(self.classification in CLASSIFICATIONS, "map classification")
        _check(_int_in(self.classes, 2, 12), "number of map classes")
        _check(isinstance(self.ramp, str) and 0 < len(self.ramp) <= 64, "map colour ramp")
        _check(isinstance(self.shared_breaks, bool) and isinstance(self.labels, bool), "map options")
        _check(self.basemap in BASEMAPS, "basemap")
        _check(self.legend in LEGENDS, "legend position")


@dataclass(frozen=True)
class Settings:
    requests_in_flight: int = 32
    retries_per_request: int = 3
    appearance: str = "system"
    open_at_start: str = "session"
    library_location: str | None = None
    large_result_bytes: int = 500 * 1000 * 1000
    cleanup_after_days: int = 180
    headers: str = "labels"
    attributes: bool = False
    map: MapDefaults = field(default_factory=MapDefaults)

    def __post_init__(self) -> None:
        _check(_int_in(self.requests_in_flight, 1, 256), "requests in flight (1 to 256)")
        _check(_int_in(self.retries_per_request, 0, 10), "retries per request (0 to 10)")
        _check(self.appearance in APPEARANCES, "appearance")
        _check(self.open_at_start in STARTS, "what opens at start")
        _check(self.library_location is None or (isinstance(self.library_location, str)
                                                 and 0 < len(self.library_location) <= 1024
                                                 and os.path.isabs(self.library_location)
                                                 and "\0" not in self.library_location), "library location")
        _check(_int_in(self.large_result_bytes, 1_000_000, 10**13), "large-result threshold")
        _check(_int_in(self.cleanup_after_days, 1, 3650), "clean-up age")
        _check(self.headers in HEADERS, "column headers")
        _check(isinstance(self.attributes, bool), "attributes")
        _check(isinstance(self.map, MapDefaults), "map defaults")

    def to_json(self) -> dict:
        return {"schema": SCHEMA, **asdict(self)}


def _int_in(value: Any, low: int, high: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def _check(ok: bool, what: str) -> None:
    if not ok:
        raise ValueError(f"the {what} setting is out of range")


def _forbidden(value: Any, where: str) -> str | None:
    if isinstance(value, dict):
        for key, item in value.items():
            if _FORBIDDEN.search(key):
                return f"{where}{key}"
            found = _forbidden(item, f"{where}{key}.")
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _forbidden(item, where)
            if found:
                return found
    return None


@dataclass(frozen=True)
class SettingsRead:
    """Settings as read, and the members that took their default because
    their value was of the wrong type or out of range (messages the app can
    show once)."""

    settings: Settings
    problems: tuple[str, ...] = ()


def _absolute(value: Any) -> Any:
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > 1024 or "\0" in value or not os.path.isabs(value):
        raise ValueError
    return value


def from_json(document: dict, path: Any = None) -> SettingsRead:
    """Settings from a parsed file. Refused whole (``StoreError``) only for a
    schema this version cannot read or a member named like a certificate,
    TLS or verification switch; any other bad member takes its default and
    is reported."""
    document = check_schema(document, current=SCHEMA, what="settings file", path=path)
    member = _forbidden(document, "")
    if member:
        raise StoreError(
            f"The settings file holds {member!r}, which would change how connections are checked. The app always checks "
            "certificates and has no such setting; remove that member (or delete the settings file) to start.",
            path=path,
            code="damaged",
        )
    problems: list[str] = []

    def take(read: Any, default: Any, label: str) -> Any:
        try:
            return read()
        except StoreError as exc:
            problems.append(f"{exc.message.replace('; the file is damaged.', '')}; the default ({default!r}) is used.")
            return default
        except ValueError:
            problems.append(f"In the settings file, {label!r} is not usable; the default ({default!r}) is used.")
            return default

    f = Fields(document, "the settings file", path)
    d = Settings()
    dm = MapDefaults()
    raw_map = take(lambda: f.json_object("map", max_bytes=4096, default={}), {}, "map")
    m = Fields(raw_map, "the map defaults of the settings file", path)
    map_defaults = MapDefaults(
        classification=take(lambda: m.choice("classification", CLASSIFICATIONS, default=dm.classification),
                            dm.classification, "map.classification"),
        classes=take(lambda: m.integer("classes", low=2, high=12, default=dm.classes), dm.classes, "map.classes"),
        ramp=take(lambda: m.text("ramp", max_chars=64, default=dm.ramp, allow_empty=False), dm.ramp, "map.ramp"),
        shared_breaks=take(lambda: m.boolean("shared_breaks", default=dm.shared_breaks), dm.shared_breaks,
                           "map.shared_breaks"),
        labels=take(lambda: m.boolean("labels", default=dm.labels), dm.labels, "map.labels"),
        basemap=take(lambda: m.choice("basemap", BASEMAPS, default=dm.basemap), dm.basemap, "map.basemap"),
        legend=take(lambda: m.choice("legend", LEGENDS, default=dm.legend), dm.legend, "map.legend"),
    )
    settings = Settings(
        requests_in_flight=take(lambda: f.integer("requests_in_flight", low=1, high=256, default=d.requests_in_flight),
                                d.requests_in_flight, "requests_in_flight"),
        retries_per_request=take(lambda: f.integer("retries_per_request", low=0, high=10, default=d.retries_per_request),
                                 d.retries_per_request, "retries_per_request"),
        appearance=take(lambda: f.choice("appearance", APPEARANCES, default=d.appearance), d.appearance, "appearance"),
        open_at_start=take(lambda: f.choice("open_at_start", STARTS, default=d.open_at_start), d.open_at_start,
                           "open_at_start"),
        library_location=take(lambda: f.custom("library_location", _absolute, "the full path of a folder, or null",
                                               default=None), None, "library_location"),
        large_result_bytes=take(lambda: f.integer("large_result_bytes", low=1_000_000, high=10**13,
                                                  default=d.large_result_bytes), d.large_result_bytes, "large_result_bytes"),
        cleanup_after_days=take(lambda: f.integer("cleanup_after_days", low=1, high=3650, default=d.cleanup_after_days),
                                d.cleanup_after_days, "cleanup_after_days"),
        headers=take(lambda: f.choice("headers", HEADERS, default=d.headers), d.headers, "headers"),
        attributes=take(lambda: f.boolean("attributes", default=d.attributes), d.attributes, "attributes"),
        map=map_defaults,
    )
    return SettingsRead(settings, tuple(problems))


def read_settings(path: Any) -> SettingsRead:
    """The settings in ``path`` with the problems found (defaults when there
    is no file). ``StoreError`` when the file cannot be used at all: it
    cannot be parsed, is too large, is from a newer version of the app, or
    carries a certificate, TLS or verification switch."""
    document = read_document(path, limit=MAX_BYTES, what="settings file")
    if document is None:
        return SettingsRead(Settings())
    return from_json(document, path)


def load_settings(path: Any) -> Settings:
    """:func:`read_settings` without the list of problems."""
    return read_settings(path).settings


def save_settings(path: Any, settings: Settings, guard: KeyGuard, *, ops: atomic.Ops | None = None) -> None:
    if not isinstance(settings, Settings):
        raise TypeError("save_settings takes a Settings value")
    data = encode(settings.to_json())
    guard.check(data, "settings file", path)
    atomic.write_file(path, data, what="settings file", ops=ops)


__all__ = ["MapDefaults", "Settings", "SettingsRead", "load_settings", "read_settings", "save_settings"]
