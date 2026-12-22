"""Run from isolated dashboard root, passing the League root and dashboard harness."""
import ast, os, runpy, sys, unittest
from pathlib import Path
from types import SimpleNamespace as NS
from datetime import timedelta
from unittest.mock import Mock
league=Path(sys.argv[1])
d=runpy.run_path(sys.argv[2])
now=d['NOW']
h=d['h']
etf='etf_rotation_v1'

direct=h.check_bot
configs=h.BOTS
class Bridge(d['Offline']):
    def emit(self,bot,status,offset=0):
        path={etf:'league_core/status.py','stock_momentum_v1':'bots/stock_momentum_v1/league_status.py',
              'crypto_ema_atr_v1':'bots/crypto_ema_atr_v1/crypto_bot/league/league_status.py'}[bot]
        tree=ast.parse((league/path).read_text())
        tree.body=[x for x in tree.body if isinstance(x,ast.FunctionDef) and x.name in ('heartbeat','end_run','start_run')]
        put=Mock()
        env=dict(_config=lambda:dict(bot_id=bot),os=NS(environ={},getenv=lambda k:None),_current_run_id=None,
                 _post=put,_now_iso=lambda:(now+timedelta(minutes=offset)).isoformat())
        exec(compile('from __future__ import annotations\n'+ast.unparse(tree),path,'exec'),env)
        if status == 'running':
            env['uuid'] = NS(uuid4=lambda: 'fixture')
            env['start_run']()
            self.assertEqual(put.call_count, 2)
        else:
            env['end_run'](None,status)
            put.assert_called_once()
        self.assertEqual(put.call_args.args[1],'bot_status')
        row=put.call_args.args[2][0]
        self.assertEqual(row['last_run_status'],status if status!='invalid' else 'warning')
        self.registry=[dict(bot_id=bot,status='active',expected_cadence_minutes=60)]
        self.statuses=[row]
        return h.check_league_bots(now)
    def test_emitted_active_cycle(self):
        self.check.return_value = d['status'](state='healthy')
        for label in ('success', 'running', 'running', 'success'):
            self.emit(etf, label)
            self.assertEqual(h.main(), 0)
        self.post.assert_not_called()

    def test_etf(self):
        for status,want in [('success','healthy'),('warning','degraded'),('failed','down'),
                             ('timeout','down'),('invalid','degraded')]:
            result=self.emit(etf,status)
            self.assertEqual((result.outcome,result.bots[0].status),('success',want))
    def test_skipped(self):
        for bot in ('stock_momentum_v1','crypto_ema_atr_v1'):
            for status in ('failed','timeout','warning','success'):
                self.assertEqual(self.emit(bot,status).bots,[])
    def test_partial(self):
        self.emit(etf,'failed')
        self.registry.append(dict(bot_id='missing'))
        result=h.check_league_bots(now)
        self.assertEqual((result.outcome,result.bots[0].status),('partial','down'))
    def test_skew_difference(self):
        self.assertEqual(self.emit(etf,'success',5).bots[0].status,'degraded')
        self.assertEqual(self.emit(etf,'failed',5).bots[0].status,'down')
    def test_offhours(self):
        self.emit(etf,'failed')
        self.assertEqual(h.check_league_bots(now+timedelta(hours=12)).bots[0].status,'muted')
    def test_dedicated(self):
        for cfg in configs:
            if cfg.name not in ('Crypto','Stock'):
                continue
            os.environ.update({cfg.supabase_url_env:'mock://db',cfg.supabase_key_env:'fixture'})
            for status in ('success','failed','timeout'):
                query=Mock()
                query.select.return_value=query.order.return_value=query.limit.return_value=query
                query.eq.return_value=query.lt.return_value=query.gte.return_value=query
                query.execute.return_value=NS(data=[{cfg.runs_started_col:now.isoformat(),cfg.runs_status_col:status}],count=0)
                h.create_client.return_value=NS(table=lambda name:query)
                result=direct(cfg,now)
                print(cfg.name,status,result.status,query.execute.call_count)
                self.assertEqual(query.execute.call_count,3)
                self.assertEqual(result.status,'healthy' if status=='success' else 'down')
    def test_skew_matrix(self):
        for age in (0,10):
            for status,want in [('success','degraded' if age else 'healthy'),('warning','degraded'),('timeout','down'),('failed','down')]:
                self.assertEqual(self.emit(etf,status,age).bots[0].status,want)
unittest.main(argv=['bridge'],verbosity=2)
