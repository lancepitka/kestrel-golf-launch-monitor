"""What kestrel.exe runs: PyInstaller's entry script (see kestrel.spec)."""

import multiprocessing
import os
import sys

if __name__ == "__main__":
    # A windowed program has no console, and its output streams are None. Give prints
    # somewhere to go, here and in the analysis workers.
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w"))  # noqa: SIM115
    # The analysis workers are this same program started again: this runs them.
    multiprocessing.freeze_support()

    from kestrel.analysis.app import main

    sys.exit(main())
