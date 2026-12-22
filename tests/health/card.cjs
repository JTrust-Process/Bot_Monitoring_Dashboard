const fs=require('fs'),vm=require('vm'),src=fs.readFileSync('dashboard/components/HealthDashboard.jsx','utf8')
const path='dashboard/run-status.json'
const ctx={rules:fs.existsSync(path)?JSON.parse(fs.readFileSync(path)):null,ERRORS_6H_DEGRADED:2,ERRORS_6H_DOWN:5,STUCK_RUN_MINUTES:60,inActiveWindow:()=>true,inMarketHours:()=>true}
vm.runInNewContext(src.slice(src.indexOf('function deriveStatus'),src.indexOf('const STATUS_VAR')),ctx)
let failures=0
for(const name of ['Crypto','Stock']){
const bot={name,expectedMinutes:45,cols:{runStarted:'ts',errorTs:'err'}}
for(const [states,expected,age=1] of [[['running','success'],'ok'],[['running','running','timeout'],'bad'],[['in_progress','warning'],'warn'],[['completed'],name==='Crypto'?'ok':'warn'],[['bogus'],'warn'],[['failed'],'bad'],[['error'],'bad'],[['timeout'],'bad'],[['warning'],'warn'],[[null],'warn'],[['running','failed'],'bad'],[['started','timeout'],'bad'],[['running'],'warn'],[['success'],'ok'],[['success'],'bad',120],[['success'],'warn',-120]]){
const r=ctx.deriveStatus(bot,states.map((status,i)=>({status,ts:new Date(Date.now()-(age+i)*60000).toISOString()})),[],{stuckCount:0})
console.log(name,states,r.status,expected)
if(r.status!==expected)failures++
}}
process.exitCode=failures?1:0
