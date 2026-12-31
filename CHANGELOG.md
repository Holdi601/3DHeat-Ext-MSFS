# Changelog

## 0.2.0

**On Windows, and you use this program on its own (without the 3DHeat app)? Please download this version once by hand.**
Versions before this one close when they try to update themselves, and stay the old version.

1. Close the program.
2. Under **Assets** below, click the file that ends in `windows-x64.zip`.
3. Unpack it into a new folder and start the program from there. Your settings stay; the old folder can go.

You only do this once: from this version on, the program's own update works. Tools you installed in the 3DHeat app are
updated by the app; there is nothing to do.

- Every conversion checks itself: are the units there, inside the map, moving at a plausible speed,
  for the whole length, with their kills? The answer, `good` or `incomplete` with the reason, is in the
  table's footer (`heat3d_check`), in the match document (`selfCheck.check`) and on one `HEAT3D_CHECK` line per file
  (https://github.com/Holdi601/3DHeat/blob/main/docs/converters.md#the-verdict).
- An extract that writes an empty or broken .glb (or any other empty file) is no longer recorded as
  installed: the map fails with "<file>: empty or broken glTF, not installed", and the status shows such a
  file already in the levels folder as `changed`, so the program offers to extract it again.
- A check for new maps reads a game's item lists and hashes its big archives again only when the game or the tool changed,
  and no longer holds the PC up while it runs.

## 0.1.0

- First release: a read-only MSFS 2024 flight recorder over SimConnect (`heat3d-msfs record | convert | watch |
  inventory | status | config`, app buttons *Record MSFS 2024 flights* (tray), *Convert*, *Status*, *Inventory*).
  Every SimVar the SDK documents on every object the sim lists, whole lives with spawn/despawn, every system,
  flow, key and input event, failures/damage/crash, the sim's frame rate and the recorder's own cost, into one
  `.3dheat` per flight. Runs beside Tacview and other SimConnect clients (tested on a fake sim).
- Standalone builds for Windows (CI), smoke-run on every push.
