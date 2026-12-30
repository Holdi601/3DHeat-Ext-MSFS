"""The completeness check (heat3d_check.py), the same in every 3DHeat replay converter: synthetic matches only."""

import io
import json
import sys
from pathlib import Path

import pytest

pa = pytest.importorskip("pyarrow")
import pyarrow.compute as pc  # noqa: E402
import pyarrow.parquet as pq  # noqa: E402

# A converter's copy sits in its package, the kit's in its check folder.
ROOT = Path(__file__).resolve().parents[1]
if (ROOT / "check" / "heat3d_check.py").is_file():
    sys.path.insert(0, str(ROOT / "check"))
    import heat3d_check as hc
else:
    import importlib

    sys.path.insert(0, str(ROOT))
    hc = importlib.import_module(next(ROOT.glob("heat3d_*/heat3d_check.py")).parent.name + ".heat3d_check")


def match(people=("a", "b", "c", "d"), seconds=600, speed=5.0, wide=1.0, kills=(("a", "c"), ("b", "d")),
          won=True):
    """A match in the shape of the converters' tables: a position a second each, kills, their deaths, a winner."""
    rows = []
    for k, p in enumerate(people):
        team = "1" if k < len(people) / 2 else "2"
        for t in range(seconds):
            # to and fro, so nobody leaves the map
            rows.append((float(t), 10.0 * k + wide * abs((t * speed) % 400 - 200), 5.0 + k, 0.0, p, team, "position", ""))
    side = {p: "1" if k < len(people) / 2 else "2" for k, p in enumerate(people)}
    for i, (a, b) in enumerate(kills):
        rows.append((60.0 + i, 1.0, 1.0, 0.0, a, side.get(a, ""), "kill", b))
        rows.append((60.0 + i, 1.0, 1.0, 0.0, b, side.get(b, ""), "death", a))
    names = ("time", "x", "y", "z", "player", "team", "event", "other")
    cols = {n: [r[i] for r in rows] for i, n in enumerate(names)} if rows else {n: [] for n in names}
    if won:
        cols["matchWon"] = [1 if t == "1" else 0 for t in cols["team"]]
    t = pa.table(cols)
    return t.replace_schema_metadata({b"heat3d": json.dumps({"columns": {"x": "x"}}).encode()})


def doc(people=("a", "b", "c", "d"), deaths=2, **more):
    return {"format": "heat3d-dota-match", "duration": 600, "winner": "1",
            "players": [{"name": p, "deaths": deaths if i == 0 else 0} for i, p in enumerate(people)],
            "selfCheck": {"completeness": {"types": {"x": {"seen": 10, "decoded": 8, "partial": 0, "raw": 2, "lost": 0}},
                                           "lost": 0}}, **more}


def failed(v):
    return [c["id"] for c in v["checks"] if c["ok"] is False]


def test_a_whole_match_is_good():
    v = hc.check(match(), doc(), "dota")
    assert v["verdict"] == "good" and v["reasons"] == [] and v["unknown"] == [] and v["v"] == 1
    assert [c["id"] for c in v["checks"]] == ["people", "undecoded", "positions", "moving", "speed", "duration", "kills",
                                              "winner"]


def test_a_table_that_lost_all_people_is_never_good():
    """The user's first Ready or Not recording: rows were written, but nobody was in them."""
    empty = match(people=(), kills=())
    assert "people" in failed(hc.check(empty, doc(), "dota"))
    nameless = match(people=("",) * 4, kills=())
    assert "people" in failed(hc.check(nameless, doc(), "dota"))
    only_events = match().filter(pc.not_equal(match()["event"], "position"))
    assert {"people", "positions", "moving"} <= set(failed(hc.check(only_events, doc(), "dota")))


@pytest.mark.parametrize("table, document, what", [
    (match(people=("a", "b", "c")), doc(), "people"),  # one of the roster missing
    (match(speed=0), doc(), "moving"),
    (match(speed=150.0, wide=50.0), doc(), "speed"),
    (match(seconds=200), doc(), "duration"),
    (match(kills=()), doc(), "kills"),
    (match(kills=(("", "c"), ("", "d"))), doc(), "kills"),
    (match(won=False), doc(), "winner"),
    (match(won=False), doc(winner=None), "winner"),
    (match(), doc(truncated=True), "duration"),
])
def test_what_is_missing_is_named(table, document, what):
    v = hc.check(table, document, "dota")
    assert v["verdict"] == "incomplete" and what in failed(v), v["reasons"]


def test_lost_data_and_places_outside_the_map():
    d = doc()
    d["selfCheck"]["completeness"]["lost"] = 3
    assert failed(hc.check(match(), d, "dota")) == ["undecoded"]
    far = match()
    x = pc.multiply(far["x"], 1e6)
    assert "positions" in failed(hc.check(far.set_column(1, "x", x), doc(), "dota"))


def test_opponents_nobody_saw_are_not_missing():
    d = {"format": "heat3d-wot-match", "recordingSeconds": 600, "duration": 600, "winnerTeam": 1, "complete": True,
         "players": [{"name": "a", "team": 1, "own": True}, {"name": "b", "team": 1}, {"name": "c", "team": 2},
                     {"name": "never seen", "team": 2}]}
    t = match(people=("a", "b", "c"), kills=(("a", "c"),))
    v = hc.check(t, d, "wot")
    assert v["verdict"] == "good", v["reasons"]
    assert "never seen by the recording player" in v["checks"][0]["text"]
    d["players"][3]["team"] = 1  # one of the own side has to be there
    assert "people" in failed(hc.check(t, d, "wot"))


def test_somebody_seen_for_a_moment_need_not_move():
    t = match()
    keep = pc.or_(pc.is_in(t["player"], pa.array(["a", "b"])), pc.less(t["time"], 1.0))  # c and d: one sample each
    moving = next(c for c in hc.check(t.filter(keep), doc(), "dota")["checks"] if c["id"] == "moving")
    assert moving["ok"] is True and moving["expected"] == 2


def test_the_player_who_recorded_it_is_named():
    d = doc()
    hc.stamp(match(), d, "dota")
    assert "recorder" not in d  # a server's recording
    d["players"][1]["own"] = True
    hc.stamp(match(), d, "dota")
    assert d["recorder"] == "b"
    wt = {"author": "=CLAN= c", "authorUserId": "7", "players": [{"name": "b", "userId": "6"}, {"name": "c", "userId": 7}]}
    assert hc.recorder_of(wt) == "c"


def test_a_failing_check_does_not_say_good():
    v = hc.check(None, doc(), "dota")
    assert v["verdict"] == "incomplete" and "check itself failed" in v["reasons"][0]


def test_who_won_is_written_to_the_rows():
    t = hc.with_outcome(match(won=False), "2", "objective")
    rows = t.select(["team", "won", "matchWon", "round", "roundEndReason"]).to_pylist()
    assert {(r["team"], r["won"], r["matchWon"]) for r in rows} == {("1", 0, 0), ("2", 1, 1)}
    assert {(r["round"], r["roundEndReason"]) for r in rows} == {(1, "objective")}
    assert "matchWon" in json.loads(t.schema.metadata[b"heat3d"])["columns"]["extra"]
    nobody = hc.with_outcome(match(won=False), None)
    assert nobody["matchWon"].null_count == nobody.num_rows
    draw = hc.with_outcome(match(won=False), None, draw=True)
    assert set(draw["won"].to_pylist()) == {0} and set(draw["roundEndReason"].to_pylist()) == {"draw"}


def test_the_verdict_is_in_the_file_and_on_stdout(tmp_path):
    d, f = doc(), tmp_path / "m.parquet"
    pq.write_table(hc.stamp(match(), d, "dota"), f)
    v = hc.read(f)
    assert v == d["selfCheck"]["check"] and v["verdict"] == "good"
    out = io.StringIO()
    hc.report(f, out)
    line = out.getvalue()
    assert line.startswith("HEAT3D_CHECK {") and line.count("\n") == 1
    assert json.loads(line[13:]) == {"file": str(f), **v}


def sim(n=60, kill=("a", "b")):
    rows = [{"Time": 1.7e9 + t, "X": 100.0 * t, "Y": 5.0 + k, "Altitude": 900.0, "Object": o, "Event": "",
             "Shooter": "", "Target": ""} for k, o in enumerate("ab") for t in range(n)]
    if kill:
        rows.append({**rows[-1], "Event": "kill", "Shooter": kill[0], "Target": kill[1]})
    return pa.Table.from_pylist(rows)


@pytest.mark.parametrize("game", ["dcs", "il2", "msfs", "xplane"])
def test_a_simulator_table_written_in_pieces(tmp_path, game):
    f = tmp_path / "flight.parquet"
    t = sim().replace_schema_metadata({b"heat3d": b"{}"})
    pq.write_table(t, f, row_group_size=50)
    (tmp_path / "flight.match.json").write_text(json.dumps({"players": [{"name": "Somebody"}]}), encoding="utf-8")
    v = hc.stamp_file(f, game)
    assert v["verdict"] == "good" and v["game"] == game, v["reasons"]
    assert hc.read(f) == v
    back = pq.ParquetFile(f)
    assert back.read().equals(t) and back.num_row_groups == 3 and back.schema_arrow.metadata[b"heat3d"] == b"{}"
    assert json.loads((tmp_path / "flight.match.json").read_text(encoding="utf-8"))["selfCheck"]["check"] == v
    assert sorted(p.name for p in tmp_path.iterdir()) == ["flight.match.json", "flight.parquet"]


def test_a_simulator_kill_names_both():
    assert failed(hc.check(sim(kill=("", "b")), None, "dcs")) == ["kills"]
    v = hc.check(sim(kill=None), None, "dcs")
    assert v["verdict"] == "good" and "kills" in v["unknown"]


@pytest.mark.parametrize("up", ["y", "z"])
def test_a_session_recorded_while_playing(up):
    t = match(people=("me",), kills=(), won=False)
    if up == "y":
        t = t.rename_columns(["time", "x", "z", "y", *t.column_names[4:]])
    v = hc.check(t, None, "somegame", rules=hc.session_rules(up))
    assert v["verdict"] == "good" and v["game"] == "somegame", v["reasons"]
    still = match(people=("me",), kills=(), speed=0)
    assert failed(hc.check(still, None, "somegame", rules=hc.session_rules("z"))) == ["moving"]
