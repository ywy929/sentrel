# Alarms

An alarm targets one device or one gateway. Four kinds exist: a threshold alarm (a device
channel crossed a rule), a device silence alarm, a gateway silence alarm, and a vendor feed
failure alarm (`feed_failure`, on a `vendor_cloud` gateway). There is at most
one open alarm per target and rule; a repeat only refreshes the open one. Alarms live under
`/api/v1/alarms`, and the dashboard-style counts under `/api/v1/alarms/summary`.

## Rules

A device type declares its rules in `alarmRules` (at most 50 per type), set with `POST` or
`PATCH` on `/device-types`:

```json
{"alarmRules": [
  {"key": "temp_high", "condition": "air.temperature > 8", "severity": "major"},
  {"key": "temp_low",  "condition": "air.temperature < 0", "severity": "minor"},
  {"key": "door_open", "condition": "door.open == true",   "severity": "warning"}
]}
```

A condition is `<channel key> <op> <value>`, and the channel must be declared on the same
type. A `number` or `integer` channel takes `<`, `<=`, `>` or `>=` with a decimal number; `==`
is allowed only on `integer` channels, with an integer. A `boolean` channel takes `== true` or
`== false` and nothing else. A `string` channel takes no rules. The severity is `critical`,
`major`, `minor` or `warning` (the default). A rule key matches `^[a-z][a-z0-9_]{0,31}$` and is
unique within the type. A rule that breaks any of this is a `422` naming the rule.

Rules are checked against the committed latest values right after every ingest (on both
lanes, REST and broker, in the same transaction as the write), not against the incoming message. A
rule whose channel has no value yet neither raises nor clears. The alarm's rule key is
`threshold:<key>`. When the condition stops holding, the alarm is cleared with reason
`recovered`. Changing a type's rules or channels re-evaluates every live, in-service device of
that type inside the `PATCH`, so a new threshold applies at once (an open alarm shows the new
condition) and a removed rule clears its alarms at once (reason `rule_removed`). A rule whose
condition changed and whose channel has no value yet clears its open alarm the same way, since
that alarm stands for a condition no longer declared.

## Silence

A type can declare `reportingIntervalSeconds` (10 to 86 400) and `staleAfterSeconds` (at least
10, and at least the interval when both are set; the column caps it at 2 147 483 647). A device is silent when its newest reading is older than the
threshold: `staleAfterSeconds` if set, else three times `reportingIntervalSeconds`, else none
(the device is never alarmed). A device that has never reported raises nothing. The alarm's
rule key is `silence`, and a fresh reading clears it as `recovered`.

A physical gateway is silent when nothing was received from it for longer than the smallest
threshold among its live, in-service devices that have one (no such device: not evaluated; no
reception inside the 90-day retention window: not evaluated). Its rule key is
`gateway_silence`. While a gateway is silent its devices' silence alarms are suppressed: not
raised, not cleared, not touched, because every device behind it would be silent for the same
reason. If a device's type loses its silence settings, or a gateway is left with no live,
in-service device that has a threshold, the open silence alarm is cleared with reason
`rule_removed` rather than left stranded. (A gateway that has a threshold but no reception in
the retention window is left as it is.) Self-reporting gateways are
never evaluated for silence; their device is.

Vendor gateways get no `gateway_silence`; the sweep judges their feed instead and raises
`feed_failure` while it is down, suppressing their devices' silence alarms. The rules are in
[Vendor lane](vendor-lane.md#feed-failure-and-suppression). The sweep's counts include `feedsDown`.

A device with `inService: false` is skipped everywhere: setting it clears the device's open
alarms (reason `not_in_service`) and none is raised while it is out of service. Deleting a
device or gateway clears its alarms with reason `target_deleted`; they stay readable as history.

## Lifecycle

Statuses are `active`, `acknowledged`, `shelved` and `cleared`; open means not cleared.

| Action | Route | From | To |
|---|---|---|---|
| acknowledge | `POST /alarms/{id}/acknowledge` | `active` | `acknowledged` |
| shelve | `POST /alarms/{id}/shelve` with `until` | `active`, `acknowledged` | `shelved` |
| shelve again | `POST /alarms/{id}/shelve` with `until` | `shelved` | `shelved`, with the new `until` |
| unshelve | `POST /alarms/{id}/unshelve` | `shelved` | `active`, or `acknowledged` if it had been |
| clear | `POST /alarms/{id}/clear` | any open | `cleared` (reason `manual`) |

`until` must be in the future and at most 7 days ahead. A shelved alarm is still evaluated
and keeps its latest value; when `until` passes, the sweep returns it to its prior status. A
recovery or a removed rule clears a shelved alarm too. Shelving an alarm that is already
shelved moves its `until` and records the new shelver. Every action takes an optional `notes`
(each note is stamped with the time and the user's id). Acknowledge, shelve and clear record
the acting user (`acknowledgedBy`, `shelvedBy`, `clearedBy`); unshelve records no one and sets
`shelvedBy` back to null. Acknowledging an alarm that is already acknowledged, or clearing one
that is already cleared, changes nothing, and any `notes` sent with it are ignored. `GET /alarms` lists `active` and `acknowledged` alarms by default (repeat
`status=` to select, e.g. `shelved` or `cleared` for history) with `severity`, `kind`, `deviceId`, `gatewayId`, `zoneId`,
`siteId`, `from`, `to`, `limit` and `cursor` filters.

## Scopes

`alarms:read` is held by viewers, operators, admins and service keys. `alarms:write`
(acknowledge, shelve, unshelve, clear) is held by operators and admins, never by a service key:
these are decisions a person makes.

## The sweep

Silence and shelf expiry are time-driven, so `sentrel scheduler` calls `POST
/internal/alarms/sweep` every 60 seconds, besides the partition maintenance every 6 hours.
Change them with `--sweep-interval` and `--maintenance-interval` (seconds). The sweep runs one
transaction per target and carries on past a failure. Each tick the scheduler authenticates
with `SENTREL_SCHEDULER_SECRET`.

## Seeded rules and the simulator

`sentrel seed` gives "Room sensor" the three rules above plus `reportingIntervalSeconds: 60`,
and "Refrigeration controller" `evaporator_warm: evaporator.temperature > -5` (major) plus the
same interval. It adds the rules only to a seeded type that has none, and the interval only when the
type has neither `reportingIntervalSeconds` nor `staleAfterSeconds`, so it never overwrites
rules or silence settings you set. To raise an alarm on demand:

```bash
uv run sentrel simulate --config var/simulator.json --once --excursion quayside-hub-1-rs
```

`--excursion <externalId>` holds that device's `air.temperature` at 12.0 for the run, so
`temp_high` raises. Stop the simulator and, about three to four minutes after the last reading
(the three-minute threshold plus up to one 60-second sweep), the sweep raises `silence`.

## Known limits

- No duration conditions ("open for 5 minutes") and no rate-of-change rules.
- A change to a device type re-evaluates every device of the type inside the `PATCH`; for a
  type with many devices that request is slower.
- A manual clear does not stop the rule: if the condition still holds, the next reading raises
  the alarm again.
- No notifications or webhooks; read the alarms through the API.
- Rules belong to the type; there are no per-zone or per-device overrides.
