"""Open a verified recovery copy locally. It cannot run mail/model/webhook automation."""
import argparse
import json
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('directory',type=Path);parser.add_argument('--port',type=int,default=8021)
    args=parser.parse_args();root=args.directory.resolve()
    config=json.loads((root/'recovery-config.json').read_text(encoding='utf-8'))
    config.update(TESTING=True,DATABASE=str(root/'instance/mailhub.sqlite3'),DATABASE_URL='',QUEUE_BACKEND='thread',
                  RENTAL_OPERATING_MODE='recovery',START_WORKER=False,AUTO_REPLY_ENABLED=False,FEISHU_WEBHOOK_URL='',LLM_API_KEY='',
                  LANDLORD_TEST_DATABASE=str(root/'test-knowledge/landlord-replies.sqlite3'),RENTAL_TRIAL_DATABASE=str(root/'local-trial/reviews.sqlite3'))
    from asgi import create_app
    import uvicorn
    uvicorn.run(create_app(config),host='127.0.0.1',port=args.port)
