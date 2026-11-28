"""The record of files moved to the cache must not be lost."""

import json
import os
import time

import pytest

from cachepuller.db import Promoted
from cachepuller.ledger import MARKER, read_marker, write_marker
from cachepuller.service import LEDGER_GRACE, PoolUsage, Service
from conftest import FakeOpenChecker, write

GiB = 1024**3


def make_service(cfg, db, used=10 * GiB):
    usage = lambda path: PoolUsage(total=100 * GiB, used=used, avail=100 * GiB - used)
    return Service(cfg, db, open_checker=FakeOpenChecker(), require_mounts=False, usage_fn=usage)


def hot(db, share, rel, hits=3):
    now = time.time()
    db.record_hits({(share, rel): [now - i for i in range(hits)]})


def recorded(db):
    return sorted(f"{p.share}/{p.relpath}" for p in db.promoted())


def actions(db):
    return [(action, f"{share}/{rel}") for _ts, action, share, rel, _size, result, _msg in db.history(100)
            if result == "ok"]


@pytest.fixture
def xattrs(tmp_path):
    probe = tmp_path / "probe"
    probe.write_bytes(b"")
    if not write_marker(str(probe), "disk1", 0):
        pytest.skip("filesystem has no user extended attributes")


def promote(cfg, db, rel="tv/e1.mkv", disk="disk1", data=b"x" * 1000):
    write(f"{cfg.mnt_root}/{disk}/media/{rel}", data)
    hot(db, "media", rel)
    svc = make_service(cfg, db)
    assert svc.run_cycle().promoted == [f"media/{rel}"]
    return svc


def test_moved_file_carries_a_marker(unraid, db, xattrs):
    promote(unraid, db, disk="disk2")
    marker = read_marker(f"{unraid.mnt_root}/cache/media/tv/e1.mkv")
    assert marker["origin"] == "disk2" and marker["at"] > 0


def test_marker_is_not_taken_back_to_the_array(unraid, db, xattrs):
    mnt = unraid.mnt_root
    write(f"{mnt}/cache/media/cold.mkv", b"c" * 3000)
    write_marker(f"{mnt}/cache/media/cold.mkv", "disk2", 1)
    db.add_promoted(Promoted("media", "cold.mkv", "cache", "disk2", 3000, time.time()))
    usage = lambda path: PoolUsage(total=10000, used=9000, avail=1000) if path.endswith("cache") \
        else PoolUsage(total=10**12, used=0, avail=10**12)
    svc = Service(unraid, db, open_checker=FakeOpenChecker(), require_mounts=False, usage_fn=usage)
    assert svc.run_cycle().demoted == ["media/cold.mkv"]
    assert MARKER not in os.listxattr(f"{mnt}/disk2/media/cold.mkv")


def test_file_moved_back_by_the_mover_is_logged(unraid, db):
    mnt = unraid.mnt_root
    svc = promote(unraid, db)
    os.rename(f"{mnt}/cache/media/tv/e1.mkv", f"{mnt}/disk1/media/tv/e1.mkv")  # what the mover does
    db.record_hits({})  # (score stays; irrelevant here)
    svc._reconcile_promoted(svc.disks(), time.time())
    assert recorded(db) == []
    assert ("mover", "media/tv/e1.mkv") in actions(db)
    msg = next(m for _ts, a, _s, _r, _sz, _res, m in db.history(10) if a == "mover")
    assert "disk1" in msg


def test_missing_file_is_kept_on_record_for_the_grace_period(unraid, db):
    now = time.time()
    db.add_promoted(Promoted("media", "gone.mkv", "cache", "disk1", 5, now))
    svc = make_service(unraid, db)
    svc._reconcile_promoted(svc.disks(), now)
    svc._reconcile_promoted(svc.disks(), now + LEDGER_GRACE - 60)
    assert recorded(db) == ["media/gone.mkv"]
    assert svc.missing_promoted() == {("media", "gone.mkv")}
    assert svc.resync_needed  # it may have been renamed: look for its marker
    svc._reconcile_promoted(svc.disks(), now + LEDGER_GRACE + 60)
    assert recorded(db) == []
    assert ("gone", "media/gone.mkv") in actions(db)
    assert svc.missing_promoted() == set()


def test_file_that_comes_back_is_not_written_off(unraid, db):
    mnt = unraid.mnt_root
    now = time.time()
    db.add_promoted(Promoted("media", "a.mkv", "cache", "disk1", 3, now))
    svc = make_service(unraid, db)
    svc._reconcile_promoted(svc.disks(), now)  # e.g. the pool wasn't fully available yet
    write(f"{mnt}/cache/media/a.mkv", b"abc")
    svc._reconcile_promoted(svc.disks(), now + LEDGER_GRACE + 60)
    assert recorded(db) == ["media/a.mkv"]
    assert svc.missing_promoted() == set()


def test_nothing_is_written_off_while_the_array_is_stopped(unraid, db):
    now = time.time()
    db.add_promoted(Promoted("media", "a.mkv", "cache", "disk1", 3, now))
    with open(f"{unraid.emhttp_dir}/var.ini", "w") as fh:
        fh.write('mdState="STOPPED"\n')
    svc = make_service(unraid, db)
    svc._reconcile_promoted(svc.disks(), now)
    svc._reconcile_promoted(svc.disks(), now + 10 * LEDGER_GRACE)
    assert recorded(db) == ["media/a.mkv"]


def test_record_survives_the_share_being_unmanaged_for_a_while(unraid, db):
    svc = promote(unraid, db)
    unraid.exclude_shares = ["media"]
    svc.run_cycle()
    assert recorded(db) == ["media/tv/e1.mkv"]


def test_size_is_refreshed_and_marker_added_to_older_records(unraid, db, xattrs):
    mnt = unraid.mnt_root
    write(f"{mnt}/cache/media/old.mkv", b"x" * 700)
    db.add_promoted(Promoted("media", "old.mkv", "cache", "disk2", 5, 1234.0))
    svc = make_service(unraid, db)
    svc._reconcile_promoted(svc.disks(), time.time())
    assert db.promoted()[0].size == 700
    assert read_marker(f"{mnt}/cache/media/old.mkv") == {"v": 1, "origin": "disk2", "at": 1234}


def test_lost_record_is_restored_from_the_marker(unraid, db, xattrs):
    svc = promote(unraid, db, disk="disk2")
    db.remove_promoted("media", "tv/e1.mkv")  # however the row got lost
    db.set_meta("ledger_history_replayed", "1")  # the activity log is not consulted again
    report = svc.resync_ledger()
    assert report["from_markers"] == 1 and report["bytes"] == 1000
    p = db.promoted()[0]
    assert (p.share, p.relpath, p.pool, p.origin_disk, p.size) == ("media", "tv/e1.mkv", "cache", "disk2", 1000)
    assert ("recovered", "media/tv/e1.mkv") in actions(db)
    assert svc.resync_ledger()["from_markers"] == 0  # nothing left to restore


def test_renamed_folder_keeps_its_record(unraid, db, xattrs):
    mnt = unraid.mnt_root
    svc = promote(unraid, db)
    now = time.time()
    os.rename(f"{mnt}/cache/media/tv", f"{mnt}/cache/media/TV Shows")
    svc._reconcile_promoted(svc.disks(), now)
    assert svc.resync_needed
    svc.resync_ledger()
    # Recognised as the same file right away: no leftover "missing" record.
    assert recorded(db) == ["media/TV Shows/e1.mkv"]
    assert svc.missing_promoted() == set()
    msg = next(m for _ts, a, _s, _r, _sz, _res, m in db.history(10) if a == "recovered")
    assert msg == "renamed on the cache: was tv/e1.mkv"


def test_record_is_restored_from_the_activity_log(unraid, db):
    """Files moved by older versions have no marker: replay the history once."""
    mnt = unraid.mnt_root
    svc = promote(unraid, db, rel="a.mkv", disk="disk2")
    promote(unraid, db, rel="changed.mkv")
    promote(unraid, db, rel="went-back.mkv")
    for rel in ("a.mkv", "changed.mkv", "went-back.mkv"):
        db.remove_promoted("media", rel)
        try:
            os.removexattr(f"{mnt}/cache/media/{rel}", MARKER)
        except OSError:
            pass
    write(f"{mnt}/cache/media/changed.mkv", b"different size now")
    os.rename(f"{mnt}/cache/media/went-back.mkv", f"{mnt}/disk1/media/went-back.mkv")

    report = svc.resync_ledger()

    assert report["from_history"] == 1
    assert recorded(db) == ["media/a.mkv"]
    assert db.promoted()[0].origin_disk == "disk2"
    # Replayed once only: a record removed later for a good reason stays removed.
    db.remove_promoted("media", "a.mkv")
    try:
        os.removexattr(f"{mnt}/cache/media/a.mkv", MARKER)
    except OSError:
        pass
    assert svc.resync_ledger()["from_history"] == 0


def test_history_replay_ignores_files_moved_back_later(unraid, db):
    mnt = unraid.mnt_root
    svc = promote(unraid, db, rel="a.mkv")
    db.remove_promoted("media", "a.mkv")
    db.log_action("demote", "media", "a.mkv", f"{mnt}/cache/media/a.mkv", f"{mnt}/disk1/media/a.mkv", 1000, "ok")
    try:
        os.removexattr(f"{mnt}/cache/media/a.mkv", MARKER)
    except OSError:
        pass
    assert svc.resync_ledger()["from_history"] == 0


def test_ignore_list_stats_separate_moved_from_kept(unraid, db):
    mnt = unraid.mnt_root
    svc = promote(unraid, db, rel="moved.mkv", data=b"m" * 1000)
    write(f"{mnt}/cache/media/native.mkv", b"n" * 400)  # written to the cache directly
    hot(db, "media", "native.mkv")
    svc.run_cycle()
    stats = json.loads(db.get_meta("ignore_stats"))["pools"]["cache"]
    assert stats == {"listed_files": 2, "listed_bytes": 1400, "kept_files": 1, "kept_bytes": 400,
                     "released_files": 0, "released_bytes": 0}


def test_resync_marks_records_from_older_versions(unraid, db, xattrs):
    mnt = unraid.mnt_root
    write(f"{mnt}/cache/media/old.mkv", b"x" * 700)
    db.add_promoted(Promoted("media", "old.mkv", "cache", "disk2", 700, 1234.0))
    svc = make_service(unraid, db)
    svc.resync_ledger()
    assert read_marker(f"{mnt}/cache/media/old.mkv")["origin"] == "disk2"
    db.remove_promoted("media", "old.mkv")
    assert svc.resync_ledger()["from_markers"] == 1
