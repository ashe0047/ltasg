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
import json
import math
import os
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import wraps
from typing import Annotated, Any, Literal, cast

from aiohttp import ClientError

from ltasg.api import LTADataMall, LTADataMallHTTPError
from ltasg.constants import DEFAULT_BASE_URL, LTA_SERVICES, TransportType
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

TRAIN_LINES = ("EWL", "NSL", "NEL", "CCL", "DTL", "TEL", "CGL", "BPL", "SLRT", "PLRT")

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


def _minutes_until(eta: str, now: datetime) -> int | None:
    try:
        when = datetime.fromisoformat(eta)
    except ValueError:
        return None
    if when.tzinfo is None:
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
    try:
        return datetime.fromisoformat(iso).strftime("%H:%M")
    except ValueError:
        return iso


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

    async def bus_stops(self) -> list[dict[str, Any]]:
        """All bus stops, cached for :data:`BUS_STOPS_TTL_SECONDS`."""
        async with self._stops_lock:
            fresh = time.monotonic() - self._stops_loaded_at < BUS_STOPS_TTL_SECONDS
            if self._stops is None or not fresh:
                self._stops = await self.bus.stops()
                self._stops_loaded_at = time.monotonic()
            return self._stops


# ----------------------------------------------------------------------
# Server factory
# ----------------------------------------------------------------------


def build_server(client: Any | None = None) -> Any:
    """Create the FastMCP server.

    Args:
        client: Optional pre-built client (used by tests). By default a real
            :class:`~ltasg.api.LTADataMall` is created from ``LTA_API_KEY``
            when the server starts, and closed when it stops.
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
    )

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
        a = app(ctx)
        if service_no:
            services = await a.bus.arrival(code, service_no.strip())  # type: ignore[arg-type]
        else:
            # Bus.arrival() requires a service; the API doesn't, so go via the
            # same shared client for the "everything at this stop" case.
            bus_endpoints = cast(
                dict[str, str],
                LTA_SERVICES["PUBLIC_TRANSPORT_SERVICES"][TransportType.BUS],
            )
            services = await a.bus.lta_api.fetch(
                bus_endpoints["ARRIVAL"],
                query_params={"BusStopCode": code},
                records_key="Services",
            )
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
        if not query and lat is None:
            raise InputError("Provide a text query, or lat and long, or both.")
        if (lat is None) != (long is None):
            raise InputError("lat and long must be given together.")
        if lat is not None and long is not None:
            _check_coords(lat, long)
        stops = await app(ctx).bus_stops()

        matches: list[tuple[float | None, dict[str, Any]]] = [(None, s) for s in stops]
        if lat is not None and long is not None:
            matches = list(nearest(stops, lat, long, radius_km))  # type: ignore[arg-type]
        if query:
            terms = query.casefold().split()
            matches = [
                (d, s)
                for d, s in matches
                if all(
                    t
                    in f"{s.get('BusStopCode', '')} {s.get('Description', '')} "
                    f"{s.get('RoadName', '')}".casefold()
                    for t in terms
                )
            ]
            if lat is None:
                q = query.casefold()
                matches.sort(
                    key=lambda m: (
                        m[1].get("BusStopCode") != query.strip(),
                        not str(m[1].get("Description", "")).casefold().startswith(q),
                    )
                )
        out = []
        for dist, s in matches[: _limit(limit)]:
            item = {
                "bus_stop_code": s.get("BusStopCode"),
                "name": s.get("Description"),
                "road": s.get("RoadName"),
                "lat": s.get("Latitude"),
                "long": s.get("Longitude"),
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
        records = await app(ctx).bus.services(service_no.strip())
        if not records:
            raise InputError(f"No bus service '{service_no}' found.")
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
        want = station.strip().upper() if station else None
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
        hits = nearest(rows, lat, long, radius_km * 1.5)  # API radius is approximate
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
            f"{API_KEY_ENV_VAR} is not set. Request a key at "
            "https://datamall.lta.gov.sg/ and export it, e.g.\n"
            f"  {API_KEY_ENV_VAR}=... ltasg-mcp",
            file=sys.stderr,
        )
        raise SystemExit(2)

    server = build_server()
    if args.transport == "http":
        server.run(transport="http", host=args.host, port=args.port)
    else:
        server.run(show_banner=False)  # stdout carries the protocol; keep it clean


if __name__ == "__main__":  # pragma: no cover
    main()
