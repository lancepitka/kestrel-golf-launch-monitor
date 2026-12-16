"""Worker processes end when the program that started them is stopped the hard way
(a closed terminal, Task Manager, another program's terminate()), and leave a Ctrl+C in
the terminal to that program."""

import os
import signal
import subprocess
import sys
import time
from concurrent.futures import CancelledError, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool

import pytest

from kestrel.protocol import workers

# A stand-in for kestrel-service: it starts the analysis workers the way the service
# does, says who they are, and then just stays.
PROGRAM = """
import os, time
from kestrel.analysis.service import _warm, start_workers

if __name__ == "__main__":
    pool = start_workers(2)
    workers = sorted(set(pool.map(_warm, range(16))))
    print(os.getpid(), *workers, flush=True)
    time.sleep(120)
"""


def alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        kernel = ctypes.windll.kernel32
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return False
        ended = kernel.WaitForSingleObject(handle, 0) == 0
        kernel.CloseHandle(handle)
        return not ended
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # one that has ended but not been collected yet still has its number
        with open(f"/proc/{pid}/stat") as stat:
            return stat.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        pass
    # Nothing to read: this system has no /proc, or the process was collected between
    # the two looks. Looking again tells which.
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def kill(pid: int) -> None:
    """Stop one process at once, with no chance to tidy up, and none of its children."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], check=False, capture_output=True)
    else:
        os.kill(pid, signal.SIGKILL)


def test_analysis_workers_end_when_the_service_is_killed():
    child = subprocess.Popen([sys.executable, "-c", PROGRAM], stdout=subprocess.PIPE, text=True)
    workers: list[int] = []
    try:
        # The program's own number, which is not the child's where Python is started
        # through a launcher, then its workers'.
        parent, *workers = (int(word) for word in child.stdout.readline().split())
        assert workers and all(alive(pid) for pid in workers)

        kill(parent)
        deadline = time.monotonic() + 20.0
        while any(alive(pid) for pid in workers) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert [pid for pid in workers if alive(pid)] == []
    finally:
        child.kill()
        child.wait(10)
        child.stdout.close()
        for pid in workers:
            if alive(pid):
                kill(pid)


def test_analysis_workers_leave_ctrl_c_to_the_service():
    """A Ctrl+C in the service's terminal reaches every worker too. One that acted on
    it would die with a traceback of its own, or fail the shot it was measuring."""
    from kestrel.analysis.service import start_workers

    pool = start_workers(2)
    try:
        for _ in range(8):  # whichever worker takes it
            assert pool.submit(signal.getsignal, signal.SIGINT).result(60) == signal.SIG_IGN
    finally:
        pool.shutdown(cancel_futures=True)


def test_the_simulators_render_process_leaves_ctrl_c_to_the_daemon():
    from kestrel.sim.backend import open_hardware
    from kestrel.sim.config import SimConfig
    from kestrel.sim.world import RealClock

    cfg = SimConfig()
    cfg.session.kind = "empty"
    hardware = open_hardware(cfg, clock=RealClock())
    try:
        render = hardware.world._workers
        assert render is not None  # a real-time rig renders in a process of its own
        assert render.submit(signal.getsignal, signal.SIGINT).result(60) == signal.SIG_IGN
    finally:
        hardware.close()
    assert hardware.world._workers is None


def test_a_pool_is_stopped_without_waiting_for_the_job_in_hand():
    pool = ProcessPoolExecutor(max_workers=1, initializer=workers.quiet_worker)
    worker = pool.submit(os.getpid).result(60)
    try:
        job = pool.submit(time.sleep, 120)  # a render that would take two minutes more
        deadline = time.monotonic() + 30.0
        while not job.running() and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.3)  # the worker has it
        began = time.monotonic()
        workers.stop_now(pool)
        assert time.monotonic() - began < 5.0  # it does not wait
        with pytest.raises((BrokenProcessPool, CancelledError)):
            job.result(30)
        deadline = time.monotonic() + 20.0
        while alive(worker) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not alive(worker)
    finally:
        if alive(worker):
            kill(worker)
