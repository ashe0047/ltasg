"""Tests for the optional MCP server. No network: the LTA client is faked."""

import asyncio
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
    "plan_departure",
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
    # An empty ServiceNo means "every service" to DataMall (verified live).
    assert fake.calls == [("v3/BusArrival", {"BusStopCode": "83139", "ServiceNo": ""})]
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
    monkeypatch.delenv(srv.TOKEN_ENV_VAR, raising=False)
    monkeypatch.setattr(srv, "build_server", lambda client=None, **kw: Spy())

    srv.main([])
    srv.main(["--transport", "http", "--host", "127.0.0.1", "--port", "9000"])

    assert runs[0] == ((), {"show_banner": False})
    assert runs[1] == ((), {"transport": "http", "host": "127.0.0.1", "port": 9000})


# ----------------------------------------------------------------------
# HTTP authentication
# ----------------------------------------------------------------------

GOOD_TOKEN = "t" * 24  # synthetic; never a real credential


@pytest.mark.parametrize(
    "host,expected",
    [
        ("127.0.0.1", True),
        ("127.5.5.5", True),
        ("::1", True),
        ("[::1]", True),
        ("localhost", True),
        ("LOCALHOST", True),
        ("0.0.0.0", False),
        ("192.168.1.10", False),
        ("::", False),
        ("example.com", False),
    ],
)
def test_is_loopback_host(host, expected):
    assert srv.is_loopback_host(host) is expected


def _main_with(monkeypatch, argv, token=None):
    built: dict = {}

    class Spy:
        def run(self, *a, **kw):
            built["run"] = kw

    def fake_build(client=None, **kw):
        built["build"] = kw
        return Spy()

    monkeypatch.setenv(srv.API_KEY_ENV_VAR, "test-key")
    if token is None:
        monkeypatch.delenv(srv.TOKEN_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(srv.TOKEN_ENV_VAR, token)
    monkeypatch.setattr(srv, "build_server", fake_build)
    srv.main(argv)
    return built


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10", "::", "example.com"])
def test_http_off_loopback_without_token_refuses_to_start(monkeypatch, capsys, host):
    with pytest.raises(SystemExit) as exc:
        _main_with(monkeypatch, ["--transport", "http", "--host", host])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert srv.TOKEN_ENV_VAR in err and "non-loopback" in err


def test_http_short_token_is_rejected(monkeypatch, capsys):
    with pytest.raises(SystemExit) as exc:
        _main_with(monkeypatch, ["--transport", "http"], token="short")
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "at least" in err and "short" not in err.replace("must be at least", "")


def test_http_off_loopback_with_token_starts_and_passes_token(monkeypatch):
    built = _main_with(
        monkeypatch, ["--transport", "http", "--host", "0.0.0.0"], token=GOOD_TOKEN
    )
    assert built["build"] == {"auth_token": GOOD_TOKEN}
    assert built["run"]["host"] == "0.0.0.0"


def test_http_on_loopback_needs_no_token_but_uses_one_if_set(monkeypatch):
    assert _main_with(monkeypatch, ["--transport", "http"])["build"] == {
        "auth_token": None
    }
    built = _main_with(monkeypatch, ["--transport", "http"], token=GOOD_TOKEN)
    assert built["build"] == {"auth_token": GOOD_TOKEN}


def test_stdio_never_uses_the_http_token(monkeypatch):
    built = _main_with(monkeypatch, [], token=GOOD_TOKEN)
    assert built["build"] == {"auth_token": None}


async def test_bearer_verifier_accepts_only_the_exact_token():
    verifier = srv._bearer_verifier(GOOD_TOKEN)
    assert await verifier.verify_token(GOOD_TOKEN) is not None
    for bad in ("", "x", GOOD_TOKEN[:-1], GOOD_TOKEN + "x", GOOD_TOKEN.upper()):
        assert await verifier.verify_token(bad) is None


# ----------------------------------------------------------------------
# Server identity and advertised capabilities
# ----------------------------------------------------------------------


async def test_server_reports_ltasg_version_not_fastmcps():
    import ltasg

    async with Client(srv.build_server(FakeClient())) as c:
        assert c.server_info.name == "ltasg"
        assert c.server_info.version == ltasg.__version__


async def test_advertises_only_capabilities_it_uses():
    async with Client(srv.build_server(FakeClient())) as c:
        caps = c.server_capabilities
    assert caps.tools is not None and caps.tools.list_changed is False
    assert caps.prompts is not None and caps.prompts.list_changed is False
    assert caps.resources is None  # no resources, so no subscribe/list_changed
    assert caps.logging is None  # no log messages are ever emitted


# ----------------------------------------------------------------------
# plan_departure: pure planning logic (frozen clock: 20:00 SGT)
# ----------------------------------------------------------------------

SGT = srv.SGT
NOW_SGT = NOW.astimezone(SGT)  # 2026-01-01 20:00 SGT


def _bus(hhmm: str | None, load="SEA", feature="WAB", type_="DD", offset="+08:00"):
    if hhmm is None:
        return {"EstimatedArrival": ""}
    return {
        "EstimatedArrival": f"2026-01-01T{hhmm}:00{offset}",
        "Load": load,
        "Feature": feature,
        "Type": type_,
    }


def _svc(no, *etas, **kw):
    slots = ("NextBus", "NextBus2", "NextBus3")
    rec = {"ServiceNo": no, "Operator": "SBST"}
    for slot, eta in zip(slots, list(etas) + [None] * 3, strict=False):
        rec[slot] = _bus(eta, **kw)
    return rec


ARRIVALS = [
    _svc("190", "20:12", "20:24", "20:36"),
    _svc("63", "20:15", "20:27", "20:41", load="SDA", feature=""),
]


def plan(arrivals=ARRIVALS, walk=5, rf=None, rt=None, wanted=None):
    return srv.build_departure_plan(arrivals, NOW_SGT, walk, rf, rt, wanted)


def at(hhmm: str):
    return srv.parse_sgt_time(hhmm, NOW_SGT)


def test_plan_sorted_by_leave_by_with_all_times_in_sgt():
    p = plan()
    got = [(o["service"], o["arrival"], o["leave_by"]) for o in p["options"]]
    assert got[:3] == [
        ("190", "20:12", "20:07"),
        ("63", "20:15", "20:10"),
        ("190", "20:24", "20:19"),
    ]
    first = p["options"][0]
    assert first["leave_in_minutes"] == 7 and first["arrives_in_minutes"] == 12
    assert first["leave_by_at"] == "2026-01-01T20:07:00+08:00"
    assert first["load"] == "seats available" and first["wheelchair_accessible"]
    assert p["options"][1]["wheelchair_accessible"] is False
    assert p["recommendation"] == (
        "190 at 20:12 - leave by 20:07 (in 7 min). Next: 190 at 20:24 (leave by 20:19)."
    )


def test_plan_converts_non_sgt_arrival_timestamps():
    utc = [_svc("190", "12:12", offset="+00:00")]  # 12:12 UTC == 20:12 SGT
    (opt,) = plan(utc)["options"]
    assert opt["arrival"] == "20:12" and opt["leave_by"] == "20:07"


def test_plan_walk_time_removes_buses_you_cannot_make():
    p = plan(walk=15)  # 190@20:12 -> leave 19:57, already gone; 63@20:15 -> 20:00 ok
    assert [o["service"] for o in p["options"]][:2] == ["63", "190"]
    assert p["options"][0]["leave_by"] == "20:00"
    assert p["options"][0]["leave_in_minutes"] == 0
    assert p["recommendation"].startswith("63 at 20:15 - leave now")


def test_plan_ready_from_skips_earlier_buses():
    p = plan(rf=at("20:10"))
    assert [(o["service"], o["leave_by"]) for o in p["options"]][0] == ("63", "20:10")


def test_plan_ready_to_excludes_later_departures():
    p = plan(rt=at("20:15"))
    assert {o["leave_by"] for o in p["options"]} <= {"20:07", "20:10"}
    assert len(p["options"]) == 2


def test_plan_window_beyond_three_buses_is_flagged_not_guessed():
    p = plan(rt=at("21:00"))
    notes = " ".join(p["notes"])
    assert "Service 190" in notes and "Service 63" in notes
    assert "only reports the next 3 buses" in notes and "20:31" in notes
    assert "cannot be predicted" in notes


def test_plan_nothing_catchable_in_the_future_window():
    p = plan(rf=at("21:00"))
    assert p["options"] == []
    assert p["recommendation"] == "No catchable bus is known for leaving from 21:00."
    assert any("cannot be predicted" in n for n in p["notes"])


def test_plan_window_inside_the_data_has_no_coverage_note():
    assert plan(rf=at("20:05"), rt=at("20:25"))["notes"] == []


def test_plan_fewer_than_three_buses_is_not_flagged_as_data_limit():
    p = plan([_svc("190", "20:12")], rt=at("21:00"))
    assert p["notes"] == [] and len(p["options"]) == 1


def test_plan_service_filter_and_missing_service_note():
    p = plan(wanted=srv.split_services(["63", "999"]))
    assert {o["service"] for o in p["options"]} == {"63"}
    assert any("Service 999 has no buses" in n for n in p["notes"])


def test_plan_caps_options_and_says_so():
    many = [_svc(str(n), "20:30", "20:31", "20:32") for n in range(100, 106)]
    p = plan(many)
    assert len(p["options"]) == srv.PLAN_MAX_OPTIONS
    assert any("Showing the first 8 of 18" in n for n in p["notes"])


def test_plan_limited_standing_is_mentioned():
    p = plan([_svc("190", "20:12", load="LSD")])
    assert "limited standing" in p["recommendation"]


@pytest.mark.parametrize(
    "text,expected",
    [("08:05", (8, 5)), ("8:05", (8, 5)), ("0805", (8, 5)), ("23:59", (23, 59))],
)
def test_parse_sgt_time_formats(text, expected):
    morning = datetime(2026, 1, 1, 6, 0, tzinfo=SGT)
    got = srv.parse_sgt_time(text, morning)
    assert (got.hour, got.minute) == expected and got.tzinfo == SGT


def test_parse_sgt_time_iso_and_rollover_and_errors():
    assert srv.parse_sgt_time("2026-01-01T08:30:00", NOW_SGT).hour == 8  # naive = SGT
    assert srv.parse_sgt_time("2026-01-01T00:30:00+00:00", NOW_SGT).hour == 8
    late = datetime(2026, 1, 1, 23, 50, tzinfo=SGT)
    assert srv.parse_sgt_time("06:30", late).day == 2  # tomorrow morning
    soon_past = datetime(2026, 1, 1, 6, 40, tzinfo=SGT)
    assert srv.parse_sgt_time("06:30", soon_past).day == 1  # just passed: today
    for bad in ("25:00", "8:75", "soon", ""):
        with pytest.raises(srv.InputError):
            srv.parse_sgt_time(bad, NOW_SGT)


def test_train_status_line_variants():
    assert srv.train_status_line({"Status": 1}) == "Trains running normally."
    line = srv.train_status_line(
        {
            "Status": 2,
            "AffectedSegments": [{"Line": "EWL", "Stations": "EW21,EW22"}],
            "Message": [{"Content": "Delay of 20 min"}],
        }
    )
    assert line == "Train disruption - EWL: EW21,EW22. Delay of 20 min"
    assert "unavailable (HTTP 503" in srv.train_status_line(None, "HTTP 503 ...")
    long = srv.train_status_line({"Status": 2, "Message": [{"Content": "x" * 500}]})
    assert len(long) <= 240 and long.endswith("...")


# ----------------------------------------------------------------------
# plan_departure: the tool end to end
# ----------------------------------------------------------------------

PLAN_ROUTES = {
    "v3/BusArrival": ARRIVALS,
    "TrainServiceAlerts": {"Status": 1},
    "BusStops": STOPS,
}


async def test_plan_departure_by_code_is_stateless_and_complete():
    data, fake = await call(
        PLAN_ROUTES, "plan_departure", bus_stop="83139", walk_minutes=5
    )
    assert ("v3/BusArrival", {"BusStopCode": "83139", "ServiceNo": ""}) in fake.calls
    assert not any(e == "BusStops" for e, _ in fake.calls)  # code needs no lookup
    assert data["as_of"] == "20:00" and data["timezone"] == "Asia/Singapore"
    assert data["stop"]["code"] == "83139" and data["walk_minutes"] == 5
    assert data["window"] == {"ready_from": "20:00", "ready_to": None}
    assert data["recommendation"].startswith("190 at 20:12 - leave by 20:07")
    assert data["train_status"] == "Trains running normally."
    assert len(data["options"]) == 6 and data["notes"] == []


async def test_plan_departure_resolves_a_unique_stop_name():
    data, _ = await call(
        PLAN_ROUTES, "plan_departure", bus_stop="parkway parade", walk_minutes=3
    )
    assert data["stop"] == {
        "code": "83139",
        "name": "Opp Parkway Parade",
        "road": "Marine Parade Rd",
    }


async def test_plan_departure_ambiguous_name_lists_codes_and_does_not_guess():
    msg = await call_error(
        PLAN_ROUTES, "plan_departure", bus_stop="victoria", walk_minutes=3
    )
    assert "will not guess" in msg and "01012" in msg and "01013" in msg


async def test_plan_departure_unknown_name_and_leading_zero_code():
    assert "No bus stop matches" in await call_error(
        PLAN_ROUTES, "plan_departure", bus_stop="atlantis", walk_minutes=3
    )
    _, fake = await call(
        PLAN_ROUTES, "plan_departure", bus_stop="01012", walk_minutes=3
    )
    assert ("v3/BusArrival", {"BusStopCode": "01012", "ServiceNo": ""}) in fake.calls


async def test_plan_departure_service_filter_accepts_comma_strings():
    data, _ = await call(
        PLAN_ROUTES,
        "plan_departure",
        bus_stop="83139",
        walk_minutes=5,
        services=["190, 999"],
    )
    assert {o["service"] for o in data["options"]} == {"190"}
    assert any("Service 999" in n for n in data["notes"])


async def test_plan_departure_ready_window_flags_data_limit():
    data, _ = await call(
        PLAN_ROUTES,
        "plan_departure",
        bus_stop="83139",
        walk_minutes=5,
        ready_from="20:05",
        ready_to="21:00",
    )
    assert data["window"] == {"ready_from": "20:05", "ready_to": "21:00"}
    assert any("cannot be predicted" in n for n in data["notes"])


async def test_plan_departure_survives_train_feed_failure():
    routes = {**PLAN_ROUTES, "TrainServiceAlerts": LTADataMallHTTPError("TSA", 503)}
    data, _ = await call(routes, "plan_departure", bus_stop="83139", walk_minutes=5)
    assert data["options"] and "Train status unavailable" in data["train_status"]


async def test_plan_departure_bus_failure_is_a_clear_error():
    routes = {**PLAN_ROUTES, "v3/BusArrival": LTADataMallHTTPError("BA", 403)}
    msg = await call_error(routes, "plan_departure", bus_stop="83139", walk_minutes=5)
    assert "API key" in msg


@pytest.mark.parametrize(
    "args,fragment",
    [
        ({"ready_to": "19:00"}, "already passed"),
        ({"ready_from": "20:30", "ready_to": "20:20"}, "earlier than ready_from"),
        ({"ready_from": "tomorrow-ish"}, "Could not read time"),
        ({"ready_from": "25:00"}, "valid 24-hour"),
        ({"walk_minutes": -1}, "walk_minutes"),
        ({"walk_minutes": 500}, "walk_minutes"),
        ({"bus_stop": "   "}, "5-digit"),
    ],
)
async def test_plan_departure_rejects_bad_input_before_any_upstream_call(
    args, fragment
):
    fake = FakeClient(PLAN_ROUTES)
    full = {"bus_stop": "83139", "walk_minutes": 5, **args}
    async with Client(srv.build_server(fake)) as c:
        with pytest.raises(ToolError, match=fragment):
            await c.call_tool("plan_departure", full)
    assert fake.calls == []


# ----------------------------------------------------------------------
# Prompt
# ----------------------------------------------------------------------


async def test_morning_commute_prompt_is_advertised_and_templated():
    async with Client(srv.build_server(FakeClient())) as c:
        prompts = await c.list_prompts()
        assert [p.name for p in prompts] == ["morning_commute"]
        got = await c.get_prompt(
            "morning_commute",
            {
                "bus_stop": "83139",
                "walk_minutes": "6",
                "services": "190, 63",
                "ready_to": "08:15",
            },
        )
    text = got.messages[0].content.text
    assert (
        "plan_departure(bus_stop='83139', walk_minutes=6, services=['190', '63']"
        in text
    )
    assert "ready_to='08:15'" in text
    for must in (
        "leave_by_at",
        "recommendation",
        "train_status",
        "notes",
        "HEADS-UP",
        "LEAVE NOW",
    ):
        assert must in text
    assert "Do not poll" in text and "Never invent timings" in text


# ----------------------------------------------------------------------
# Progress on the slow first bus-stop load
# ----------------------------------------------------------------------


class SlowStops(FakeClient):
    async def fetch(self, endpoint, query_params=None, records_key="value"):
        if endpoint == "BusStops":
            await asyncio.sleep(0.05)
        return await super().fetch(endpoint, query_params, records_key)


async def test_cold_bus_stop_load_reports_progress_and_warm_does_not():
    events: list[tuple] = []

    async def on_progress(progress, total, message):
        events.append((progress, total, message))

    async with Client(
        srv.build_server(SlowStops({"BusStops": STOPS})), progress_handler=on_progress
    ) as c:
        await c.call_tool("find_bus_stops", {"query": "victoria"})
        cold = list(events)
        await c.call_tool("find_bus_stops", {"query": "parkway"})
    assert cold and "bus stop list" in cold[0][2] and cold[0][1] is None
    progress_values = [e[0] for e in cold]
    assert progress_values == sorted(set(progress_values))  # strictly increasing
    assert events == cold  # warm cache: no further progress


async def test_plan_departure_by_name_also_reports_progress_when_cold():
    events: list[tuple] = []

    async def on_progress(progress, total, message):
        events.append(message)

    routes = {**PLAN_ROUTES}
    async with Client(
        srv.build_server(SlowStops(routes)), progress_handler=on_progress
    ) as c:
        await c.call_tool("plan_departure", {"bus_stop": "parkway", "walk_minutes": 3})
    assert events and "bus stop list" in events[0]


# ----------------------------------------------------------------------
# Review fixes: blank input, stop-cache resilience, error masking, radius
# ----------------------------------------------------------------------


async def test_bus_arrivals_service_filter_is_stripped_and_blank_means_all():
    _, fake = await call(
        {"v3/BusArrival": [ARRIVAL]},
        "bus_arrivals",
        bus_stop_code="83139",
        service_no=" 63 ",
    )
    assert fake.calls[0][1] == {"BusStopCode": "83139", "ServiceNo": "63"}
    _, fake = await call(
        {"v3/BusArrival": [ARRIVAL]},
        "bus_arrivals",
        bus_stop_code="83139",
        service_no="   ",
    )
    assert fake.calls[0][1] == {"BusStopCode": "83139", "ServiceNo": ""}


@pytest.mark.parametrize("blank", ["", " ", "\t \n"])
async def test_blank_text_is_rejected_before_any_upstream_call(blank):
    for tool, args in [
        ("find_bus_stops", {"query": blank}),
        ("carpark_availability", {"query": blank}),
    ]:
        fake = FakeClient({})
        async with Client(srv.build_server(fake)) as c:
            with pytest.raises(ToolError, match="query"):
                await c.call_tool(tool, args)
        assert fake.calls == [], tool
    fake = FakeClient({})
    async with Client(srv.build_server(fake)) as c:
        with pytest.raises(ToolError, match="blank"):
            await c.call_tool("bus_service_info", {"service_no": blank})
    # Used to download every service (a large paged fetch) for "   ".
    assert fake.calls == []


async def test_blank_query_with_coordinates_falls_back_to_the_coordinates():
    data, _ = await call(
        {"BusStops": STOPS}, "find_bus_stops", query="  ", lat=1.2966, long=103.8521
    )
    assert {s["bus_stop_code"] for s in data["stops"]} == {"01012", "01013"}


def test_clean_text():
    assert srv.clean_text(None, "x") is None
    assert srv.clean_text("  ", "x") is None
    assert srv.clean_text(" a b ", "x") == "a b"
    with pytest.raises(srv.InputError, match="x must not be blank"):
        srv.clean_text(" ", "x", required=True)


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _state(monkeypatch, fake):
    clock = _Clock()
    monkeypatch.setattr(srv.time, "monotonic", clock)
    return srv.AppState.from_client(fake), clock


async def test_stop_cache_serves_stale_list_when_refresh_fails_and_backs_off(
    monkeypatch,
):
    fake = FakeClient({"BusStops": STOPS})
    state, clock = _state(monkeypatch, fake)
    assert await state.bus_stops() == STOPS
    fake.routes["BusStops"] = LTADataMallHTTPError("BusStops", 429)

    clock.t += srv.BUS_STOPS_TTL_SECONDS + 1  # expired: refresh is attempted
    assert await state.bus_stops() == STOPS  # ... fails, stale list is served
    attempts = sum(1 for e, _ in fake.calls if e == "BusStops")
    assert attempts == 2

    clock.t += srv.BUS_STOPS_RETRY_SECONDS - 1  # still backing off
    assert await state.bus_stops() == STOPS
    assert sum(1 for e, _ in fake.calls if e == "BusStops") == attempts

    clock.t += 2  # back-off over: one more try, which now succeeds
    fake.routes["BusStops"] = STOPS[:1]
    assert await state.bus_stops() == STOPS[:1]
    assert sum(1 for e, _ in fake.calls if e == "BusStops") == attempts + 1
    await state.bus_stops()  # fresh again
    assert sum(1 for e, _ in fake.calls if e == "BusStops") == attempts + 1


async def test_stop_cache_cold_failure_is_not_retried_on_every_call(monkeypatch):
    fake = FakeClient({"BusStops": LTADataMallHTTPError("BusStops", 429)})
    state, clock = _state(monkeypatch, fake)
    with pytest.raises(LTADataMallHTTPError):
        await state.bus_stops()
    with pytest.raises(LTADataMallHTTPError):  # same error, no new upstream call
        await state.bus_stops()
    assert len(fake.calls) == 1
    clock.t += srv.BUS_STOPS_RETRY_SECONDS + 1
    fake.routes["BusStops"] = STOPS
    assert await state.bus_stops() == STOPS
    assert len(fake.calls) == 2


async def test_stop_lookup_tool_reports_rate_limit_during_backoff():
    routes = {"BusStops": LTADataMallHTTPError("BusStops", 429)}
    fake = FakeClient(routes)
    async with Client(srv.build_server(fake)) as c:
        for _ in range(2):
            with pytest.raises(ToolError, match="rate limit"):
                await c.call_tool("find_bus_stops", {"query": "victoria"})
    assert len(fake.calls) == 1


async def test_unexpected_errors_are_masked_but_known_ones_stay_clear():
    secret = "token=abc123 /home/user/secret/path"
    msg = await call_error(
        {"BusServices": RuntimeError(secret)}, "bus_service_info", service_no="63"
    )
    assert "abc123" not in msg and "/home/user" not in msg
    msg = await call_error(
        {"BusServices": LTADataMallHTTPError("BusServices", 429)},
        "bus_service_info",
        service_no="63",
    )
    assert "rate limit" in msg
    assert "No bus service" in await call_error(
        {"BusServices": []}, "bus_service_info", service_no="999"
    )


async def test_bicycle_parking_respects_the_requested_radius():
    def rack(name, lat):
        return {
            "Description": name,
            "Latitude": lat,
            "Longitude": 103.856,
            "RackType": "Yellow Box",
            "RackCount": 4,
            "ShelterIndicator": "N",
        }

    rows = [rack("near", 1.3027), rack("outside", 1.3054)]  # ~300 m and ~600 m
    data, _ = await call(
        {"BicycleParkingv2": rows},
        "bicycle_parking_nearby",
        lat=1.3,
        long=103.856,
        radius_km=0.5,
    )
    assert [x["description"] for x in data["locations"]] == ["near"]
    data, _ = await call(
        {"BicycleParkingv2": rows},
        "bicycle_parking_nearby",
        lat=1.3,
        long=103.856,
        radius_km=1.0,
    )
    assert [x["description"] for x in data["locations"]] == ["near", "outside"]


def test_time_helpers_share_one_parser():
    aware = "2026-01-01T12:05:00+00:00"
    assert srv._parse_arrival(aware).hour == 20  # converted to Singapore time
    assert srv._parse_arrival("2026-01-01T12:05:00") is None  # naive
    assert srv._parse_arrival("nonsense") is None and srv._parse_arrival("") is None
    assert srv._minutes_until(aware, NOW) == 5
    assert srv._minutes_until("2026-01-01T11:00:00+00:00", NOW) == 0  # past
    assert srv._minutes_until("2026-01-01T12:05:00", NOW) is None
    assert srv._hhmm("2026-01-01T07:30:00+08:00") == "07:30"
    assert srv._hhmm("bad") == "bad"


@pytest.mark.parametrize(
    "exc,needle",
    [
        (LTADataMallHTTPError("X", 404), "not found"),
        (LTADataMallHTTPError("X", 503), "problems"),
        (LTADataMallHTTPError("X", 418), "HTTP 418"),
        (TimeoutError(), "timed out"),
        (srv.ClientError(), "Could not reach"),
    ],
)
def test_describe_error_covers_every_branch(exc, needle):
    assert needle in (srv.describe_error(exc) or "")
    assert srv.describe_error(ValueError("x")) is None


def test_limit_clamps():
    assert srv._limit(0) == 1 and srv._limit(500) == 50 and srv._limit(7) == 7
