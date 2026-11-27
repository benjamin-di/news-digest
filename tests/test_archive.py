"""archive: filename-timestamp helpers that key every window walk.

mtime is deliberately never consulted: the vault is a git clone, and git
stamps files at checkout time, so mtimes are not content-stable.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from news_digest import archive

NOW = datetime(2026, 8, 13, 12, 0, tzinfo=timezone.utc)


def _touch(dir_: Path, name: str) -> Path:
    dir_.mkdir(parents=True, exist_ok=True)
    p = dir_ / name
    p.write_text("---\n---\nbody", encoding="utf-8")
    return p


def test_filename_ts_roundtrips_filename_for():
    ts = datetime(2026, 8, 12, 23, 30, 3, tzinfo=timezone.utc)
    name = archive.filename_for(ts, "AM")
    assert name == "2026-08-12T233003Z-AM.md"
    assert archive.filename_ts(Path(name)) == ts


def test_filename_ts_unparseable_returns_none():
    assert archive.filename_ts(Path("notes.md")) is None
    assert archive.filename_ts(Path("2026-99-99T999999Z-AM.md")) is None


def test_files_in_window_newest_first_by_filename(tmp_path: Path):
    old = _touch(tmp_path, archive.filename_for(NOW - timedelta(days=40), "AM"))
    mid = _touch(tmp_path, archive.filename_for(NOW - timedelta(days=10), "PM"))
    new = _touch(tmp_path, archive.filename_for(NOW - timedelta(days=1), "AM"))
    got = archive.files_in_window(tmp_path, 30, now=NOW)
    assert got == [new, mid]
    assert old not in got


def test_files_in_window_keeps_unparseable_names_last(tmp_path: Path):
    new = _touch(tmp_path, archive.filename_for(NOW - timedelta(days=1), "AM"))
    odd = _touch(tmp_path, "hand-edited.md")
    assert archive.files_in_window(tmp_path, 30, now=NOW) == [new, odd]


def test_files_in_window_missing_dir(tmp_path: Path):
    assert archive.files_in_window(tmp_path / "absent", 30, now=NOW) == []


def test_most_recent_fire_ts(tmp_path: Path):
    assert archive.most_recent_fire_ts(tmp_path / "absent") is None
    _touch(tmp_path, "hand-edited.md")
    assert archive.most_recent_fire_ts(tmp_path) is None
    _touch(tmp_path, archive.filename_for(NOW - timedelta(days=3), "AM"))
    newest = NOW - timedelta(days=1)
    _touch(tmp_path, archive.filename_for(newest, "PM"))
    assert archive.most_recent_fire_ts(tmp_path) == newest


def test_age_minutes_uses_filename_not_mtime(tmp_path: Path):
    """A re-cloned vault (fresh mtimes everywhere) must not look like a
    just-completed fire to the duplicate-fire skip."""
    _touch(  # freshly written => fresh mtime; filename says 2 days ago
        tmp_path, archive.filename_for(NOW - timedelta(days=2), "AM")
    )
    age = archive.most_recent_archive_age_minutes(tmp_path)
    assert age is not None and age > 24 * 60
