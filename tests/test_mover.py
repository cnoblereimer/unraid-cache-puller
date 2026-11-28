import json
import os
import time
from datetime import datetime

import pytest

from cachepuller.cron import Schedule, split_line
from cachepuller.mover import HostFS, MoverMonitor, parse_action_list
from conftest import write

GiB = 1024**3
MiB = 1024**2


# -- cron ---------------------------------------------------------------------


@pytest.mark.parametrize("expr, after, expected", [
    ("40 3 * * *", "2026-11-28 02:00", "2026-11-28 03:40"),
    ("40 3 * * *", "2026-11-28 03:40", "2026-11-29 03:40"),
    ("*/15 * * * *", "2026-11-28 10:07", "2026-11-28 10:15"),
    ("0 0 1 * *", "2026-11-28 10:07", "2026-12-01 00:00"),
    ("0 4 * * 0", "2026-11-28 10:07", "2026-11-29 04:00"),      # Saturday -> Sunday
    ("0 4 * * 7", "2026-11-28 10:07", "2026-11-29 04:00"),      # 7 is Sunday too
    ("0 4 * * mon-fri", "2026-11-28 10:07", "2026-11-30 04:00"),
    ("30 1 15 * 1", "2026-11-28 10:07", "2026-11-30 01:30"),    # day of month OR weekday
    ("0 */6 * * *", "2026-11-28 23:30", "2026-11-29 00:00"),
    ("@daily", "2026-11-28 10:07", "2026-11-29 00:00"),
    ("0 0 29 2 *", "2026-11-28 10:07", "2028-02-29 00:00"),
])
def test_cron_next(expr, after, expected):
    fmt = "%Y-%m-%d %H:%M"
    assert Schedule(expr).next(datetime.strptime(after, fmt)) == datetime.strptime(expected, fmt)


def test_cron_lines():
    assert split_line("40 3 * * * /usr/local/sbin/mover start |& logger -t move") == (
        "40 3 * * *", "/usr/local/sbin/mover start |& logger -t move")
    assert split_line("# Generated mover schedule:") is None
    assert split_line("MAILTO=root") is None
    assert split_line("@hourly /bin/true") == ("0 * * * *", "/bin/true")
    with pytest.raises(ValueError):
        Schedule("61 * * * *")


# -- host files -----------------------------------------------------------------


def test_hostfs_follows_links_inside_the_host_root(tmp_path):
    host = tmp_path / "host"
    (host / "run").mkdir(parents=True)
    (host / "var").mkdir()
    (host / "etc").mkdir()
    os.symlink("/run", host / "var" / "run")           # absolute, as on Unraid
    (host / "run" / "mover.pid").write_text("123\n")
    (tmp_path / "run").mkdir()                          # must NOT be used
    fs = HostFS(str(host), {"/mnt": str(tmp_path / "mnt")})
    assert fs.resolve("/var/run/mover.pid") == str(host / "run" / "mover.pid")
    assert fs.read_text("/var/run/mover.pid") == "123\n"
    assert fs.resolve("/mnt/cache/x") == str(tmp_path / "mnt" / "cache" / "x")
    os.symlink("/mnt/cache/logs", host / "logs")        # a link into a mounted folder
    assert fs.resolve("/logs/a.txt") == str(tmp_path / "mnt" / "cache" / "logs" / "a.txt")
    assert fs.usable and not HostFS(str(tmp_path / "nope")).usable


# -- Mover Tuning's plan ----------------------------------------------------------


def action_row(share, action, src, dst, path, size, ftype="f", links=1, inode=1):
    return f"cache|{share}|yes|1700000000|{size}|0|0|0|{links}|{inode}|{action}|{src}|{dst}|{ftype}|{path}\n"


def test_parse_action_list(tmp_path):
    p = tmp_path / "Mover_action_2026-11-28T034000.list"
    p.write_text(
        action_row("games", "move from secondary", "/mnt/disk1", "/mnt/cache", "games/big.iso", 500)
        + action_row("media", "move from primary", "/mnt/cache", "/mnt/user0", "media/a.mkv", 100)
        + action_row("media", "keep on primary", "/mnt/cache", "none", "media/hot.mkv", 999)
        + action_row("media", "move from primary", "/mnt/cache", "/mnt/user0", "media/odd|name.mkv", 50)
        + action_row("media", "move from primary", "/mnt/cache", "/mnt/user0", "media/empty", 0, ftype="d")
        + action_row("media", "move from primary", "/mnt/cache", "/mnt/user0", "media/l1", 30, links=2, inode=7)
        + action_row("media", "move from primary", "/mnt/cache", "/mnt/user0", "media/l2", 30, links=2, inode=7)
    )
    plan = parse_action_list(str(p))
    assert plan.total_bytes == 680 and plan.total_files == 5
    flows = {(f.share, f.src, f.dst): f for f in plan.flows}
    media = flows[("media", "cache", "user0")]
    assert (media.files, media.folders, media.bytes) == (4, 1, 180)
    assert flows[("games", "disk1", "cache")].bytes == 500
    # Pool -> array rows are handled first, whatever their place in the file.
    assert plan.index["/mnt/cache/media/a.mkv"] == 0
    assert plan.index["/mnt/cache/media/odd|name.mkv"] == 1
    assert plan.index["/mnt/disk1/games/big.iso"] == 4
    assert plan.advance("/mnt/disk1/games/big.iso") and plan.done_bytes == 180
    assert media.done_files == 4 and media.done_bytes == 180
    assert not plan.advance("/mnt/cache/media/hot.mkv")


def test_parse_action_list_rejects_other_files(tmp_path):
    p = tmp_path / "x.list"
    p.write_text("just|some|text\n" * 60)
    assert parse_action_list(str(p)) is None


# -- the monitor --------------------------------------------------------------------


class Fake:
    """A fake Unraid host: /proc, the host's root and the mounted folders."""

    def __init__(self, tmp_path, cfg):
        self.cfg = cfg
        self.proc = tmp_path / "proc"
        self.host = tmp_path / "host"
        for d in ("etc/cron.d", "run", "var", "tmp/ca.mover.tuning",
                  "usr/local/emhttp/plugins/ca.mover.tuning", "boot/config/plugins/ca.mover.tuning"):
            (self.host / d).mkdir(parents=True)
        os.symlink("/run", self.host / "var" / "run")
        self.proc.mkdir()
        (self.proc / "stat").write_text("cpu 0 0\nbtime 1000\n")
        cfg.host_root = str(self.host)
        cfg.mover_process_names = ["mover", "age_mover"]
        self.mnt = cfg.mnt_root

    def monitor(self, db=None):
        return MoverMonitor(self.cfg, db, proc=str(self.proc))

    def process(self, pid, comm, ppid=1, cmdline="", fds=()):
        d = self.proc / str(pid)
        (d / "fd").mkdir(parents=True, exist_ok=True)
        (d / "fdinfo").mkdir(exist_ok=True)
        (d / "stat").write_text(f"{pid} ({comm}) S {ppid} " + " ".join(["0"] * 17) + " 0 0\n")
        (d / "cmdline").write_bytes(cmdline.replace(" ", "\0").encode())
        for n in os.listdir(d / "fd"):
            os.unlink(d / "fd" / n)
        for n, (path, pos, flags) in enumerate(fds, start=3):
            os.symlink(path, d / "fd" / str(n))
            (d / "fdinfo" / str(n)).write_text(f"pos:\t{pos}\nflags:\t{flags}\nmnt_id:\t1\n")

    def kill(self, pid):
        import shutil
        shutil.rmtree(self.proc / str(pid))

    def pidfile(self, pid):
        (self.host / "run" / "mover.pid").write_text(f"{pid}\n")

    def status(self, **kv):
        lines = [f'{k}="{v}"' if k in ("File", "Action") else f"{k}={v}" for k, v in kv.items()]
        with open(os.path.join(self.cfg.emhttp_dir, "mover.ini"), "w") as fh:
            fh.write("\n".join(lines) + "\n")

    def tuning(self, **kv):
        (self.host / "usr/local/emhttp/plugins/ca.mover.tuning/default.cfg").write_text(
            'moverDisabled="no"\nmovingThreshold="85"\nfreeingThreshold="25"\nage="no"\n'
            'filelistf="no"\nfilelistv=""\nloggingFolder="/tmp"\nversion="2026.11.27"\nmovefilesTool="rsync"\n')
        (self.host / "boot/config/plugins/ca.mover.tuning/ca.mover.tuning.cfg").write_text(
            "".join(f'{k}="{v}"\n' for k, v in kv.items()))

    def plan(self, text, mtime):
        p = self.host / "tmp/ca.mover.tuning/Mover_action_2026-11-28T034000.list"
        p.write_text(text)
        os.utime(p, (mtime, mtime))


@pytest.fixture
def fake(tmp_path, unraid):
    return Fake(tmp_path, unraid)


RD, WR = "0100000", "0100001"


def test_idle(fake):
    m = fake.monitor()
    m.poll(5000)
    s = m.state(5000)
    assert s["enabled"] and not s["running"] and s["run"] is None
    assert s["tuning"] == {"installed": False}


def test_mover_tuning_run_with_status_file(fake, db):
    mnt = fake.mnt
    src = write(f"{mnt}/cache/media/Movies/film.mkv", b"x" * 4000)
    fake.tuning()
    fake.process(500, "age_mover", cmdline="/bin/bash /usr/local/emhttp/plugins/ca.mover.tuning/age_mover start")
    fake.pidfile(500)
    t0 = 5000.0
    fake.plan(
        action_row("media", "move from primary", "/mnt/cache".replace("/mnt", mnt), f"{mnt}/user0", "media/done.mkv", 60 * GiB)
        + action_row("media", "move from primary", f"{mnt}/cache", f"{mnt}/user0", "media/Movies/film.mkv", 40 * GiB)
        + action_row("games", "move from secondary", f"{mnt}/disk1", f"{mnt}/cache", "games/big.iso", 20 * GiB),
        mtime=t0 - 30)
    fake.status(TotalSize=120 * GiB, RemainSize=60 * GiB, Throughput=100 * MiB, ETA=614, MoverPid=500,
                File=src, Action=f"Moving to {mnt}/user0/ ")
    m = fake.monitor(db)
    m.poll(t0)
    fake.status(TotalSize=120 * GiB, RemainSize=59 * GiB, Throughput=100 * MiB, ETA=604, MoverPid=500,
                File=src, Action=f"Moving to {mnt}/user0/ ")
    m.poll(t0 + 10)
    s = m.state(t0 + 10)
    run = s["run"]
    assert s["running"] and run["kind"] == "tuning" and run["phase"] == "moving" and run["source"] == "status"
    assert run["total"] == 120 * GiB and run["remaining"] == 59 * GiB and run["percent"] == 50.8
    assert run["rate"] == pytest.approx(GiB / 10)             # measured over the last 10 s
    assert run["eta"] == pytest.approx(590, abs=1)
    assert run["finish_at"] == pytest.approx(t0 + 10 + 590, abs=1)
    cur = run["current"]
    assert (cur["share"], cur["relpath"]) == ("media", "Movies/film.mkv")
    assert cur["from"] == {"name": "cache", "kind": "pool"} and cur["to"] == {"name": "array", "kind": "array"}
    flows = {(f["share"], f["from"]["name"], f["to"]["name"]): f for f in run["plan"]["flows"]}
    assert flows[("media", "cache", "array")]["done_bytes"] == 60 * GiB
    assert flows[("media", "cache", "array")]["active"] and not flows[("games", "disk1", "cache")]["active"]
    assert flows[("games", "disk1", "cache")]["done_files"] == 0

    # The run ends: status file and process go away.
    os.unlink(os.path.join(fake.cfg.emhttp_dir, "mover.ini"))
    os.unlink(fake.host / "run" / "mover.pid")
    fake.kill(500)
    m.poll(t0 + 20)
    s = m.state(t0 + 20)
    assert not s["running"]
    assert s["last_run"]["bytes"] == 61 * GiB and s["last_run"]["kind"] == "tuning"
    assert json.loads(db.get_meta("mover_last_run"))["ended"] == t0 + 20
    assert db.history(1)[0][1] == "mover_run"
    # A new monitor (container restart) still knows the last run.
    assert fake.monitor(db).state()["last_run"]["bytes"] == 61 * GiB


def test_rsync_copy_shows_position_and_real_disk(fake):
    mnt = fake.mnt
    src = write(f"{mnt}/cache/media/Movies/film.mkv", b"x" * 4000)
    fake.tuning()
    fake.process(500, "age_mover", cmdline="/bin/bash /usr/local/emhttp/plugins/ca.mover.tuning/age_mover start",
                 fds=[(f"{mnt}/user/appdata/logs/Mover_action.list", 10, RD)])  # its own files don't count
    fake.pidfile(500)
    fake.process(510, "rsync", ppid=500, fds=[(src, 1000, RD)])
    fake.process(511, "rsync", ppid=510, fds=[(f"{mnt}/user0/media/Movies/.film.mkv.Ab12Cd", 900, WR)])
    fake.process(40, "shfs", fds=[(f"{mnt}/disk2/media/Movies/.film.mkv.Ab12Cd", 900, WR),
                                  (f"{mnt}/disk1/media/other.mkv", 5, RD)])
    m = fake.monitor()
    m.poll(5000)
    cur = m.state(5000)["run"]["current"]
    assert cur["path"] == src and cur["size"] == 4000 and cur["pos"] == 1000 and cur["percent"] == 25.0
    assert cur["to"] == {"name": "disk2", "kind": "disk"}


def test_plan_gives_totals_without_a_status_file(fake):
    mnt = fake.mnt
    a = write(f"{mnt}/cache/media/a.mkv", b"x" * 1000)
    b = write(f"{mnt}/cache/media/b.mkv", b"x" * 3000)
    fake.tuning()
    fake.process(500, "age_mover", cmdline="/bin/bash /usr/local/emhttp/plugins/ca.mover.tuning/age_mover start")
    fake.pidfile(500)
    m = fake.monitor()
    m.poll(5000)
    assert m.state(5000)["run"]["phase"] == "calculating"
    fake.plan(action_row("media", "move from primary", f"{mnt}/cache", f"{mnt}/user0", "media/a.mkv", 1000)
              + action_row("media", "move from primary", f"{mnt}/cache", f"{mnt}/user0", "media/b.mkv", 3000),
              mtime=5004)
    fake.process(510, "rsync", ppid=500, fds=[(b, 1500, RD)])
    m.poll(5010)
    run = m.state(5010)["run"]
    assert run["source"] == "plan" and run["total"] == 4000 and run["done"] == 2500 and run["remaining"] == 1500
    assert run["phase"] == "moving" and run["plan"]["flows"][0]["done_files"] == 1
    assert run["plan"]["flows"][0]["done_bytes"] == 2500 and run["plan"]["flows"][0]["active"]


def test_unraid_mover_copying_inside_shfs(fake, db):
    mnt = fake.mnt
    src = write(f"{mnt}/cache/media/show.mkv", b"x" * 8000)
    fake.process(600, "mover", cmdline="/bin/bash /usr/local/sbin/mover start")
    fake.process(601, "find", ppid=600)
    fake.process(602, "move", ppid=600)
    fake.process(40, "shfs", fds=[(src, 2000, RD), (f"{mnt}/disk1/media/show.mkv", 2000, WR),
                                  (f"{mnt}/disk2/media/someone-watching.mkv", 77, RD)])
    m = fake.monitor(db)
    m.poll(5000)                      # no pid file: found by name
    run = m.state(5000)["run"]
    assert run["kind"] == "unraid" and run["source"] == "processes" and run["total"] is None
    cur = run["current"]
    assert cur["relpath"] == "show.mkv" and cur["pos"] == 2000 and cur["percent"] == 25.0
    assert cur["from"]["name"] == "cache" and cur["to"] == {"name": "disk1", "kind": "disk"}
    fake.process(40, "shfs", fds=[(src, 6000, RD), (f"{mnt}/disk1/media/show.mkv", 6000, WR)])
    m.poll(5010)
    run = m.state(5010)["run"]
    assert run["done"] == 6000 and run["rate"] == pytest.approx(400) and run["eta"] is None
    os.unlink(src)                    # moved
    fake.process(40, "shfs")
    for pid in (600, 601, 602):
        fake.kill(pid)
    m.poll(5020)
    last = m.state(5020)["last_run"]
    assert last["bytes"] == 8000 and last["files"] == 1 and not last["exact"]


def test_stale_status_file_is_ignored(fake):
    fake.status(TotalSize=100, RemainSize=50, MoverPid=999, File="", Action="Moving")
    m = fake.monitor()
    m.poll(5000)
    assert not m.state(5000)["running"]


def test_schedule_and_settings(fake):
    cfg = fake.cfg
    with open(os.path.join(cfg.emhttp_dir, "var.ini"), "a") as fh:
        fh.write('version="7.2.3"\ntimeZone="America/New_York"\nshareMoverSchedule="40 3 * * *"\n')
    (fake.host / "etc/cron.d/root").write_text(
        "# Generated schedule for Mover Tuning move:\n"
        "0 */6 * * * /usr/local/emhttp/plugins/ca.mover.tuning/mover start |& logger -t move\n\n"
        "30 4 * * 0 /usr/local/emhttp/plugins/ca.mover.tuning/mover.php force start |& logger -t move\n"
        "*/5 * * * * /usr/local/emhttp/plugins/ca.mover.tuning/age_mover watchdog >/dev/null 2>&1\n"
        "0 1 * * * /usr/local/sbin/something-else\n")
    ignore = write(cfg.mover_ignore_file, b"/mnt/cache/media/hot.mkv\n")
    fake.tuning(age="yes", daysold="7", filelistf="yes", filelistv="/mnt/user/appdata/cp/mover-ignore.txt",
                movingThreshold="70")
    theirs = f"{cfg.mnt_root}/user/appdata/cp/mover-ignore.txt"
    os.makedirs(os.path.dirname(theirs))
    os.link(ignore, theirs)
    m = fake.monitor()
    now = datetime(2026, 11, 28, 22, 0).timestamp()
    m.poll(now)
    s = m.state(now)
    t = s["tuning"]
    assert t["installed"] and t["version"] == "2026.11.27" and t["moving_threshold"] == 70
    assert t["freeing_threshold"] == 25 and t["age_days"] == 7 and t["ignore_list_is_ours"] is True
    assert [(e["kind"], e["cron"]) for e in s["schedule"]] == [("tuning", "0 */6 * * *"), ("forced", "30 4 * * 0")]
    assert s["next_at"] == s["schedule"][0]["next_at"] and now < s["next_at"] <= now + 6 * 3600

    # Mover Tuning pointed at some other list: say so.
    fake.tuning(filelistf="yes", filelistv="/mnt/user/appdata/other.txt")
    m.poll(now + 100)
    assert m.state(now + 100)["tuning"]["ignore_list_is_ours"] is None
    fake.tuning()
    m.poll(now + 200)
    assert m.state(now + 200)["tuning"]["ignore_list_is_ours"] is False


def test_schedule_falls_back_to_unraid_settings(fake):
    with open(os.path.join(fake.cfg.emhttp_dir, "var.ini"), "a") as fh:
        fh.write('shareMoverSchedule="40 3 * * *"\n')
    m = fake.monitor()
    m.poll(5000)
    assert [(e["kind"], e["cron"]) for e in m.state(5000)["schedule"]] == [("unraid", "40 3 * * *")]
