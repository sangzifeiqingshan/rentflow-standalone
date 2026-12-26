"""Verify a backup or restore SQLite into a new paused directory; no mail or Redis replay."""
import argparse
import json
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from email_system.backup_recovery import verify_archive,restore_sqlite

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('archive',type=Path);parser.add_argument('--target',type=Path)
    args=parser.parse_args()
    result=restore_sqlite(args.archive,args.target) if args.target else verify_archive(args.archive)
    print(json.dumps(result))
