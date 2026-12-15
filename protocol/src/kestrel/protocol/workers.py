"""Worker processes that do not outlive the program that started them.

Not part of any wire format: a helper shared by the packages that start worker
processes (the analysis service's ball fitters, the simulator's renderer).

A process pool's workers keep running when their parent is stopped the hard way: a
closed terminal, Task Manager, another program's terminate(). Each worker holds the
far end of the pool's queue open, so none of them ever sees it close, and they wait
for work for ever, each with NumPy and OpenCV loaded.
"""

import multiprocessing
import os
import threading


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
