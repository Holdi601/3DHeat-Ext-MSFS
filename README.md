# 3DHeat-Ext-MSFS

A flight recorder for Microsoft Flight Simulator 2024 that feeds the 3DHeat viewer. Through SimConnect it reads -
and only reads - your aircraft and every other object the sim lists (AI traffic, other players, boats, ground
vehicles, animals), every SimVar the SDK documents, every system, flow, key and input event, and writes one
`.3dheat` file per flight.

- Needs `SimConnect.dll` from the free MSFS 2024 SDK (not included; see docs/recorder.md).
- `heat3d-msfs record` records; `heat3d-msfs convert --all` converts flights left over; the standalone app
  (`python -m heat3d_ext_msfs.standalone_spec`) does both with buttons and a tray icon.
- Details, rates, what is recorded and what is not: [docs/recorder.md](docs/recorder.md).

Development: `pip install -e .[test]`, `python -m pytest` (synthetic SimConnect messages only),
`python -I tools/bench_fake.py` (recorder and converter cost), `python -I tools/build_inventory.py --cache <folder>`
(rebuild the SimVar inventory from the SDK documentation).

Not affiliated with or endorsed by Microsoft or Asobo Studio. MIT licence.
