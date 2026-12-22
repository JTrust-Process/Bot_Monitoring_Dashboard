import sys,runpy,json,unittest,os
from unittest.mock import Mock
from pathlib import Path
from datetime import timedelta
from types import SimpleNamespace as NS
here=Path(__file__).parent
d=runpy.run_path(str(here/'test_reliability.py'))
h,N=d['h'],d['NOW']
check,cfgs=h.check_bot,h.BOTS
class Cases(d['Offline']):
    def read(self,states,age=1,count=0,idx=0):
        c=cfgs[idx]
        os.environ.update({c.supabase_url_env:'mock://local',c.supabase_key_env:'mock'})
        q=Mock()
        q.select.return_value=q.order.return_value=q.limit.return_value=q
        q.eq.return_value=q.lt.return_value=q.gte.return_value=q
        rows=[{c.runs_started_col:(N-timedelta(minutes=age+i)).isoformat(),c.runs_status_col:s} for i,s in enumerate(states)]
        q.execute.side_effect=[NS(data=rows),NS(count=count),NS(count=count)]
        h.create_client.return_value=NS(table=lambda name:q)
        return check(c,N)
    def test_D1(self):
        for label in ('started','running','in_progress','in-progress'):
            for i in range(2):
                with self.subTest(label=label,i=i):
                    self.assertEqual(self.read([label,'running','failed'],idx=i).status,'down')
        self.assertNotEqual(self.read(['running']).status,'healthy')
    def test_D3(self):
        p={'notified_status':'degraded','last_alert_at':N.isoformat()}
        self.assertEqual(h.should_alert(p,self.read(['failed']),N),(True,'alert'))
        p['notified_status']='down'
        self.assertFalse(h.should_alert(p,self.read(['failed']),N)[0])
    def test_D4(self):
        self.registry=[dict(bot_id='fund')]
        for val in (None,'','success?',True,{},[],3,'running','error','started'):
            with self.subTest(val=val):
                self.statuses=[d['row'](last_run_status=val)]
                self.assertNotEqual(h.check_league_bots(N).bots[0].status,'healthy')
        self.statuses=[d['row'](last_run_status='success',health='down')]
        self.assertEqual(h.check_league_bots(N).bots[0].status,'down')
    def test_D5(self):
        self.assertEqual(self.read(['success'],count=None).status,'degraded')
        self.assertEqual(self.read(['failed'],count=None).status,'down')
    def test_D6(self):
        self.assertEqual(self.read(['success'],-4320).status,'degraded')
        self.assertEqual(self.read(['failed'],-4320).status,'down')
    def test_pending_never_recovers(self):
        for label in ('started','running','in_progress'):
            result=self.read([label,'running'])
            prev={'status':'down','notified_status':'down','last_alert_at':N.isoformat()}
            self.assertFalse(h.should_alert(prev,result,N)[0])
            h.retain_failure(result,prev)
            self.assertEqual(result.status,'down')
        self.assertEqual(h.should_alert(prev,self.read(['success']),N),(True,'recovered'))

    def test_delivery(self):
        h.BOTS=[cfgs[0]]
        from unittest.mock import patch
        with patch.object(h,'check_league_bots',return_value=h.LeagueResult('success',[])):
            for seq,ok,total in [(['warning'],True,1),(['failed'],False,2),(['failed'],True,3),
                (['running','failed'],True,3),(['failed'],True,3),(['completed'],True,4),(['completed'],True,4)]:
                self.check.return_value=self.read(seq)
                self.post.return_value=d['response'](204 if ok else 400)
                h.main()
                self.assertEqual(self.post.call_count,total)
if __name__=='__main__':unittest.main(verbosity=2)
