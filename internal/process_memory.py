"""Linux process identity helpers for prod OOM attribution (#1466)."""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from contextlib import contextmanager
from typing import Iterator, Optional

logger = logging.getLogger("process_memory")

_HEARTBEAT_STARTED = False
_PROCESS_START_PERF = time.perf_counter()


def _process_uptime_from_proc() -> Optional[float]:
    """Process age from Linux /proc (None if unreadable)."""
    try:
        clk_tck = os.sysconf("SC_CLK_TCK")
        if clk_tck <= 0:
            return None
        with open("/proc/uptime", encoding="utf-8") as handle:
            system_uptime = float(handle.read().split()[0])
        with open("/proc/self/stat", encoding="utf-8") as handle:
            stat = handle.read()
        rparen = stat.rfind(")")
        if rparen < 0:
            return None
        fields = stat[rparen + 2 :].split()
        if len(fields) <= 19:
            return None
        starttime = int(fields[19])
        return max(0.0, system_uptime - starttime / clk_tck)
    except (AttributeError, OSError, ValueError, IndexError):
        return None


def process_uptime_seconds() -> float:
    """Seconds since this process started (from /proc when available).

    Falls back to monotonic time since ``process_memory`` was first imported when
    /proc is unreadable (e.g. non-Linux).
    """
    proc_age = _process_uptime_from_proc()
    if proc_age is not None:
        return proc_age
    return time.perf_counter() - _PROCESS_START_PERF


def set_linux_process_comm(name: str) -> None:
    """Set the 15-char kernel thread name (visible in OOM killer lines)."""
    title = (name or "")[:15]
    if not title:
        return
    try:
        import ctypes

        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        buf = ctypes.create_string_buffer(title.encode("utf-8", errors="replace")[:15])
        libc.prctl(15, buf, 0, 0, 0)
    except Exception:
        pass


def read_rss_kb(pid: Optional[int] = None) -> Optional[int]:
    target = pid if pid is not None else os.getpid()
    path = f"/proc/{target}/status"
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1])
    except OSError:
        return None
    return None


_MAX_HEARTBEAT_THREADS = 24
_MAX_HEARTBEAT_THREAD_FRAMES_CHARS = 1600
_PRIORITY_THREAD_NAME_PREFIXES: tuple[str, ...] = (
    "MainThread",
    "resolver-cycle-work",
    "pump-ladder-body",
    "pump-ladder-scan",
    "pump-ladder-fetch",
    "score-snap-write",
    "snap-score",
    "daily-pick-work",
    "daily-pick-tick",
    "dpick-score",
    "hour-pick-work",
    "hour-pick-tick",
    "desk-snapshot-work",
    "live-subnets-sync",
    "rss-heartbeat",
)


def _thread_priority(thread: object) -> int:
    """Rank known heavy-worker and main threads ahead of generic pool threads."""
    try:
        name = str(getattr(thread, "name", "") or "")
    except Exception:
        return 1
    for prefix in _PRIORITY_THREAD_NAME_PREFIXES:
        if name.startswith(prefix):
            return 0
    return 1


def _sanitize_log_token(value: object, max_len: int = 40) -> str:
    """Make a compact, single-line, delimiter-safe log token."""
    text = str(value or "unnamed")
    cleaned = "".join(
        ch if (32 < ord(ch) < 127 and ch not in (",", "=")) else "_"
        for ch in text
    )
    cleaned = cleaned[:max_len]
    return cleaned or "unnamed"


def _compact_frame_filename(path: object) -> str:
    """Return at most parent/basename (e.g. pump/scheduler.py) without full host paths."""
    if not isinstance(path, str) or not path:
        return "?"
    norm = path.replace("\\", "/").rstrip("/")
    if not norm:
        return "?"
    parts = [part for part in norm.split("/") if part and part != "."]
    if not parts:
        return "?"
    if len(parts) >= 2:
        return f"{parts[-2]}/{parts[-1]}"
    return parts[-1]


def _format_thread_frames(
    max_threads: Optional[int] = None,
    max_chars: Optional[int] = None,
) -> str:
    """Format live thread names and top frames for rss-heartbeat without raising."""
    if max_threads is None:
        max_threads = _MAX_HEARTBEAT_THREADS
    if max_chars is None:
        max_chars = _MAX_HEARTBEAT_THREAD_FRAMES_CHARS
    frames = None
    try:
        threads = list(threading.enumerate())
    except Exception:
        return "unavailable"
    try:
        frames = sys._current_frames()
    except Exception:
        return "unavailable"

    try:
        total = len(threads)
        if total == 0:
            return "none"
        threads.sort(key=_thread_priority)
        cap_threads = max(0, max_threads)
        cap_chars = max(0, max_chars)
        entries: list[str] = []
        used_chars = 0
        omitted = 0

        for idx, thread in enumerate(threads):
            if len(entries) >= cap_threads:
                omitted = total - idx
                break
            try:
                tname = _sanitize_log_token(getattr(thread, "name", None))
                ident = getattr(thread, "ident", None)
            except Exception:
                tname = "unnamed"
                ident = None

            if ident is None:
                loc = "no_ident"
            else:
                frame = frames.get(ident)
                if frame is None:
                    loc = "no_frame"
                else:
                    try:
                        code = frame.f_code
                        filename = _sanitize_log_token(
                            _compact_frame_filename(code.co_filename),
                            max_len=60,
                        )
                        lineno = int(frame.f_lineno)
                        funcname = _sanitize_log_token(code.co_name or "?", max_len=40)
                        loc = f"{filename}:{lineno}:{funcname}"
                    except Exception:
                        loc = "frame_error"
                    finally:
                        del frame

            entry = f"{tname}={loc}"
            sep = 1 if entries else 0
            remaining_after = total - (idx + 1)
            suffix_reserve = len(f",+{remaining_after}_more") if remaining_after > 0 else 0
            if used_chars + sep + len(entry) + suffix_reserve > cap_chars:
                omitted = total - idx
                break
            entries.append(entry)
            used_chars += sep + len(entry)

        if omitted > 0:
            more_token = f"+{omitted}_more"
            sep = 1 if entries else 0
            if used_chars + sep + len(more_token) <= cap_chars:
                entries.append(more_token)
            elif not entries:
                return more_token[:cap_chars] if cap_chars > 0 else ""

        result = ",".join(entries)
        return result[:cap_chars] if len(result) > cap_chars else result
    except Exception:
        return "unavailable"
    finally:
        if isinstance(frames, dict):
            frames.clear()
        del frames


def log_memory_snapshot(label: str) -> None:
    rss = read_rss_kb()
    rss_str = "unknown" if rss is None else str(rss)
    try:
        thread_count: int | str = threading.active_count()
    except Exception:
        thread_count = "unknown"
    thread_frames = _format_thread_frames()
    logger.info(
        "%s pid=%s rss_kb=%s threads=%s thread_frames=%s",
        label,
        os.getpid(),
        rss_str,
        thread_count,
        thread_frames,
    )


# Exact names emitted by the whole-job scopes: pick_scheduler.py heavy_job_rss_scope("daily_pick_scheduler")
# and pump/scheduler.py log_heavy_job_rss("pump_ladder_scan", ...). Sub-stage names such as
# "daily_pick_scheduler:market_context" must NOT match (exact set membership, no prefix match).
_TRIM_AFTER_JOBS = frozenset({"daily_pick_scheduler", "pump_ladder_scan"})


def _read_mallinfo2() -> str:
    """glibc mallinfo2 in KB (arena=brk heap, hblkhd=mmap'd, uordblks=in use, fordblks=free, keepcost=main-arena top chunk only).

    Tells allocator fragmentation (fordblks large) apart from a live object graph (uordblks large).
    mi_keep_main_kb is glibc keepcost: the MAIN arena's top chunk only. It is NOT total trimmable memory
    (other arenas' free tops are not included), so do not read it as "what malloc_trim could return".
    "unknown" on non-glibc, glibc < 2.33 (no mallinfo2) or any ctypes failure.
    """
    try:
        import ctypes

        names = (
            "arena", "ordblks", "smblks", "hblks", "hblkhd",
            "usmblks", "fsmblks", "uordblks", "fordblks", "keepcost",
        )  # fmt: skip

        class _MallInfo2(ctypes.Structure):
            _fields_ = [(n, ctypes.c_size_t) for n in names]

        fn = ctypes.CDLL("libc.so.6").mallinfo2
        fn.restype = _MallInfo2
        mi = fn()
        kb = {n: getattr(mi, n) // 1024 for n in ("arena", "hblkhd", "uordblks", "fordblks", "keepcost")}
        return (
            f"mi_arena_kb={kb['arena']} mi_hblkhd_kb={kb['hblkhd']} mi_uord_kb={kb['uordblks']} "
            f"mi_ford_kb={kb['fordblks']} mi_keep_main_kb={kb['keepcost']}"
        )
    except Exception:
        return "mi_arena_kb=unknown mi_hblkhd_kb=unknown mi_uord_kb=unknown mi_ford_kb=unknown mi_keep_main_kb=unknown"


def _read_mem_breakdown() -> str:
    """End-of-job fields: anon RSS, file-backed PSS, whole-read time (breakdown_ms), thread count, gc counts, glibc mallinfo2, arena cap."""
    # anon_kb is resident anonymous memory (RSS basis). pss_file_kb is Pss_File: the proportional-share
    # of file-backed pages (shared file mappings are prorated), so it is NOT file RSS and is not
    # directly additive with rss_kb.
    parts = []
    t0 = time.perf_counter()
    try:
        with open("/proc/self/smaps_rollup", encoding="utf-8") as handle:
            kb = {
                ln.split(":")[0]: ln.split()[1] for ln in handle if ":" in ln and len(ln.split()) >= 2
            }
        parts.append(f"anon_kb={kb['Anonymous']} pss_file_kb={kb['Pss_File']}")
    except (OSError, KeyError, IndexError, ValueError):  # ValueError incl. UnicodeDecodeError
        parts.append("anon_kb=unknown pss_file_kb=unknown")
    import gc

    parts.append(f"threads={threading.active_count()} gc={'/'.join(map(str, gc.get_count()))}")
    parts.append(_read_mallinfo2())
    # breakdown_ms wraps the WHOLE memory read (smaps_rollup + gc + mallinfo2), so slow reads are visible.
    parts.append(f"breakdown_ms={(time.perf_counter() - t0) * 1000.0:.2f}")
    parts.append(f"arena_max={os.environ.get('MALLOC_ARENA_MAX') or 'unset'}")
    return " ".join(parts)


def _maybe_malloc_trim(name: str) -> None:
    """Env-flagged malloc_trim(0) after the daily pick / pump scan; logs RSS before and after."""
    flag = os.environ.get("MEMORY_MALLOC_TRIM_AFTER_JOBS", "").lower()
    if name not in _TRIM_AFTER_JOBS or flag not in ("1", "true", "yes", "on"):
        return
    try:
        import ctypes

        trim = ctypes.CDLL("libc.so.6").malloc_trim  # glibc only; AttributeError/OSError elsewhere
    except (OSError, AttributeError):
        logger.info("malloc_trim name=%s unavailable (non-glibc)", name)
        return
    before = read_rss_kb()
    released = trim(0)
    logger.info(
        "malloc_trim name=%s rss_before_kb=%s rss_after_kb=%s released=%s",
        name,
        before,
        read_rss_kb(),
        released,
    )


def log_heavy_job_rss(
    name: str,
    phase: str,
    *,
    started_at: Optional[float] = None,
    process_uptime_s: Optional[float] = None,
) -> None:
    """RSS bookends for heavy jobs (#1538 observability)."""
    try:
        from internal.run_mode import get_run_mode

        run_mode = get_run_mode()
        pid = os.getpid()
        rss = read_rss_kb()
        if phase == "milestone" and process_uptime_s is None:
            process_uptime_s = process_uptime_seconds()
        held_ms = 0.0
        if phase == "end" and started_at is not None:
            held_ms = (time.perf_counter() - started_at) * 1000.0
        msg = (
            f"heavy_job_rss name={name} phase={phase} run_mode={run_mode} pid={pid} "
            f"rss_kb={'unknown' if rss is None else rss} held_ms={held_ms:.1f}"
        )
        if process_uptime_s is not None:
            msg += f" process_uptime_s={process_uptime_s:.3f}"
        if phase == "end":
            msg += " " + _read_mem_breakdown()
        logger.info(msg)
        if phase == "end":
            _maybe_malloc_trim(name)
    except Exception as exc:
        logger.debug("heavy_job_rss log failed: %s", exc)


@contextmanager
def heavy_job_rss_scope(name: str) -> Iterator[None]:
    """RSS start/end bookends around a block; the end line is logged even if the block raises."""
    t0 = time.perf_counter()
    log_heavy_job_rss(name, "start")
    try:
        yield
    finally:
        log_heavy_job_rss(name, "end", started_at=t0)


def _rss_heartbeat_label() -> str:
    if os.environ.get("LIVE_SUBNETS_FETCH_CHILD") == "1":
        return "rss-heartbeat role=live_subnets_fetch_child"
    from internal.run_mode import get_run_mode

    return f"rss-heartbeat run_mode={get_run_mode()}"


def start_rss_heartbeat(interval_seconds: float = 120.0) -> None:
    global _HEARTBEAT_STARTED
    if _HEARTBEAT_STARTED:
        return
    if interval_seconds <= 0:
        return
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("CI"):
        return
    label = _rss_heartbeat_label()

    def _loop() -> None:
        while True:
            log_memory_snapshot(label)
            time.sleep(interval_seconds)

    _HEARTBEAT_STARTED = True
    threading.Thread(target=_loop, daemon=True, name="rss-heartbeat").start()
