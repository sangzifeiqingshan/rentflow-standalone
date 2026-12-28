"""Inspect explicitly chosen .env locally; never print its values or connect."""
import argparse
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from email_system.deployment_readiness import assess


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--config',type=Path,required=True)
    parser.add_argument('--output',type=Path)
    args=parser.parse_args()
    config={}
    for line in args.config.read_text(encoding='utf-8-sig').splitlines():
        text=line.strip()
        if not text or text.startswith('#') or '=' not in text:continue
        key,value=text.removeprefix('export ').split('=',1)
        config[key.strip()]=value.strip().strip('\"\'')
    report=assess(config)
    if args.output:
        args.output.parent.mkdir(parents=True,exist_ok=True)
        args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(report))
    return 0 if report['configuration_complete'] else 2


if __name__=='__main__':raise SystemExit(main())
