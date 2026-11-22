# 7. Scenario mode lives in the simulator

## Status

Accepted, 2026-11-22.

## Context

A demo with only healthy rooms has nothing to show: no alarms, nothing for the assistant to
find. sentrel needs staged incidents (a room warming up, a door left open, a gateway going
quiet) on demand and on a schedule. Where they are injected decides what they prove. An
incident that skips part of the pipeline shows nothing about that part.

## Decision

Scenarios are a feature of the MQTT simulator (`src/sentrel/scenarios.py`,
`sentrel simulate`), not of the API:

- three scenarios: `room-warming` (a zone's `air.temperature` rises 1 °C a minute, up to
  +8 °C), `door-left-open` (a device reads `door.open = true`) and `gateway-silent` (a gateway
  publishes nothing);
- effects change only what the simulator publishes, never its walk state, so readings return
  to normal when a run ends;
- runs come from the simulator config's schedule (the seed writes an hourly one) or on demand
  through a control endpoint inside the simulator (`127.0.0.1:8765`, driven by
  `sentrel scenario start` and `list`). Off loopback it requires a bearer token; on loopback
  it checks the `Host` header, against DNS rebinding.

An incident then travels the real path: simulator, EMQX, forwarder, API ingest, threshold
evaluation and the silence sweep. The alarm, the UI's status table and the assistant all see it
because it is real data to them.

## Alternatives

| Option | Verdict |
| --- | --- |
| An API route that writes fake readings or alarms | Rejected: bypasses the broker lane, and puts a fault-injection write path in the product. |
| Database fixtures | Rejected: static; nothing raises or clears, and the sweep is not exercised. |
| A separate tool between broker and forwarder | Rejected: another process, and it would have to rewrite binary frames. |
| Scenarios in the fake vendor clouds too | Deferred: not built; the vendor lane has no incidents yet. |

## Consequences

Positive:

- Incidents prove the whole broker pipeline, alarms included.
- No product code knows scenarios exist.
- The schedule gives the public demo something to ask about every hour without anyone acting.

Negative:

- Broker lane only: devices behind the fake vendor clouds have no scenarios.
- On-demand runs live in the simulator's memory and are lost when it restarts.
- No UI button; scenarios start from the command line or the schedule.
- A scheduled run starts only on a tick inside its minute, so `--interval` must stay at 60 s or
  less.

## Revisit if

- The vendor lane needs incidents (add them to the fake clouds).
- A UI button is wanted: the API would then need an authenticated path to the simulator.
