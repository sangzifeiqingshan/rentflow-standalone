"""Stage only Git-visible source and the built frontend, with fresh private P2 settings."""
import json
import secrets
import shutil
import subprocess
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]

if __name__=='__main__':
    output=ROOT/'artifacts/p2-testing';context=output/'image-context';context.mkdir(parents=True,exist_ok=True)
    if not (ROOT/'frontend/dist/index.html').is_file():raise RuntimeError('Build frontend before staging the local image')
    files=subprocess.check_output(['git','ls-files','--cached','--others','--exclude-standard','-z'],cwd=ROOT).decode('utf-8').split('\0')
    count=0
    for name in files:
        if not name:continue
        path=Path(name)
        if path.parts[0] in {'instance','artifacts','data','exports','.git'} or name.startswith('.env') and name!='.env.example':raise RuntimeError('Private files must not enter the build context')
        source=ROOT/path
        if not source.is_file() or source.is_symlink():continue
        target=context/path;target.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(source,target);count+=1
    shutil.copytree(ROOT/'frontend/dist',context/'frontend/dist',dirs_exist_ok=True)
    (context/'.dockerignore').write_text('.git\n.env\n.env.*\ninstance\nartifacts\nfrontend/node_modules\n',encoding='utf-8')
    environment=output/'local.env'
    common=Path(subprocess.check_output(['git','rev-parse','--path-format=absolute','--git-common-dir'],cwd=ROOT,text=True).strip()).parent
    existing_environment=common/'artifacts/p2-testing/local.env'
    if not environment.exists() and existing_environment.resolve()!=environment.resolve() and existing_environment.exists():
        # The fixed isolated Compose project may already own persistent volumes.
        # Reuse only its own settings, never production .env or credentials.
        shutil.copy2(existing_environment,environment)
    if not environment.exists():environment.write_text('P2_POSTGRES_PASSWORD='+secrets.token_hex(16)+'\nP2_API_PORT=18020\n',encoding='utf-8')
    print(json.dumps({'staged_source_files':count,'frontend_bundle_present':True,'private_data_included':False}))
