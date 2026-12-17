"""Tests for the optional MCP server. No network: the LTA client is faked."""

import json
import os
import subprocess
import sys
import textwrap
from datetime import UTC, datetime
from typing import Any

import pytest
from ltasg.api import LTADataMallHTTPError
from ltasg.mcp import server as srv

fastmcp = pytest.importorskip("fastmcp")
Client = fastmcp.Client
ToolError = pytest.importorskip("fastmcp.exceptions").ToolError

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

ARRIVAL = {
    "ServiceNo": "63",
    "Operator": "SBST",
    "NextBus": {
        "EstimatedArrival": "2026-01-01T12:05:00+00:00",
        "Load": "SEA",
        "Feature": "WAB",
        "Type": "DD",
    },
    "NextBus2": {
        "EstimatedArrival": "2026-01-01T12:11:00+00:00",
        "Load": "LSD",
        "Feature": "",
        "Type": "SD",
    },
    "NextBus3": {"EstimatedArrival": ""},
}

STOPS = [
    {
        "BusStopCode": "83139",
        "RoadName": "Marine Parade Rd",
        "Description": "Opp Parkway Parade",
        "Latitude": 1.3010,
        "Longitude": 103.9050,
    },
    {
        "BusStopCode": "01012",
        "RoadName": "Victoria St",
        "Description": "Hotel Grand Pacific",
        "Latitude": 1.2965,
        "Longitude": 103.8520,
    },
    {
        "BusStopCode": "01013",
        "RoadName": "Victoria St",
        "Description": "St. Joseph's Church",
        "Latitude": 1.2970,
        "Longitude": 103.8525,
    },
]


class FakeClient:
    """Stands in for LTADataMall: canned data per endpoint, records calls."""

    def __init__(self, routes: dict[str, Any] | None = None) -> None:
        self.routes = routes or {}
        self.calls: list[tuple[str, dict | None]] = []
        self.closed = False

    async def fetch(self, endpoint, query_params=None, records_key="value"):
        self.calls.append((endpoint, query_params))
        result = self.routes[endpoint]
        if isinstance(result, BaseException):
            raise result
        return result

    async def fetch_value(self, endpoint, query_params=None):
        return await self.fetch(endpoint, query_params)

    async def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch):
    monkeypatch.setattr(srv, "_now", lambda: NOW)


async def call(routes: dict[str, Any], tool: str, **args):
    """Call a tool through FastMCP's in-memory client; return structured data."""
    fake = FakeClient(routes)
    async with Client(srv.build_server(fake)) as c:
        result = await c.call_tool(tool, args)
    return result.data, fake


async def call_error(routes: dict[str, Any], tool: str, **args) -> str:
    fake = FakeClient(routes)
    async with Client(srv.build_server(fake)) as c:
        with pytest.raises(ToolError) as exc:
            await c.call_tool(tool, args)
    return str(exc.value)


# ----------------------------------------------------------------------
# Server shape
# ----------------------------------------------------------------------

EXPECTED_TOOLS = {
    "bus_arrivals",
    "find_bus_stops",
    "bus_service_info",
    "train_service_alerts",
    "train_station_crowd",
    "train_lift_maintenance",
    "taxis_nearby",
    "taxi_stands_nearby",
    "traffic_incidents",
    "expressway_travel_times",
    "carpark_availability",
    "flood_alerts",
    "bicycle_parking_nearby",
    "ev_charging_points",
}


async def test_registers_expected_tools_all_read_only():
    async with Client(srv.build_server(FakeClient())) as c:
        tools = await c.list_tools()
    assert {t.name for t in tools} == EXPECTED_TOOLS
    for t in tools:
        assert t.annotations is not None
        assert t.annotations.read_only_hint is True, t.name
        assert t.description, f"{t.name} needs a description"


async def test_one_shared_client_serves_every_domain_and_is_closed():
    fake = FakeClient(
        {
            "BusServices": [{"ServiceNo": "63", "Operator": "SBST"}],
            "TrainServiceAlerts": {"Status": 1},
            "Taxi-Availability": [],
            "EstTravelTimes": [],
            "BicycleParkingv2": [],
        }
    )
    async with Client(srv.build_server(fake)) as c:
        await c.call_tool("bus_service_info", {"service_no": "63"})
        await c.call_tool("train_service_alerts", {})
        await c.call_tool("taxis_nearby", {"lat": 1.3, "long": 103.85})
        await c.call_tool("expressway_travel_times", {})
        await c.call_tool("bicycle_parking_nearby", {"lat": 1.3, "long": 103.85})
    endpoints = {e for e, _ in fake.calls}
    assert endpoints == {
        "BusServices",
        "TrainServiceAlerts",
        "Taxi-Availability",
        "EstTravelTimes",
        "BicycleParkingv2",
    }
    assert fake.closed


async def test_state_wires_all_wrappers_to_the_client():
    state = srv.AppState.from_client(FakeClient())
    wrappers = [state.bus, state.train, state.taxi, state.traffic, state.other]
    assert all(w.lta_api is state.client for w in wrappers)


async def test_missing_api_key_fails_on_start(monkeypatch):
    monkeypatch.delenv(srv.API_KEY_ENV_VAR, raising=False)
    with pytest.raises(Exception, match=srv.API_KEY_ENV_VAR):
        async with Client(srv.build_server()):
            pass


# ----------------------------------------------------------------------
# Bus
# ----------------------------------------------------------------------


async def test_bus_arrivals_trims_and_computes_minutes():
    data, fake = await call(
        {"v3/BusArrival": [ARRIVAL]}, "bus_arrivals", bus_stop_code="83139"
    )
    assert fake.calls == [("v3/BusArrival", {"BusStopCode": "83139"})]
    (svc,) = data["services"]
    assert svc["service"] == "63" and svc["operator"] == "SBST"
    first, second = svc["next_buses"]  # NextBus3 has no ETA and is dropped
    assert first["minutes"] == 5 and second["minutes"] == 11
    assert first["load"] == "seats available"
    assert first["type"] == "double deck"
    assert first["wheelchair_accessible"] is True
    assert second["wheelchair_accessible"] is False
    assert "OriginCode" not in str(data) and "Latitude" not in str(data)


async def test_bus_arrivals_with_service_passes_it_through():
    _, fake = await call(
        {"v3/BusArrival": [ARRIVAL]},
        "bus_arrivals",
        bus_stop_code="01012",
        service_no="63",
    )
    # leading zero must survive (it would not if coerced to int)
    assert fake.calls == [
        ("v3/BusArrival", {"BusStopCode": "01012", "ServiceNo": "63"})
    ]


@pytest.mark.parametrize("bad", ["123", "abcde", "1234567", ""])
async def test_bus_arrivals_rejects_bad_stop_code(bad):
    msg = await call_error({}, "bus_arrivals", bus_stop_code=bad)
    assert "5 digits" in msg


async def test_find_bus_stops_by_text_and_caches_the_stop_list():
    fake = FakeClient({"BusStops": STOPS})
    async with Client(srv.build_server(fake)) as c:
        r1 = await c.call_tool("find_bus_stops", {"query": "victoria"})
        r2 = await c.call_tool("find_bus_stops", {"query": "parkway"})
    assert [s["bus_stop_code"] for s in r1.data["stops"]] == ["01012", "01013"]
    assert r2.data["stops"][0]["bus_stop_code"] == "83139"
    assert sum(1 for e, _ in fake.calls if e == "BusStops") == 1


async def test_find_bus_stops_nearby_sorted_with_distance():
    data, _ = await call(
        {"BusStops": STOPS}, "find_bus_stops", lat=1.2966, long=103.8521, radius_km=0.5
    )
    codes = [s["bus_stop_code"] for s in data["stops"]]
    assert codes == ["01012", "01013"]  # Marine Parade is ~5 km away
    assert data["stops"][0]["distance_m"] < data["stops"][1]["distance_m"]


async def test_find_bus_stops_needs_some_criteria():
    assert "query" in await call_error({}, "find_bus_stops")
    assert "together" in await call_error({}, "find_bus_stops", lat=1.3)


async def test_find_bus_stops_limit_is_enforced():
    data, _ = await call({"BusStops": STOPS}, "find_bus_stops", query="a", limit=1)
    assert len(data["stops"]) == 1 and data["total_matches"] > 1


async def test_bus_service_info_trimmed_and_unknown_service():
    rec = {
        "ServiceNo": "63",
        "Operator": "SBST",
        "Direction": 1,
        "Category": "TRUNK",
        "OriginCode": "01012",
        "DestinationCode": "83139",
        "AM_Peak_Freq": "05-09",
        "AM_Offpeak_Freq": "08-12",
        "PM_Peak_Freq": "06-10",
        "PM_Offpeak_Freq": "10-14",
        "LoopDesc": "",
    }
    data, fake = await call({"BusServices": [rec]}, "bus_service_info", service_no="63")
    assert fake.calls == [("BusServices", {"ServiceNo": "63"})]
    assert data["operator"] == "SBST" and data["category"] == "TRUNK"
    assert data["directions"][0]["frequency_min"]["am_peak"] == "05-09"

    msg = await call_error({"BusServices": []}, "bus_service_info", service_no="999")
    assert "999" in msg


# ----------------------------------------------------------------------
# Train
# ----------------------------------------------------------------------


async def test_train_alerts_normal_and_disrupted():
    data, _ = await call({"TrainServiceAlerts": {"Status": 1}}, "train_service_alerts")
    assert data["status"] == "normal" and data["affected_segments"] == []

    disrupted = {
        "Status": 2,
        "AffectedSegments": [
            {
                "Line": "EWL",
                "Direction": "Both",
                "Stations": "EW21,EW22",
                "FreePublicBus": "EW21",
                "FreeMRTShuttle": "",
                "MRTShuttleDirection": "",
                "Unused": "x",
            }
        ],
        "Message": [{"Content": "Delay of 20 min", "CreatedDate": "2026-01-01"}],
    }
    data, _ = await call({"TrainServiceAlerts": disrupted}, "train_service_alerts")
    assert data["status"] == "disrupted"
    assert data["affected_segments"][0] == {
        "Line": "EWL",
        "Direction": "Both",
        "Stations": "EW21,EW22",
        "FreePublicBus": "EW21",
    }
    assert data["messages"][0]["Content"] == "Delay of 20 min"


async def test_train_crowd_realtime_filters_station():
    rows = [
        {"Station": "EW13", "StartTime": "t0", "EndTime": "t1", "CrowdLevel": "h"},
        {"Station": "EW14", "StartTime": "t0", "EndTime": "t1", "CrowdLevel": "l"},
    ]
    data, fake = await call(
        {"PCDRealTime": rows}, "train_station_crowd", train_line="EWL", station="ew13"
    )
    assert fake.calls == [("PCDRealTime", {"TrainLine": "EWL"})]
    assert data["stations"] == [{"station": "EW13", "crowd": "high", "as_of": "t0"}]


def _forecast_payload(stations: int = 1, level_for=lambda n, i: "l") -> list[dict]:
    """Real PCDForecast shape: one day record, 48 half-hour intervals/station."""
    day = "2026-01-01"
    intervals = [
        (f"{day}T{h:02d}:{m:02d}:00+08:00", i)
        for i, (h, m) in enumerate((h, m) for h in range(24) for m in (0, 30))
    ]
    return [
        {
            "Date": f"{day}T00:00:00+08:00",
            "Stations": [
                {
                    "Station": f"EW{n}",
                    "Interval": [
                        {"Start": start, "CrowdLevel": level_for(n, i)}
                        for start, i in intervals
                    ],
                }
                for n in range(1, stations + 1)
            ],
        }
    ]


async def test_train_crowd_forecast_is_a_windowed_run_length_timeline():
    # NOW is 12:00 UTC == 20:00 SGT. Levels by interval index: 40 == 20:00.
    levels = {40: "l", 41: "l", 42: "m", 43: "m", 44: "h", 45: "h"}
    rows = _forecast_payload(1, lambda n, i: levels.get(i, "l"))
    data, _ = await call(
        {"PCDForecast": rows}, "train_station_crowd", train_line="EWL", forecast=True
    )
    assert data["window_hours"] == 3
    (st,) = data["stations"]
    # default 3h window: 20:00-23:00; consecutive equal levels collapse to runs
    assert st["timeline"] == [
        {"from": "20:00", "crowd": "low"},
        {"from": "21:00", "crowd": "moderate"},
        {"from": "22:00", "crowd": "high"},
    ]  # 23:00 onwards is outside the 3h window


async def test_train_crowd_forecast_whole_line_is_bounded_by_size():
    """Real payload is ~95 KB for a line (33 stations x 48 intervals)."""
    rows = _forecast_payload(33, lambda n, i: "lmh"[(n + i) % 3])
    raw_size = len(json.dumps(rows))
    assert raw_size > 90_000  # guard: this fixture is as big as the real thing
    for hours in (1, 3, 24):
        data, _ = await call(
            {"PCDForecast": rows},
            "train_station_crowd",
            train_line="EWL",
            forecast=True,
            hours=hours,
        )
        assert len(json.dumps(data)) <= srv.MAX_RESPONSE_BYTES, hours


async def test_train_crowd_forecast_station_filter_and_hours_validation():
    rows = _forecast_payload(3)
    data, _ = await call(
        {"PCDForecast": rows},
        "train_station_crowd",
        train_line="EWL",
        forecast=True,
        station="ew2",
    )
    assert [s["station"] for s in data["stations"]] == ["EW2"]
    msg = await call_error(
        {"PCDForecast": rows},
        "train_station_crowd",
        train_line="EWL",
        forecast=True,
        hours=99,
    )
    assert "hours" in msg


async def test_train_crowd_rejects_unknown_line():
    msg = await call_error({}, "train_station_crowd", train_line="XYZ")
    assert "EWL" in msg  # validation error lists the allowed values


async def test_train_lifts_filter():
    rows = [
        {
            "Line": "NSL",
            "StationCode": "NS1",
            "StationName": "Jurong East",
            "LiftID": "B1L",
        },
        {
            "Line": "EWL",
            "StationCode": "EW1",
            "StationName": "Pasir Ris",
            "LiftID": "A1L",
        },
    ]
    data, _ = await call(
        {"v2/FacilitiesMaintenance": rows}, "train_lift_maintenance", station="jurong"
    )
    assert data["count"] == 1 and data["lifts"][0]["StationCode"] == "NS1"


# ----------------------------------------------------------------------
# Taxi
# ----------------------------------------------------------------------


async def test_taxis_nearby_counts_and_orders():
    taxis = [
        {"Latitude": 1.3005, "Longitude": 103.8500},  # ~55 m
        {"Latitude": 1.3100, "Longitude": 103.8500},  # ~1.1 km
        {"Latitude": 1.3050, "Longitude": 103.8500},  # ~555 m
        {"Latitude": 1.4000, "Longitude": 103.8500},  # far
    ]
    data, _ = await call(
        {"Taxi-Availability": taxis},
        "taxis_nearby",
        lat=1.3,
        long=103.85,
        radius_km=1.0,
        limit=2,
    )
    assert data["available_within_radius"] == 2
    assert data["available_island_wide"] == 4
    assert [n["distance_m"] for n in data["nearest"]] == [56, 556]


async def test_taxi_stands_nearby():
    stands = [
        {
            "TaxiCode": "A01",
            "Name": "Raffles Hotel",
            "Type": "Stand",
            "Bfa": "Yes",
            "Latitude": 1.2950,
            "Longitude": 103.8540,
        }
    ]
    data, _ = await call(
        {"TaxiStands": stands}, "taxi_stands_nearby", lat=1.2951, long=103.8541
    )
    (stand,) = data["stands"]
    assert stand["name"] == "Raffles Hotel" and stand["wheelchair_accessible"] is True


async def test_invalid_coordinates_fail_before_any_upstream_call():
    fake = FakeClient({"BusStops": STOPS, "CarParkAvailabilityv2": []})
    async with Client(srv.build_server(fake)) as c:
        for tool in ("find_bus_stops", "carpark_availability"):
            with pytest.raises(ToolError, match="outside Singapore"):
                await c.call_tool(tool, {"lat": 51.5, "long": -0.12})
    assert fake.calls == []


@pytest.mark.parametrize("lat,long", [(51.5, -0.12), (103.85, 1.3)])
async def test_coordinates_outside_singapore_rejected(lat, long):
    msg = await call_error({}, "taxis_nearby", lat=lat, long=long)
    assert "outside Singapore" in msg


# ----------------------------------------------------------------------
# Traffic / Other
# ----------------------------------------------------------------------


async def test_traffic_incidents_filter_and_limit():
    rows = [
        {"Type": "Accident", "Message": "AYE", "Latitude": 1.3, "Longitude": 103.7},
        {"Type": "Roadwork", "Message": "CTE", "Latitude": 1.4, "Longitude": 103.8},
        {"Type": "Accident", "Message": "PIE", "Latitude": 1.3, "Longitude": 103.9},
    ]
    data, _ = await call(
        {"TrafficIncidents": rows},
        "traffic_incidents",
        incident_type="accident",
        limit=1,
    )
    assert data["total"] == 2 and len(data["incidents"]) == 1
    assert data["incidents"][0]["message"] == "AYE"


async def test_expressway_travel_times_totals():
    rows = [
        {
            "Name": "PIE",
            "Direction": 1,
            "StartPoint": "A",
            "EndPoint": "B",
            "EstTime": 3,
        },
        {
            "Name": "PIE",
            "Direction": 1,
            "StartPoint": "B",
            "EndPoint": "C",
            "EstTime": 4,
        },
        {
            "Name": "PIE",
            "Direction": 2,
            "StartPoint": "C",
            "EndPoint": "B",
            "EstTime": 5,
        },
        {
            "Name": "CTE",
            "Direction": 1,
            "StartPoint": "X",
            "EndPoint": "Y",
            "EstTime": 9,
        },
    ]
    data, _ = await call(
        {"EstTravelTimes": rows}, "expressway_travel_times", expressway="pie"
    )
    assert data["totals_minutes"] == {"PIE dir 1": 7, "PIE dir 2": 5}
    data, _ = await call(
        {"EstTravelTimes": rows},
        "expressway_travel_times",
        expressway="PIE",
        direction=2,
    )
    assert len(data["segments"]) == 1


async def test_carpark_availability_by_name_and_proximity():
    rows = [
        {
            "Development": "Suntec City",
            "Area": "Marina",
            "AvailableLots": 120,
            "LotType": "C",
            "Agency": "URA",
            "Location": "1.2950 103.8580",
        },
        {
            "Development": "Suntec City",
            "Area": "Marina",
            "AvailableLots": 30,
            "LotType": "Y",
            "Agency": "URA",
            "Location": "1.2950 103.8580",
        },
        {
            "Development": "Far Away",
            "Area": "Tuas",
            "AvailableLots": 9,
            "LotType": "C",
            "Agency": "HDB",
            "Location": "1.3200 103.6500",
        },
    ]
    routes = {"CarParkAvailabilityv2": rows}
    data, _ = await call(routes, "carpark_availability", query="suntec")
    assert [c["available_lots"] for c in data["carparks"]] == [120]  # cars only

    data, _ = await call(
        routes, "carpark_availability", lat=1.2951, long=103.8581, radius_km=1
    )
    assert [c["development"] for c in data["carparks"]] == ["Suntec City"]
    assert data["carparks"][0]["distance_m"] < 50

    assert "query" in await call_error(routes, "carpark_availability")


async def test_flood_alerts_capped():
    rows = [{"Id": i} for i in range(30)]
    data, _ = await call({"PubFloodAlerts": rows}, "flood_alerts", limit=5)
    assert data["total"] == 30 and len(data["alerts"]) == 5


async def test_bicycle_parking_nearby():
    rows = [
        {
            "Description": "Bugis MRT",
            "Latitude": 1.3008,
            "Longitude": 103.8560,
            "RackType": "Yellow Box",
            "RackCount": 10,
            "ShelterIndicator": "Y",
        }
    ]
    data, fake = await call(
        {"BicycleParkingv2": rows}, "bicycle_parking_nearby", lat=1.3, long=103.856
    )
    assert fake.calls[0][1] == {"Lat": 1.3, "Long": 103.856, "Dist": 0.5}
    (loc,) = data["locations"]
    assert loc["sheltered"] is True and loc["rack_count"] == 10


def _ev_station(connector_statuses: list[str]) -> dict:
    """Real EVChargingPoints shape: charger -> plugTypes -> evIds."""
    return {
        "address": "2 ORCHARD TURN SINGAPORE 238801",
        "name": "ION ORCHARD",
        "longitude": 103.832032,
        "latitude": 1.30398,
        "locationId": "832032238801",
        "status": "",
        "chargingPoints": [
            {
                "status": st,
                "operatingHours": "",
                "operator": "EXAMPLE CHARGING PTE. LTD.",
                "position": "L7 8",
                "name": "ION ORCHARD",
                "id": "",
                "plugTypes": [
                    {
                        "plugType": "Type 2",
                        "powerRating": "AC",
                        "chargingSpeed": "22",
                        "price": "0.7400",
                        "priceType": "kWh",
                        "evIds": [{"id": "", "evCpId": f"CP-{i}", "status": st}],
                    }
                ],
            }
            for i, st in enumerate(connector_statuses)
        ],
    }


async def test_ev_charging_points_unwraps_and_summarises_nested_chargers():
    payload = [{"evLocationsData": [_ev_station(["0", "1", "1"])]}]
    data, fake = await call(
        {"EVChargingPoints": payload}, "ev_charging_points", postal_code="238801"
    )
    assert fake.calls == [("EVChargingPoints", {"PostalCode": "238801"})]
    assert data["total"] == 1  # one station, not one wrapper record
    (st,) = data["stations"]
    assert st["name"] == "ION ORCHARD" and st["connectors"] == 3
    assert st["connector_status"] == {"occupied": 1, "available": 2}
    assert st["plugs"] == [
        {
            "plug_type": "Type 2",
            "power": "AC",
            "speed_kw": "22",
            "price": "0.7400",
            "price_unit": "kWh",
            "connectors": 3,
        }
    ]
    assert "chargingPoints" not in str(data) and "evCpId" not in str(data)


async def test_ev_charging_points_big_site_stays_small_and_empty_is_ok():
    big = [{"evLocationsData": [_ev_station(["1"] * 200)]}]
    data, _ = await call(
        {"EVChargingPoints": big}, "ev_charging_points", postal_code="018956"
    )
    assert data["stations"][0]["connectors"] == 200
    assert len(json.dumps(data)) < 1_000  # 200 chargers -> aggregates only

    empty = [{"evLocationsData": []}]  # what LTA returns for an unknown code
    data, _ = await call(
        {"EVChargingPoints": empty}, "ev_charging_points", postal_code="999999"
    )
    assert data == {"total": 0, "stations": []}
    assert "6 digits" in await call_error({}, "ev_charging_points", postal_code="2388")


# ----------------------------------------------------------------------
# Size bounding
# ----------------------------------------------------------------------


def test_enforce_size_trims_largest_list_and_flags_truncation():
    result = {
        "total": 500,
        "items": [{"m": "x" * 200} for _ in range(500)],
        "tiny": [1],
    }
    out = srv.enforce_size(result, max_bytes=5_000)
    assert len(json.dumps(out)) <= 5_000
    assert out["truncated"] is True and out["tiny"] == [1] and out["total"] == 500
    assert 0 < len(out["items"]) < 500
    small = {"items": [1, 2, 3]}
    assert srv.enforce_size(small) is small  # untouched, no flag


async def test_wide_records_cannot_exceed_the_size_ceiling_despite_count_limit():
    # 50 records (the max `limit`) with ~2 KB messages each = ~100 KB raw
    rows = [
        {"Type": "Accident", "Message": "x" * 2000, "Latitude": 1.3, "Longitude": 103.8}
        for _ in range(60)
    ]
    data, _ = await call({"TrafficIncidents": rows}, "traffic_incidents", limit=50)
    assert len(json.dumps(data)) <= srv.MAX_RESPONSE_BYTES
    assert data["truncated"] is True and data["total"] == 60


# ----------------------------------------------------------------------
# Error handling
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "exc,expected",
    [
        (LTADataMallHTTPError("TrainServiceAlerts", 403), "API key"),
        (LTADataMallHTTPError("TrainServiceAlerts", 401), "LTA_API_KEY"),
        (LTADataMallHTTPError("TrainServiceAlerts", 429), "rate limit"),
        (LTADataMallHTTPError("TrainServiceAlerts", 503), "HTTP 503"),
        (TimeoutError(), "timed out"),
    ],
)
async def test_upstream_errors_become_clear_tool_errors(exc, expected):
    msg = await call_error({"TrainServiceAlerts": exc}, "train_service_alerts")
    assert expected in msg


async def test_connection_error_message():
    from aiohttp import ClientConnectionError

    msg = await call_error(
        {"TrainServiceAlerts": ClientConnectionError("boom")}, "train_service_alerts"
    )
    assert "Could not reach LTA DataMall" in msg


def test_describe_error_ignores_unknown_exceptions():
    assert srv.describe_error(KeyError("x")) is None


# ----------------------------------------------------------------------
# Optional-dependency behaviour and CLI
# ----------------------------------------------------------------------


def _run_without_fastmcp(code: str) -> subprocess.CompletedProcess:
    """Run ``code`` in a fresh interpreter where ``import fastmcp`` fails."""
    prelude = textwrap.dedent(
        """\
        import sys
        sys.modules["fastmcp"] = None  # makes `import fastmcp` raise ImportError
        """
    )
    src = os.path.join(os.path.dirname(__file__), "..", "src")
    return subprocess.run(
        [sys.executable, "-I", "-c", prelude + textwrap.dedent(code)],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": src},
    )


def test_core_sdk_and_server_module_import_without_fastmcp():
    r = _run_without_fastmcp(
        """\
        import ltasg, ltasg.mcp.server
        from ltasg import Bus, Train, Taxi, Traffic, Other
        print("ok")
        """
    )
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "ok"


def test_main_prints_install_hint_when_fastmcp_missing():
    r = _run_without_fastmcp(
        """\
        from ltasg.mcp.server import main
        main([])
        """
    )
    assert r.returncode == 1
    assert "pip install 'ltasg[mcp]'" in r.stderr
    assert r.stdout == ""  # stdout is the MCP protocol channel; never pollute it
    assert "Traceback" not in r.stderr


def test_main_requires_api_key(monkeypatch, capsys):
    monkeypatch.delenv(srv.API_KEY_ENV_VAR, raising=False)
    with pytest.raises(SystemExit) as exc:
        srv.main([])
    assert exc.value.code == 2
    assert srv.API_KEY_ENV_VAR in capsys.readouterr().err


def test_main_runs_stdio_by_default_and_http_on_request(monkeypatch):
    runs: list[tuple[tuple, dict]] = []

    class Spy:
        def run(self, *a, **kw):
            runs.append((a, kw))

    monkeypatch.setenv(srv.API_KEY_ENV_VAR, "test-key")
    monkeypatch.setattr(srv, "build_server", lambda client=None: Spy())

    srv.main([])
    srv.main(["--transport", "http", "--host", "0.0.0.0", "--port", "9000"])

    assert runs[0] == ((), {"show_banner": False})
    assert runs[1] == ((), {"transport": "http", "host": "0.0.0.0", "port": 9000})
