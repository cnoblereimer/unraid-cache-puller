"""Watches Unraid's mover: what it is moving, where to, and when it will finish.

Three sources are combined, best first, so this works with Unraid's own mover
and with the Mover Tuning plugin (which replaces or wraps it):

1. **The mover's status file** (``/usr/local/emhttp/state/mover.ini``), written
   by Unraid 7.4+ ("Mover Progress") and by Mover Tuning: total and remaining
   bytes, the file being moved and the step the run is on.
2. **Mover Tuning's action list** (``Mover_action_<time>.list`` in its log
   folder): the whole plan, i.e. every file with its size, source and
   destination. It gives the per-share breakdown, and the totals when there is
   no status file.
3. **The processes themselves** (needs ``--pid=host``): which file the mover's
   rsync, or shfs on behalf of Unraid's ``move``, has open and how far into it
   they are. This gives the live position in the current file, the real
   destination disk and a measured speed for any mover.

Host files that aren't mounted into the container are read through
``HOST_ROOT`` (``/proc/1/root`` by default, which ``--pid=host`` plus
``SYS_PTRACE`` make readable). Nothing here ever writes to the host.
"""

from __future__ import annotations

import collections
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime

from .config import Config
from .cron import CronError, Schedule, split_line
from .unraid import parse_ini

log = logging.getLogger(__name__)

TUNING_DIR = "/usr/local/emhttp/plugins/ca.mover.tuning"
TUNING_CFG = "/boot/config/plugins/ca.mover.tuning/ca.mover.tuning.cfg"
STATUS_FILE = "/usr/local/emhttp/state/mover.ini"
PID_FILE = "/var/run/mover.pid"
CRON_FILE = "/etc/cron.d/root"

# The order Mover Tuning works through its action list (age_mover, processTheMoves).
ACTION_ORDER = (
    "move from primary",
    "move unattended to secondary",
    "sync from primary",
    "move from secondary",
    "sync from secondary",
    "move unattended to primary",
    "sync unattended to secondary",
)
COPY_TOOLS = ("rsync", "move", "mv", "cp")
MAX_PLAN_ROWS = 250_000  # rows indexed for progress; beyond this only totals are kept
RATE_WINDOW = 120.0  # seconds of history behind "speed now"
_DISK_RE = re.compile(r"^disk\d+$")
_DEST_RE = re.compile(r"\bto\s+(/\S+)")
_O_DIRECTORY = 0o200000


# ---------------------------------------------------------------------------
# host files


class HostFS:
    """Maps a path on the Unraid host to one this container can open."""

    def __init__(self, root: str, direct: dict[str, str] | None = None):
        self.root = root.rstrip("/")
        # Host folders that are mounted into the container, longest first.
        self.direct = sorted(((k.rstrip("/"), v.rstrip("/")) for k, v in (direct or {}).items()),
                             key=lambda kv: -len(kv[0]))

    @property
    def usable(self) -> bool:
        return not self.root or os.path.isdir(os.path.join(self.root, "etc"))

    def resolve(self, path: str, _hops: int = 0) -> str:
        path = os.path.normpath(path)
        for prefix, target in self.direct:
            if path == prefix or path.startswith(prefix + "/"):
                return target + path[len(prefix):]
        if not self.root:
            return path
        # Follow symlinks by hand: an absolute link inside the host's root
        # would otherwise be resolved against the container's own root.
        done: list[str] = []
        parts = [p for p in path.split("/") if p]
        for i, part in enumerate(parts):
            here = os.path.join(self.root, *done, part)
            try:
                target = os.readlink(here)
            except OSError:
                done.append(part)
                continue
            if _hops >= 40:
                break
            base = "/" if target.startswith("/") else "/" + "/".join(done)
            rest = "/".join(parts[i + 1:])
            return self.resolve(os.path.join(base, target, rest), _hops + 1)
        return os.path.join(self.root, *done)

    def read_text(self, path: str, limit: int = 1 << 20) -> str | None:
        try:
            with open(self.resolve(path), encoding="utf-8", errors="replace") as fh:
                return fh.read(limit)
        except OSError:
            return None

    def read_ini(self, path: str) -> dict[str, str] | None:
        try:
            return parse_ini(self.resolve(path))
        except OSError:
            return None

    def exists(self, path: str) -> bool:
        return os.path.exists(self.resolve(path))


# ---------------------------------------------------------------------------
# Mover Tuning's plan


@dataclass
class _Flow:
    share: str
    src: str
    dst: str
    verb: str  # "move" or "sync"
    files: int = 0
    folders: int = 0
    bytes: int = 0
    done_files: int = 0
    done_bytes: int = 0


@dataclass
class Plan:
    """Mover Tuning's action list, reduced to what progress needs."""

    path: str
    stamp: tuple[float, int]
    flows: list[_Flow] = field(default_factory=list)
    total_bytes: int = 0
    total_files: int = 0
    indexed: bool = True
    # Files in the order they will be handled: (flow index, bytes).
    order: list[tuple[int, int]] = field(default_factory=list)
    index: dict[str, int] = field(default_factory=dict)
    cum: list[int] = field(default_factory=lambda: [0])
    cursor: int = 0

    def advance(self, src_path: str) -> bool:
        """Mark everything before ``src_path`` as done. False if it isn't in the plan."""
        pos = self.index.get(src_path)
        if pos is None:
            return False
        while self.cursor < pos:
            flow, size = self.order[self.cursor]
            self.flows[flow].done_files += 1
            self.flows[flow].done_bytes += size
            self.cursor += 1
        return True

    def finish(self) -> None:
        while self.cursor < len(self.order):
            flow, size = self.order[self.cursor]
            self.flows[flow].done_files += 1
            self.flows[flow].done_bytes += size
            self.cursor += 1

    @property
    def done_bytes(self) -> int:
        return self.cum[self.cursor]

    def flow_of(self, src_path: str) -> _Flow | None:
        pos = self.index.get(src_path)
        return self.flows[self.order[pos][0]] if pos is not None else None


def parse_action_list(path: str, stamp: tuple[float, int] = (0.0, 0)) -> Plan | None:
    """Read a ``Mover_action_*.list``. None if it doesn't look like one.

    Rows are ``PRIMARYSTORAGENAME|SHARENAME|SHAREUSECACHE|MODIFYTIME|FILESIZE|
    POOLSUM|THRESHOLD|PROJECTED|NBLINKS|INODE|ACTION|FROM|TO|FILETYPE|FILEPATH``;
    the path comes last because it may contain the separator.
    """
    buckets: dict[str, list[tuple[int, int, str]]] = {a: [] for a in ACTION_ORDER}
    flows: dict[tuple[str, str, str, str], int] = {}
    plan = Plan(path=path, stamp=stamp)
    seen_links: set[tuple] = set()
    rows = valid = 0
    try:
        with open(path, encoding="utf-8", errors="surrogateescape") as fh:
            for line in fh:
                rows += 1
                f = line.rstrip("\n").split("|", 14)
                if len(f) != 15 or not f[11].startswith("/"):
                    if rows >= 50 and not valid:
                        return None
                    continue
                valid += 1
                action = f[10]
                if action not in buckets:
                    continue  # "keep ..." rows stay where they are
                try:
                    size, links = int(f[4]), int(f[8] or 0)
                except ValueError:
                    continue
                is_dir = f[13] == "d"
                key = (f[1], os.path.basename(f[11]), os.path.basename(f[12].rstrip("/")),
                       "sync" if action.startswith("sync") else "move")
                idx = flows.get(key)
                if idx is None:
                    idx = flows[key] = len(plan.flows)
                    plan.flows.append(_Flow(*key))
                flow = plan.flows[idx]
                if is_dir:
                    flow.folders += 1
                    continue
                if links > 1:  # every name of a hard-linked file is listed; it moves once
                    link = (action, f[11], f[12], f[9], f[3])
                    if link in seen_links:
                        size = 0
                    seen_links.add(link)
                flow.files += 1
                flow.bytes += size
                plan.total_files += 1
                plan.total_bytes += size
                if plan.indexed:
                    buckets[action].append((idx, size, f"{f[11].rstrip('/')}/{f[14]}"))
                    if plan.total_files > MAX_PLAN_ROWS:
                        plan.indexed = False
    except OSError:
        return None
    if rows and not valid:
        return None
    if plan.indexed:
        for action in ACTION_ORDER:
            for idx, size, src in buckets[action]:
                plan.index.setdefault(src, len(plan.order))
                plan.order.append((idx, size))
                plan.cum.append(plan.cum[-1] + size)
    return plan


# ---------------------------------------------------------------------------
# the monitor


@dataclass
class _Fd:
    pid: int
    path: str
    root: str
    share: str
    rel: str
    pos: int
    write: bool


@dataclass
class _Copy:
    """A file being copied right now, as seen in the process table."""

    src: _Fd
    dst_root: str = ""
    pos: int = 0


@dataclass
class _Run:
    pid: int
    started: float
    kind: str = "unraid"  # or "tuning"
    status_seen: bool = False
    action: str = ""
    total: int | None = None
    remain: int | None = None
    done: int = 0
    reported_rate: int = 0
    reported_eta: int = 0
    plan: Plan | None = None
    plan_checked: float = 0.0
    current: dict | None = None
    cur_path: str = ""
    cur_pos: int = 0
    cur_size: int = 0
    cur_since: float = 0.0
    observed: int = 0  # bytes of files seen finishing, when nothing else counts
    files_seen: int = 0
    moving_since: float | None = None
    samples: collections.deque = field(default_factory=collections.deque)
    recent: collections.deque = field(default_factory=lambda: collections.deque(maxlen=6))


class MoverMonitor:
    IDLE_INTERVAL = 5.0
    BUSY_INTERVAL = 2.0
    PROCESS_SCAN_INTERVAL = 10.0
    STATIC_INTERVAL = 60.0

    def __init__(self, cfg: Config, db=None, proc: str = "/proc", host: HostFS | None = None):
        self.cfg = cfg
        self.db = db
        self.proc = proc
        self.host = host or HostFS(cfg.host_root, {
            "/mnt": cfg.mnt_root,
            "/boot/config/shares": cfg.shares_cfg_dir,
            "/var/local/emhttp": cfg.emhttp_dir,
            "/usr/local/emhttp/state": cfg.emhttp_dir,
        })
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._run: _Run | None = None
        self._name_scan_at = 0.0
        self._name_pid: int | None = None
        self._static_at = 0.0
        self._static: dict = {"tuning": {"installed": None}, "schedule": [], "sources": {}}
        self._tz = None
        self._checked_at: float | None = None
        self.last_run: dict | None = None
        if db is not None:
            try:
                self.last_run = json.loads(db.get_meta("mover_last_run") or "null")
            except ValueError:
                self.last_run = None

    # -- thread ------------------------------------------------------------

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="mover-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll()
            except Exception:
                log.exception("mover monitor failed")
            self._stop.wait(self.BUSY_INTERVAL if self._run else self.IDLE_INTERVAL)

    # -- processes -----------------------------------------------------------

    def _alive(self, pid: int) -> bool:
        return os.path.exists(os.path.join(self.proc, str(pid)))

    def _table(self) -> dict[int, tuple[str, int]]:
        """pid -> (command name, parent pid) for every process on the host."""
        out: dict[int, tuple[str, int]] = {}
        try:
            names = os.listdir(self.proc)
        except OSError:
            return out
        for name in names:
            if not name.isdigit():
                continue
            try:
                with open(os.path.join(self.proc, name, "stat"), encoding="utf-8", errors="replace") as fh:
                    stat = fh.read()
            except OSError:
                continue
            a, b = stat.find("("), stat.rfind(")")
            rest = stat[b + 2:].split()
            if a < 0 or b < 0 or len(rest) < 2 or not rest[1].lstrip("-").isdigit():
                continue
            out[int(name)] = (stat[a + 1:b], int(rest[1]))
        return out

    def _cmdline(self, pid: int) -> str:
        try:
            with open(os.path.join(self.proc, str(pid), "cmdline"), "rb") as fh:
                return fh.read().replace(b"\0", b" ").decode(errors="replace").strip()
        except OSError:
            return ""

    def _started(self, pid: int, now: float) -> float:
        """When a process started, from its start tick and the boot time."""
        try:
            with open(os.path.join(self.proc, str(pid), "stat"), encoding="utf-8", errors="replace") as fh:
                stat = fh.read()
            ticks = int(stat[stat.rfind(")") + 2:].split()[19])
            with open(os.path.join(self.proc, "stat"), encoding="utf-8") as fh:
                btime = next(int(line.split()[1]) for line in fh if line.startswith("btime "))
            started = btime + ticks / os.sysconf("SC_CLK_TCK")
            if 0 < started <= now + 5:
                return min(started, now)
        except (OSError, ValueError, IndexError, StopIteration):
            pass
        return now

    def _find_mover(self, now: float, status: dict | None) -> int | None:
        files = [self.host.resolve(PID_FILE), *self.cfg.mover_pid_files]
        for pf in dict.fromkeys(files):
            try:
                with open(pf) as fh:
                    text = fh.read().strip()
            except OSError:
                continue
            if text.isdigit() and self._alive(int(text)):
                return int(text)
        if status:
            pid = status.get("MoverPid", "")
            if pid.isdigit() and self._alive(int(pid)):
                return int(pid)
        # No pid file: look for the mover by name, now and then (it reads every process).
        names = set(self.cfg.mover_process_names)
        if not names:
            return None
        if self._name_pid is not None and self._alive(self._name_pid):
            return self._name_pid
        self._name_pid = None
        if now - self._name_scan_at >= self.PROCESS_SCAN_INTERVAL:
            self._name_scan_at = now
            table = self._table()
            found = [pid for pid, (comm, _pp) in table.items() if comm in names]
            # Take the outermost one: Mover Tuning's "mover" starts "age_mover".
            tops = [p for p in found if table[p][1] not in found]
            if tops:
                self._name_pid = min(tops)
        return self._name_pid

    def _split(self, path: str) -> tuple[str, str, str] | None:
        """/mnt/<root>/<share>/<rel> -> (root, share, rel)."""
        prefix = self.cfg.mnt_root.rstrip("/") + "/"
        if not path.startswith(prefix):
            return None
        parts = path[len(prefix):].split("/", 2)
        if len(parts) < 3 or not all(parts):
            return None
        return parts[0], parts[1], parts[2]

    def _fds(self, pid: int) -> list[_Fd]:
        out: list[_Fd] = []
        base = os.path.join(self.proc, str(pid))
        try:
            fds = os.listdir(os.path.join(base, "fd"))
        except OSError:
            return out
        for fd in fds:
            try:
                link = os.readlink(os.path.join(base, "fd", fd))
            except OSError:
                continue
            if link.endswith(" (deleted)"):
                link = link[:-10]
            where = self._split(link)
            if where is None:
                continue
            pos = flags = 0
            try:
                with open(os.path.join(base, "fdinfo", fd)) as fh:
                    for line in fh:
                        if line.startswith("pos:"):
                            pos = int(line.split()[1])
                        elif line.startswith("flags:"):
                            flags = int(line.split()[1], 8)
            except (OSError, ValueError, IndexError):
                continue
            if flags & _O_DIRECTORY:
                continue
            out.append(_Fd(pid, link, *where, pos=pos, write=bool(flags & 3)))
        return out

    @staticmethod
    def _same_file(read: _Fd, write: _Fd) -> bool:
        """Is ``write`` the copy of ``read`` on another disk (possibly under a temp name)?"""
        if read.share != write.share or read.root == write.root:
            return False
        if read.rel == write.rel:
            return True
        name = os.path.basename(read.rel)
        return os.path.dirname(read.rel) == os.path.dirname(write.rel) and name in os.path.basename(write.rel)

    def _sample(self, run: _Run, hint: str) -> _Copy | None:
        """Find the file being copied: by the mover's own processes, or inside shfs."""
        table = self._table()
        family = {run.pid}
        grew = True
        while grew:
            grew = False
            for pid, (_comm, ppid) in table.items():
                if ppid in family and pid not in family:
                    family.add(pid)
                    grew = True
        # Only the copy tools: the mover's own shell has its lists and logs open.
        own: list[_Fd] = []
        for pid in family:
            if table.get(pid, ("", 0))[0] in COPY_TOOLS:
                own.extend(self._fds(pid))
        shfs: list[_Fd] = []
        for pid, (comm, _pp) in table.items():
            if comm == "shfs":
                shfs.extend(self._fds(pid))

        copy: _Copy | None = None
        reads = [f for f in own if not f.write]
        if reads:  # rsync: the sender reads the source, the receiver writes the copy
            src = next((f for f in reads if f.path == hint), None) or max(reads, key=lambda f: f.pos)
            copy = _Copy(src, pos=src.pos)
            for w in own:
                if w.write and self._same_file(src, w):
                    copy.dst_root = w.root
                    copy.pos = max(copy.pos, w.pos)
                    break
        else:  # Unraid's move copies inside shfs: one file open on two disks at once
            raw = [f for f in shfs if f.root not in ("user", "user0")]
            pairs = [(r, w) for w in raw if w.write for r in raw if not r.write and self._same_file(r, w)]
            if hint:
                pairs = [p for p in pairs if p[0].path == hint] or pairs
            if pairs:
                src, w = max(pairs, key=lambda p: p[1].pos)
                copy = _Copy(src, dst_root=w.root, pos=max(src.pos, w.pos))
            elif hint:
                src = next((f for f in raw if f.path == hint and not f.write), None)
                if src is not None:
                    copy = _Copy(src, pos=src.pos)
        if copy is None:
            return None
        # A copy through /mnt/user0 lands on a real disk: shfs has it open there.
        if copy.dst_root in ("", "user", "user0"):
            for w in shfs:
                if w.write and w.root not in ("user", "user0") and self._same_file(copy.src, w):
                    copy.dst_root = w.root
                    copy.pos = max(copy.pos, w.pos)
                    break
        return copy

    # -- status file and plan --------------------------------------------------

    def _read_status(self) -> dict | None:
        kv = self.host.read_ini(STATUS_FILE)
        if not kv or not ({"TotalSize", "RemainSize", "File", "Action"} & set(kv)):
            return None
        for key in ("File", "Action"):
            if key in kv:
                kv[key] = re.sub(r"\\(.)", r"\1", kv[key])
        return kv

    def _log_dir(self) -> str:
        folder = (self._static.get("tuning") or {}).get("log_folder") or "/tmp"
        if not folder.startswith("/"):
            folder = "/tmp"
        return self.host.resolve(os.path.join(folder, "ca.mover.tuning"))

    def _load_plan(self, run: _Run, now: float) -> None:
        if now - run.plan_checked < 5:
            return
        run.plan_checked = now
        folder = self._log_dir()
        try:
            names = [n for n in os.listdir(folder) if n.startswith("Mover_action_") and n.endswith(".list")]
        except OSError:
            return
        best: tuple[float, int, str] | None = None
        for name in names:
            path = os.path.join(folder, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            # This run's list: written after the run started.
            if st.st_mtime >= run.started - 5 and (best is None or st.st_mtime > best[0]):
                best = (st.st_mtime, st.st_size, path)
        if best is None or now - best[0] < 2:  # none yet, or still being written
            return
        stamp = (best[0], best[1])
        if run.plan is not None and run.plan.stamp == stamp:
            return
        plan = parse_action_list(best[2], stamp)
        if plan is None:
            log.debug("could not read the mover plan in %s", best[2])
        run.plan = plan

    # -- one look ---------------------------------------------------------------

    def poll(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        status = self._read_status()
        pid = self._find_mover(now, status)
        with self._lock:
            self._checked_at = now
            if pid is None:
                if self._run is not None:
                    self._finish(self._run, now)
                    self._run = None
            else:
                if self._run is not None and self._run.pid != pid:
                    self._finish(self._run, now)
                    self._run = None
                if self._run is None:
                    self._run = self._begin(pid, now)
                self._update(self._run, status, now)
            if now - self._static_at >= self.STATIC_INTERVAL or self._static_at > now:
                self._static_at = now
                self._refresh_static(now)

    def _begin(self, pid: int, now: float) -> _Run:
        cmd = self._cmdline(pid)
        kind = "tuning" if ("ca.mover.tuning" in cmd or "age_mover" in cmd) else "unraid"
        run = _Run(pid=pid, started=self._started(pid, now), kind=kind)
        log.info("mover started (%s, pid %d)", "Mover Tuning" if kind == "tuning" else "Unraid mover", pid)
        return run

    def _place(self, root: str) -> dict:
        if _DISK_RE.match(root):
            return {"name": root, "kind": "disk"}
        if root in ("user0", "user", ""):
            return {"name": "array", "kind": "array"}
        return {"name": root, "kind": "pool"}

    def _note_file(self, run: _Run, path: str, pos: int, size: int, now: float) -> None:
        """Keep count of files as the mover goes from one to the next."""
        if path != run.cur_path:
            if run.cur_path:
                gone = not os.path.exists(run.cur_path)
                whole = gone or run.cur_pos >= run.cur_size * 0.9
                run.observed += run.cur_size if whole else run.cur_pos
                run.files_seen += 1
                if run.current:
                    run.recent.appendleft({**run.current, "pos": None, "percent": None, "finished_at": now})
            run.cur_path, run.cur_pos, run.cur_size, run.cur_since = path, 0, size, now
        run.cur_pos = max(run.cur_pos, min(pos, size) if size else pos)

    def _update(self, run: _Run, status: dict | None, now: float) -> None:
        def number(key: str) -> int:
            try:
                return max(0, int(float(status.get(key, 0) or 0)))
            except ValueError:
                return 0

        hint = ""
        if status:
            run.status_seen = True
            run.action = status.get("Action", "")
            hint = status.get("File", "")
            run.reported_rate, run.reported_eta = number("Throughput"), number("ETA")
            total = number("TotalSize")
            if total:
                run.total, run.remain = total, min(total, number("RemainSize"))
                run.done = run.total - run.remain
        elif run.status_seen:
            run.action = "Finishing"  # the status file goes just before the run ends
        if run.kind == "tuning" or run.plan is not None:
            self._load_plan(run, now)

        copy = None
        try:
            copy = self._sample(run, hint)
        except Exception:  # never let a surprise in /proc stop the monitor
            log.debug("could not sample the mover's processes", exc_info=True)
        path = copy.src.path if copy else hint
        where = self._split(path) if path else None
        if where is None:
            if run.cur_path:
                self._note_file(run, "", 0, 0, now)
            run.current = None
        else:
            root, share, rel = where
            try:
                size = os.stat(path).st_size
            except OSError:
                size = run.cur_size if path == run.cur_path else 0
            pos = copy.pos if copy else 0
            self._note_file(run, path, pos, size, now)
            dst = copy.dst_root if copy else ""
            flow = run.plan.flow_of(path) if run.plan else None
            if not dst or dst in ("user", "user0"):
                m = _DEST_RE.search(run.action)
                named = os.path.basename(m.group(1).rstrip("/")) if m else (flow.dst if flow else "")
                dst = dst or named
            run.current = {
                "path": path, "share": share, "relpath": rel,
                "from": self._place(root), "to": self._place(dst) if dst else None,
                "size": size, "pos": run.cur_pos if copy else None,
                "percent": round(100 * run.cur_pos / size, 1) if copy and size else None,
                "verb": flow.verb if flow else ("sync" if run.action.startswith("Synchron") else "move"),
            }
            if run.plan:
                run.plan.advance(path)

        if not run.status_seen:
            if run.plan and run.plan.indexed and run.plan.total_bytes:
                run.total = run.plan.total_bytes
                run.done = min(run.total, run.plan.done_bytes + (run.cur_pos if run.current else 0))
                run.remain = run.total - run.done
            else:
                run.total = run.remain = None
                run.done = run.observed + run.cur_pos
        if run.moving_since is None and (run.done or run.current):
            run.moving_since = now
        run.samples.append((now, run.done))
        while run.samples and now - run.samples[0][0] > RATE_WINDOW:
            run.samples.popleft()

    def _finish(self, run: _Run, now: float) -> None:
        if run.cur_path:
            self._note_file(run, "", 0, 0, now)
        if not run.status_seen and run.total is None:
            run.done = run.observed
        if run.plan and run.remain == 0:
            run.plan.finish()
        files = run.plan.cursor if run.plan and run.plan.indexed else run.files_seen
        self.last_run = {
            "kind": run.kind, "started": run.started, "ended": now,
            "bytes": run.done, "total": run.total, "files": files,
            "exact": run.status_seen or bool(run.plan and run.plan.indexed),
        }
        name = "Mover Tuning" if run.kind == "tuning" else "Unraid mover"
        log.info("mover finished after %.0f s (%s, about %d bytes moved)", now - run.started, name, run.done)
        if self.db is not None:
            try:
                self.db.set_meta("mover_last_run", json.dumps(self.last_run))
                if run.done:
                    self.db.log_action("mover_run", "", name, None, None, run.done, "ok",
                                       f"ran for {_duration(now - run.started)}"
                                       + (f", {files} file(s)" if files else ""))
            except Exception:
                log.exception("could not record the mover run")

    # -- schedule and settings ---------------------------------------------------

    def _refresh_static(self, now: float) -> None:
        var = self.host.read_ini("/var/local/emhttp/var.ini") or {}
        self._tz = None
        if var.get("timeZone"):
            try:
                from zoneinfo import ZoneInfo
                self._tz = ZoneInfo(var["timeZone"])
            except Exception:
                self._tz = None
        tuning = self._tuning()
        self._static = {
            "tuning": tuning,
            "schedule": self._schedule(var, tuning),
            "unraid_version": var.get("version", ""),
            "progress_setting": var.get("shareMoverProgress", ""),
            "sources": {
                "host": self.host.usable,
                "status_file": os.path.isdir(os.path.dirname(self.host.resolve(STATUS_FILE))),
                "plugin_settings": tuning.get("installed") is not None,
            },
        }

    def _tuning(self) -> dict:
        defaults = self.host.read_ini(os.path.join(TUNING_DIR, "default.cfg"))
        saved = self.host.read_ini(TUNING_CFG)
        if defaults is None and saved is None:
            # Not installed, or the host's files can't be seen at all.
            return {"installed": False if self.host.usable else None}
        c = {**(defaults or {}), **(saved or {})}

        def percent(key: str) -> int | None:
            try:
                v = int(c.get(key, ""))
            except ValueError:
                return None
            return v if 0 <= v <= 100 else None

        def days() -> int | None:
            if c.get("age") != "yes":
                return None
            try:
                return int(c.get("daysold", ""))
            except ValueError:
                return None

        ignore = c.get("filelistv", "").strip() if c.get("filelistf") == "yes" else ""
        return {
            "installed": True,
            "version": c.get("version", ""),
            "disabled": c.get("moverDisabled") == "yes",
            "test_mode": c.get("testmode") == "yes",
            "moving_threshold": percent("movingThreshold"),
            "freeing_threshold": percent("freeingThreshold"),
            "age_filter": c.get("age") == "yes",
            "age_days": days(),
            "ignore_list": ignore,
            "ignore_list_is_ours": self._is_our_ignore_list(ignore),
            "tool": c.get("movefilesTool", ""),
            "watchdog": c.get("watchdog") == "yes",
            "watchdog_threshold": percent("watchdogThreshold"),
            "log_folder": c.get("loggingFolder", ""),
        }

    def _is_our_ignore_list(self, theirs: str) -> bool | None:
        """Does Mover Tuning skip the files on Cache Puller's ignore list?"""
        ours = self.cfg.mover_ignore_file
        if not ours:
            return None
        if not theirs:
            return False
        try:
            a, b = os.stat(self.host.resolve(theirs)), os.stat(ours)
        except OSError:
            return None
        if (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino):
            return True
        # The same file reached through /mnt/user and through the pool looks different.
        return a.st_size == b.st_size and int(a.st_mtime) == int(b.st_mtime)

    def _schedule(self, var: dict, tuning: dict) -> list[dict]:
        entries: list[dict] = []
        text = self.host.read_text(CRON_FILE)
        if text is not None:
            for line in text.splitlines():
                parsed = split_line(line)
                if not parsed or "mover" not in parsed[1] or "watchdog" in parsed[1]:
                    continue
                expr, command = parsed
                if "mover.php force" in command:
                    kind, label = "forced", "Forced move (everything, without Mover Tuning's filters)"
                elif "ca.mover.tuning" in command:
                    kind, label = "tuning", "Mover Tuning schedule"
                elif tuning.get("installed") and _before(var.get("version", ""), (7, 2, 1)):
                    kind, label = "tuning", "Mover schedule (runs Mover Tuning)"
                else:
                    kind, label = "unraid", "Unraid mover schedule"
                entries.append({"kind": kind, "label": label, "cron": expr})
        elif var.get("shareMoverSchedule"):
            # The live crontab can't be read: fall back to Unraid's Mover Settings.
            entries.append({"kind": "unraid", "label": "Mover schedule (from Unraid's Mover Settings)",
                            "cron": var["shareMoverSchedule"].strip()})
        seen = set()
        return [e for e in entries if not (e["cron"], e["kind"]) in seen and not seen.add((e["cron"], e["kind"]))]

    def _next_runs(self, now: float) -> list[dict]:
        out = []
        base = datetime.fromtimestamp(now, self._tz) if self._tz else datetime.fromtimestamp(now)
        for e in self._static.get("schedule", []):
            entry = dict(e, next_at=None)
            try:
                nxt = Schedule(e["cron"]).next(base)
                if nxt is not None:
                    entry["next_at"] = nxt.timestamp()
            except (CronError, ValueError, OverflowError):
                pass
            out.append(entry)
        out.sort(key=lambda e: (e["next_at"] is None, e["next_at"] or 0))
        return out

    # -- for the UI ---------------------------------------------------------------

    def state(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        with self._lock:
            static = self._static
            schedule = self._next_runs(now)
            out = {
                "enabled": True,
                "checked_at": self._checked_at,
                "running": self._run is not None,
                "tuning": static.get("tuning"),
                "unraid_version": static.get("unraid_version", ""),
                "progress_setting": static.get("progress_setting", ""),
                "sources": static.get("sources", {}),
                "schedule": schedule,
                "next_at": next((e["next_at"] for e in schedule if e["next_at"]), None),
                "last_run": self.last_run,
                "run": self._run_state(self._run, now) if self._run else None,
            }
        return out

    def _run_state(self, run: _Run, now: float) -> dict:
        action = run.action
        paused = action == "Paused"
        if paused:
            phase = "paused"
        elif run.current or action.startswith(("Moving", "Synchron")):
            phase = "moving"
        elif action.startswith("Calculating") or (run.kind == "tuning" and not run.status_seen and run.plan is None):
            phase = "calculating"
        elif action:
            phase = "working"
        else:
            phase = "moving" if run.kind == "unraid" else "working"

        rate_now = 0.0
        if len(run.samples) >= 2 and not paused:
            (t0, d0), (t1, d1) = run.samples[0], run.samples[-1]
            if t1 - t0 >= 6:
                rate_now = max(0.0, (d1 - d0) / (t1 - t0))
        if run.reported_rate:
            rate_avg = float(run.reported_rate)
        elif run.moving_since is not None and now - run.moving_since >= 6:
            rate_avg = run.done / (now - run.moving_since)
        else:
            rate_avg = 0.0

        eta = None
        if run.remain is not None and not paused and phase != "calculating":
            if run.remain == 0:
                eta = 0.0
            else:
                rate = rate_now or rate_avg
                if rate > 0:
                    eta = run.remain / rate
                elif run.reported_eta:
                    eta = float(run.reported_eta)

        source = "status" if run.status_seen else ("plan" if run.total is not None else "processes")
        plan = None
        if run.plan:
            cur = run.current or {}
            active = run.plan.flow_of(cur["path"]) if cur else None
            plan = {
                "files": run.plan.total_files, "bytes": run.plan.total_bytes,
                "flows": [{
                    "share": f.share, "from": self._place(f.src), "to": self._place(f.dst),
                    "verb": f.verb, "files": f.files, "folders": f.folders, "bytes": f.bytes,
                    "done_files": f.done_files if run.plan.indexed else None,
                    # The part of the file in hand counts towards its own row.
                    "done_bytes": min(f.bytes, f.done_bytes + (run.cur_pos if f is active else 0))
                    if run.plan.indexed else None,
                    "active": f is active,
                } for f in run.plan.flows],
            }
        return {
            "kind": run.kind, "pid": run.pid, "started": run.started,
            "phase": phase, "action": action, "source": source,
            "total": run.total, "done": run.done, "remaining": run.remain,
            "percent": round(100 * run.done / run.total, 1) if run.total else None,
            "rate": rate_now, "rate_average": rate_avg,
            "eta": eta, "finish_at": now + eta if eta is not None else None,
            "current": run.current, "files_seen": run.files_seen,
            "recent": list(run.recent), "plan": plan,
        }


def _before(version: str, target: tuple[int, ...]) -> bool:
    nums = tuple(int(n) for n in re.findall(r"\d+", version)[:3])
    return bool(nums) and nums < target


def _duration(seconds: float) -> str:
    s = int(seconds)
    if s < 90:
        return f"{s} s"
    if s < 5400:
        return f"{round(s / 60)} min"
    return f"{s // 3600} h {s % 3600 // 60} min"
