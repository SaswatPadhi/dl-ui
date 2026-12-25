"""Has a program run on some of this machine's processors alone, then becomes it: a Firefox that
says it has four is as fast as one that does. ``hold.py 0,2,5,6 PROGRAM...``"""

import os
import sys

os.sched_setaffinity(0, map(int, sys.argv[1].split(",")))
os.execvp(sys.argv[2], sys.argv[2:])
