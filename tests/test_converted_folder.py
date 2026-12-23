"""Converted flights go to the 3DHeat library's own folder for the game the files name."""

from pathlib import Path

from heat3d_ext_msfs import config, convert


def test_flights_go_to_the_librarys_folder_for_their_game(tmp_path, monkeypatch):
    monkeypatch.setenv("HEAT3D_LEVELS", str(tmp_path / "levels"))
    assert config.recordings_dir() == tmp_path / "converted" / convert.GAME
    assert Path(config.recordings_dir()).name == "msfs"
