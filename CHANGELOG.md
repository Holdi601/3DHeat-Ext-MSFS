# Changelog

## Unreleased

- An extract that writes an empty or broken .glb (or any other empty file) is no longer recorded as
  installed: the map fails with "<file>: empty or broken glTF, not installed", and the status shows such a
  file already in the levels folder as `changed`, so the program offers to extract it again.

## 0.1.0

- First release: a read-only MSFS 2024 flight recorder over SimConnect (`heat3d-msfs record | convert | watch |
  inventory | status | config`, app buttons *Record MSFS 2024 flights* (tray), *Convert*, *Status*, *Inventory*).
  Every SimVar the SDK documents on every object the sim lists, whole lives with spawn/despawn, every system,
  flow, key and input event, failures/damage/crash, the sim's frame rate and the recorder's own cost, into one
  `.3dheat` per flight. Runs beside Tacview and other SimConnect clients (tested on a fake sim).
- Standalone builds for Windows (CI), smoke-run on every push.
