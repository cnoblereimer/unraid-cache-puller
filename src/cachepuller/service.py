"""Decide what to move and do it, one cycle at a time."""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import stat
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from .config import Config
from .db import Database, FileFilter, Promoted, is_hot
from .ledger import MARKER, make_marker, read_marker, write_marker
from .safety import OpenFileChecker, mover_running
from .transfer import Journal, TransferAborted, ensure_parents, safe_move
from .tracker import TEMP_PREFIX
from .unraid import Share, array_disks, array_state, fs_type, load_shares, managed_shares, pool_mounted

log = logging.getLogger(__name__)


@dataclass
class PoolUsage:
    total: int
    used: int
    avail: int

    @classmethod
    def of(cls, path: str) -> "PoolUsage":
        st = os.statvfs(path)
        total = st.f_blocks * st.f_frsize
        return cls(total, total - st.f_bfree * st.f_frsize, st.f_bavail * st.f_frsize)


@dataclass
class Gate:
    key: str
    label: str
    ok: bool
    detail: str


@dataclass
class FileCheck:
    """Where a tracked file is and whether it can be promoted."""

    state: str  # "pool", "candidate", "cold", "blocked", "missing"
    reason: str
    location: str  # pool name, disk name, "several disks" or ""
    size: int = 0
    src: str = ""
    src_root: str = ""
    dst: str = ""
    dst_root: str = ""


# A cleanup that finds more than this share of a share's tracked files missing
# (and at least MASS_MISSING_MIN of them) assumes something is wrong, e.g. a
# disk that isn't mounted, and leaves that share alone.
MASS_MISSING_FRACTION = 0.5
MASS_MISSING_MIN = 50

# A file this app moved to a pool that can't be found on the pool OR the array
# stays on record this long before it is written off, in case the disk or the
# path is only temporarily unavailable. (Found on the array, it is recorded as
# moved back by the mover right away.)
LEDGER_GRACE = 6 * 3600.0


@dataclass
class CleanupReport:
    started: float
    finished: float | None = None
    checked: int = 0
    removed: int = 0
    removed_examples: list[str] = field(default_factory=list)
    skipped_shares: list[str] = field(default_factory=list)
    skipped_reason: str | None = None


@dataclass
class CycleReport:
    skipped_reason: str | None = None
    promoted: list[str] = field(default_factory=list)
    demoted: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    bytes_promoted: int = 0
    bytes_demoted: int = 0
    ignore_list_entries: int = 0


class Service:
    def __init__(
        self,
        cfg: Config,
        db: Database,
        *,
        open_checker: OpenFileChecker | None = None,
        suppress: Callable[[str, str], None] | None = None,
        require_mounts: bool | None = None,
        usage_fn: Callable[[str], PoolUsage] = PoolUsage.of,
        stop: threading.Event | None = None,
    ):
        self.cfg = cfg
        self.db = db
        self.open_checker = open_checker or OpenFileChecker(cfg.open_file_check)
        self.suppress = suppress or (lambda share, rel: None)
        self.require_mounts = cfg.require_mounts if require_mounts is None else require_mounts
        self.usage_fn = usage_fn
        self.stop = stop or threading.Event()
        self.journal = Journal(os.path.join(cfg.config_dir, "transfer.journal"))
        # Moved files currently not found anywhere -> when that was first seen.
        self._missing_since: dict[tuple[str, str], float] = {}
        self.resync_needed = False
        self.last_resync: dict | None = None

    # -- discovery ---------------------------------------------------------

    def shares(self) -> list[Share]:
        return managed_shares(self.cfg, load_shares(self.cfg))

    def disks(self) -> list[str]:
        return array_disks(self.cfg, self.require_mounts)

    def watch_roots(self) -> dict[str, str]:
        roots: dict[str, str] = {}
        disks = self.disks()
        for s in self.shares():
            for d in disks:
                roots[os.path.join(self.cfg.mnt_root, d, s.name)] = s.name
            if pool_mounted(self.cfg, s.pool, self.require_mounts):
                roots[os.path.join(self.cfg.mnt_root, s.pool, s.name)] = s.name
        return roots

    def _p(self, *parts: str) -> str:
        return os.path.join(self.cfg.mnt_root, *parts)

    # -- gates -----------------------------------------------------------

    def gates(self) -> list[Gate]:
        """Every safety condition, in order, with whether it currently passes."""
        cfg = self.cfg
        out: list[Gate] = []
        hour_ok = cfg.allowed_hours is None or time.localtime().tm_hour in cfg.allowed_hours
        out.append(Gate("hours", "Allowed hours", hour_ok,
                        "any time" if cfg.allowed_hours is None else
                        ("inside the allowed hours" if hour_ok else "outside ALLOWED_HOURS")))
        st = array_state(cfg)
        if not st.known:
            out.append(Gate("array", "Array started", not cfg.require_array_state,
                            f"array state unknown ({st.detail})"))
        else:
            out.append(Gate("array", "Array started", st.started,
                            "started" if st.started else f"array not started ({st.detail})"))
            parity_ok = not (st.parity_running and cfg.skip_during_parity)
            out.append(Gate("parity", "No parity operation", parity_ok,
                            "parity check/rebuild in progress" if st.parity_running else "idle"))
        mover = mover_running(cfg.mover_pid_files, cfg.mover_process_names)
        out.append(Gate("mover", "Mover idle", mover is None,
                        f"mover is running ({mover})" if mover else "idle"))
        out.append(Gate("openfiles", "Open-file check", self.open_checker.usable,
                        ("active" if getattr(self.open_checker, "enabled", True) else "disabled")
                        if self.open_checker.usable else
                        "open-file check unavailable (need --pid=host and SYS_PTRACE)"))
        return out

    def blocked_reason(self) -> str | None:
        """Why moving files is not safe right now (None if it is)."""
        for g in self.gates():
            if not g.ok:
                return g.detail
        return None

    def _excluded(self, rel: str) -> bool:
        name = os.path.basename(rel)
        if name.startswith(TEMP_PREFIX):
            return True
        return any(
            fnmatch.fnmatchcase(rel, pat) or fnmatch.fnmatchcase(name, pat)
            for pat in self.cfg.exclude_patterns
        )

    def _is_open(self, share: str, rel: str) -> Callable[[str], bool]:
        user_paths = [self._p("user", share, rel), self._p("user0", share, rel)]
        return lambda p: self.open_checker.is_open([p, *user_paths])

    # -- cycle -----------------------------------------------------------

    def run_cycle(self, now: float | None = None) -> CycleReport:
        now = time.time() if now is None else now
        report = CycleReport()
        shares = self.shares()
        disks = self.disks()
        self.db.prune(now=now)
        self._reconcile_promoted(disks, now)

        reason = self.blocked_reason()
        if reason:
            report.skipped_reason = reason
            log.info("not moving files: %s", reason)
        else:
            pools = sorted({s.pool for s in shares if pool_mounted(self.cfg, s.pool, self.require_mounts)})
            if self.cfg.demote_on_pressure:
                for pool in pools:
                    self._demote_pool(pool, shares, disks, report, now)
            self._promote(shares, disks, report, now)

        report.ignore_list_entries = self.write_mover_ignore(shares, now)
        verb = "would move" if self.cfg.dry_run else "moved"
        log.info(
            "cycle done: %s %d file(s) to pool (%s), %d back to array (%s), %d failed; "
            "%d file(s) in mover ignore list",
            verb,
            len(report.promoted),
            human(report.bytes_promoted),
            len(report.demoted),
            human(report.bytes_demoted),
            len(report.failed),
            report.ignore_list_entries,
        )
        return report

    # -- the record of files moved to pools -----------------------------------

    def _reconcile_promoted(self, disks: list[str], now: float) -> None:
        """Bring the record of files moved to pools in line with the disks.

        A record is never dropped silently or on a single failed lookup:

        * still on the pool: kept (size refreshed, marker added if missing);
        * not on the pool but on an array disk: the mover moved it back, which
          is written to the activity log;
        * found nowhere: kept for LEDGER_GRACE in case the pool, a disk or the
          path is temporarily unavailable, then logged as gone. A rename is
          picked up by resync_ledger() through the file's marker.
        """
        blocked = self.cleanup_blocked()  # array stopped etc.: can't tell where files are
        mounted: dict[str, bool] = {}
        current: set[tuple[str, str]] = set()
        for p in self.db.promoted():
            key = (p.share, p.relpath)
            current.add(key)
            if p.pool not in mounted:
                mounted[p.pool] = pool_mounted(self.cfg, p.pool, self.require_mounts)
            if not mounted[p.pool]:
                continue
            path = self._p(p.pool, p.share, p.relpath)
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                st = None
            except OSError:
                continue
            if st is not None:
                self._missing_since.pop(key, None)
                if st.st_size != p.size:
                    self.db.update_promoted_size(p.share, p.relpath, st.st_size)
                if not self.cfg.dry_run and read_marker(path) is None:
                    write_marker(path, p.origin_disk, p.promoted_at)
                continue
            if blocked:
                continue
            disk = next((d for d in disks if os.path.lexists(self._p(d, p.share, p.relpath))), None)
            if disk is not None:
                self.db.remove_promoted(p.share, p.relpath)
                self.db.log_action("mover", p.share, p.relpath, path, self._p(disk, p.share, p.relpath),
                                   p.size, "ok", f"now on {disk}: moved back by the mover")
                self._missing_since.pop(key, None)
                continue
            first = self._missing_since.get(key)
            if first is None:
                self._missing_since[key] = now
                self.resync_needed = True  # it may have been renamed: look for its marker
            elif now - first >= LEDGER_GRACE:
                self.db.remove_promoted(p.share, p.relpath)
                self.db.log_action("gone", p.share, p.relpath, path, None, p.size, "ok",
                                   "no longer on the cache or the array (deleted or renamed)")
                self._missing_since.pop(key, None)
        for key in list(self._missing_since):  # (list(): the web UI reads this from another thread)
            if key not in current:
                self._missing_since.pop(key, None)

    def missing_promoted(self) -> set[tuple[str, str]]:
        """Recorded files that currently can't be found (within the grace period)."""
        return set(list(self._missing_since))

    def _top_dir(self, path: str | None) -> str:
        """The pool or disk name of an absolute path under the mount root."""
        if not path:
            return ""
        rel = os.path.relpath(path, self.cfg.mnt_root)
        return "" if rel.startswith("..") else rel.split(os.sep, 1)[0]

    def resync_ledger(self) -> dict:
        """Restore records of files this app moved to a pool.

        1. Once: replay the activity log. A successful move to a pool with no
           later move back, whose file is still on the pool with the same
           size, is put back on record (and marked).
        2. Scan the shares on their pools for files carrying this app's
           marker that are not on record (lost rows, renamed files/folders).
        """
        report = {"started": time.time(), "finished": None, "from_history": 0, "from_markers": 0,
                  "bytes": 0, "scanned": 0, "skipped_reason": None}
        reason = self.cleanup_blocked()
        if reason:
            report["skipped_reason"] = reason
            report["finished"] = time.time()
            self.last_resync = report
            return report
        mounted: dict[str, bool] = {}

        def is_mounted(pool: str) -> bool:
            if pool not in mounted:
                mounted[pool] = pool_mounted(self.cfg, pool, self.require_mounts)
            return mounted[pool]

        known: set[tuple[str, str]] = set()
        # Recorded files not at their path right now, by what their marker
        # says, to recognise them if they turn up under a new name.
        absent: dict[tuple[str, str, int, int], Promoted] = {}
        for p in self.db.promoted():
            known.add((p.share, p.relpath))
            if not is_mounted(p.pool):
                continue
            path = self._p(p.pool, p.share, p.relpath)
            if not os.path.lexists(path):
                absent[(p.pool, p.origin_disk, round(p.promoted_at), p.size)] = p
            elif not self.cfg.dry_run and read_marker(path) is None:
                write_marker(path, p.origin_disk, p.promoted_at)  # records from older versions

        if self.db.get_meta("ledger_history_replayed") is None:
            complete = True
            for share, rel, src, dst, size, ts in self.db.unrecorded_promotions():
                if self.stop.is_set():
                    complete = False
                    break
                pool = self._top_dir(dst)
                if not pool or (share, rel) in known or dst != self._p(pool, share, rel):
                    continue
                if not is_mounted(pool):
                    complete = False
                    continue
                try:
                    st = os.lstat(dst)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode) or st.st_size != size:
                    continue
                origin = self._top_dir(src)
                self.db.add_promoted(Promoted(share, rel, pool, origin, st.st_size, ts))
                if not self.cfg.dry_run:
                    write_marker(dst, origin, ts)
                self.db.log_action("recovered", share, rel, None, dst, st.st_size, "ok",
                                   "put back on record: found in the activity log and still on the cache")
                known.add((share, rel))
                report["from_history"] += 1
                report["bytes"] += st.st_size
            if complete:
                self.db.set_meta("ledger_history_replayed", str(int(time.time())))

        for share in load_shares(self.cfg).values():
            if not share.array_is_secondary or not is_mounted(share.pool):
                continue
            root = self._p(share.pool, share.name)
            for dirpath, _dirnames, filenames in os.walk(root):
                if self.stop.is_set():
                    break
                for name in filenames:
                    report["scanned"] += 1
                    if name.startswith(TEMP_PREFIX):
                        continue
                    path = os.path.join(dirpath, name)
                    marker = read_marker(path)
                    if marker is None:
                        continue
                    rel = os.path.relpath(path, root)
                    if (share.name, rel) in known:
                        continue
                    try:
                        st = os.lstat(path)
                    except OSError:
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    try:
                        at = float(marker.get("at") or st.st_mtime)
                    except (TypeError, ValueError):
                        at = st.st_mtime
                    origin = str(marker.get("origin") or "")
                    self.db.add_promoted(Promoted(share.name, rel, share.pool, origin, st.st_size, at))
                    old = absent.pop((share.pool, origin, round(at), st.st_size), None)
                    if old is not None and old.share == share.name:
                        # Same file under a new name: retire the old record.
                        self.db.remove_promoted(old.share, old.relpath)
                        self._missing_since.pop((old.share, old.relpath), None)
                        known.discard((old.share, old.relpath))
                        message = f"renamed on the cache: was {old.relpath}"
                    else:
                        message = "put back on record: found by its marker on the cache"
                    self.db.log_action("recovered", share.name, rel, None, path, st.st_size, "ok", message)
                    known.add((share.name, rel))
                    report["from_markers"] += 1
                    report["bytes"] += st.st_size
        self.resync_needed = False
        report["finished"] = time.time()
        self.last_resync = report
        recovered = report["from_history"] + report["from_markers"]
        log.info("moved-files record checked: %d file(s) on the cache scanned, %d put back on record (%s)%s",
                 report["scanned"], recovered, human(report["bytes"]),
                 f": {report['from_history']} from the activity log, {report['from_markers']} by their marker"
                 if recovered else "")
        return report

    def _pool_budget(self, share: Share, usage: PoolUsage) -> int:
        limit_used = int(usage.total * self.cfg.cache_max_percent / 100)
        reserve = max(self.cfg.cache_min_free, share.floor)
        return max(0, min(limit_used - usage.used, usage.avail - reserve))

    # -- removing deleted files from the list ----------------------------------

    def cleanup_blocked(self) -> str | None:
        """Why missing files can't be judged reliably right now."""
        st = array_state(self.cfg)
        if not st.known:
            return f"array state unknown ({st.detail})"
        if not st.started:
            return "array not started"
        if not self.disks():
            return "no array disks mounted"
        return None

    def file_exists(self, share: Share, rel: str, disks: list[str]) -> bool:
        """Whether the file is on the share's pool or any array disk."""
        locations = ([share.pool] if share.pool else []) + disks
        return any(os.path.lexists(self._p(loc, share.name, rel)) for loc in locations)

    def _share_checkable(self, share: Share, disks: list[str]) -> str | None:
        """Why this share's files can't be checked (None if they can)."""
        if share.pool and not pool_mounted(self.cfg, share.pool, self.require_mounts):
            return f"pool {share.pool} is not mounted"
        locations = ([share.pool] if share.pool else []) + disks
        if not any(os.path.isdir(self._p(loc, share.name)) for loc in locations):
            return "share folder not found on any disk or pool"
        return None

    def cleanup_missing(self, now: float | None = None) -> CleanupReport:
        """Forget tracked files that no longer exist anywhere."""
        report = CleanupReport(started=time.time() if now is None else now)
        reason = self.cleanup_blocked()
        if reason:
            report.skipped_reason = reason
            report.finished = time.time()
            log.info("not checking for deleted files: %s", reason)
            return report
        all_shares = load_shares(self.cfg)
        if not all_shares:
            report.skipped_reason = f"no share configs found in {self.cfg.shares_cfg_dir}"
            report.finished = time.time()
            return report
        disks = self.disks()
        self.db.missing_reset()
        for name in self.db.tracked_shares():
            if self.stop.is_set():
                break
            total = self.db.count(FileFilter(share=name))
            share = all_shares.get(name)
            if share is None:
                log.info("share %s no longer exists; forgetting its %d file(s)", name, total)
                for batch in self.db.relpaths(name):
                    self.db.missing_add(name, batch)
            else:
                why = self._share_checkable(share, disks)
                if why:
                    report.skipped_shares.append(f"{name}: {why}")
                    log.warning("not checking share %s for deleted files: %s", name, why)
                    continue
                # Files are checked in batches and the missing ones staged in
                # a temporary table, so memory stays flat with millions of
                # files. Nothing is deleted until the whole share is checked.
                missing = 0
                suspicious = False
                for batch in self.db.relpaths(name):
                    if self.stop.is_set():
                        break
                    gone = [rel for rel in batch if not self.file_exists(share, rel, disks)]
                    if gone:
                        self.db.missing_add(name, gone)
                        missing += len(gone)
                    if missing >= MASS_MISSING_MIN and missing > MASS_MISSING_FRACTION * total:
                        suspicious = True
                        break
                if self.stop.is_set():
                    self.db.missing_discard(name)
                    break
                if suspicious:
                    self.db.missing_discard(name)
                    msg = (f"more than {MASS_MISSING_FRACTION:.0%} of its {total} files look deleted, "
                           "which is suspicious (unmounted disk?); left alone")
                    report.skipped_shares.append(f"{name}: {msg}")
                    log.warning("share %s: %s", name, msg)
                    continue
            report.checked += total
            examples = self.db.missing_examples(name, max(0, 20 - len(report.removed_examples)))
            removed = self.db.missing_commit(name)
            if removed:
                report.removed += removed
                report.removed_examples.extend(f"{name}/{rel}" for rel in examples)
        report.finished = time.time()
        log.info("deleted-file check: %d file(s) checked, %d removed from the list%s",
                 report.checked, report.removed,
                 f", skipped: {'; '.join(report.skipped_shares)}" if report.skipped_shares else "")
        return report

    def forget_if_missing(self, share_name: str, rel: str) -> tuple[bool, str]:
        """Forget one file if it no longer exists anywhere."""
        reason = self.cleanup_blocked()
        if reason:
            return False, f"can't check right now: {reason}"
        share = load_shares(self.cfg).get(share_name)
        if share is None:
            return False, f"share {share_name} not found"
        disks = self.disks()
        why = self._share_checkable(share, disks)
        if why:
            return False, f"can't check right now: {why}"
        if self.file_exists(share, rel, disks):
            return False, "the file still exists"
        self.db.forget([(share_name, rel)])
        return True, f"removed {share_name}/{rel} from the list"

    def check_file(
        self, share: Share, rel: str, score: float, disks: list[str], now: float | None = None
    ) -> FileCheck:
        cfg = self.cfg
        now = time.time() if now is None else now
        pool_share_root = self._p(share.pool, share.name)
        dst = os.path.join(pool_share_root, rel)
        try:
            pool_st = os.lstat(dst)
        except OSError:
            pool_st = None
        if pool_st is not None:
            return FileCheck("pool", "on the pool", share.pool, pool_st.st_size)
        located = [d for d in disks if os.path.lexists(self._p(d, share.name, rel))]
        if not located:
            return FileCheck("missing", "not found (deleted or renamed)", "")
        if len(located) > 1:
            return FileCheck("blocked", f"exists on several disks ({', '.join(located)})", "several disks")
        disk = located[0]
        src_root = self._p(disk, share.name)
        src = os.path.join(src_root, rel)
        try:
            st = os.lstat(src)
        except OSError:
            return FileCheck("missing", "not found", disk)

        def blocked(reason: str) -> FileCheck:
            return FileCheck("blocked", reason, disk, st.st_size)

        if self._excluded(rel):
            return blocked("matches an exclude pattern")
        if not stat.S_ISREG(st.st_mode):
            return blocked("not a regular file")
        if st.st_nlink > 1:
            return blocked("hard-linked")
        if st.st_size < cfg.min_file_size:
            return blocked("smaller than the minimum file size")
        if cfg.max_file_size and st.st_size > cfg.max_file_size:
            return blocked("larger than the maximum file size")
        if now - st.st_mtime < cfg.min_file_age:
            return blocked("modified recently")
        if not pool_mounted(cfg, share.pool, self.require_mounts):
            return blocked(f"pool {share.pool} is not mounted")
        if not is_hot(score, cfg.min_score):
            return FileCheck("cold", "not used often enough yet", disk, st.st_size)
        return FileCheck("candidate", "will be moved to the pool", disk, st.st_size,
                         src, src_root, dst, pool_share_root)

    def _promote(self, shares: list[Share], disks: list[str], report: CycleReport, now: float) -> None:
        cfg = self.cfg
        by_name = {s.name: s for s in shares}
        # Bytes committed this cycle per pool (so dry runs budget correctly too).
        committed: dict[str, int] = {}
        files_left = cfg.max_files_per_run
        bytes_left = cfg.max_bytes_per_run

        for fs in self.db.hot(cfg.min_score, now=now):
            if self.stop.is_set() or files_left <= 0:
                break
            share = by_name.get(fs.share)
            if share is None:
                continue
            chk = self.check_file(share, fs.relpath, fs.score, disks, now)
            if chk.state != "candidate":
                if chk.state == "blocked" and "several disks" in chk.reason:
                    log.warning("%s/%s %s; not touching it", share.name, fs.relpath, chk.reason)
                continue
            file_size = chk.size
            if file_size > bytes_left:
                continue
            usage = self.usage_fn(self._p(share.pool))
            budget = self._pool_budget(share, usage) - (committed.get(share.pool, 0) if cfg.dry_run else 0)
            if file_size > budget:
                log.debug("no room on %s for %s/%s", share.pool, share.name, fs.relpath)
                continue
            # Re-check the gates before every file: the mover or a parity
            # check may have started since the cycle began.
            reason = self.blocked_reason()
            if reason:
                log.info("stopping promotions: %s", reason)
                report.skipped_reason = reason
                break
            size = self._move_to_pool(share, fs.relpath, chk, fs.score, report, now)
            if size is None:
                continue
            committed[share.pool] = committed.get(share.pool, 0) + size
            report.promoted.append(f"{share.name}/{fs.relpath}")
            report.bytes_promoted += size
            files_left -= 1
            bytes_left -= size

    def _move_to_pool(
        self, share: Share, rel: str, chk: FileCheck, score: float, report: CycleReport, now: float
    ) -> int | None:
        """Move one checked candidate to the pool. Returns the size, or None if skipped."""
        cfg = self.cfg
        disk, src_root, src, dst_root, dst = chk.location, chk.src_root, chk.src, chk.dst_root, chk.dst
        if not self._ensure_share_root(share, src_root, dst_root):
            return None
        label = f"{share.name}/{rel}"
        if cfg.dry_run:
            log.info("[dry-run] would promote %s (%s, score %.1f) %s -> %s", label, human(chk.size), score, disk, share.pool)
            return chk.size
        self.suppress(share.name, rel)
        try:
            size = safe_move(
                src, dst, src_root, dst_root,
                verify=cfg.verify,
                is_open=self._is_open(share.name, rel),
                min_age=cfg.min_file_age,
                now=now,
                journal=self.journal,
                # The file itself carries the record that we moved it here.
                set_xattrs={MARKER: make_marker(disk, time.time())},
            )
        except TransferAborted as exc:
            log.info("skipped %s: %s", label, exc)
            self.db.log_action("promote", share.name, rel, src, dst, chk.size, "skipped", str(exc))
            return None
        except OSError as exc:
            log.error("failed to promote %s: %s", label, exc)
            self.db.log_action("promote", share.name, rel, src, dst, chk.size, "error", str(exc))
            report.failed.append(label)
            return None
        finally:
            self.suppress(share.name, rel)
        log.info("promoted %s (%s, score %.1f) %s -> %s", label, human(size), score, disk, share.pool)
        self.db.add_promoted(Promoted(share.name, rel, share.pool, disk, size, time.time()))
        self.db.log_action("promote", share.name, rel, src, dst, size, "ok")
        return size

    def promote_one(self, share_name: str, rel: str, now: float | None = None) -> tuple[bool, str]:
        """Move a single file to the pool on request, whatever its score.

        All safety gates and file checks still apply.
        """
        now = time.time() if now is None else now
        share = next((s for s in self.shares() if s.name == share_name), None)
        if share is None:
            return False, f"share {share_name} is not managed"
        reason = self.blocked_reason()
        if reason:
            return False, f"not safe right now: {reason}"
        chk = self.check_file(share, rel, float("inf"), self.disks(), now)
        if chk.state != "candidate":
            return False, chk.reason
        if chk.size > self._pool_budget(share, self.usage_fn(self._p(share.pool))):
            return False, f"not enough room on pool {share.pool} within the configured limits"
        report = CycleReport()
        size = self._move_to_pool(share, rel, chk, self.db.score_of(share.name, rel, now), report, now)
        if size is None:
            return False, "skipped, see the activity log" if not report.failed else "failed, see the activity log"
        if self.cfg.dry_run:
            return True, f"dry run: would move {human(size)} from {chk.location} to {share.pool}"
        # Keep the ignore list current so the mover doesn't move it straight back.
        self.write_mover_ignore(self.shares(), now)
        return True, f"moved {human(size)} from {chk.location} to {share.pool}"

    def _ensure_share_root(self, share: Share, src_root: str, pool_share_root: str) -> bool:
        if os.path.isdir(pool_share_root):
            return True
        if fs_type(self._p(share.pool)) == "zfs":
            # Unraid creates a dataset per share on ZFS pools; don't create a
            # plain directory in its place.
            log.warning("share %s has no directory on ZFS pool %s yet; skipping", share.name, share.pool)
            return False
        if self.cfg.dry_run:
            return True
        try:
            ensure_parents(os.path.dirname(src_root), self._p(share.pool), share.name)
            return True
        except (OSError, TransferAborted) as exc:
            log.error("cannot create %s: %s", pool_share_root, exc)
            return False

    def _demote_pool(
        self, pool: str, shares: list[Share], disks: list[str], report: CycleReport, now: float
    ) -> None:
        cfg = self.cfg
        usage = self.usage_fn(self._p(pool))
        limit_used = int(usage.total * cfg.cache_max_percent / 100)
        if usage.used <= limit_used:
            return
        to_free = usage.used - limit_used
        log.info("pool %s is above %.0f%% (%s over); demoting cold files it received", pool, cfg.cache_max_percent, human(to_free))
        by_name = {s.name: s for s in shares}
        candidates = []
        for p in self.db.promoted():
            share = by_name.get(p.share)
            if p.pool != pool or share is None:
                continue
            score = self.db.score_of(p.share, p.relpath, now)
            if is_hot(score, cfg.min_score):
                continue  # still hot, keep it
            candidates.append((score, p, share))
        candidates.sort(key=lambda c: c[0])

        for score, p, share in candidates:
            if to_free <= 0 or self.stop.is_set():
                break
            src_root = self._p(pool, share.name)
            src = os.path.join(src_root, p.relpath)
            try:
                st = os.lstat(src)
            except OSError:
                continue
            if any(os.path.lexists(self._p(d, share.name, p.relpath)) for d in disks):
                continue
            disk = self._pick_disk(share, disks, p.origin_disk, st.st_size)
            if disk is None:
                log.warning("no array disk with room for %s/%s", share.name, p.relpath)
                continue
            reason = self.blocked_reason()
            if reason:
                report.skipped_reason = reason
                break
            dst_root = self._p(disk, share.name)
            dst = os.path.join(dst_root, p.relpath)
            label = f"{share.name}/{p.relpath}"
            if cfg.dry_run:
                log.info("[dry-run] would demote %s (%s, score %.1f) %s -> %s", label, human(st.st_size), score, pool, disk)
                size = st.st_size
            else:
                self.suppress(share.name, p.relpath)
                try:
                    size = safe_move(
                        src, dst, src_root, dst_root,
                        verify=cfg.verify,
                        is_open=self._is_open(share.name, p.relpath),
                        min_age=cfg.min_file_age,
                        now=now,
                        journal=self.journal,
                        skip_xattrs=(MARKER,),
                    )
                except TransferAborted as exc:
                    log.info("skipped demoting %s: %s", label, exc)
                    self.db.log_action("demote", share.name, p.relpath, src, dst, st.st_size, "skipped", str(exc))
                    continue
                except OSError as exc:
                    log.error("failed to demote %s: %s", label, exc)
                    self.db.log_action("demote", share.name, p.relpath, src, dst, st.st_size, "error", str(exc))
                    report.failed.append(label)
                    continue
                finally:
                    self.suppress(share.name, p.relpath)
                log.info("demoted %s (%s) %s -> %s", label, human(size), pool, disk)
                self.db.remove_promoted(share.name, p.relpath)
                self.db.log_action("demote", share.name, p.relpath, src, dst, size, "ok")
            report.demoted.append(label)
            report.bytes_demoted += size
            to_free -= size

    def _pick_disk(self, share: Share, disks: list[str], origin: str, size: int) -> str | None:
        """Prefer the disk the file came from; else the allowed disk with most room."""

        def room(d: str) -> int:
            try:
                return self.usage_fn(self._p(d)).avail - share.floor - size
            except OSError:
                return -1

        allowed = [d for d in disks if share.allows_disk(d) and os.path.isdir(self._p(d, share.name))]
        if origin in allowed and room(origin) > 0:
            return origin
        best = max(allowed, key=room, default=None)
        return best if best is not None and room(best) > 0 else None

    # -- mover ignore list -------------------------------------------------

    # Looking at every file of the "yes" shares on a pool is given up after this
    # many entries or seconds; the list is then left uncapped for this run.
    MOVABLE_SCAN_ENTRIES = 500_000
    MOVABLE_SCAN_SECONDS = 30.0

    def _movable_bytes(self, pool: str, share_names: list[str]) -> int | None:
        """Bytes on ``pool`` in shares the mover empties to the array. None if too many to count."""
        total = entries = 0
        deadline = time.monotonic() + self.MOVABLE_SCAN_SECONDS
        stack = [self._p(pool, name) for name in share_names]
        while stack:
            try:
                with os.scandir(stack.pop()) as it:
                    for e in it:
                        entries += 1
                        try:
                            if e.is_dir(follow_symlinks=False):
                                stack.append(e.path)
                            elif e.is_file(follow_symlinks=False):
                                total += e.stat(follow_symlinks=False).st_size
                        except OSError:
                            continue
            except OSError:
                continue
            if entries > self.MOVABLE_SCAN_ENTRIES or time.monotonic() > deadline or self.stop.is_set():
                return None
        return total

    def _ignore_budget(self, pool: str, listed_bytes: int) -> int | None:
        """How much the ignore list may protect on ``pool``; None = no limit.

        Once the mover has taken everything it is allowed to, the pool holds
        what the mover never moves (cache-only shares and the like) plus the
        files on the list. That has to fit under the pool limit, or the pool
        stays too full with nothing the mover may take.
        """
        try:
            usage = self.usage_fn(self._p(pool))
        except OSError:
            return None
        limit_used = int(usage.total * self.cfg.cache_max_percent / 100)
        if usage.used <= limit_used:
            return None
        yes = [s.name for s in load_shares(self.cfg).values()
               if s.use_cache == "yes" and s.pool == pool]
        movable = self._movable_bytes(pool, yes)
        if movable is None:
            log.info("pool %s: too many files to size up; mover ignore list not capped this run", pool)
            return None
        fixed = max(0, usage.used - max(movable, listed_bytes))
        return max(0, limit_used - fixed)

    def write_mover_ignore(self, shares: list[Share], now: float) -> int:
        """Write hot files that are on a pool, so the mover leaves them there.

        Only "yes" shares need this (the mover moves them pool -> array).
        While a pool is over its limit, the list protects the hottest files
        only as far as the limit allows; the rest is left to the mover.
        """
        path = self.cfg.mover_ignore_file
        if not path:
            return 0
        if self.cfg.dry_run:
            path += ".dry-run"
        yes_shares = {s.name: s for s in shares if s.use_cache == "yes"}
        moved_here = {(p.share, p.relpath) for p in self.db.promoted()}
        # Per pool, hottest first: (share, relpath, size, pool path).
        hot: dict[str, list[tuple[str, str, int, str]]] = {}
        for fs in self.db.hot(self.cfg.min_score, now=now):
            share = yes_shares.get(fs.share)
            if share is None or self._excluded(fs.relpath):
                continue
            pool_path = self._p(share.pool, share.name, fs.relpath)
            try:
                st = os.stat(pool_path)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            hot.setdefault(share.pool, []).append((fs.share, fs.relpath, st.st_size, pool_path))

        lines: list[str] = []
        # Per pool: what the list protects, how much of that was already on
        # the pool rather than moved there by this app ("kept"), and what was
        # left off because the pool is over its limit ("released").
        stats: dict[str, dict[str, int]] = {}
        for pool, files in hot.items():
            entry = stats[pool] = {"listed_files": 0, "listed_bytes": 0, "kept_files": 0, "kept_bytes": 0,
                                   "released_files": 0, "released_bytes": 0}
            budget = self._ignore_budget(pool, sum(f[2] for f in files)) if self.cfg.ignore_list_cap else None
            for share_name, rel, size, pool_path in files:
                if budget is not None and entry["listed_bytes"] + size > budget:
                    entry["released_files"] += 1
                    entry["released_bytes"] += size
                    continue
                entry["listed_files"] += 1
                entry["listed_bytes"] += size
                if (share_name, rel) not in moved_here:
                    entry["kept_files"] += 1
                    entry["kept_bytes"] += size
                if self.cfg.mover_ignore_style in ("pool", "both"):
                    lines.append(pool_path)
                if self.cfg.mover_ignore_style in ("user", "both"):
                    lines.append(self._p("user", share_name, rel))
            if entry["released_files"]:
                log.info("pool %s is over %.0f%%: %d frequently used file(s) (%s) left off the mover "
                         "ignore list so the mover can make room", pool, self.cfg.cache_max_percent,
                         entry["released_files"], human(entry["released_bytes"]))
        self.db.set_meta("ignore_stats", json.dumps(
            {"at": now, "dry_run": self.cfg.dry_run, "min_score": self.cfg.min_score, "pools": stats}))
        lines.sort()
        tmp = f"{path}.tmp"
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write("".join(f"{line}\n" for line in lines))
        os.replace(tmp, path)
        return len(lines)


def human(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"
