"""Run P0 offline audit/replay; private source and reports never enter Git."""
import argparse
import json
import os
import sys
from pathlib import Path

os.environ['RENTAL_AUTONOMOUS_ENABLED']='false'  # Explicit historical/manual contract replay.
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--archive',type=Path,default=ROOT/'instance/preview-test-knowledge/landlord-replies.sqlite3')
    args=parser.parse_args()
    def no_network(event,values):
        if event=='socket.connect':raise RuntimeError('P0 offline execution forbids all network access')
    sys.addaudithook(no_network)
    from email_system.history_p0 import run,write_review_pack
    directory=args.archive.resolve().parent/'acceptance'
    result=run(args.archive,directory/'annotations.json')
    directory.mkdir(parents=True,exist_ok=True)
    temporary=directory/'p0-report.json.tmp';temporary.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    os.replace(temporary,directory/'p0-report.json')
    write_review_pack(result,args.archive,directory)
    print(json.dumps({'offline_pass':result['offline_pass'],'annotation_errors':result['annotation_errors'],
        'single_turn':{k:v for k,v in result.get('single_turn',{}).items() if k!='results'},
        'multi_turn':{k:v for k,v in result.get('multi_turn',{}).items() if k!='results'},
        'model_evaluation':result['model_evaluation'],'source_unchanged':result['source_unchanged']}))
    return 0 if result['offline_pass'] else 1


if __name__=='__main__':raise SystemExit(main())
