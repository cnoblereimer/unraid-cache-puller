import json
import os
import time
import urllib.error
import urllib.request

import pytest

from cachepuller.daemon import Daemon
from cachepuller.db import Promoted
from cachepuller.service import PoolUsage, Service
from cachepuller.settings import SettingsStore
from cachepuller.web import Api, start_web
from conftest import FakeOpenChecker, write

GiB = 1024**3


@pytest.fixture
def daemon(unraid, db):
    base_env = {
        "MNT_ROOT": unraid.mnt_root, "SHARES_CFG_DIR": unraid.shares_cfg_dir,
        "EMHTTP_DIR": unraid.emhttp_dir, "CONFIG_DIR": unraid.config_dir,
        "DRY_RUN": "false", "MIN_FILE_AGE_MINUTES": "0", "CACHE_MIN_FREE": "0", "MIN_SCORE": "2",
        "MOVER_PID_FILES": unraid.mover_pid_files[0], "MOVER_IGNORE_FILE": unraid.mover_ignore_file,
        "REQUIRE_MOUNTS": "false",
    }
    store = SettingsStore(os.path.join(unraid.config_dir, "settings.json"), base_env=base_env)
    usage = lambda path: PoolUsage(total=100 * GiB, used=10 * GiB, avail=90 * GiB)
    svc = Service(unraid, db, open_checker=FakeOpenChecker(), require_mounts=False, usage_fn=usage)
    d = Daemon(unraid, db, store, service=svc)
    return d


def hot(db, share, rel, hits=3):
    now = time.time()
    db.record_hits({(share, rel): [now - i for i in range(hits)]})


def test_overview(daemon, unraid):
    o = Api(daemon).overview()
    assert all(g["ok"] for g in o["gates"])
    shares = {s["name"]: s["status"] for s in o["shares"]}
    assert shares == {"media": "managed", "games": "managed", "backup": "not applicable",
                      "appdata": "not applicable", "p2p": "not applicable"}
    assert [p["name"] for p in o["pools"]] == ["cache"]


def test_files_states(daemon, unraid, db):
    mnt = unraid.mnt_root
    write(f"{mnt}/disk1/media/hot.mkv")
    write(f"{mnt}/disk1/media/cold.mkv")
    write(f"{mnt}/cache/media/onpool.mkv")
    hot(db, "media", "hot.mkv", 3)
    hot(db, "media", "cold.mkv", 1)
    hot(db, "media", "onpool.mkv", 5)
    hot(db, "media", "gone.mkv", 4)
    rows = {r["relpath"]: r["state"] for r in Api(daemon).files()["rows"]}
    assert rows == {"hot.mkv": "candidate", "cold.mkv": "cold", "onpool.mkv": "pool", "gone.mkv": "missing"}
    assert [r["relpath"] for r in Api(daemon).files(q="COLD")["rows"]] == ["cold.mkv"]
    assert len(Api(daemon).files(hot_only=True)["rows"]) == 3


def test_settings_roundtrip_and_validation(daemon):
    api = Api(daemon)
    data = api.save_settings({"changes": {"DRY_RUN": False, "MIN_SCORE": 5, "CACHE_MIN_FREE": "20G",
                                          "EXCLUDE_PATTERNS": ["*.part", "tmp/*"]}})
    values = {f["key"]: f["value"] for f in data["fields"]}
    assert values["DRY_RUN"] is False and values["MIN_SCORE"] == 5
    assert values["CACHE_MIN_FREE"] == "20G"
    assert daemon.cfg.exclude_patterns == ["*.part", "tmp/*"]
    assert daemon.service.cfg is daemon.cfg
    with pytest.raises(ValueError):
        api.save_settings({"changes": {"CACHE_MAX_PERCENT": 150}})
    with pytest.raises(ValueError):
        api.save_settings({"changes": {"MNT_ROOT": "/"}})  # not editable
    assert daemon.cfg.cache_max_percent == 80  # unchanged after a failed save
    api.reset_settings()
    assert not os.path.exists(daemon.store.path)


def test_promote_and_exclude(daemon, unraid, db):
    mnt = unraid.mnt_root
    write(f"{mnt}/disk1/media/[x] a.mkv")
    hot(db, "media", "[x] a.mkv", 1)  # below MIN_SCORE: manual move still allowed
    api = Api(daemon)
    res = api.promote({"share": "media", "relpath": "[x] a.mkv"})
    assert res["ok"], res
    assert os.path.exists(f"{mnt}/cache/media/[x] a.mkv")

    write(f"{mnt}/disk1/media/[y] b.mkv")
    hot(db, "media", "[y] b.mkv", 5)
    api.exclude({"share": "media", "relpath": "[y] b.mkv"})
    row = next(r for r in api.files()["rows"] if r["relpath"] == "[y] b.mkv")
    assert row["state"] == "blocked" and "exclude" in row["reason"]
    with pytest.raises(ValueError):
        api.promote({"share": "media", "relpath": "../etc/passwd"})


def test_promote_respects_gates(daemon, unraid, db):
    write(f"{unraid.mnt_root}/disk1/media/a.mkv")
    with open(f"{unraid.emhttp_dir}/var.ini", "w") as fh:
        fh.write('mdState="STOPPED"\n')
    res = Api(daemon).promote({"share": "media", "relpath": "a.mkv"})
    assert not res["ok"] and "not safe" in res["message"]


def _req(url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_http_server(daemon):
    server = start_web(daemon, "127.0.0.1", 0, None)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        status, body = _req(base + "/")
        assert status == 200 and b"Cache Puller" in body
        assert _req(base + "/app.js")[0] == 200
        status, body = _req(base + "/api/overview")
        assert status == 200 and "gates" in json.loads(body)
        # POST without JSON content type is refused (CSRF protection)
        assert _req(base + "/api/run", b"{}", {"Content-Type": "text/plain"})[0] == 415
        # Cross-origin POST is refused
        assert _req(base + "/api/run", b"{}", {"Content-Type": "application/json",
                                               "Origin": "http://evil.example"})[0] == 403
        assert _req(base + "/api/run", b"{}", {"Content-Type": "application/json"})[0] == 200
        assert _req(base + "/nope")[0] == 404
    finally:
        server.shutdown()


def test_http_password(daemon):
    server = start_web(daemon, "127.0.0.1", 0, "s3cret")
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        assert _req(base + "/api/overview")[0] == 401
        import base64
        auth = {"Authorization": "Basic " + base64.b64encode(b"admin:s3cret").decode()}
        assert _req(base + "/api/overview", headers=auth)[0] == 200
        bad = {"Authorization": "Basic " + base64.b64encode(b"admin:nope").decode()}
        assert _req(base + "/api/overview", headers=bad)[0] == 401
    finally:
        server.shutdown()


def test_forget_endpoint(daemon, unraid, db):
    write(f"{unraid.mnt_root}/disk1/media/here.mkv")
    hot(db, "media", "here.mkv", 1)
    hot(db, "media", "gone.mkv", 1)
    api = Api(daemon)
    assert not api.forget({"share": "media", "relpath": "here.mkv"})["ok"]
    assert api.forget({"share": "media", "relpath": "gone.mkv"})["ok"]
    assert [r["relpath"] for r in api.files()["rows"]] == ["here.mkv"]
    assert "cleanup" in api.overview()


@pytest.fixture
def library(daemon, unraid, db):
    """Files in different places with different scores and access times."""
    mnt = unraid.mnt_root
    now = time.time()
    write(f"{mnt}/disk1/media/b-hot.mkv", b"x" * 300)
    write(f"{mnt}/disk2/media/a-cold.mkv", b"x" * 100)
    write(f"{mnt}/cache/media/c-pool.mkv", b"x" * 200)
    write(f"{mnt}/disk1/games/d-game.bin", b"x" * 50)
    db.record_hits({
        ("media", "b-hot.mkv"): [now - 30, now - 20, now - 10],      # score 3, used now
        ("media", "a-cold.mkv"): [now - 10 * 86400],                 # used 10 days ago
        ("media", "c-pool.mkv"): [now - 3600 * 5, now - 3600 * 4],   # used 4 hours ago
        ("games", "d-game.bin"): [now - 60],
        ("media", "e-gone.mkv"): [now - 120],
    })
    return Api(daemon)


def paths(res):
    return [f"{r['share']}/{r['relpath']}" for r in res["rows"]]


def test_sorting(library):
    assert paths(library.files(sort="path"))[0] == "games/d-game.bin"
    assert paths(library.files(sort="path", direction="desc"))[0] == "media/e-gone.mkv"
    assert paths(library.files(sort="hits"))[0] == "media/b-hot.mkv"
    assert paths(library.files(sort="last_access"))[:2] == ["media/b-hot.mkv", "games/d-game.bin"]
    assert paths(library.files(sort="last_access", direction="asc"))[0] == "media/a-cold.mkv"
    res = library.files(sort="size")
    assert res["checked"] and paths(res)[:3] == ["media/b-hot.mkv", "media/c-pool.mkv", "media/a-cold.mkv"]
    with pytest.raises(ValueError):
        library.files(sort="bogus")


def test_filters(library):
    assert paths(library.files(share="games")) == ["games/d-game.bin"]
    assert set(paths(library.files(since=86400))) == {
        "media/b-hot.mkv", "games/d-game.bin", "media/c-pool.mkv", "media/e-gone.mkv"}
    assert paths(library.files(status="pool")) == ["media/c-pool.mkv"]
    assert paths(library.files(status="missing")) == ["media/e-gone.mkv"]
    assert paths(library.files(where="disk2")) == ["media/a-cold.mkv"]
    assert paths(library.files(where="cache")) == ["media/c-pool.mkv"]
    assert set(paths(library.files(where="array"))) == {"media/b-hot.mkv", "media/a-cold.mkv", "games/d-game.bin"}
    # Filters combine.
    assert paths(library.files(where="array", share="media", since=86400)) == ["media/b-hot.mkv"]
    res = library.files(status="cold", sort="path")
    assert res["total"] == len(res["rows"])
    opts = library.files()["options"]
    assert opts["shares"] == ["games", "media"] and opts["pools"] == ["cache"]
    with pytest.raises(ValueError):
        library.files(status="bogus")


def test_cached_checks_are_redone_after_a_move(library, unraid):
    assert paths(library.files(status="pool")) == ["media/c-pool.mkv"]
    res = library.promote({"share": "media", "relpath": "a-cold.mkv"})
    assert res["ok"], res
    assert paths(library.files(status="pool", sort="path")) == ["media/a-cold.mkv", "media/c-pool.mkv"]


def test_http_files_query(daemon, library):
    server = start_web(daemon, "127.0.0.1", 0, None)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        status, body = _req(base + "/api/files?status=pool&sort=path&dir=asc&where=cache&since=86400")
        assert status == 200
        assert [r["relpath"] for r in json.loads(body)["rows"]] == ["c-pool.mkv"]
        assert _req(base + "/api/files?sort=nope")[0] == 400
    finally:
        server.shutdown()


def test_status_filter_asks_to_narrow_huge_lists(library, monkeypatch):
    monkeypatch.setattr(Api, "CHECK_LIMIT", 4)
    res = library.files(status="pool")
    assert res["too_many"] == {"candidates": 5, "limit": 4}
    assert res["rows"] == []
    # Narrowed down by a cheap filter, it works again.
    res = library.files(status="pool", since=6 * 3600)
    assert res["too_many"] is None
    assert paths(res) == ["media/c-pool.mkv"]
    # Plain sorting never needs disk checks, whatever the size.
    assert library.files(sort="hits")["too_many"] is None


def test_overview_reports_moved_and_kept_space(daemon, unraid, db):
    mnt = unraid.mnt_root
    write(f"{mnt}/disk1/media/moved.mkv", b"m" * 1000)
    write(f"{mnt}/cache/media/native.mkv", b"n" * 400)
    hot(db, "media", "moved.mkv")
    hot(db, "media", "native.mkv")
    daemon.run_cycle()
    db.add_promoted(Promoted("media", "unfindable.mkv", "cache", "disk1", 9999, time.time()))
    daemon.service._reconcile_promoted(daemon.service.disks(), time.time())
    o = Api(daemon).overview()
    pool = o["pools"][0]
    assert (pool["promoted_files"], pool["promoted_bytes"]) == (1, 1000)  # the unfindable one isn't counted
    assert (pool["kept_files"], pool["kept_bytes"]) == (1, 400)
    assert o["ledger"]["missing"] == 1


def test_mover_state_in_the_api(daemon, unraid, tmp_path):
    from cachepuller.mover import HostFS, MoverMonitor

    api = Api(daemon)
    assert api.overview()["mover"] == {"enabled": False} == api.mover()
    (tmp_path / "proc").mkdir()
    daemon.mover = MoverMonitor(unraid, daemon.db, proc=str(tmp_path / "proc"), host=HostFS(str(tmp_path / "host")))
    daemon.mover.poll()
    m = api.overview()["mover"]
    assert m["enabled"] and not m["running"] and m["tuning"] == {"installed": None}
    json.dumps(api.mover())
