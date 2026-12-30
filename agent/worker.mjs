// JSONL transport. stdout is protocol-only; credentials never enter persisted events.
import readline from 'node:readline';
import {PcbSession,createModels,describeModels,ensureAgentDir} from './runtime.mjs';
const send=message=>process.stdout.write(JSON.stringify(message)+'\n');
console.log=(...args)=>console.error(...args);
const pending=new Map(),sessions=new Map();
let active=null,sequence=0;

function rpc(run,name,args,id,signal) {
  signal?.throwIfAborted();
  return new Promise((resolve,reject)=>{
    const requestId=`${run}:${++sequence}`;
    // A submitted write must return its real result even if cancellation arrives.
    const timeout=setTimeout(()=>{
      pending.delete(requestId);
      const reason='工作台响应超时；若已提交 PCB 修改，请核对画布，勿重复执行。';
      if(active?.runId===run)void active.session?.abort(reason);
      reject(new Error(reason));
    },name==='workflow_check'?1800000:name==='ui_dialog'?300000:name==='show_editor'?90000:['run_erc','run_drc','export_artifacts'].includes(name)?210000:30000);
    pending.set(requestId,{resolve,reject,timeout});
    send({type:'tool_request',runId:run,requestId,toolCallId:id,name,args});
  });
}

async function start(message) {
  const {runId,projectId,settings,text,transcript,cwd,workspace}=message;
  if(active) {send({type:'run_end',runId,status:'failed',notice:'已有任务正在运行。'});return;}
  try {
    active={runId,projectId,session:null,stopRequested:false};
    if(message.type==='catalog') {
      const runtime=await createModels(ensureAgentDir(workspace),settings);
      send({type:'run_end',runId,projectId,status:'completed',info:describeModels(runtime)});return;
    }
    let entry=sessions.get(projectId);
    const signature=JSON.stringify({settings,cwd,workspace});
    if(!entry || entry.signature!==signature) {
      if(entry) await entry.session.dispose();
      const session=await PcbSession.create({projectId,settings,transcript,cwd,workspace,
        callTool:(...args)=>rpc(active.runId,...args),
        askUi:args=>rpc(active.runId,'ui_dialog',args,'ui'),
        emit:event=>{if(active?.projectId===projectId)send({...event,runId:active.runId,projectId});},
      });
      entry={session,signature};sessions.set(projectId,entry);
    }
    const {stopRequested,stopReason}=active;
    active={runId,projectId,session:entry.session};
    if(stopRequested){send({type:'run_end',runId,projectId,status:stopReason?'failed':'stopped',notice:stopReason || '任务已在初始化期间停止。'});return;}
    if(message.type==='inspect') {
      if(message.reload) await entry.session.session.reload();
      send({type:'run_end',runId,projectId,status:'completed',info:entry.session.describe()});return;
    }
    send({type:'run_start',runId,projectId});
    const showEditor=message.presentEditors ? role=>rpc(runId,'show_editor',{role},'view') : undefined;
    const result=await entry.session.run(text,showEditor);
    send({type:'run_end',runId,projectId,...result});
  } catch(error) {
    send({type:'run_end',runId,projectId,status:'failed',notice:error.message});
  } finally {active=null;}
}

const input=readline.createInterface({input:process.stdin,crlfDelay:Infinity});
input.on('line',async line=>{
  let m;
  try {
    m=JSON.parse(line);
    if(m.type==='run'||m.type==='inspect'||m.type==='catalog') {void start(m);return;}
    if(m.type==='forget_project') {
      if(active?.projectId===m.projectId) throw new Error('工程任务仍在退出。');
      const entry=sessions.get(m.projectId);
      if(entry) {await entry.session.dispose();sessions.delete(m.projectId);}
      send({type:'project_forgotten',controlId:m.controlId});return;
    }
    if(m.type==='tool_result') {
      const p=pending.get(m.requestId);if(!p)return;
      pending.delete(m.requestId);clearTimeout(p.timeout);
      m.error ? p.reject(new Error(m.error)) : p.resolve(m.result);return;
    }
    if(m.type==='abort') {if(active?.runId===m.runId){active.stopRequested=true;active.stopReason ||= m.reason;await active.session?.abort(m.reason);}return;}
    if(m.type==='steer') {
      if(active?.runId!==m.runId) throw new Error('任务已结束，请重新发送补充要求。');
      if(!active.session) throw new Error('Agent 尚在启动，请稍后追加要求。');
      await active.session.steer(m.text,m.queued);
      send({type:'control_ack',runId:m.runId,controlId:m.controlId,text:m.text,queued:m.queued});return;
    }
  } catch(error) {send({type:'control_error',controlId:m?.controlId,runId:m?.runId,notice:error.message});}
});
input.on('close',async()=>{
  for(const p of pending.values()){clearTimeout(p.timeout);p.reject(new Error('工作台已关闭。'));}
  pending.clear();
  await Promise.allSettled([...sessions.values()].map(e=>e.session.dispose()));
  process.exit(0);
});
send({type:'ready',protocol:2,engine:'pi-coding-agent',version:'1.5.2'});
