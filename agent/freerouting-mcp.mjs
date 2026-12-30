import fs from 'node:fs';
import path from 'node:path';
import {randomUUID} from 'node:crypto';

// The pinned upstream queue has a wall-clock timer for every Python command.
// Routing tools run without that timer; MCP progress keeps client inactivity
// checks alive, and MCP cancellation reaches the running native child.
export function installRoutingLifecycle(server,state,{progressIntervalMs=5000}={}) {
  const dispatch=server.processNextRequest.bind(server);
  server.processNextRequest=()=>{
    const next=server.requestQueue[0]?.request;
    dispatch();
    if(['autoroute','route_kicad_tools'].includes(next?.command) && server.currentRequestHandler?.requestId===next.requestId)
      clearTimeout(server.currentRequestHandler.timeoutHandle);
  };
  const jobs=new Map();
  const directory=path.join(state,'freerouting','jobs');fs.mkdirSync(directory,{recursive:true});
  for(const name of ['autoroute','route_kicad_tools']){
    const routing=server.server._registeredTools[name];
    if(!routing)continue;
    const handler=routing.handler;
    routing.update({callback:async(args,extra)=>{
      const id=randomUUID().replaceAll('-',''),cancelFile=path.join(directory,id+'.cancel');
      const cancel=()=>fs.writeFileSync(cancelFile,'stop');
      let progress=0;
      const report=()=>{
        if(extra._meta?.progressToken===undefined || extra.signal.aborted)return;
        void extra.sendNotification({method:'notifications/progress',params:{progressToken:extra._meta.progressToken,
          progress:++progress,message:'正在自动布线，可随时停止。'}}).catch(()=>{});
      };
      extra.signal.addEventListener('abort',cancel,{once:true});
      if(extra.signal.aborted)cancel();
      const timer=setInterval(report,progressIntervalMs);report();
      const task=Promise.resolve().then(()=>handler({...args,_yolopcbRoutingId:id},extra));
      jobs.set(id,{cancel,task});
      try {return await task;}
      finally {
        clearInterval(timer);extra.signal.removeEventListener('abort',cancel);
        jobs.delete(id);fs.rmSync(cancelFile,{force:true});
      }
    }});
  }
  return async()=>{
    for(const job of jobs.values())job.cancel();
    if(!jobs.size)return;
    let timer;
    try {await Promise.race([Promise.allSettled([...jobs.values()].map(j=>j.task)),
      new Promise(resolve=>{timer=setTimeout(resolve,5000);})]);}
    finally {clearTimeout(timer);}
  };
}
