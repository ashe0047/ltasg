# ltasg

[![CI](https://github.com/ashe0047/ltasg/actions/workflows/ci.yml/badge.svg)](https://github.com/ashe0047/ltasg/actions/workflows/ci.yml)
[![PyPI version](https://img.shields.io/pypi/v/ltasg?logo=pypi)](https://pypi.org/project/ltasg/)
[![Python versions](https://img.shields.io/pypi/pyversions/ltasg.svg?logo=python)](https://pypi.org/project/ltasg/)
[![License](https://img.shields.io/badge/license-MIT-blue.svg)](https://opensource.org/licenses/MIT)

Async Python client for Singapore’s [LTA DataMall API](https://datamall.lta.gov.sg/), covering bus, train, taxi, traffic, and passenger-volume data. The same package also ships an optional [MCP server](#mcp-server) so AI assistants can query live Singapore transport data.

## Requirements

- Python 3.12 or newer
- An LTA DataMall API key

## Installation

```sh
python -m pip install ltasg
```

## API key setup

Request an API key from the [LTA DataMall portal](https://datamall.lta.gov.sg/). Keep the key private and provide it when creating a client. The library does not read or persist credentials automatically. (Only the optional [MCP server](#mcp-server) reads `LTA_API_KEY` from the environment.)

## Usage

Clients are asynchronous context managers. The context closes the underlying `aiohttp` session when the client is no longer needed.

```python
import asyncio
import os

from ltasg.transport.bus import Bus


async def main() -> None:
    api_key = os.environ["LTA_API_KEY"]

    async with Bus(api_key=api_key) as bus:
        arrivals = await bus.arrival(71111, "63")
        print(arrivals)


if __name__ == "__main__":
    asyncio.run(main())
```

## Supported API groups

The client exposes the 30 upstream DataMall APIs implemented by this project. `Stop Services` is an additional convenience helper: it fetches Bus Routes once and filters service numbers locally, so it is not counted as a separate upstream endpoint.

- **Bus:** arrival, services, routes, stops, passenger volume by bus stops, passenger volume by origin-destination bus stops, and planned bus routes
- **Train:** service alerts, facilities maintenance, real-time and forecast station crowd density, and passenger volume by train stations and origin-destination train stations
- **Taxi:** availability and taxi stands
- **Traffic:** carpark availability, estimated travel times, faulty traffic lights, planned road openings, approved road works, traffic images, traffic incidents, traffic speed bands, VMS/EMAS, traffic flow, and flood alerts
- **Other:** bicycle parking, geospatial whole island, EV charging points, and batched EV charging points

Some passenger-volume and traffic-flow APIs return a DataMall download link rather than the dataset itself. Refer to the method docstrings and the official guide for response details.

## MCP server

`ltasg` can also run as a [Model Context Protocol](https://modelcontextprotocol.io/) server, so assistants such as Claude can answer questions like “when is the next 63 at the stop opposite Parkway Parade?” or “are there taxis near me?”. It is built with [FastMCP](https://gofastmcp.com/) and is **optional**: `pip install ltasg` still installs only `aiohttp`.

```sh
python -m pip install 'ltasg[mcp]'
export LTA_API_KEY=your-datamall-account-key
ltasg-mcp                       # stdio (default), for local MCP clients
```

Example client configuration (Claude Desktop, Claude Code, Cursor, and similar):

```json
{
  "mcpServers": {
    "ltasg": {
      "command": "ltasg-mcp",
      "env": { "LTA_API_KEY": "your-datamall-account-key" }
    }
  }
}
```

With [uv](https://docs.astral.sh/uv/) you can skip the install step: `"command": "uvx", "args": ["--from", "ltasg[mcp]", "ltasg-mcp"]`.

`ltasg-mcp --transport http --host 127.0.0.1 --port 8000` serves over HTTP instead. The HTTP transport has no authentication, so keep it on localhost or put it behind your own authenticating proxy; anyone who can reach it can spend your DataMall quota.

### Tools

All tools are read-only and return trimmed results rather than raw DataMall payloads. Every result is also capped at about 20 KB; if a result is cut to fit, it includes `"truncated": true`.

| Tool | What it answers |
| --- | --- |
| `bus_arrivals` | Minutes until the next three buses at a stop, with crowding and wheelchair access; one service or all of them |
| `find_bus_stops` | Find a stop code by name/road, or by proximity to a coordinate |
| `bus_service_info` | Operator, category, terminal stops and frequencies for a service |
| `train_service_alerts` | Current MRT/LRT disruptions and shuttle/bus details |
| `train_station_crowd` | Platform crowd level per station on a line, now or as a compact forecast timeline for the next few hours |
| `train_lift_maintenance` | Lifts under maintenance, optionally for one station |
| `taxis_nearby` | Taxi count around a point and the nearest few |
| `taxi_stands_nearby` | Nearest taxi stands, with wheelchair accessibility |
| `traffic_incidents` | Current accidents, breakdowns and roadworks |
| `expressway_travel_times` | Segment travel times with per-direction totals |
| `carpark_availability` | Available lots by name and/or distance |
| `flood_alerts` | Active PUB flood alerts |
| `bicycle_parking_nearby` | Bicycle parking near a point |
| `ev_charging_points` | EV charging stations at a postal code: connectors by status, plug types, power and price |
| `plan_departure` | Which bus to catch and when to leave: catchable buses with leave-by time, load and wheelchair access, a one-line recommendation and a train status line |

Not exposed: the large passenger-volume, geospatial and batch downloads (they return download links rather than answers), traffic speed bands, and the raw bulk bus-route/stop dumps. Use the Python SDK for those.

### Morning commute

`plan_departure` answers “which bus should I take, and when do I need to leave?” without opening a transport app. It is stateless, so the caller supplies the stop, walking time and services each time:

```text
plan_departure(bus_stop="92049", walk_minutes=4, services=["47", "196"],
               ready_from="08:05", ready_to="08:20")
```

- `bus_stop` is a 5-digit code or a stop name (a name that matches several stops is refused with the candidate codes, never guessed).
- `leave_by` is the bus's arrival minus `walk_minutes`. Buses you can no longer make are dropped; the rest are sorted by `leave_by`, with minutes until you must leave, load and wheelchair access.
- `ready_from` / `ready_to` are Singapore-time `HH:MM` (default: now, no upper limit). All times in the result are Singapore time, so the caller never converts anything.
- DataMall reports only the next three buses per service (roughly 30 minutes). If your window reaches past that, `notes` says so instead of guessing; check again closer to the time.

The `morning_commute` prompt tells an assistant how to use it: send a heads-up with the recommendation and train status, set one reminder at `leave_by_at`, then re-check and send “leave now” (arrivals shift by a few minutes). Scheduling and messaging belong to the assistant; ltasg only does the bus maths.

### Securing the HTTP transport

stdio needs no authentication. For `--transport http`:

- On a loopback host (`127.0.0.1`, `::1`, `localhost`) a token is optional.
- On any other host the server **refuses to start** unless `LTASG_MCP_TOKEN` is set (at least 16 characters). Clients must send `Authorization: Bearer <token>`; anything else gets `401`.

```sh
export LTASG_MCP_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
ltasg-mcp --transport http --host 0.0.0.0 --port 8000
```

A static bearer token suits a private deployment where you control the client. It is not OAuth, and it is not enough for a hosted connector in a consumer chat app (those expect the MCP authorization flow). Terminate TLS in front of it; the token is otherwise sent in clear text.

### Behaviour worth knowing

- One shared HTTP client (and session) serves every tool and is closed when the server stops.
- The full bus-stop list (a dozen paginated calls) is fetched on first use of `find_bus_stops` (or `plan_departure` by name) and cached in memory for 24 hours. That first call sends progress notifications every two seconds if the client asked for them.
- The server advertises only what it uses: tools and one prompt, no resources, no list-changed events, no log messages.
- Failures are reported as short messages, for example a rejected key (`401`/`403`), rate limiting (`429`), a timeout, or an unreachable network.
- Coordinates outside Singapore and malformed stop or postal codes are rejected before any request is made.
- If FastMCP is not installed, `ltasg-mcp` prints `pip install 'ltasg[mcp]'` instead of a traceback.

## Documentation

The authoritative endpoint parameters and response schemas are in the [LTA DataMall API User Guide](https://datamall.lta.gov.sg/content/dam/datamall/datasets/LTA_DataMall_API_User_Guide.pdf?ref=public_apis).

## Troubleshooting

- **401 or 403 responses:** verify that `LTA_API_KEY` is present, valid, and passed as `api_key` (for the MCP server, set it in the client's `env`).
- **Empty results:** DataMall datasets can legitimately be empty; check the endpoint and query parameters against the official guide.
- **Connection or timeout errors:** check network access and retry the request. Use one client context for a group of requests so the HTTP session is reused.
- **Unexpected response shapes:** confirm the DataMall API version and inspect the raw endpoint documentation; upstream datasets can change independently of this package.

## Contributing

Bug reports, improvements, and new API coverage are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md), [SUPPORT.md](SUPPORT.md), and the [issue tracker](https://github.com/ashe0047/ltasg/issues).

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE) for details.
