"""Hold a task-scoped Windows system-awake request until a fixed UTC deadline."""
import argparse
import ctypes
from datetime import datetime,timezone
import os
import time


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--until',required=True);args=p.parse_args()
    deadline=datetime.fromisoformat(args.until).astimezone(timezone.utc)
    if os.name!='nt':raise RuntimeError('Windows-only helper')
    set_state=ctypes.windll.kernel32.SetThreadExecutionState
    set_state.argtypes=[ctypes.c_uint];set_state.restype=ctypes.c_uint
    if not set_state(0x80000001):raise RuntimeError('Could not establish system-awake request')
    try:
        print('Launch system-awake request active until '+deadline.isoformat(),flush=True)
        while datetime.now(timezone.utc)<deadline:
            time.sleep(min(30,max(0,(deadline-datetime.now(timezone.utc)).total_seconds())))
    finally:
        set_state(0x80000000)


if __name__=='__main__':main()
