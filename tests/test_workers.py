"""Worker processes end when the program that started them is stopped the hard way
(a closed terminal, Task Manager, another program's terminate())."""

import os
import signal
import subprocess
import sys
import time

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
