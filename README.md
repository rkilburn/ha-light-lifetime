# Light Lifetime

Track **lifetime on-hours**, **switch cycles**, **dropout counts** and **age** for every light
in Home Assistant.

Lights are discovered automatically — including ones you pair later. There is no per-bulb
configuration, no YAML to regenerate, and no dependency on the recorder.

Requires Home Assistant **2026.9.0** or newer.

## Why this exists

Home Assistant has no built-in way to answer "how many hours has this bulb actually been on?"

- [`history_stats`](https://www.home-assistant.io/integrations/history_stats/) is bounded by
  `purge_keep_days` (10 by default) and needs a config block per entity.
- Helper-based YAML recipes (`input_number` + automations) persist, but can't create entities
  at runtime, so every new bulb means editing a package and reloading.
- Existing trackers are per-entity and window-based (today / week / year), not lifetime.

This integration keeps its own ledger in `.storage`, completely outside the recorder, and
creates sensors dynamically as lights appear.

## Entities

Six sensors per light, attached to the bulb's own device:

| Sensor | Device class | State class | Notes |
| --- | --- | --- | --- |
| `sensor.<light>_on_hours` | `duration` (h) | `total_increasing` | Lifetime hours switched on |
| `sensor.<light>_dropouts` | — | `total_increasing` | Times the light went `unavailable` |
| `sensor.<light>_turn_on_count` | — | `total_increasing` | Times the light was switched on |
| `sensor.<light>_turn_off_count` | — | `total_increasing` | Times the light was switched off |
| `sensor.<light>_first_seen` | `timestamp` | — | When first added, if knowable |
| `sensor.<light>_age` | `duration` (h) | `measurement` | Hours since first connected |

Pick which of these you want under **Sensors for each light** — see [Options](#options). Hours
answer "how worn is this bulb?"; switch cycles answer the other half, since LED drivers and
relays are rated in cycles as well as hours, and a bulb on a motion sensor can rack up tens of
thousands of them while barely accumulating hours.

Plus four sensors covering every tracked light at once, used by the example dashboard's
badges and handy for whole-collection automations:

| Sensor | Meaning |
| --- | --- |
| `sensor.lights_total_hours` | Combined on-hours across all tracked lights |
| `sensor.lights_tracked` | How many lights are being tracked |
| `sensor.lights_on` | How many are on right now |
| `sensor.lights_total_dropouts` | Combined dropout count |

These can be turned off with the **Overall light sensors** option, though the prebuilt
dashboard depends on them.

The per-light counters carry `state_class: total_increasing`, so Home Assistant records them
into **long-term statistics** — which are never purged. You get permanent hourly history per
bulb, which an `input_number` can never give you. A drop to zero there means what
`total_increasing` expects it to mean: the bulb was replaced and its counters reset.

`sensor.lights_total_hours` and `sensor.lights_total_dropouts` are `total` instead. They are
cumulative like the per-light counters, but they are recomputed over whatever is tracked right
now, so they fall when a light is excluded, reset or removed — `total` records that as a real
decrease rather than a meter swap. `sensor.lights_tracked` and `sensor.lights_on` are
`measurement`, being counts of the moment rather than running totals.

## Installation

### HACS (custom repository)

1. HACS → Integrations → ⋮ → Custom repositories
2. Add `https://github.com/rkilburn/ha-light-lifetime`, category **Integration**
3. Install, restart Home Assistant
4. Settings → Devices & Services → Add Integration → **Light Lifetime**

### Manual

Copy `custom_components/light_lifetime` into your Home Assistant `config/custom_components/`
directory and restart.

## Options

Setup asks for the mode first, then shows only the options that apply to it — a config flow
schema is static, so fields cannot be hidden reactively within a single form.

**Two ways to choose what gets tracked**, set at install and changeable later via Configure:

| Mode | Behaviour |
| --- | --- |
| **Track all lights** (default) | Every light is tracked except the ones you exclude. New lights are picked up automatically. |
| **Track only selected lights** | Only the lights you pick are tracked. New lights are *not* added automatically — that is the trade-off of opting in. |

| Option | Default | Meaning |
| --- | --- | --- |
| Which lights to track | Track all | Opt-out or opt-in, as above. |
| Brands to track | all | Multi-select of the manufacturers found on your system. Empty means every brand. Track-all mode only. |
| Lights to track | none | Opt-in mode only: the explicit allow-list. |
| Lights to ignore | none | Track-all mode only: the exclusions. |
| Switches to track as lights | none | Both modes. Switches are never tracked unless picked here — use it for smart plugs that drive a lamp. The brand and group filters do not apply to an explicit pick. |
| Carry history over to replacement entities | on | When a light is removed and a new entity appears on the same physical device, add the old history to the new one automatically. See [Keeping history through re-pairing](#keeping-history-through-re-pairing). |
| Exclude groups and rooms | on | Skip light entities that aggregate other lights (Hue Rooms and Zones, Zigbee2MQTT groups, HA light groups). Leaving these in double-counts every member bulb. |
| Sensors for each light | all six | Which statistics get a sensor per light. Unticking one removes its sensors; the counters keep running underneath. |
| Overall light sensors | on | Create the four whole-collection sensors above. Required by the prebuilt dashboard. |
| Count downtime as on-time | off | When Home Assistant is offline, assume lights that were on stayed on. Off means only observed time counts. |

The brand dropdown is built from the manufacturers actually present on your instance, read
from the device registry, so it lists real values rather than a guessed set. You can also type
a brand that is not listed yet. A light with no manufacturer recorded cannot match a brand
filter, so it is excluded while one is active.

Narrowing the selection — fewer lights, or fewer sensors per light — removes the now-unused
sensors, but their counters are **kept** in the ledger. Re-include a light, or re-tick a sensor,
and its history is still there. Renaming a light updates the lists above, so it stays chosen or
ignored under its new name.

Configure opens a menu: **Tracking settings** (everything above), **Carry history from one
light to another**, and **Restore a ledger backup**. The two history tools change only the
ledger, never the settings.

## Keeping history through re-pairing

A bulb's history belongs to the bulb, not to whichever entity currently represents it. Moving
bulbs between integrations (Hue bridge to Zigbee2MQTT or ZHA), re-pairing them, renaming them
or turning a plug from a light into a switch all create new registry entries; none of them
lose history.

| What happened | What Light Lifetime does |
| --- | --- |
| Light renamed `A` → `B` | The record moves with it. If `B` already has history (a dead bulb whose id is being reused) the two are **merged**, never overwritten. |
| Light removed, a new one created under the **same** entity_id | The new entity continues the old record: same totals, same first-seen, same sensor unique_ids. |
| Light removed, a new entity appears on the **same device** (same Zigbee IEEE address, or same device) | The old record is added onto the new entity's, with a notification and a backup first. |
| New entity paired first, old one deleted afterwards | Same as above, when the old one is deleted. |
| Removed while Home Assistant was down | Same as above, at the next start. |
| Several earlier lights match one new entity (e.g. the segments of one strip) | Nothing is guessed, then or later, even while some of them still exist. Use `transfer_history`. |
| Light removed for good | Its sensors are removed straight away. Its history stays in the ledger as a *removed* record. |

The physical identity is the Zigbee IEEE address, found in the device connections (Hue, ZHA), the
device identifiers (Zigbee2MQTT `zigbee2mqtt_0x…`, deCONZ) or those integrations' unique_ids.
Lights without one, such as Matter or Wi-Fi bulbs, are only matched by device. The address is
recorded for every light from this version on; bulbs that were already removed before upgrading
have no address on record (unless their deleted registry entry's unique_id carries one), so carry
those over by hand with `transfer_history`.

Two lights registered together on one device — the channels of a dual controller — are not
each other's history, so a successor must have been registered well after its predecessor.

Every merge, transfer, reset, overwriting backfill or `set_values` that lowers a counter takes a
**backup** of the ledger first (one per call, however many lights it covers), and one is taken
daily. The newest 10 of those and the newest 7 daily ones are kept in
`.storage/light_lifetime.backups`; restore one from Configure or with `restore_backup`. A merge
undone this way is not made again automatically. If the ledger itself is ever missing or
unreadable while backups exist, a repair issue says so. Records
merged away are kept in the ledger's archive too, and listed by `list_records`.

## Using the values in automations

The point of a numeric entity is that other automations can use it directly:

```yaml
automation:
  - alias: "Warn when a bulb passes 25,000 hours"
    trigger:
      - platform: numeric_state
        entity_id: sensor.kitchen_fl_on_hours
        above: 25000
    action:
      - service: notify.mobile_app
        data:
          message: "Kitchen front-left has passed its rated life."

  - alias: "Flag a flaky radio"
    trigger:
      - platform: numeric_state
        entity_id: sensor.kitchen_fl_dropouts
        above: 50
    action:
      - service: persistent_notification.create
        data:
          message: "Kitchen front-left has dropped out 50+ times; check its mesh position."
```

Template access works too:

```jinja
{{ states('sensor.kitchen_fl_on_hours') | float(0) }}
{{ (states('sensor.kitchen_fl_age') | float(0) / 24) | round(0) }} days old
```

## Services

### `light_lifetime.reset`

Zero a light's counters and set first-seen to now. **Use this when you physically replace a
bulb** in an existing fixture — the entity stays the same, but the hardware is new.

```yaml
service: light_lifetime.reset
data:
  entity_id: light.kitchen_fl
```

### `light_lifetime.set_values`

Seed or correct counters, e.g. from a known install date or an estimate carried in from
another system.

```yaml
service: light_lifetime.set_values
data:
  entity_id: light.kitchen_fl
  on_hours: 1200
  turn_on_count: 4000
  turn_off_count: 4000
  first_seen: "2023-06-01 12:00:00"
```

### `light_lifetime.backfill`

Seed counters from Home Assistant's own recorder history. It appears in the UI as
**Light Lifetime backfill from recorder**, so it is identifiable where Home Assistant shows an
action's name without its integration.

```yaml
action: light_lifetime.backfill
data:
  days: 30          # optional; the recorder returns only what it retained
  overwrite: false  # optional; skip lights that already have time
```

Returns a response with `updated`, `skipped`, `total_hours` and a per-entity breakdown.

**This recovers only what the recorder still holds** — `purge_keep_days`, which defaults to
10. It is a partial seed, not a lifetime total, and there is no way around that: state history
older than the purge window is gone, and lights generate no long-term statistics until this
integration creates them. Lights that already have counters, or have been on for longer than the
recorder remembers, are skipped, so running it twice will not double-count. Nothing recorded
before a light was reset, or before its history was carried to another light, is ever replayed:
that belongs to a different bulb.

### `light_lifetime.transfer_history`

Carry one record's history onto another light (or an opted-in switch). The source may no longer
exist — that is the usual case. `mode: add` (default) sums both histories and keeps the earliest
first-seen; `mode: replace` makes the target's history the source's. The source record is
archived, not deleted, and a backup is taken first.

```yaml
action: light_lifetime.transfer_history
data:
  from_entity_id: light.kitchen_fr
  to_entity_id: light.kitchen_spot_1
  mode: add
```

Returns the target's new totals.

### `light_lifetime.list_records`

Returns every ledger record with `status: live` or `dead` (removed from Home Assistant), its
totals and any previous entity_ids, plus the archive of merged records.

### `light_lifetime.list_backups` / `light_lifetime.restore_backup`

`list_backups` returns the backups with their reason, time and totals. `restore_backup` with a
`backup_id` puts that ledger back and reloads; the ledger it replaces is backed up first.

## Dashboard

A ready-made dashboard lives in [`examples/dashboard.yaml`](examples/dashboard.yaml) — paste it
into a dashboard in raw YAML mode. It needs **no custom cards**, and every card discovers bulbs
from the entities themselves, so newly tracked lights appear without editing anything.

It gives you four summary badges across the top, then a ranked leaderboard with inline bars
and a connection-health panel that surfaces the bulbs dropping out most:

```
|    | Bulb               |            | Hours |
|---:|--------------------|------------|------:|
| 🥇 | Bed Right          | ██████████ |  43.3 |
| 🥈 | Bed Left           | ██████████ |  43.3 |
| 🥉 | Lamp               | ████████·· |  35.0 |
|  4 | En Suite Shower    | ████████·· |  34.7 |
```

Bulbs currently lit are flagged, any bulb past 10 dropouts is marked for investigation, and
names are prefixed with their area where that disambiguates them.

## Design notes

**Attribute churn is ignored.** Only changes where the state *value* differs are counted.
On a fleet running adaptive lighting, brightness and colour updates can be 85% of all light
events — on one real instance, 1712 events/day of which only 266 were genuine transitions.

**Switch cycles count switching, not flakiness.** A turn-on is an observed `off` → `on`
transition and a turn-off an observed `on` → `off`; a bulb dropping to `unavailable` and coming
back is a dropout and a recovery, not somebody working the switch. Counting those would turn one
flaky radio into thousands of phantom cycles. The consequence is that a switch-off missed during
an outage is simply never counted, which is why the two counters can drift apart by a few.

**Downtime is not silently counted.** The tracker writes a heartbeat every five minutes. If
Home Assistant is killed uncleanly with a light on, the open interval is truncated at the last
heartbeat rather than absorbing the entire outage. Opt into `count_downtime` if you would
rather assume lights stayed on.

**First-seen is never fabricated.** Home Assistant backfilled `created_at` into registry
entries that predate the field using the Unix epoch (`1970-01-01`). Bulbs carrying that
sentinel report `unknown` with `is_floor: true` and a `tracked_since` attribute, rather than
being stamped with today's date and presented as fact. Only genuinely known dates are reported.

The `first_seen_source` attribute says where the date came from: `registry` when Home
Assistant recorded it, `manual` when you stated it — a `reset` after a bulb swap, or a
`first_seen` passed to `set_values` — and `unknown` for the sentinel case above, which is the
only one that sets `is_floor`.

> **Note:** on-hours accumulate from installation forward. There is no way to reconstruct
> history for bulbs that predate it — the recorder only keeps `purge_keep_days` of state, and
> lights produce no long-term statistics until this integration creates them. Use
> `light_lifetime.set_values` if you have a credible estimate to seed.

**Storage is a single JSON document** at `.storage/light_lifetime.data`, written through
Home Assistant's own `Store` helper — the same mechanism behind the entity and device
registries. That means atomic writes, debounced to at most once every 60 seconds plus a flush
on shutdown, and inclusion in native Home Assistant backups (`.storage` is not on the backup
component's exclusion list). The recorder's long-term statistics act as an independent second
copy of the numbers, so the values are recoverable even if the ledger is lost.

**Renames are followed.** If you change a light's `entity_id`, its counters move with it,
and its sensors keep their unique_id: per-light sensors are keyed on the record's *ledger id*,
which stays with the history through renames, re-pairing and inheritance. For records that
predate ledger ids it is the registry id the sensors were already keyed on, so upgrading
renames nothing.

**Sensors are named after the light, not its address.** A sensor created before its light had
a device is named from the light's name, and re-attached to the device once one exists; one
still called `sensor.0x…_on_hours` is renamed to match the device (statistics follow the rename).

**New records are seeded from the recorder.** A light that starts with no record (and inherits
none) is backfilled from whatever the recorder still holds for that entity_id, 30 seconds after
it is first seen, unless you have reset it or set its values in the meantime.

## Brand assets

`custom_components/light_lifetime/brand/` holds `icon.png` (256x256) and `icon@2x.png` (512x512).
Since Home Assistant 2026.3 custom integrations serve their own brand images from the repository,
so there is no entry in the legacy `home-assistant/brands` `custom_integrations` folder.

## Development

Home Assistant 2026.9, the minimum this integration supports, needs **Python 3.14**.

```bash
python3.14 -m venv .venv
.venv/bin/pip install -r requirements-test.txt
# Home Assistant pins its indirect dependencies only in this file:
.venv/bin/pip install -c .venv/lib/python3.14/site-packages/homeassistant/package_constraints.txt \
  -r requirements-test.txt
.venv/bin/python -m pytest tests/ -v
```

### Releasing

1. Actions → **Release PR** → Run workflow, and give it a version like `0.7.0`. It opens a pull
   request that bumps `manifest.json`. The bump has to ride along with the tag: HACS installs from
   the tag, but Home Assistant reads the version from the manifest.
2. GitHub does not start checks on a pull request opened by a workflow. Close and reopen it to
   run Validate.
3. Merge it. The **Release** workflow then tags `v<version>` and publishes the release straight
   away with generated notes, which can be edited afterwards.

To call a release off, close the pull request without merging. If publishing fails part-way,
run the Release workflow again from `main`; it picks up where it stopped.

## License

MIT
