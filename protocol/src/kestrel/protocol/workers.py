"""Worker processes that stop when, and only when, the program that started them does.

Not part of any wire format: helpers shared by the packages that start worker
processes (the analysis service's ball fitters, the simulator's renderer).

Two things go wrong with a process pool's workers as they come:

  - They keep running when their parent is stopped the hard way: a closed terminal,
    Task Manager, another program's terminate(). Each worker holds the far end of the
    pool's queue open, so none of them ever sees it close, and they wait for work for
    ever, each with NumPy and OpenCV loaded.
  - A Ctrl+C in a terminal goes to every process started from it, the workers too. A
    worker that is waiting for work dies with a traceback of its own. One in the
    middle of a job passes KeyboardInterrupt back as the job's result, and that
    surfaces in whichever thread of the parent was waiting for it.
"""

import multiprocessing
import os
import signal
import threading
from concurrent.futures import ProcessPoolExecutor


def exit_with_parent() -> None:
    """Call in a worker process as it starts: when its parent ends, however it ends,
    the worker ends too."""
    parent = multiprocessing.parent_process()
    if parent is None:
        return  # not a worker

    def watch() -> None:
        parent.join()
        os._exit(1)

    threading.Thread(target=watch, name="exit-with-parent", daemon=True).start()


def ignore_ctrl_c() -> None:
    """Call in a worker process as it starts: Ctrl+C is for its parent to act on. The
    parent stops its workers, and exit_with_parent() covers a parent that cannot."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)


def quiet_worker() -> None:
    """A process pool's initializer: the worker ends with its parent, and not before."""
    ignore_ctrl_c()
    exit_with_parent()


def stop_now(pool: ProcessPoolExecutor) -> None:
    """Shut a pool down without waiting for the jobs its workers are in the middle of.

    shutdown(wait=False) lets a running job finish, and the interpreter waits for it
    on its way out: seconds, for a render. The jobs' results are of no use to a
    program that is stopping, so the workers are ended. Whoever is waiting for a job
    gets BrokenProcessPool.
    """
    # No public way to reach them before Python 3.14, and shutdown() lets go of them.
    processes = list((getattr(pool, "_processes", None) or {}).values())
    pool.shutdown(wait=False, cancel_futures=True)
    for process in processes:
        process.terminate()
