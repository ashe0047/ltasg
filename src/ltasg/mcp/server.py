"""MCP server exposing a curated, read-only slice of the LTA DataMall SDK.

Run with ``ltasg-mcp`` (needs ``pip install 'ltasg[mcp]'`` and ``LTA_API_KEY``).

FastMCP is imported lazily inside :func:`build_server` and :func:`main` so that
this module can always be imported, which lets the ``ltasg-mcp`` entry point
print an install hint instead of a traceback when FastMCP is missing.

Design notes:

* One shared :class:`~ltasg.api.LTADataMall` client (one HTTP session) is
  created in the server lifespan and injected into the Bus/Train/Taxi/Traffic/
  Other wrappers, then closed on shutdown.
* Tools are task-shaped ("buses due at this stop", "taxis near me"), not 1:1
  endpoint wrappers, and every tool is read-only.
* Outputs are trimmed to the fields an LLM needs and capped in size.
* Upstream failures are turned into short, actionable error messages.
"""

import argparse
import asyncio
import contextlib
import hmac
import ipaddress
import json
import math
import os
import re
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from functools import wraps
from typing import Annotated, Any, Literal

from aiohttp import ClientError

from ltasg import __version__
from ltasg.api import LTADataMall, LTADataMallHTTPError
from ltasg.constants import DEFAULT_BASE_URL
from ltasg.other import Other
from ltasg.traffic import Traffic
from ltasg.transport.bus import Bus
from ltasg.transport.taxi import Taxi
from ltasg.transport.train import Train

API_KEY_ENV_VAR = "LTA_API_KEY"
INSTALL_HINT = (
    "The ltasg MCP server needs FastMCP, which is an optional dependency.\n"
    "Install it with:  pip install 'ltasg[mcp]'"
)

#: Bus stops barely change; cache the full list (11+ paginated calls) for a day.
BUS_STOPS_TTL_SECONDS = 24 * 60 * 60
BUS_STOPS_RETRY_SECONDS = 60.0  # pause after a failed stop-list refresh

TRAIN_LINES = ("EWL", "NSL", "NEL", "CCL", "DTL", "TEL", "CGL", "BPL", "SLRT", "PLRT")

#: Optional bearer token for the HTTP transport (required off loopback).
TOKEN_ENV_VAR = "LTASG_MCP_TOKEN"
MIN_TOKEN_LENGTH = 16

#: Singapore has no DST, so a fixed offset avoids a tzdata dependency.
SGT = timezone(timedelta(hours=8), "SGT")
#: DataMall reports at most this many upcoming buses per service.
_BUS_SLOTS = ("NextBus", "NextBus2", "NextBus3")
PLAN_MAX_OPTIONS = 8
_TIME_RE = re.compile(r"^(\d{1,2}):?(\d{2})$")

_CROWD_LEVELS = {"l": "low", "m": "moderate", "h": "high"}
_BUS_LOAD = {
    "SEA": "seats available",
    "SDA": "standing available",
    "LSD": "limited standing",
}
_BUS_TYPE = {"SD": "single deck", "DD": "double deck", "BD": "bendy"}
#: Hard ceiling for any tool result (UTF-8 JSON bytes). Keeps responses small
#: enough for an LLM context regardless of how large upstream datasets grow.
MAX_RESPONSE_BYTES = 20_000

#: EV connector status codes observed from LTA (0 and 1); other codes pass through.
_EV_STATUS = {"1": "available", "0": "occupied"}
_LOT_TYPES = {"C": "car", "Y": "motorcycle", "H": "heavy vehicle"}


# ----------------------------------------------------------------------
# Pure helpers (no FastMCP needed)
# ----------------------------------------------------------------------


class InputError(ValueError):
    """Invalid tool input; the message is shown to the caller verbatim."""


def _now() -> datetime:
    """Current time (UTC, aware). Isolated so tests can freeze it."""
    return datetime.now(UTC)


def describe_error(exc: BaseException) -> str | None:
    """Return a caller-friendly message for known upstream failures, else ``None``."""
    if isinstance(exc, LTADataMallHTTPError):
        s = exc.status
        if s in (401, 403):
            return (
                f"LTA DataMall rejected the API key (HTTP {s}). "
                f"Check that {API_KEY_ENV_VAR} is a valid DataMall AccountKey."
            )
        if s == 404:
            return f"LTA DataMall endpoint '{exc.endpoint}' was not found (HTTP 404)."
        if s == 429:
            return "LTA DataMall rate limit reached (HTTP 429). Retry shortly."
        if s >= 500:
            return f"LTA DataMall is having problems (HTTP {s}). Try again later."
        return f"LTA DataMall returned HTTP {s} for '{exc.endpoint}'."
    if isinstance(exc, TimeoutError):
        return "Request to LTA DataMall timed out. Try again."
    if isinstance(exc, ClientError):
        return f"Could not reach LTA DataMall ({type(exc).__name__}). Try again."
    return None


def pick(record: dict[str, Any], keys: Sequence[str]) -> dict[str, Any]:
    """Keep only ``keys`` present in ``record`` (empty strings/None dropped)."""
    return {k: record[k] for k in keys if record.get(k) not in (None, "")}


def clean_text(value: str | None, name: str, *, required: bool = False) -> str | None:
    """Strip ``value``; blank counts as missing.

    A whitespace-only string is truthy, so it would otherwise slip past
    ``if value`` checks and turn into "match everything" upstream.
    """
    text = (value or "").strip()
    if text:
        return text
    if required:
        raise InputError(f"{name} must not be blank.")
    return None


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6_371_000 * math.asin(math.sqrt(a))


def _to_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _record_point(rec: dict[str, Any]) -> tuple[float, float] | None:
    lat, lon = _to_float(rec.get("Latitude")), _to_float(rec.get("Longitude"))
    if lat is None or lon is None:
        return None
    return lat, lon


def nearest(
    records: Sequence[dict[str, Any]],
    lat: float,
    lon: float,
    radius_km: float,
    point: Callable[[dict[str, Any]], tuple[float, float] | None] = _record_point,
) -> list[tuple[float, dict[str, Any]]]:
    """Records within ``radius_km`` of (lat, lon) as ``(metres, record)``."""
    out: list[tuple[float, dict[str, Any]]] = []
    for rec in records:
        p = point(rec)
        if p is None:
            continue
        d = haversine_m(lat, lon, p[0], p[1])
        if d <= radius_km * 1000:
            out.append((d, rec))
    out.sort(key=lambda t: t[0])
    return out


def _check_coords(lat: float, long: float) -> None:
    # Singapore is ~1.1-1.5N, 103.6-104.1E. Loose bounds catch swapped/garbage input.
    if not (1.0 <= lat <= 1.6 and 103.5 <= long <= 104.2):
        raise InputError(
            f"({lat}, {long}) is outside Singapore "
            "(expected lat ~1.2-1.5, long ~103.6-104.1)."
        )


def _check_bus_stop_code(code: str) -> str:
    code = str(code).strip()
    if not (code.isdigit() and len(code) == 5):
        raise InputError(
            f"bus_stop_code must be 5 digits (e.g. '83139'), got {code!r}."
        )
    return code


def _parse_arrival(eta: Any) -> datetime | None:
    """Aware ISO timestamp as Singapore time; ``None`` if empty/naive/invalid."""
    if not eta:
        return None
    try:
        dt = datetime.fromisoformat(str(eta))
    except ValueError:
        return None
    return dt.astimezone(SGT) if dt.tzinfo else None


def _minutes_until(eta: str, now: datetime) -> int | None:
    when = _parse_arrival(eta)
    if when is None:
        return None
    return max(0, round((when - now).total_seconds() / 60))


def trim_bus_arrivals(services: list[dict[str, Any]], now: datetime) -> list[dict]:
    """Per service: up to three upcoming buses with minutes-away and crowding."""
    result = []
    for svc in services:
        buses = []
        for slot in ("NextBus", "NextBus2", "NextBus3"):
            bus = svc.get(slot) or {}
            eta = bus.get("EstimatedArrival")
            if not eta:
                continue
            item: dict[str, Any] = {
                "minutes": _minutes_until(eta, now),
                "estimated_arrival": eta,
            }
            if bus.get("Load"):
                item["load"] = _BUS_LOAD.get(bus["Load"], bus["Load"])
            if bus.get("Type"):
                item["type"] = _BUS_TYPE.get(bus["Type"], bus["Type"])
            item["wheelchair_accessible"] = bus.get("Feature") == "WAB"
            buses.append(item)
        result.append(
            {
                "service": svc.get("ServiceNo"),
                "operator": svc.get("Operator"),
                "next_buses": buses,
            }
        )
    return result


def _json_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


def enforce_size(result: dict[str, Any], max_bytes: int = MAX_RESPONSE_BYTES) -> dict:
    """Shrink ``result`` below ``max_bytes`` by trimming its largest top-level list.

    Count limits (``limit=``) are the first line of defence; this is the
    backstop that bounds by *size*, so nested or wide records cannot blow up
    a response. Adds ``truncated: true`` when anything was dropped.
    """
    if _json_size(result) <= max_bytes:
        return result
    out = dict(result)
    out["truncated"] = True
    while _json_size(out) > max_bytes:
        candidates = [k for k, v in out.items() if isinstance(v, list) and v]
        if not candidates:
            break
        k = max(candidates, key=lambda key: _json_size(out[key]))
        out[k] = out[k][: len(out[k]) // 2]
    return out


def _hhmm(iso: str) -> str:
    when = _parse_arrival(iso)
    return _clock(when) if when else iso


def crowd_timeline(
    intervals: list[dict[str, Any]], now: datetime, hours: int
) -> list[dict[str, str]]:
    """Intervals from the one covering ``now`` to ``hours`` ahead, as runs.

    LTA returns 48 half-hour intervals per station for the whole day; consecutive
    intervals with the same level are collapsed to ``{"from", "crowd"}``.
    """
    end = now + timedelta(hours=hours)
    runs: list[dict[str, str]] = []
    for i in intervals:
        try:
            start = datetime.fromisoformat(str(i.get("Start")))
        except ValueError:
            continue
        if start.tzinfo is None or start + timedelta(minutes=30) <= now or start >= end:
            continue
        level = str(i.get("CrowdLevel", "")).lower()
        crowd = _CROWD_LEVELS.get(level, level or "unknown")
        if not runs or runs[-1]["crowd"] != crowd:
            runs.append({"from": start.strftime("%H:%M"), "crowd": crowd})
    return runs


def summarize_ev_location(loc: dict[str, Any]) -> dict[str, Any]:
    """One EV station: totals, per-status connector counts and plug/price groups.

    LTA nests ``chargingPoints`` -> ``plugTypes`` -> ``evIds``; a busy site can
    have dozens of connectors, so only aggregates are returned.
    """
    status_counts: dict[str, int] = {}
    plugs: dict[tuple, int] = {}
    operators: set[str] = set()
    connectors = 0
    for cp in loc.get("chargingPoints") or []:
        if cp.get("operator"):
            operators.add(cp["operator"])
        for plug in cp.get("plugTypes") or []:
            ev_ids = plug.get("evIds") or [{"status": cp.get("status")}]
            key = (
                plug.get("plugType"),
                plug.get("powerRating"),
                plug.get("chargingSpeed"),
                plug.get("price"),
                plug.get("priceType"),
            )
            plugs[key] = plugs.get(key, 0) + len(ev_ids)
            for ev in ev_ids:
                connectors += 1
                raw = str(ev.get("status", "unknown"))
                label = _EV_STATUS.get(raw, f"status {raw}")
                status_counts[label] = status_counts.get(label, 0) + 1
    return {
        "name": loc.get("name"),
        "address": loc.get("address"),
        "lat": loc.get("latitude"),
        "long": loc.get("longitude"),
        "operators": sorted(operators),
        "connectors": connectors,
        "connector_status": status_counts,
        "plugs": [
            {
                "plug_type": k[0],
                "power": k[1],
                "speed_kw": k[2],
                "price": k[3],
                "price_unit": k[4],
                "connectors": n,
            }
            for k, n in plugs.items()
        ],
    }


def is_loopback_host(host: str) -> bool:
    """True for ``localhost`` and loopback IPs (127.0.0.0/8, ::1)."""
    h = host.strip().lower().strip("[]")
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _terms(query: str) -> list[str]:
    return query.casefold().split()


def _stop_matches(stop: dict[str, Any], terms: Sequence[str]) -> bool:
    hay = (
        f"{stop.get('BusStopCode', '')} {stop.get('Description', '')} "
        f"{stop.get('RoadName', '')}"
    ).casefold()
    return all(t in hay for t in terms)


def match_stops_by_text(stops: Sequence[dict[str, Any]], query: str) -> list[dict]:
    """Stops whose code/name/road contain every word of ``query``, best first."""
    found = [s for s in stops if _stop_matches(s, _terms(query))]
    q = query.casefold()
    found.sort(
        key=lambda s: (
            s.get("BusStopCode") != query.strip(),
            not str(s.get("Description", "")).casefold().startswith(q),
        )
    )
    return found


def now_sgt() -> datetime:
    return _now().astimezone(SGT)


def _clock(dt: datetime) -> str:
    return dt.astimezone(SGT).strftime("%H:%M")


def parse_sgt_time(text: str, now: datetime) -> datetime:
    """Parse ``HH:MM`` (today, Singapore time) or an ISO-8601 datetime."""
    raw = text.strip()
    m = _TIME_RE.match(raw)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2))
        if hour > 23 or minute > 59:
            raise InputError(f"{text!r} is not a valid 24-hour time (HH:MM).")
        t = now.astimezone(SGT).replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        # "06:30" asked at 23:50 means tomorrow; asked at 06:40 it is simply past.
        return t + timedelta(days=1) if t < now - timedelta(hours=12) else t
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        raise InputError(
            f"Could not read time {text!r}. Use 24-hour Singapore time, e.g. '08:15'."
        ) from None
    return (dt if dt.tzinfo else dt.replace(tzinfo=SGT)).astimezone(SGT)


def split_services(values: Sequence[str] | None) -> set[str]:
    """Normalise service filters (accepts ['190', '63,10e'] style input)."""
    out: set[str] = set()
    for value in values or []:
        out.update(p.casefold() for p in re.split(r"[,\s]+", str(value)) if p)
    return out


def build_departure_plan(
    services: Sequence[dict[str, Any]],
    now: datetime,
    walk_minutes: int,
    ready_from: datetime | None = None,
    ready_to: datetime | None = None,
    wanted: set[str] | None = None,
) -> dict[str, Any]:
    """Which buses can be caught, and when to leave. All times are Singapore time.

    A bus is catchable when ``leave_by`` (arrival minus walking time) is not
    before the later of ``now`` and ``ready_from``; with ``ready_to`` set, buses
    you would have to leave for after it are left out. DataMall reports only the
    next three buses per service, so a window reaching past the third bus is
    reported in ``notes`` rather than guessed.
    """
    walk = timedelta(minutes=walk_minutes)
    start = max(ready_from or now, now)
    options: list[dict[str, Any]] = []
    notes: list[str] = []
    seen: set[str] = set()

    for svc in services:
        number = str(svc.get("ServiceNo", ""))
        if wanted and number.casefold() not in wanted:
            continue
        seen.add(number.casefold())
        buses = sorted(
            (
                (arrival, bus)
                for slot in _BUS_SLOTS
                if (bus := svc.get(slot) or {})
                and (arrival := _parse_arrival(bus.get("EstimatedArrival")))
            ),
            key=lambda pair: pair[0],
        )
        for arrival, bus in buses:
            leave_by = arrival - walk
            if leave_by < start or (ready_to and leave_by > ready_to):
                continue
            item: dict[str, Any] = {
                "service": number,
                "arrival": _clock(arrival),
                "leave_by": _clock(leave_by),
                "leave_by_at": leave_by.isoformat(timespec="seconds"),
                "leave_in_minutes": int((leave_by - now).total_seconds() // 60),
                "arrives_in_minutes": max(
                    0, int((arrival - now).total_seconds() // 60)
                ),
                "wheelchair_accessible": bus.get("Feature") == "WAB",
            }
            if bus.get("Load"):
                item["load"] = _BUS_LOAD.get(bus["Load"], bus["Load"])
            if bus.get("Type"):
                item["bus_type"] = _BUS_TYPE.get(bus["Type"], bus["Type"])
            options.append(item)
        # Three buses means DataMall may know of more that it is not telling us.
        if len(buses) == len(_BUS_SLOTS):
            known_until = buses[-1][0] - walk
            needed = ready_to or start
            if needed > known_until:
                scope = (
                    f"the window runs to {_clock(needed)}"
                    if ready_to
                    else f"you can leave from {_clock(needed)}"
                )
                notes.append(
                    f"Service {number}: DataMall only reports the next "
                    f"{len(_BUS_SLOTS)} buses, up to leave-by {_clock(known_until)}; "
                    f"{scope}, so later buses cannot be predicted yet. "
                    "Check again closer to the time."
                )

    for missing in sorted((wanted or set()) - seen):
        notes.append(
            f"Service {missing.upper()} has no buses reported at this stop right now "
            "(not serving this stop, or not operating)."
        )
    options.sort(key=lambda o: (o["leave_by_at"], o["service"]))
    if len(options) > PLAN_MAX_OPTIONS:
        notes.append(f"Showing the first {PLAN_MAX_OPTIONS} of {len(options)} options.")
        options = options[:PLAN_MAX_OPTIONS]
    return {
        "options": options,
        "notes": notes,
        "recommendation": recommend(options, start, ready_to),
    }


def recommend(
    options: Sequence[dict[str, Any]], start: datetime, ready_to: datetime | None
) -> str:
    """One-line advice for the first catchable bus, plus the next one."""
    if not options:
        window = f"from {_clock(start)}" + (
            f" to {_clock(ready_to)}" if ready_to else ""
        )
        return f"No catchable bus is known for leaving {window}."
    first = options[0]
    when = (
        "leave now"
        if first["leave_in_minutes"] <= 0
        else f"leave by {first['leave_by']} (in {first['leave_in_minutes']} min)"
    )
    text = f"{first['service']} at {first['arrival']} - {when}"
    if first.get("load") == "limited standing":
        text += ", limited standing"
    later = next((o for o in options[1:] if o["service"] == first["service"]), None)
    later = later or (options[1] if len(options) > 1 else None)
    if later:
        text += (
            f". Next: {later['service']} at {later['arrival']} "
            f"(leave by {later['leave_by']})"
        )
    return text + "."


def train_status_line(value: dict[str, Any] | None, error: str | None = None) -> str:
    """One short line from the train service alerts feed."""
    if error or value is None:
        return f"Train status unavailable ({error or 'no data'})."
    if value.get("Status") == 1:
        return "Trains running normally."
    segments = "; ".join(
        f"{seg.get('Line', '?')}: {seg.get('Stations', 'see alert')}"
        for seg in value.get("AffectedSegments") or []
    )
    message = next(
        (m.get("Content") for m in value.get("Message") or [] if m.get("Content")), ""
    )
    line = f"Train disruption - {segments or 'see alerts'}"
    if message:
        line += f". {message}"
    return line if len(line) <= 240 else line[:237] + "..."


def _limit(limit: int, maximum: int = 50) -> int:
    return max(1, min(int(limit), maximum))


# ----------------------------------------------------------------------
# Shared state
# ----------------------------------------------------------------------


@dataclass
class AppState:
    """Everything tools need, created once per server in the lifespan."""

    client: Any  # LTADataMall (or a test double with the same async surface)
    bus: Bus
    train: Train
    taxi: Taxi
    traffic: Traffic
    other: Other
    _stops: list[dict[str, Any]] | None = field(default=None, repr=False)
    _stops_loaded_at: float = field(default=0.0, repr=False)
    _stops_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _stops_retry_at: float = field(default=0.0, repr=False)
    _stops_error: BaseException | None = field(default=None, repr=False)

    @classmethod
    def from_client(cls, client: Any) -> "AppState":
        """Wire every SDK wrapper to the single shared ``client``."""
        wrappers: list[Any] = [Bus(), Train(), Taxi(), Traffic(), Other()]
        for w in wrappers:
            # The wrappers lazily create their own (unused) client; swap in ours
            # so the whole server shares one HTTP session.
            w.lta_api = client
        bus, train, taxi, traffic, other = wrappers
        return cls(client, bus, train, taxi, traffic, other)  # type: ignore[arg-type]

    @property
    def stops_ready(self) -> bool:
        """True when the bus-stop list is cached and fresh (no upstream calls)."""
        fresh = time.monotonic() - self._stops_loaded_at < BUS_STOPS_TTL_SECONDS
        return self._stops is not None and fresh

    async def arrivals(
        self, bus_stop_code: str, service_no: str | None = None
    ) -> list[dict[str, Any]]:
        """Raw v3 arrival records for a stop (optionally one service)."""
        # DataMall treats an empty ServiceNo as "every service at the stop"
        # (checked against the live API), and Bus.arrival() always sends the
        # parameter, so no need to reach into the SDK's client for that case.
        return await self.bus.arrival(bus_stop_code, (service_no or "").strip())  # type: ignore[arg-type]

    async def bus_stops(self) -> list[dict[str, Any]]:
        """All bus stops, cached for :data:`BUS_STOPS_TTL_SECONDS`.

        If a refresh fails (for example HTTP 429) the previous list is served
        instead, and the upstream is left alone for
        :data:`BUS_STOPS_RETRY_SECONDS` rather than retried by every call.
        With no previous list, calls during that pause re-raise the last error.
        """
        async with self._stops_lock:
            now = time.monotonic()
            if self._stops is not None and now - self._stops_loaded_at < (
                BUS_STOPS_TTL_SECONDS
            ):
                return self._stops
            if now < self._stops_retry_at:
                if self._stops is not None:
                    return self._stops
                assert self._stops_error is not None
                raise self._stops_error
            try:
                self._stops = await self.bus.stops()
            except Exception as exc:
                self._stops_retry_at = time.monotonic() + BUS_STOPS_RETRY_SECONDS
                self._stops_error = exc
                if self._stops is not None:
                    return self._stops
                raise
            self._stops_loaded_at = time.monotonic()
            self._stops_retry_at = 0.0
            self._stops_error = None
            return self._stops


# ----------------------------------------------------------------------
# Server factory
# ----------------------------------------------------------------------


def _bearer_verifier(token: str) -> Any:
    """FastMCP auth provider accepting exactly one static bearer token.

    Uses a constant-time comparison. FastMCP's own ``StaticTokenVerifier`` is
    documented as test/dev only and does a plain dict lookup. This is a
    stop-gap for self-hosted use; it is not OAuth.
    """
    from fastmcp.server.auth import AccessToken, TokenVerifier

    expected = token.encode()

    class StaticBearer(TokenVerifier):
        async def verify_token(self, token: str) -> AccessToken | None:
            if hmac.compare_digest(token.encode(), expected):
                return AccessToken(token=token, client_id="ltasg-mcp", scopes=[])
            return None

    return StaticBearer()


def _advertise_only_what_is_used(mcp: Any) -> None:
    """Trim capabilities FastMCP advertises by default but this server never uses.

    On protocol 2026-07-28, FastMCP derives ``listChanged``/``subscribe`` from
    ``subscriptions/listen`` being served, and always declares resources and
    logging. ltasg has fixed tools, no resources and emits no log messages, so
    claiming otherwise just invites pointless subscriptions. FastMCP has no
    public switch for this, so we wrap the low-level server's
    ``get_capabilities``; ``test_mcp_server`` pins the result so a FastMCP
    change cannot silently alter it.
    """
    low = getattr(mcp, "_mcp_server", None)
    original = getattr(low, "get_capabilities", None)
    if low is None or original is None:  # FastMCP internals moved; keep its defaults
        return

    def get_capabilities(*args: Any, **kwargs: Any) -> Any:
        caps = original(*args, **kwargs)
        update: dict[str, Any] = {"logging": None, "resources": None}
        if caps.tools:
            update["tools"] = caps.tools.model_copy(update={"list_changed": False})
        if caps.prompts:
            update["prompts"] = caps.prompts.model_copy(update={"list_changed": False})
        return caps.model_copy(update=update)

    low.get_capabilities = get_capabilities  # type: ignore[union-attr]


def build_server(client: Any | None = None, *, auth_token: str | None = None) -> Any:
    """Create the FastMCP server.

    Args:
        client: Optional pre-built client (used by tests). By default a real
            :class:`~ltasg.api.LTADataMall` is created from ``LTA_API_KEY``
            when the server starts, and closed when it stops.
        auth_token: If given, HTTP transports require ``Authorization: Bearer
            <token>``. Has no effect on stdio.
    """
    from fastmcp import Context, FastMCP
    from fastmcp.exceptions import ToolError
    from fastmcp.server.lifespan import lifespan
    from pydantic import Field

    @lifespan
    async def app_lifespan(server: Any):
        shared = client
        if shared is None:
            key = os.environ.get(API_KEY_ENV_VAR, "").strip()
            if not key:
                raise RuntimeError(
                    f"{API_KEY_ENV_VAR} is not set. Get a DataMall AccountKey at "
                    "https://datamall.lta.gov.sg/ and export it before starting."
                )
            shared = LTADataMall(DEFAULT_BASE_URL, key)
        try:
            yield {"app": AppState.from_client(shared)}
        finally:
            await shared.close()

    mcp = FastMCP(
        "ltasg",
        instructions=(
            "Live Singapore transport data from LTA DataMall. All tools are "
            "read-only. Times are Singapore time. Bus stop codes are 5 digits; "
            "use find_bus_stops to look one up from a name or coordinates."
        ),
        lifespan=app_lifespan,
        version=__version__,
        # Unexpected exceptions reach the caller as a generic error; known
        # upstream failures are turned into clear ToolErrors by ``tool``.
        mask_error_details=True,
        auth=_bearer_verifier(auth_token) if auth_token else None,
    )
    _advertise_only_what_is_used(mcp)

    READ_ONLY = {"readOnlyHint": True, "idempotentHint": True, "openWorldHint": True}

    def tool(fn: Callable) -> Callable:
        """Register ``fn`` as a read-only tool with uniform error handling."""

        @wraps(fn)
        async def guarded(*args: Any, **kwargs: Any):
            try:
                result = await fn(*args, **kwargs)
                return enforce_size(result) if isinstance(result, dict) else result
            except InputError as exc:
                raise ToolError(str(exc)) from exc
            except ToolError:
                raise
            except Exception as exc:
                message = describe_error(exc)
                if message is None:
                    raise
                raise ToolError(message) from exc

        return mcp.tool(annotations=READ_ONLY)(guarded)

    def app(ctx: Context) -> AppState:
        state: AppState = ctx.lifespan_context["app"]  # type: ignore[assignment]
        return state

    Lat = Annotated[float, Field(description="Latitude in Singapore, e.g. 1.3521")]
    Long = Annotated[float, Field(description="Longitude in Singapore, e.g. 103.8198")]
    Radius = Annotated[
        float, Field(gt=0, le=10, description="Search radius in kilometres")
    ]
    Limit = Annotated[int, Field(ge=1, le=50, description="Maximum results")]

    @contextlib.asynccontextmanager
    async def progress_while_loading(ctx: Context, message: str):
        """Send indeterminate progress every 2 s while a slow load runs."""

        async def beat() -> None:
            n = 0
            while True:
                text = message if n == 0 else f"{message} ({n * 2}s)"
                await ctx.report_progress(progress=n, total=None, message=text)
                n += 1
                await asyncio.sleep(2)

        task = asyncio.create_task(beat())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def load_stops(ctx: Context, a: AppState) -> list[dict[str, Any]]:
        """Bus stops from cache, reporting progress on the slow first load."""
        if a.stops_ready:
            return await a.bus_stops()
        async with progress_while_loading(
            ctx, "Loading the bus stop list (first use, ~10-20 s)"
        ):
            return await a.bus_stops()

    async def resolve_stop(ctx: Context, a: AppState, query: str) -> dict[str, Any]:
        """A 5-digit code, or a unique stop name, to ``{code, name?, road?}``."""
        text = query.strip()
        if text.isdigit() and len(text) == 5:
            cached = (
                next(
                    (s for s in await a.bus_stops() if s.get("BusStopCode") == text),
                    None,
                )
                if a.stops_ready
                else None
            )
            return {
                "code": text,
                **pick(cached or {}, ["Description", "RoadName"]),
            }
        if not text:
            raise InputError("bus_stop must be a 5-digit stop code or a stop name.")
        found = match_stops_by_text(await load_stops(ctx, a), text)
        exact = [
            s
            for s in found
            if str(s.get("Description", "")).casefold() == text.casefold()
        ]
        if len(exact) == 1:
            found = exact
        if not found:
            raise InputError(f"No bus stop matches {text!r}. Try find_bus_stops.")
        if len(found) > 1:
            options = "; ".join(
                f"{s.get('BusStopCode')} ({s.get('Description')}, {s.get('RoadName')})"
                for s in found[:5]
            )
            raise InputError(
                f"{text!r} matches {len(found)} stops, so I will not guess. "
                f"Pass one of these codes as bus_stop: {options}"
                + (" ..." if len(found) > 5 else "")
            )
        s = found[0]
        return {
            "code": s.get("BusStopCode"),
            **pick(s, ["Description", "RoadName"]),
        }

    # -- Commute ------------------------------------------------------

    @tool
    async def plan_departure(
        ctx: Context,
        bus_stop: Annotated[
            str, Field(description="5-digit bus stop code, or a stop name")
        ],
        walk_minutes: Annotated[
            int,
            Field(
                ge=0,
                le=90,
                description="Minutes to walk from where you leave to the stop",
            ),
        ],
        services: Annotated[
            list[str] | None,
            Field(description="Only these services, e.g. ['190','63']. Default: all"),
        ] = None,
        ready_from: Annotated[
            str | None,
            Field(description="Earliest leave time, SGT 'HH:MM' (default now)"),
        ] = None,
        ready_to: Annotated[
            str | None,
            Field(description="Latest leave time, SGT 'HH:MM' (default none)"),
        ] = None,
    ) -> dict:
        """Which bus to catch and when to leave, all in Singapore time.

        Returns the catchable buses (arrival, leave_by = arrival minus walk time,
        minutes until you must leave, load, wheelchair access) sorted by leave_by,
        a one-line recommendation, and a short train status. DataMall only reports
        the next 3 buses per service (roughly 30 minutes); if your window goes past
        that, `notes` says so instead of guessing. Stateless: pass your stop, walk
        time and services every call."""
        a = app(ctx)
        asked_at = now_sgt()
        start = parse_sgt_time(ready_from, asked_at) if ready_from else None
        end = parse_sgt_time(ready_to, asked_at) if ready_to else None
        if end and end < asked_at:
            raise InputError(f"ready_to ({_clock(end)}) has already passed.")
        if start and end and end < start:
            raise InputError("ready_to is earlier than ready_from.")
        stop = await resolve_stop(ctx, a, bus_stop)

        async def train() -> str:
            try:
                return train_status_line(await a.train.service_alerts())
            except Exception as exc:
                reason = describe_error(exc)
                if reason is None:
                    raise
                return train_status_line(None, reason)

        arrivals, train_status = await asyncio.gather(a.arrivals(stop["code"]), train())
        now = now_sgt()
        plan = build_departure_plan(
            arrivals, now, walk_minutes, start, end, split_services(services) or None
        )
        return {
            "as_of": _clock(now),
            "timezone": "Asia/Singapore",
            "stop": {
                "code": stop["code"],
                "name": stop.get("Description"),
                "road": stop.get("RoadName"),
            },
            "walk_minutes": walk_minutes,
            "window": {
                "ready_from": _clock(max(start or now, now)),
                "ready_to": _clock(end) if end else None,
            },
            "recommendation": plan["recommendation"],
            "options": plan["options"],
            "notes": plan["notes"],
            "train_status": train_status,
        }

    @mcp.prompt(
        name="morning_commute",
        description=(
            "Instructions for an assistant to send a heads-up and a 'leave now' "
            "reminder for a bus commute using plan_departure."
        ),
    )
    def morning_commute(
        bus_stop: str,
        walk_minutes: str,
        services: str = "",
        ready_from: str = "",
        ready_to: str = "",
    ) -> str:
        wanted = [x for x in re.split(r"[,\s]+", services) if x]
        args = [f"bus_stop={bus_stop!r}", f"walk_minutes={walk_minutes}"]
        if wanted:
            args.append(f"services={wanted!r}")
        if ready_from:
            args.append(f"ready_from={ready_from!r}")
        if ready_to:
            args.append(f"ready_to={ready_to!r}")
        call = f"plan_departure({', '.join(args)})"
        return (
            "You are helping the user catch a bus in Singapore. Use the ltasg "
            "tools; all times they return are already Singapore time, so do not "
            "convert or recompute them.\n\n"
            "HEADS-UP (about 25 minutes before the user is ready):\n"
            f"1. Call {call}.\n"
            "2. Message the user: lead with `recommendation`, then `train_status`. "
            "If `notes` is not empty, pass it on briefly. In particular, if it says "
            "the window is beyond what DataMall reports, say that later buses cannot "
            "be predicted yet and offer to check again later. Never invent timings.\n"
            "3. Set ONE one-off reminder for 1 minute before `options[0].leave_by_at` "
            "using your own scheduler. Do not poll.\n\n"
            "LEAVE NOW (when that reminder fires):\n"
            f"4. Call plan_departure again with the same arguments but ready_from set "
            "to the current time, because arrivals move by a few minutes.\n"
            "5. Message: 'Leave now: ' plus the new `recommendation`. If the new first "
            "option's `leave_in_minutes` is more than 3, say it has slipped and "
            "reschedule once for its `leave_by_at`.\n\n"
            "If `options` is empty, say plainly that no catchable bus is known and "
            "offer to check again in a few minutes. If the call fails, report the "
            "error as is."
        )

    # -- Bus ----------------------------------------------------------

    @tool
    async def bus_arrivals(
        ctx: Context,
        bus_stop_code: Annotated[str, Field(description="5-digit bus stop code")],
        service_no: Annotated[
            str | None, Field(description="Only this service, e.g. '63'")
        ] = None,
    ) -> dict:
        """Real-time arrivals at a bus stop: minutes until the next three buses
        per service, with crowding and wheelchair access. Omit service_no to see
        every service at the stop."""
        code = _check_bus_stop_code(bus_stop_code)
        services = await app(ctx).arrivals(code, clean_text(service_no, "service_no"))
        return {
            "bus_stop_code": code,
            "services": trim_bus_arrivals(services, _now()),
        }

    @tool
    async def find_bus_stops(
        ctx: Context,
        query: Annotated[
            str | None,
            Field(description="Words from the stop name/road, or a stop code"),
        ] = None,
        lat: Lat | None = None,
        long: Long | None = None,
        radius_km: Radius = 0.5,
        limit: Limit = 10,
    ) -> dict:
        """Find bus stops by name/road/code, or near a coordinate (or both).
        Use this to get the 5-digit code needed by bus_arrivals."""
        query = clean_text(query, "query")
        if not query and lat is None:
            raise InputError("Provide a text query, or lat and long, or both.")
        if (lat is None) != (long is None):
            raise InputError("lat and long must be given together.")
        if lat is not None and long is not None:
            _check_coords(lat, long)
        stops = await load_stops(ctx, app(ctx))

        matches: list[tuple[float | None, dict[str, Any]]] = [(None, s) for s in stops]
        if lat is not None and long is not None:
            matches = list(nearest(stops, lat, long, radius_km))  # type: ignore[arg-type]
        if query:
            terms = _terms(query)
            matches = [(d, st) for d, st in matches if _stop_matches(st, terms)]
            if lat is None:
                ranked = match_stops_by_text([st for _, st in matches], query)
                matches = [(None, st) for st in ranked]
        out = []
        for dist, st in matches[: _limit(limit)]:
            item = {
                "bus_stop_code": st.get("BusStopCode"),
                "name": st.get("Description"),
                "road": st.get("RoadName"),
                "lat": st.get("Latitude"),
                "long": st.get("Longitude"),
            }
            if dist is not None:
                item["distance_m"] = round(dist)
            out.append(item)
        return {"total_matches": len(matches), "stops": out}

    @tool
    async def bus_service_info(
        ctx: Context,
        service_no: Annotated[
            str, Field(description="Bus service, e.g. '63' or '10e'")
        ],
    ) -> dict:
        """Operator, category, terminal stop codes and frequencies (minutes) for a
        bus service, per direction."""
        wanted = clean_text(service_no, "service_no", required=True)
        records = await app(ctx).bus.services(wanted)
        if not records:
            raise InputError(f"No bus service '{wanted}' found.")
        directions = [
            {
                "direction": r.get("Direction"),
                "origin_stop_code": r.get("OriginCode"),
                "destination_stop_code": r.get("DestinationCode"),
                "loop": r.get("LoopDesc") or None,
                "frequency_min": {
                    "am_peak": r.get("AM_Peak_Freq"),
                    "am_offpeak": r.get("AM_Offpeak_Freq"),
                    "pm_peak": r.get("PM_Peak_Freq"),
                    "pm_offpeak": r.get("PM_Offpeak_Freq"),
                },
            }
            for r in records
        ]
        first = records[0]
        return {
            "service": first.get("ServiceNo"),
            "operator": first.get("Operator"),
            "category": first.get("Category"),
            "directions": directions,
        }

    # -- Train --------------------------------------------------------

    @tool
    async def train_service_alerts(ctx: Context) -> dict:
        """Current MRT/LRT disruptions: affected segments, free shuttle/bus
        availability and official messages."""
        v = await app(ctx).train.service_alerts()
        return {
            "status": "normal" if v.get("Status") == 1 else "disrupted",
            "affected_segments": [
                pick(
                    s,
                    [
                        "Line",
                        "Direction",
                        "Stations",
                        "FreePublicBus",
                        "FreeMRTShuttle",
                        "MRTShuttleDirection",
                    ],
                )
                for s in v.get("AffectedSegments") or []
            ],
            "messages": [
                pick(m, ["Content", "CreatedDate"]) for m in v.get("Message") or []
            ],
        }

    @tool
    async def train_station_crowd(
        ctx: Context,
        train_line: Annotated[
            Literal[
                "EWL", "NSL", "NEL", "CCL", "DTL", "TEL", "CGL", "BPL", "SLRT", "PLRT"
            ],
            Field(description="Line code, e.g. EWL, NSL, DTL"),
        ],
        forecast: Annotated[
            bool, Field(description="Forecast for later today instead of right now")
        ] = False,
        hours: Annotated[
            int, Field(ge=1, le=24, description="Forecast window from now, in hours")
        ] = 3,
        station: Annotated[
            str | None, Field(description="Only this station code, e.g. 'EW13'")
        ] = None,
    ) -> dict:
        """Platform crowd level (low/moderate/high) per station on a line, now or
        forecast. Forecasts cover the next `hours` as runs of "from HH:MM: level"."""
        a = app(ctx)
        want = (clean_text(station, "station") or "").upper() or None
        if not forecast:
            rows = await a.train.station_crowd_density_realtime(train_line)
            stations = [
                {
                    "station": r.get("Station"),
                    "crowd": _CROWD_LEVELS.get(
                        str(r.get("CrowdLevel", "")).lower(), r.get("CrowdLevel")
                    ),
                    "as_of": r.get("StartTime"),
                }
                for r in rows
                if not want or r.get("Station") == want
            ]
            return {"line": train_line, "forecast": False, "stations": stations}

        rows = await a.train.station_crowd_density_forecast(train_line)
        now = _now()
        stations = []
        for day in rows:
            for st in day.get("Stations") or []:
                if want and st.get("Station") != want:
                    continue
                stations.append(
                    {
                        "station": st.get("Station"),
                        "timeline": crowd_timeline(
                            st.get("Interval") or [], now, hours
                        ),
                    }
                )
        return {
            "line": train_line,
            "forecast": True,
            "window_hours": hours,
            "stations": stations,
        }

    @tool
    async def train_lift_maintenance(
        ctx: Context,
        station: Annotated[
            str | None,
            Field(description="Station code (e.g. 'NS1') or name fragment"),
        ] = None,
    ) -> dict:
        """Lifts under maintenance in MRT stations (useful for step-free trips)."""
        rows = await app(ctx).train.facilities_maintenance()
        if station:
            s = station.strip().casefold()
            rows = [
                r
                for r in rows
                if s in str(r.get("StationCode", "")).casefold()
                or s in str(r.get("StationName", "")).casefold()
            ]
        return {
            "count": len(rows),
            "lifts": [
                pick(r, ["Line", "StationCode", "StationName", "LiftID", "LiftDesc"])
                for r in rows[:50]
            ],
        }

    # -- Taxi ---------------------------------------------------------

    @tool
    async def taxis_nearby(
        ctx: Context, lat: Lat, long: Long, radius_km: Radius = 1.0, limit: Limit = 5
    ) -> dict:
        """How many taxis are available around a point, plus the nearest few."""
        _check_coords(lat, long)
        taxis = await app(ctx).taxi.availability()
        hits = nearest(taxis, lat, long, radius_km)
        return {
            "available_within_radius": len(hits),
            "radius_km": radius_km,
            "available_island_wide": len(taxis),
            "nearest": [
                {
                    "distance_m": round(d),
                    "lat": r.get("Latitude"),
                    "long": r.get("Longitude"),
                }
                for d, r in hits[: _limit(limit)]
            ],
        }

    @tool
    async def taxi_stands_nearby(
        ctx: Context, lat: Lat, long: Long, radius_km: Radius = 1.0, limit: Limit = 5
    ) -> dict:
        """Nearest taxi stands, with wheelchair-accessibility."""
        _check_coords(lat, long)
        stands = await app(ctx).taxi.stands()
        hits = nearest(stands, lat, long, radius_km)
        return {
            "total_within_radius": len(hits),
            "stands": [
                {
                    "distance_m": round(d),
                    "name": r.get("Name"),
                    "taxi_code": r.get("TaxiCode"),
                    "type": r.get("Type"),
                    "wheelchair_accessible": str(r.get("Bfa", "")).lower() == "yes",
                    "lat": r.get("Latitude"),
                    "long": r.get("Longitude"),
                }
                for d, r in hits[: _limit(limit)]
            ],
        }

    # -- Traffic ------------------------------------------------------

    @tool
    async def traffic_incidents(
        ctx: Context,
        incident_type: Annotated[
            str | None, Field(description="Filter, e.g. 'Accident', 'Roadwork'")
        ] = None,
        limit: Limit = 20,
    ) -> dict:
        """Current traffic incidents (accidents, breakdowns, roadworks, ...)."""
        rows = await app(ctx).traffic.traffic_incidents()
        if incident_type:
            t = incident_type.strip().casefold()
            rows = [r for r in rows if t in str(r.get("Type", "")).casefold()]
        return {
            "total": len(rows),
            "incidents": [
                {
                    "type": r.get("Type"),
                    "message": r.get("Message"),
                    "lat": r.get("Latitude"),
                    "long": r.get("Longitude"),
                }
                for r in rows[: _limit(limit)]
            ],
        }

    @tool
    async def expressway_travel_times(
        ctx: Context,
        expressway: Annotated[
            str | None, Field(description="Expressway code, e.g. 'PIE', 'CTE'")
        ] = None,
        direction: Annotated[
            Literal[1, 2] | None, Field(description="1 or 2 (as defined by LTA)")
        ] = None,
    ) -> dict:
        """Estimated expressway travel times per segment, with a total per
        expressway and direction."""
        rows = await app(ctx).traffic.estimated_travel_times()
        if expressway:
            e = expressway.strip().upper()
            rows = [r for r in rows if str(r.get("Name", "")).upper() == e]
        if direction:
            rows = [r for r in rows if r.get("Direction") == direction]
        totals: dict[str, float] = {}
        for r in rows:
            key = f"{r.get('Name')} dir {r.get('Direction')}"
            totals[key] = totals.get(key, 0) + (_to_float(r.get("EstTime")) or 0)
        return {
            "totals_minutes": totals,
            "segments": [
                pick(r, ["Name", "Direction", "StartPoint", "EndPoint", "EstTime"])
                for r in rows[:60]
            ],
        }

    @tool
    async def carpark_availability(
        ctx: Context,
        query: Annotated[
            str | None, Field(description="Part of the development or area name")
        ] = None,
        lat: Lat | None = None,
        long: Long | None = None,
        radius_km: Radius = 1.0,
        lot_type: Annotated[
            Literal["C", "Y", "H"], Field(description="C=car, Y=motorcycle, H=heavy")
        ] = "C",
        limit: Limit = 10,
    ) -> dict:
        """Available carpark lots (HDB, LTA, URA) filtered by name and/or
        proximity; nearest first when lat/long given."""
        query = clean_text(query, "query")
        if not query and lat is None:
            raise InputError("Provide a text query, or lat and long, or both.")
        if (lat is None) != (long is None):
            raise InputError("lat and long must be given together.")
        if lat is not None and long is not None:
            _check_coords(lat, long)
        rows = [
            r
            for r in await app(ctx).traffic.carpark_availability()
            if r.get("LotType") == lot_type
        ]
        if query:
            q = query.strip().casefold()
            rows = [
                r
                for r in rows
                if q in str(r.get("Development", "")).casefold()
                or q in str(r.get("Area", "")).casefold()
            ]

        def loc(r: dict[str, Any]) -> tuple[float, float] | None:
            parts = str(r.get("Location", "")).split()
            if len(parts) != 2:
                return None
            a, b = _to_float(parts[0]), _to_float(parts[1])
            return (a, b) if a is not None and b is not None else None

        ranked: list[tuple[float | None, dict[str, Any]]] = [(None, r) for r in rows]
        if lat is not None and long is not None:
            ranked = list(nearest(rows, lat, long, radius_km, point=loc))  # type: ignore[arg-type]
        out = []
        for d, r in ranked[: _limit(limit)]:
            item = {
                "development": r.get("Development"),
                "area": r.get("Area"),
                "available_lots": r.get("AvailableLots"),
                "lot_type": _LOT_TYPES.get(lot_type, lot_type),
                "agency": r.get("Agency"),
            }
            if d is not None:
                item["distance_m"] = round(d)
            out.append(item)
        return {"total_matches": len(ranked), "carparks": out}

    @tool
    async def flood_alerts(ctx: Context, limit: Limit = 20) -> dict:
        """Active flood alerts from PUB (empty when there are none)."""
        rows = await app(ctx).traffic.flood_alerts()
        return {"total": len(rows), "alerts": rows[: _limit(limit)]}

    # -- Other --------------------------------------------------------

    @tool
    async def bicycle_parking_nearby(
        ctx: Context, lat: Lat, long: Long, radius_km: Radius = 0.5, limit: Limit = 10
    ) -> dict:
        """Bicycle parking near a point: rack type/count and whether sheltered."""
        _check_coords(lat, long)
        rows = await app(ctx).other.bicycle_parking(lat, long, radius_km)
        # DataMall's radius is approximate, so enforce the one that was asked for.
        hits = nearest(rows, lat, long, radius_km)
        return {
            "total": len(hits),
            "locations": [
                {
                    "distance_m": round(d),
                    "description": r.get("Description"),
                    "rack_type": r.get("RackType"),
                    "rack_count": r.get("RackCount"),
                    "sheltered": str(r.get("ShelterIndicator", "")).upper() == "Y",
                    "lat": r.get("Latitude"),
                    "long": r.get("Longitude"),
                }
                for d, r in hits[: _limit(limit)]
            ],
        }

    @tool
    async def ev_charging_points(
        ctx: Context,
        postal_code: Annotated[str, Field(description="6-digit Singapore postal code")],
        limit: Limit = 10,
    ) -> dict:
        """EV charging stations at a postal code: connector counts by status
        (available/occupied), plug types, power and price per site."""
        code = postal_code.strip()
        if not (code.isdigit() and len(code) == 6):
            raise InputError(f"postal_code must be 6 digits, got {postal_code!r}.")
        rows = await app(ctx).other.ev_charging_points(code)
        # LTA wraps the stations: [{"evLocationsData": [station, ...]}]
        locations = [
            loc for r in rows for loc in (r.get("evLocationsData") or []) if loc
        ]
        return {
            "total": len(locations),
            "stations": [summarize_ev_location(x) for x in locations[: _limit(limit)]],
        }

    return mcp


# ----------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> None:
    """``ltasg-mcp`` console script."""
    parser = argparse.ArgumentParser(
        prog="ltasg-mcp", description="MCP server for Singapore LTA DataMall."
    )
    parser.add_argument(
        "--transport", choices=["stdio", "http"], default="stdio", help="default: stdio"
    )
    parser.add_argument("--host", default="127.0.0.1", help="http only")
    parser.add_argument("--port", type=int, default=8000, help="http only")
    args = parser.parse_args(argv)

    try:
        import fastmcp  # noqa: F401
    except ImportError:
        print(INSTALL_HINT, file=sys.stderr)
        raise SystemExit(1) from None

    if not os.environ.get(API_KEY_ENV_VAR, "").strip():
        print(
            "LTA_API_KEY is not set. Request a key at "
            "https://datamall.lta.gov.sg/ and export it, e.g.\n"
            "  LTA_API_KEY=... ltasg-mcp",
            file=sys.stderr,
        )
        raise SystemExit(2)

    token = os.environ.get(TOKEN_ENV_VAR, "").strip() or None
    if args.transport == "http":
        if token is None and not is_loopback_host(args.host):
            print(
                "Refusing to serve HTTP on a non-loopback host without "
                "authentication. Set LTASG_MCP_TOKEN to a secret of at least "
                f"{MIN_TOKEN_LENGTH} characters (clients send it as "
                "'Authorization: Bearer <token>'), or bind to 127.0.0.1.",
                file=sys.stderr,
            )
            raise SystemExit(2)
        if token is not None and len(token) < MIN_TOKEN_LENGTH:
            print(
                f"LTASG_MCP_TOKEN must be at least {MIN_TOKEN_LENGTH} characters.",
                file=sys.stderr,
            )
            raise SystemExit(2)

    server = build_server(auth_token=token if args.transport == "http" else None)
    if args.transport == "http":
        server.run(transport="http", host=args.host, port=args.port)
    else:
        server.run(show_banner=False)  # stdout carries the protocol; keep it clean


if __name__ == "__main__":  # pragma: no cover
    main()
