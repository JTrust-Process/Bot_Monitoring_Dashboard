"""Run from the dashboard root. Only fake database results are supplied."""
import os,runpy,sys,unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock
d=runpy.run_path(str(Path(__file__).with_name('test_reliability.py')))
now,h=d['NOW'],d['h']
direct,configs=h.check_bot,[c for c in h.BOTS if c.name in ('Stock','Crypto')]

class Status(d['Offline']):
    def read(self,cfg,status,age=1,errors=0,stuck=0):
        os.environ.update({cfg.supabase_url_env:'mock://db',cfg.supabase_key_env:'fixture'})
        q=Mock()
        q.select.return_value=q.order.return_value=q.limit.return_value=q
        q.eq.return_value=q.lt.return_value=q.gte.return_value=q
        row={cfg.runs_started_col:(now-timedelta(minutes=age)).isoformat()}
        if status is not None:
            row[cfg.runs_status_col]=status
        q.execute.side_effect=[NS(data=[row]),NS(count=stuck),NS(count=errors)]
        h.create_client.return_value=NS(table=lambda name:q)
        result=direct(cfg,now)
        self.assertEqual(q.execute.call_count,3)
        return result.status

    def test_outcomes(self):
        self.assertEqual(len(configs),2)
        for cfg in configs:
            for status,want in [('failed','down'),('timeout','down'),('warning','degraded'),
                                ('success','healthy'),('running','degraded'),(None,'degraded'),
                                ('','degraded'),(['bad'],'degraded'),('unknown','degraded')]:
                with self.subTest(cfg=cfg.name,status=status):
                    self.assertEqual(self.read(cfg,status),want)
    def test_crypto(self):
        cfg=next(c for c in configs if c.name=='Crypto')
        self.assertEqual(self.read(cfg,'completed'),'healthy')
        self.assertEqual(self.read(cfg,'error'),'down')
    def test_stale(self):
        for cfg in configs:
            for status in ('warning','success',None,'failed'):
                self.assertEqual(self.read(cfg,status,cfg.expected_minutes*3),'down')
            self.assertEqual(self.read(cfg,'success',cfg.expected_minutes+1),'degraded')
            self.assertEqual(self.read(cfg,'success',stuck=1),'down')
    def test_recovery(self):
        for c in configs:
            self.assertEqual([self.read(c,x) for x in ('failed','timeout','success')],['down','down','healthy'])
    def test_old_interface(self):
        self.assertEqual(self.read(self.cfg,None),'healthy')
if __name__=='__main__':
    unittest.main(verbosity=2)
