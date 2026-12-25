"""Has a program run on some of this machine's processors alone, then becomes it: a Firefox that
says it has four is as fast as one that does. ``hold.py 0,2,5,6 PROGRAM...``

What its processes start stays under it, whatever becomes of those between, so that it's found
as the run is wiped (``browser.adopt``)."""

import ctypes
import os
import sys

ctypes.CDLL(None).prctl(36, 1)  # PR_SET_CHILD_SUBREAPER (kept as it becomes the program)
os.sched_setaffinity(0, map(int, sys.argv[1].split(",")))
os.execvp(sys.argv[2], sys.argv[2:])
