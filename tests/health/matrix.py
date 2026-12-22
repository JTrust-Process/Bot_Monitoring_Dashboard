"""Only extracted functions, no vendored entry points or external access."""
import ast,sys
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock,patch
root=Path(sys.argv[1])
def extract(path,names,**env):
    tree=ast.parse((root/path).read_text())
    tree.body=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names]
    exec(compile('from __future__ import annotations\n'+ast.unparse(tree),path,'exec'),env)
    return NS(**env)
for bot,sub in [('stock_momentum_v1','league_status.py'),('crypto_ema_atr_v1','crypto_bot/league/league_status.py')]:
    path='bots/'+bot+'/'
    for status,code,want in [('success',0,0),('success',None,0),('success','error',1),('success',1,1),('warning',0,'warning'),('timeout',0,1),('failed',0,1),(None,0,1),('invalid',0,1)]:
        post=Mock()
        mod=extract(path+sub,['heartbeat','end_run'],_config=lambda:dict(bot_id=bot),
                    _post=post,_now_iso=lambda:'2026-12-16T16:00:00Z',_current_run_id=None)
        original=mod.end_run
        def stub(*args,**kwargs):
            if status:
                mod.end_run(None,status=status)
            raise SystemExit(code)
        wrapper=extract(path+'main.py',['run_cycle','_observe_league_end_status','_outcome'],
                        runpy=NS(run_module=stub),traceback=Mock(),print=Mock())
        with patch('importlib.import_module',return_value=mod):
            got=wrapper.run_cycle()
        assert got==want and original is mod.end_run
        assert post.call_count==int(bool(status))
        row=post.call_args.args[2][0].get('last_run_status') if status else None
        assert row==(('warning' if status=='invalid' else status))
        print(bot,status,repr(code),'wrapper',got,'heartbeat',row)
