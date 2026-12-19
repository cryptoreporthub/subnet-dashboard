import threading
import time

from internal.council import stage_trace
from internal.store import soul_map_io


def test_a_thread_holding_the_soul_map_is_named_in_the_stall(tmp_path):
    soul_path = str(tmp_path / "soul_map.json")
    inside = threading.Event()
    release = threading.Event()

    def mutate(blob):
        inside.set()
        release.wait(timeout=10)

    holder = threading.Thread(
        target=soul_map_io.write_soul_map,
        args=(mutate,),
        kwargs={"path": soul_path},
        name="liveness-writer",
    )
    holder.start()
    try:
        assert inside.wait(timeout=5)
        stall = stage_trace.describe_stall(stage_trace.StageTrace())
    finally:
        release.set()
        holder.join(timeout=10)

    assert "soul_map_io.py" in stall
    # P1 on #1748: the write path was extracted into _mutate_and_persist, so the
    # inner frame is no longer literally "write_soul_map". The behavioral signal
    # is the module, the innermost soul_map_io frame (any one of the write path),
    # and the live thread name — assert those, not the one-time helper name.
    assert " _mutate_and_persist " in stall or " write_soul_map " in stall
    assert "liveness-writer" in stall


def test_every_thread_inside_the_soul_map_is_named_not_just_the_first_few(tmp_path):
    soul_path = str(tmp_path / "soul_map.json")
    inside = threading.Event()
    release = threading.Event()

    def mutate(blob):
        inside.set()
        release.wait(timeout=10)

    holder = threading.Thread(
        target=soul_map_io.write_soul_map,
        args=(mutate,),
        kwargs={"path": soul_path},
        name="soul-map-holder",
    )
    holder.start()
    assert inside.wait(timeout=5)
    waiters = [
        threading.Thread(
            target=soul_map_io.read_soul_map, args=(soul_path,), name=f"soul-map-waiter-{i}"
        )
        for i in range(6)
    ]
    for waiter in waiters:
        waiter.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and len(stage_trace.soul_map_threads()) < 7:
            time.sleep(0.01)
        stall = stage_trace.describe_stall(stage_trace.StageTrace())
    finally:
        release.set()
        holder.join(timeout=10)
        for waiter in waiters:
            waiter.join(timeout=10)

    for name in ["soul-map-holder"] + [f"soul-map-waiter-{i}" for i in range(6)]:
        assert name in stall


def test_the_holder_is_listed_first_so_a_truncated_stall_still_names_it(tmp_path):
    soul_path = str(tmp_path / "soul_map.json")
    inside = threading.Event()
    release = threading.Event()

    def mutate(blob):
        inside.set()
        release.wait(timeout=10)

    holder = threading.Thread(
        target=soul_map_io.write_soul_map,
        args=(mutate,),
        kwargs={"path": soul_path},
        name="the-lock-holder",
    )
    holder.start()
    assert inside.wait(timeout=5)
    waiters = [
        threading.Thread(
            target=soul_map_io.read_soul_map, args=(soul_path,), name=f"a-long-waiter-name-{i}"
        )
        for i in range(8)
    ]
    for waiter in waiters:
        waiter.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and len(stage_trace.soul_map_threads()) < 9:
            time.sleep(0.01)
        stall = stage_trace.describe_stall(stage_trace.StageTrace())
    finally:
        release.set()
        holder.join(timeout=10)
        for waiter in waiters:
            waiter.join(timeout=10)

    assert stall.startswith("soul_map: the-lock-holder")
    assert "the-lock-holder" in stall[:200]


def test_a_stall_without_soul_map_threads_does_not_mention_them():
    stall = stage_trace.describe_stall(stage_trace.StageTrace())

    assert "soul_map_io" not in stall
