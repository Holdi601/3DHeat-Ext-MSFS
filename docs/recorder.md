# MSFS 2024 flight recorder

`heat3d-msfs` records Microsoft Flight Simulator 2024 flights for the 3DHeat viewer: your aircraft and every
other object the sim lists (AI traffic, other players, helicopters, balloons, boats, ground vehicles, animals, the
walking avatar), every value SimConnect exposes for them, for their whole life, plus every event. It only reads:
no value is set, no event is sent, nothing is created or removed in the sim.

## What you need

- Windows and MSFS 2024 (Steam or Microsoft Store).
- `SimConnect.dll` from the free MSFS 2024 SDK. MSFS 2024 itself ships only its internal library. To get the SDK:
  in the sim open Options > General Options > Developers and switch Developer Mode on; in the toolbar at the top
  choose Help and download the SDK (an `.msi` file); install it. The recorder finds the DLL by itself
  (`MSFS2024_SDK` / `MSFS_SDK` environment variables, `C:\MSFS 2024 SDK\SimConnect SDK\lib\SimConnect.dll`, the
  MSFS 2020 install) or takes the file you choose. The 2020 SDK's DLL works too (without the 2024-only flow and
  input events). The DLL is never part of this tool.

## Using it

App: **Record MSFS 2024 flights** (runs in the tray; closing the window keeps recording), **Convert flights that
were not converted yet**, **Is everything ready for recording?**, **What does the recorder record?**

Command line:

    heat3d-msfs record  [-o OUT] [--own-core R] [--own-full R] [--ai-core R] [--ai-full R] [--dll FILE]
    heat3d-msfs convert [CAPTURE ...] [--all] [-o OUT] [--table-rate HZ]
    heat3d-msfs watch   [-o OUT]
    heat3d-msfs inventory [--json]
    heat3d-msfs status  [--json]
    heat3d-msfs config  [--own-core R] ...

`record` waits for the sim, connects (again after every restart), and writes a raw capture per flight to
`%LOCALAPPDATA%\3DHeat\recorders\msfs\captures\`. When a flight ends (flight end or back to the main menu, another
flight loaded, the sim closing, the recorder stopping) a converter process makes the `.3dheat`:
`%LOCALAPPDATA%\3DHeat\recordings\msfs\<Map>\<Map>_<Mode>_<Type>_<date>-<id>.3dheat`. A capture left by a recorder
that was killed or crashed is converted the next time `record`, `convert --all` or `watch` runs.

Settings (`%LOCALAPPDATA%\3DHeat\recorders\msfs\config.json`, written by the app's choices): the four rates,
`index_ranges` (per index kind), `ai_index_cap`, `values_per_block`, `rescan_s`, `radius_m`, `key_events`,
`input_events`, `dll`.

## The route (SimConnect, read-only)

| What | SimConnect call | Notes |
|---|---|---|
| Values | AddToDataDefinition + RequestDataOnSimObject, flags CHANGED + TAGGED | only changed values are sent; first message holds all |
| Objects | ObjectAdded / ObjectRemoved system events; RequestDataOnSimObjectType per type every 5 s | radius 200 km = SimConnect's maximum |
| System events | SubscribeToSystemEvent: all 33 of the docs except the empty `4sec` / `6Hz` timers | `Frame` gives the sim's frame rate |
| Flow events (2024) | SubscribeToFlowEvent | flight start/end, teleport, skip, back on track, replay, crash, ... |
| Key events | MapClientEventToSimEvent + AddClientEventToNotificationGroup, never maskable, lowest priority | every pilot input; the sim and other clients get every event first |
| Input events (2024) | EnumerateInputEvents + SubscribeInputEvent(0) | the aircraft's cockpit controls (B: events) |
| System states | RequestSystemState: AircraftLoaded, DialogMode, FlightLoaded, FlightPlan, Sim | the flight plan / flight file is read from disk when it is there |
| Airports | RequestFacilitiesList (airports) | names the flight by the departure airport |
| Refusals | exceptions mapped to the call by GetLastSentPacketID | a refused SimVar is asked again with the docs' unit, then `number` |

### Next to Tacview and other add-ons

The recorder is one more SimConnect client named "3DHeat MSFS recorder". It opens the default local connection
(config index 0), needs no SimConnect.xml or SimConnect.cfg change and no port of its own, and claims nothing: no
input or menu, no text, no AI, no freeze, no reserved keys. Its key-event groups are never maskable and sit at the
lowest priority, so every other client gets each event first and keeps it. Tacview, a second recorder or any other
add-on run beside it unchanged. Tests: `test_read_only_calls_only`, `test_one_more_client_beside_others`,
`test_two_recorders_beside_a_tacview_like_client`, `test_a_masking_client_keeps_its_events`.

## Inventory (generic recording)

`heat3d_ext_msfs/data/inventory.json` is built by `tools/build_inventory.py` from the MSFS 2024 SDK documentation
(SimVar pages, units, environment variables, key events, system events, flow events, object types, receive ids,
exceptions). It keeps names, index kinds, units, settable flags and categories. The recorder walks it: every SimVar
with a SimConnect datatype, indexed ones over their kind's range, in SI units where a unit has a dimension (metres,
m/s, kg, litres, pascals, degrees, Celsius; scaled and coded units such as `position 16k`, `frequency bcd16`, RPM,
percent, Mach and g stay as the sim gives them). A SimVar added to the docs is recorded after rebuilding the
inventory, without code changes.

Counts (built 2026-12-22): 1,676 SimVars (621 indexed, 424 settable; 1,565 numbers, 52 text, 35 structs, 24 with
no unit in the docs), 31 environment variables, 4 names only in the SimVar index, 2,099 key events, 33 system
events, 17 flow events, 11 object types, 351 unit names. Asked per object with the default ranges: core block 29,
your aircraft 6,623 values, each AI aircraft 2,212, each other AI object 396.

Index ranges (default; `index_ranges` in the settings): engine 1-4 (the docs allow 1-16), nav 1-4, com 1-3, adf 1-2,
tacan 1-2, transponder 1-2, altimeter 1-2, gear 0-3, contact point 0-15, circuit 1-32, bus 1-16, line 1-16,
tank 1-16, payload station 1-16, relay/valve/pump/door/ambient light/gas compartment 1-8, others 1-4. AI objects:
at most 2 indexes per kind (`ai_index_cap`). Boats, ground vehicles, animals and the avatar get no aircraft-system
categories.

## What a recording holds

One `.3dheat` per flight (container.py), its members:

- **table** - the Tacview table the viewer reads: one row per object each time its core block changed (`frame` rate
  = every sim frame), `X`/`Y` east/north metres on the tangent plane at the geo origin (the flight's first fix
  rounded to whole degrees, in the footer and match.json), Altitude, Heading, Pitch, Roll (Tacview's signs:
  SimConnect's pitch and bank negated), Tacview's property names (IAS, TAS, Mach, AOA, AOS, AGL, VerticalGForce,
  Throttle, EngineRPM, FuelWeight, Flaps, LandingGear, AirBrakes, Tailhook, OnGround, Health, QNH, WindSpeed,
  WindDirection), speeds, velocities, accelerations and rotation rates, and the state columns as their latest value
  on every row: AI traffic state, from/to/current airport, assigned runway and parking, IFR, ETA/ETD, ATC id, airline,
  flight number, type, model, clearances, designated runways and gates, category, livery, light states, transponder
  code and state, gear, flaps, spoilers, tailhook, parking brake, autopilot, engines running 1-4, fuel and total
  weight, sea-level pressure, wind, temperature, visibility, precipitation, in cloud, crash flag and sequence, slew,
  camera state, sim rate, `Failures` (count) and `FailureList`. Event rows at the object's place: `spawn` (cause:
  your aircraft / announced / found by the scan), `despawn`, `takeoff`, `landing`, `touchdown` (the sim's own
  touchdown normal velocity, pitch, bank, heading as columns), `crash`, `damage` (a failure SimVar changed),
  `state` (AI traffic state, assigned runway/parking, ATC clearances, gear handle, parking brake, slew, transponder).
- **props** - every value of every object as the sim sent it (Time, Object, Var, Value or Text): the complete,
  generic record of the inventory, plus the sim's frame rate and speed (`Object` = `sim`).
- **events** - rows at no place: system events, flow events, key events (with their data), input events, system
  states, every change of a text/bool/enum/mask/flags SimVar and of every failure SimVar (old -> new), SimConnect
  exceptions.
- **units** - one row per object life: SimConnect id and type, title, category, ATC names, livery, first/last seen,
  spawn and despawn cause, crashed, failures at the end.
- **packets** - every SimConnect message whole (binary), with its receive time.
- **raw** - the recorder's journal (session, settings, every definition item with its send id, requests, objects,
  refusals, rate changes, its own cost).
- **match.json** (`heat3d-sim-recording` v1) - map, mode, type, flight file, flight plan, aircraft, origin, rates,
  measured recorder cost, objects per type, coverage (asked, accepted, refused with reason, not asked with reason,
  limits), the unit of every value, airports near the start.

Name: Map = the flight plan's departure airport, else the airport within 5 km of the first fix, else the
one-degree square (`N47E008`). Mode = Career / Activity / Landing-Challenge / Bush-Trip / Free-Flight from the
flight file's path, else `Flight-Plan-IFR`/`-VFR` from the flight plan, else `unknown-mode`. Type = `Multiplayer`
only when the sim says so (multiplayer events), else `unknown-type` (SimConnect does not say whether you fly in
multiplayer).

## Rates

Per object, two blocks each: core (29 values: position, attitude, speeds, accelerations) and full (everything else,
only changes sent). Choices: every frame the sim computes, 30, 20, 10, 5, 2 or 1 a second. `frame` = SimConnect's
SIM_FRAME period; `1` = its SECOND period; others = every n-th sim frame for the frame rate measured (re-asked when
the frame rate moves by a third). Defaults: your aircraft core every frame, full 10 a second; AI core 10 a second,
AI full once a second. Events always come at their own time. The rates are in the file (footer `acmi.rates`,
match.json `rates`).

The recorder measures itself every 10 s and writes it into the file (journal, match.json `cost`): messages and bytes
per second, its own CPU share, handling time per message (p50/p99/max), the sim's frame rate (mean/min, from the
`Frame` event), objects and requests. On synthetic data (fake sim, your aircraft + 20 AI aircraft, every block every
frame, 30 frames a second): 2 µs per message p50, 34 µs p99; conversion takes about 1/11 of the flight's length.
Not yet measured on a running sim: what the full inventory costs the sim's own frame rate; the defaults are set
below every-frame for that reason until a real recording shows the numbers.

## Coverage: exposed vs recorded

| Exposed by SimConnect | Recorded | Gap / reason |
|---|---|---|
| 1,676 SimVars (docs) + 31 environment variables + 4 index-only names | 1,644 SimVars asked for every object they fit (indexed ones over the ranges above), all environment variables for your aircraft, the 4 index-only names as `number` | 23 SimVars indexed only by component / system **name** (pneumatics components, named valves): the names are aircraft-specific and SimConnect cannot list them. 9 structs without a SimConnect datatype (PBH, latlonaltpbh, PID structs, FLARM/TCAS/RA data, AI waypoint list). Indexes above the ranges (e.g. engines 5-16) unless raised in the settings; AI objects at most 2 per kind |
| SimVars the sim refuses for an object or unit | asked again with the docs' unit, then `number`; every refusal in match.json | values the sim refuses all three times |
| every object SimConnect lists (aircraft, helicopters, balloons, boats, ground vehicles, animals, avatar) | whole life, spawn/despawn rows with cause | RequestDataOnSimObjectType is limited to 200 km (SimConnect's maximum); objects announced by ObjectAdded are followed at any distance. Freeway cars and scenery animation are not SimObjects |
| AI states (AI TRAFFIC STATE, airports, runway, parking, ETA/ETD, IFR, ATC names, clearances) | state columns per row + change events | a flight phase for your own aircraft is not exposed |
| health: failures, partial panel, engine damage, wear and tear, crash flag/sequence, Crashed / CrashReset, flow PLANE_CRASH | `Health` (1, 0 after a crash until reset), `Failures`/`FailureList`, damage/crash rows, every change an event | no per-part structural damage beyond what failure SimVars say |
| 33 system events | 31 subscribed (`4sec`, `6Hz` carry nothing); frame events as a frame-rate series | - |
| 17 flow events, input events (2024 DLL) | events | not with the 2020 DLL |
| 2,099 key events | every one the sim maps, with data | a key event the sim refuses (exception, in the file) |
| system states, flight plan and flight files | events; the files' text when the path is readable on disk | files inside the sim's packages are not readable from outside |
| L: variables, add-on client data areas | - | readable only by name; SimConnect has no list of them |
| weather | ambient SimVars (wind, temperature, pressure, visibility, precipitation, cloud) | METAR / weather-station calls are gone in MSFS |
| camera | camera SimVars | the Camera API needs to take control of the camera: not read-only |
| ATC texts, chat, other players' names | - | not exposed |

## Tacview vs ours

| | Tacview (MSFS; from its published feature list, not re-tested here) | Ours |
|---|---|---|
| Your aircraft position, attitude, flight values | yes | yes, every sim frame, plus every other SimVar (6,623 values) |
| AI / other aircraft | positions | every object SimConnect lists, whole life, spawn/despawn with cause, 2,212 values per AI aircraft |
| Boats, ground vehicles, animals, avatar | - | yes |
| AI traffic state, airports, runway, parking, ATC names, clearances | - | yes, per row + change events |
| Failures, damage, crash, health | - | yes, every change an event |
| Landing rate | - | the sim's touchdown normal velocity, pitch, bank, heading |
| Pilot inputs (key events), cockpit controls (input events) | - | yes |
| System / flow events, flight plan, flight file | - | yes |
| Weather at the aircraft | partly | every ambient SimVar |
| Recorder cost and the sim's frame rate in the file | - | yes |
| Every message whole | - | yes (`packets`) |

## Not verified on a running sim

The recorder was built and tested against synthetic SimConnect messages (tests/, tools/bench_fake.py) built from the
SDK's documented layouts. Unverified until a real recording: the SimVar sign of pitch/bank (negated for Tacview), the
key-event count SimConnect accepts per client, the size of the airport list entry, the input event descriptor's hash
size (both read by entry size), SimConnect's limits on requests with many AI objects, the sim-side cost.
