"""
Does the packed program bring along everything it uses?

    python tools/check_package.py example <folder>        in the build job: the made-up example's files -> <folder>
    python tools/check_package.py run <archive> [<folder>]  on a clean machine: unpack, load every module, run the example
    python tools/check_package.py try                       the example with this Python and the source, while writing it

The same file in every 3DHeat tool (standard library only). A tool's tests run where its developer's
Python packages are installed, so a library nobody named as a requirement goes unnoticed until a user
has the download. So the packed program is asked itself, where none of our packages are:

1. Every module of the tool is loaded, and everything its code imports, also inside functions.
   `build_standalone.py` reads that list from the source (`wanted`) and puts it into the program's
   entry (`entry_text`), which answers `--package-selftest <file>`.
2. The smallest made-up example runs (`tests/package_example.py`, see `example`).

An import the code guards (`try ... except ImportError`) counts too: a part that is left out without
a word is a fault a user cannot explain. One that really is optional is named in `standalone.json`:
    "optional_imports": {"module": "what the user is told without it"}
"""

from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
#: Standard library modules that exist on one system only.
ONE_SYSTEM = {"winreg", "msvcrt", "_winapi", "winsound", "nt", "fcntl", "pwd", "grp", "resource", "termios", "pty", "tty",
              "posix", "syslog", "curses", "readline"}
SKIP_DIRS = {"tests", "test", "tools", "scripts", "build", "dist-standalone", "node_modules", "__pycache__"}
OURS = "heat3d_"
#: Parts of the shared kit that work without it.
KIT_OPTIONAL = {"psutil": "the running programs are then listed through the system itself (app/guard.py)",
                "heat3d_pass": "only the kit's own tests import it by this name"}


# --- at build time: what the code uses -------------------------------------------------------------------------------

def _modules(package: Path, name: str):
    """(module name, file) of every module under a package folder."""
    for f in sorted(package.rglob("*.py")):
        rel = f.relative_to(package)
        if set(rel.parts[:-1]) & SKIP_DIRS or f.name == "__main__.py":
            continue
        parts = [name, *rel.with_suffix("").parts]
        yield ".".join(parts[:-1] if parts[-1] == "__init__" else parts), f


def _typing_only(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")


def imports_of(source: str, module: str, is_package: bool) -> list[tuple[str, list[str], int]]:
    """(module, names taken from it, line) of every import in the source, those inside functions too."""
    out: list[tuple[str, list[str], int]] = []

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.If) and _typing_only(node.test):
            for n in node.orelse:
                visit(n)
            return
        if isinstance(node, ast.Import):
            out.extend((a.name, [], node.lineno) for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                up = module.split(".")[: len(module.split(".")) - node.level + (1 if is_package else 0)]
                base = ".".join([*up, base] if base else up)
            out.append((base, [a.name for a in node.names if a.name != "*"], node.lineno))
        for n in ast.iter_child_nodes(node):
            visit(n)

    visit(ast.parse(source))
    return out


def wanted(root: Path, packages: list[str], optional: dict[str, str] | None = None) -> dict:
    """What the packed program has to hold: its own modules, and every import with where it stands."""
    own: list[str] = []
    helpers: list[str] = []
    uses: dict[str, dict] = {}
    todo, seen = list(packages), set()
    while todo:
        name = todo.pop(0)
        if name in seen:
            continue
        seen.add(name)
        folder = root / name
        mine = folder.is_dir()
        if not mine:  # a 3DHeat library the tool uses: only the modules that are in the program count
            spec = importlib.util.find_spec(name)
            where = list(spec.submodule_search_locations or []) if spec else []
            if not where:
                continue
            folder = Path(where[0])
        for module, f in _modules(folder, name):
            (own if mine else helpers).append(module)
            for target, names, line in imports_of(f.read_text(encoding="utf-8-sig"), module, f.name == "__init__.py"):
                top = target.split(".")[0]
                if not target or top == "__future__" or (top in sys.stdlib_module_names and top in ONE_SYSTEM):
                    continue
                if top.startswith(OURS) and top not in seen:
                    todo.append(top)
                e = uses.setdefault(target, {"names": [], "in": {}})
                e["names"] = sorted({*e["names"], *names})
                e["in"].setdefault(module, line)
    return {"own": own, "helpers": helpers, "uses": uses, "optional": {**KIT_OPTIONAL, **(optional or {})}}


def entry_text(cfg: dict, package: str, root: Path = ROOT) -> str:
    """The packed program's entry: the tool, and in front of it the answer to `--package-selftest <file>`."""
    extra = [h.split(".")[0] for h in [*cfg.get("hidden_imports", []), *cfg.get("collect_submodules", [])]]
    packages = list(dict.fromkeys([package, *[e for e in extra if (root / e).is_dir()]]))
    want = wanted(root, packages, cfg.get("optional_imports"))
    return (
        "import sys\n"
        "if sys.argv[1:2] == ['--package-selftest']:\n"
        f"    WANT = {json.dumps(json.dumps(want))}\n"
        + "".join(f"    {line}\n" if line else "\n" for line in SELFTEST.strip("\n").split("\n"))
        + f"from {cfg['spec']} import SPEC\nfrom {package}.app.entry import main\nraise SystemExit(main(SPEC))\n"
    )


#: Runs inside the packed program. Writes {"ok", "modules", "imports", "missing": [...], "left_out": [...]} to the file named.
SELFTEST = '''
import importlib, importlib.util, json, os
want = json.loads(WANT)
missing, left_out, loaded = [], [], 0
def there(name):
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False
helpers = {m for m in want["helpers"] if there(m)}
for m in [*want["own"], *sorted(helpers)]:
    try:
        importlib.import_module(m)
        loaded += 1
    except BaseException as e:
        missing.append({"module": m, "why": type(e).__name__ + ": " + str(e), "in": [m]})
mine = set(want["own"]) | helpers
for target, use in sorted(want["uses"].items()):
    where = [f"{m} line {line}" for m, line in use["in"].items() if m in mine]
    if not where:
        continue
    why = None
    try:
        mod = importlib.import_module(target)
        for n in use["names"]:
            if not hasattr(mod, n):
                importlib.import_module(target + "." + n)
    except BaseException as e:
        why = type(e).__name__ + ": " + str(e)
    if why:
        told = want["optional"].get(target) or want["optional"].get(target.split(".")[0])
        (left_out if told else missing).append({"module": target, "why": told or why, "in": where[:5]})
with open(sys.argv[2], "w", encoding="utf-8") as f:
    json.dump({"ok": not missing, "modules": loaded, "imports": len(want["uses"]), "missing": missing, "left_out": left_out}, f)
    f.flush()
os._exit(0 if not missing else 1)
'''


# --- the made-up example ---------------------------------------------------------------------------------------------

def example(out: Path) -> int:
    """`tests/package_example.py` has `make(folder) -> {"run": [[argument, ...], ...], "expect": ["out/*.3dheat", ...]}`:
    it writes made-up input into the folder; the arguments and files are relative to it. Levels go to `levels/`.
    With a made-up game install: "games": {"<the game's key>": "<its folder>"}, as if the user had chosen it."""
    f = ROOT / "tests" / "package_example.py"
    out.mkdir(parents=True, exist_ok=True)
    if not f.is_file():
        reason = json.loads((ROOT / "standalone.json").read_text(encoding="utf-8")).get("no_package_example")
        if not reason:
            print("tests/package_example.py is missing (or say why in standalone.json: \"no_package_example\")")
            return 1
        (out / "example.json").write_text(json.dumps({"none": reason}), encoding="utf-8")
        print(f"no example: {reason}")
        return 0
    sys.path[:0] = [str(ROOT), str(f.parent)]
    spec = importlib.util.spec_from_file_location("package_example", f)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    plan = mod.make(out)
    (out / "example.json").write_text(json.dumps(plan), encoding="utf-8")
    print(f"example: {len(plan['run'])} command(s), {len(plan['expect'])} result(s) expected")
    return 0


# --- on the clean machine --------------------------------------------------------------------------------------------

def clean_env(tmp: Path) -> dict[str, str]:
    """No Python of this machine, no user's settings: a home, a data folder and a temp folder of its own."""
    drop = ("PYTHON", "PIP_", "VIRTUAL_ENV", "CONDA", "HEAT3D_")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(drop)}
    home = tmp / "home"
    for d in ("AppData/Local", "AppData/Roaming", "temp", "levels"):
        (home / d).mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        root = os.environ.get("SystemRoot", r"C:\Windows")
        env["PATH"] = os.pathsep.join([rf"{root}\System32", root])
    else:
        env["PATH"] = "/usr/bin:/bin"
    env.update(HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(home / "AppData/Local"), APPDATA=str(home / "AppData/Roaming"),
               XDG_DATA_HOME=str(home / "share"), TEMP=str(home / "temp"), TMP=str(home / "temp"), TMPDIR=str(home / "temp"),
               PYTHONNOUSERSITE="1", HEAT3D_LEVELS=str(home / "levels"), HEAT3D_DATA_DIR=str(home / "data"),
               HEAT3D_NO_UPDATE="1", HEAT3D_NO_REPORTS="1")
    return env


def tool_id() -> str:
    """The tool's id: the main program of plugin.json, else what its spec module says (not every tool has a plugin.json)."""
    plugin = ROOT / "plugin.json"
    if plugin.is_file():
        programs = json.loads(plugin.read_text(encoding="utf-8"))["programs"]
        return next(p["id"] for p in programs if not p.get("legacy"))
    spec = json.loads((ROOT / "standalone.json").read_text(encoding="utf-8"))["spec"]
    tree = ast.parse((ROOT / Path(*spec.split("."))).with_suffix(".py").read_text(encoding="utf-8-sig"))
    for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "Spec"):
        for k in call.keywords:
            if k.arg == "id" and isinstance(k.value, ast.Constant):
                return k.value.value
    raise SystemExit(f"{spec} names no id")


def unpack(archive: Path, to: Path) -> Path:
    """The program in the unpacked archive."""
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as z:
            z.extractall(to)
    else:
        with tarfile.open(archive) as t:
            t.extractall(to, filter="data")
    folder = next(p for p in to.iterdir() if p.is_dir())
    return folder / (folder.name + (".exe" if os.name == "nt" else ""))


def selftest(exe: Path, tmp: Path, env: dict[str, str]) -> list[str]:
    """What is missing, in plain words."""
    answer = tmp / "selftest.json"
    r = subprocess.run([str(exe), "--package-selftest", str(answer)], env=env, cwd=tmp, capture_output=True, text=True, timeout=900)
    if not answer.is_file():
        return [f"the program gave no answer to --package-selftest (exit {r.returncode}): {(r.stderr or r.stdout or '')[-1500:]}"]
    a = json.loads(answer.read_text(encoding="utf-8"))
    print(f"{a['modules']} modules loaded, {a['imports']} imports looked up")
    for m in a["left_out"]:
        print(f"  left out on purpose: {m['module']} ({m['why']})")
    return [f"{m['module']}: {m['why']} (used in {', '.join(m['in'])})" for m in a["missing"]]


def run_example(program: list[str], folder: Path, tmp: Path, env: dict[str, str]) -> list[str]:
    plan = json.loads((folder / "example.json").read_text(encoding="utf-8"))
    if plan.get("none"):
        print(f"no example: {plan['none']}")
        return []
    work = tmp / "example"
    shutil.copytree(folder, work)
    env = {**env, "HEAT3D_LEVELS": str(work / "levels")}
    if plan.get("games"):  # the folder a user chooses in the tool's window (app/paths.py `settings_file`)
        data = Path(env["LOCALAPPDATA"]) / "3DHeat" if os.name == "nt" else Path(env["XDG_DATA_HOME"]) / "3dheat"
        f = data / "extractors" / "settings" / f"{tool_id()}.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"games": {k: str(work / v) for k, v in plan["games"].items()}}), encoding="utf-8")
    for args in plan["run"]:
        r = subprocess.run([*program, *args], env=env, cwd=work, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
        if r.returncode:
            return [f"`{' '.join(args)}` ended with {r.returncode}: {(r.stdout + r.stderr)[-1500:]}"]
        print(f"ok: {' '.join(args)}")
    return [f"`{g}` was not made" for g in plan["expect"] if not any(p.stat().st_size for p in work.glob(g) if p.is_file())]


def run(archive: Path, folder: Path | None) -> int:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as t:
        tmp = Path(t)
        exe = unpack(archive, tmp / "program")
        env = clean_env(tmp)
        faults = selftest(exe, tmp, env)
        if folder is not None:
            faults += run_example([str(exe)], folder, tmp, env)
    for f in faults:
        print(f"::error::{archive.name}: {f}" if os.environ.get("GITHUB_ACTIONS") else f"FAULT {archive.name}: {f}")
    print("the package holds everything it uses" if not faults else f"{len(faults)} fault(s)")
    return 1 if faults else 0


def try_it() -> int:
    """The example from the source: says nothing about the package, only whether the example itself is right."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as t:
        tmp = Path(t)
        if example(tmp / "made"):
            return 1
        cfg = json.loads((ROOT / "standalone.json").read_text(encoding="utf-8"))
        env = {**clean_env(tmp), "PYTHONPATH": str(ROOT)}
        faults = run_example([sys.executable, "-m", cfg["spec"]], tmp / "made", tmp, env)
    print("\n".join(faults) or "the example runs")
    return 1 if faults else 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="what", required=True)
    s.add_parser("example").add_argument("folder", type=Path)
    r = s.add_parser("run")
    r.add_argument("archive", type=Path)
    r.add_argument("folder", type=Path, nargs="?")
    s.add_parser("try")
    a = p.parse_args()
    if a.what == "try":
        return try_it()
    return example(a.folder.resolve()) if a.what == "example" else run(a.archive.resolve(), a.folder and a.folder.resolve())


if __name__ == "__main__":
    raise SystemExit(main())
