# CHANGELOG

<!-- version list -->

## v1.1.1 (2026-12-17)

### Bug Fixes

- **mcp**: Blank input, stop-list resilience, error masking, radius, helpers
  ([#49](https://github.com/ashe0047/ltasg/pull/49),
  [`026727e`](https://github.com/ashe0047/ltasg/commit/026727e6a6bb1fd8d0fb12dc38ce1feb55cd6b69))

### Chores

- **deps**: Fold in dependabot bumps; ci: fix sigstore release step
  ([#48](https://github.com/ashe0047/ltasg/pull/48),
  [`d047588`](https://github.com/ashe0047/ltasg/commit/d0475889661b9ed31def5bb161370d7496d75db9))

- **deps**: Fold in open dependabot bumps ([#48](https://github.com/ashe0047/ltasg/pull/48),
  [`d047588`](https://github.com/ashe0047/ltasg/commit/d0475889661b9ed31def5bb161370d7496d75db9))

### Continuous Integration

- Stop sigstore action using a disallowed release action
  ([#48](https://github.com/ashe0047/ltasg/pull/48),
  [`d047588`](https://github.com/ashe0047/ltasg/commit/d0475889661b9ed31def5bb161370d7496d75db9))


## v1.1.0 (2026-12-17)

### Bug Fixes

- **deps**: Require aiohttp >= 3.14.4 ([#45](https://github.com/ashe0047/ltasg/pull/45),
  [`6acfb83`](https://github.com/ashe0047/ltasg/commit/6acfb832dabec4965c59ca53b317afc096a00595))

- **mcp**: Correct EV and forecast handling from live data; bound output size
  ([#45](https://github.com/ashe0047/ltasg/pull/45),
  [`6acfb83`](https://github.com/ashe0047/ltasg/commit/6acfb832dabec4965c59ca53b317afc096a00595))

- **mcp**: Use literal text in missing-key message (CodeQL false positive)
  ([#45](https://github.com/ashe0047/ltasg/pull/45),
  [`6acfb83`](https://github.com/ashe0047/ltasg/commit/6acfb832dabec4965c59ca53b317afc096a00595))

### Chores

- Professionalize and harden public repository
  ([`a17b7c0`](https://github.com/ashe0047/ltasg/commit/a17b7c0c422a6bae1af633b920964447d48ea259))

- **deps**: Bump pinned aiohttp, multidict, yarl and setuptools
  ([#45](https://github.com/ashe0047/ltasg/pull/45),
  [`6acfb83`](https://github.com/ashe0047/ltasg/commit/6acfb832dabec4965c59ca53b317afc096a00595))

### Continuous Integration

- Install build in the semantic-release job ([#47](https://github.com/ashe0047/ltasg/pull/47),
  [`aa687a6`](https://github.com/ashe0047/ltasg/commit/aa687a61b19e329bb0f91041da5c10bdb3ffdc56))

- Tolerate duplicate TestPyPI files
  ([`c173bfd`](https://github.com/ashe0047/ltasg/commit/c173bfd1ee63061170b5bd34bc60bcfc4d85b15b))

- Upgrade CodeQL action to v4
  ([`4c60014`](https://github.com/ashe0047/ltasg/commit/4c6001409d78883d480ca7b92afe3ba39153a65d))

- **mcp**: Smoke-test the ltasg-mcp entry point over stdio and HTTP
  ([#45](https://github.com/ashe0047/ltasg/pull/45),
  [`6acfb83`](https://github.com/ashe0047/ltasg/commit/6acfb832dabec4965c59ca53b317afc096a00595))

### Documentation

- Record dependency rollout completion
  ([`d3b7486`](https://github.com/ashe0047/ltasg/commit/d3b7486aa445f956ef66682f0f39e11464752912))

- Record hardening rollout verification
  ([`6c043ab`](https://github.com/ashe0047/ltasg/commit/6c043abf257ff992c27c197b489e97a89587a59e))

- Record PyPI approval hardening
  ([`028f9d9`](https://github.com/ashe0047/ltasg/commit/028f9d9bc0be227093c75889db7d426102a61ec5))

### Features

- **mcp**: Add optional FastMCP server (ltasg-mcp)
  ([#45](https://github.com/ashe0047/ltasg/pull/45),
  [`6acfb83`](https://github.com/ashe0047/ltasg/commit/6acfb832dabec4965c59ca53b317afc096a00595))

- **mcp**: Add optional FastMCP server exposed as ltasg-mcp
  ([#45](https://github.com/ashe0047/ltasg/pull/45),
  [`6acfb83`](https://github.com/ashe0047/ltasg/commit/6acfb832dabec4965c59ca53b317afc096a00595))

- **mcp**: Plan_departure tool, morning_commute prompt, HTTP auth
  ([#46](https://github.com/ashe0047/ltasg/pull/46),
  [`15223ef`](https://github.com/ashe0047/ltasg/commit/15223efd0efdfe6f9869145c3797f7e32729f311))


## v1.0.0 (2026-07-18)

### Bug Fixes

- Exclude test directory from sdist build
  ([`45a66f9`](https://github.com/ashe0047/ltasg/commit/45a66f918eaadd682fc3924133ec695e731b30da))


## v0.0.7 (2026-07-18)

### Features

- Full API parity: all 30 LTA DataMall v6.8 APIs implemented
- New Traffic class (11 APIs): carpark, travel times, traffic lights, road
  openings, road works, traffic images, incidents, speed bands, VMS/EMAS,
  traffic flow, flood alerts
- New Other class (4 APIs): bicycle parking, geospatial whole island,
  EV charging points, EV charging points batch
- Passenger Volume (PV) APIs for bus stops, OD bus, OD train, train stations
- Planned Bus Routes API

### Bug Fixes

- Bus Arrival endpoint migrated from v2 to v3
- Train service alerts response handling fixed (value is a dict, not a list)
- Station Crowd Density APIs re-enabled with mandatory TrainLine parameter
- Base URL migrated from HTTP to HTTPS
- Test suite completely rewritten and all 80 tests pass
- Constructor signature fix: base_url is now optional

### Documentation

- README updated with current feature list and correct URLs

## v0.0.6 (2024-08-16)

### Features

- Initial release with Bus, Train, Taxi transport APIs
- Bus Arrival, Services, Routes, Stops
- Taxi Availability, Taxi Stands
- Train Service Alerts
- Async aiohttp-based HTTP client with automatic pagination
