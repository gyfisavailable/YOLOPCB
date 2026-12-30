import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {createHash} from 'node:crypto';
import axios from 'axios';
import {obj,str} from '@earendil-works/pi-schema';
import {applicationRoot} from './kicad-mcp.mjs';

export const searchTool = 'mcp__tavily__tavily_search';
export const deepSeekSearch = 'deepseek_web_search';
export const manualTool = 'mcp__anymd__read';

function registerDeepSeekSearch(pi,getKey) {
  pi.registerTool({
    name:deepSeekSearch,label:'搜索厂商资料',description:'用 DeepSeek 原生联网搜索查找原厂资料。已有手册链接或本地文件时直接读手册。',
    parameters:obj({query:str({minLength:1,description:'厂商、料号和要查的资料'})}),
    async execute(_id,{query},signal) {
      const key=await getKey();
      if(!key)throw new Error('请在模型设置中配置 DeepSeek API 密钥。');
      // Keep the server-managed search in one request. Pi owns the surrounding KiCad tool loop.
      const {status,data}=await axios.post('https://api.deepseek.com/chat/completions',{
        model:'deepseek-flash',thinking:{type:'disabled'},tools:[{type:'deepseek_web_search'}],
        messages:[{role:'system',content:'请联网搜索用户指定的资料，优先返回厂商原始数据手册和产品页。'},
          {role:'user',content:query}],
      },{headers:{Authorization:'Bearer '+key},signal,timeout:90000,maxRedirects:0,validateStatus:()=>true});
      if(status!==200)throw new Error('DeepSeek 联网搜索失败（HTTP '+status+'）'+(status===402?'，请检查账户余额。':'。'));
      const message=data.choices?.[0]?.message;
      const sources=new Map();
      const calls=message?.server_tool_calls?.flatMap(step=>step.calls??[])??[];
      const citations=message?.annotations?.map(a=>a.url_citation)??[];
      for(const source of [...calls.flatMap(call=>call.sources??[]),...citations]) {
        if(/^https?:\/\//i.test(source?.url??''))sources.set(source.url,source.title||'');
      }
      if(!sources.size)throw new Error('DeepSeek 未返回可核对的搜索来源。请细化料号或提供手册链接。');
      const results=Array.from(sources,([url,title])=>({title,url}));
      return {content:[{type:'text',text:JSON.stringify(results)}],details:{sources:results}};
    },
  });
}

// Some desktop proxies resolve public sites to synthetic, non-public IPs.
// Fetch PDFs only from these HTTPS origins through that proxy. Other URLs
// use anymd's normal URL and redirect checks.
const publisherHosts = new Set(['www.ti.com','www.st.com','www.analog.com','ww1.microchip.com',
  'assets.nexperia.com','www.onsemi.com','www.nxp.com','www.diodes.com','www.infineon.com']);

export function registerDatasheets(pi,cwd,key,model,modelRuntime) {
  const server = (script,tool,env={}) => ({command:process.execPath,cwd,
    args:[path.join(applicationRoot,'node_modules',script)],env,
    exposure:'hidden',toolExposure:{[tool]:'direct'}});
  const officialDeepSeek=/^https:\/\/api\.deepseek\.com(?::443)?(?:\/|$)/i.test(model?.baseUrl) &&
    (model.provider==='deepseek'||model.id.startsWith('deepseek-'));
  if(officialDeepSeek)registerDeepSeekSearch(pi,async()=>(await modelRuntime.getAuth(model))?.auth.apiKey);
  else pi.registerMcpServer('tavily',server('tavily-mcp/build/index.js','tavily_search',{
    DEFAULT_PARAMETERS:JSON.stringify({search_depth:'basic',max_results:5,include_raw_content:false}),
    ...((key||process.env.TAVILY_API_KEY)?{TAVILY_API_KEY:key||process.env.TAVILY_API_KEY}:{}),
    ...Object.fromEntries(['HTTPS_PROXY','HTTP_PROXY','ALL_PROXY','NO_PROXY'].filter(k=>process.env[k]).map(k=>[k,process.env[k]])),
  }));
  pi.registerMcpServer('anymd',server('@sylphx/anymd/bin/anymd.js','read'));
  let cache;
  const sources=new Map();
  pi.on('tool_call',async (event,ctx)=>{
    if(event.toolName!==manualTool)return;
    const args=event.input;
    args.max_tokens=Math.min(args.max_tokens??4500,6000);
    if(typeof args.source!=='string'||!args.source.startsWith('https://')||
       !(process.env.HTTPS_PROXY||process.env.ALL_PROXY))return;
    const url=new URL(args.source);
    if(!publisherHosts.has(url.hostname)||url.port||url.username||url.password||!url.pathname.toLowerCase().endsWith('.pdf'))return;
    cache ??= await fs.mkdtemp(path.join(os.tmpdir(),'yolopcb-datasheets-'));
    const file=path.join(cache,createHash('sha256').update(url.href).digest('hex')+'.pdf');
    try {
      await fs.access(file);
    } catch {
      // Proxied redirects go back through the reader's own origin checks.
      const response=await axios.get(url.href,{responseType:'arraybuffer',timeout:30000,maxRedirects:0,signal:ctx.signal,
        maxContentLength:40*1024*1024,validateStatus:()=>true});
      if(response.status!==200||!response.data.subarray(0,1024).includes(Buffer.from('%PDF-')))return;
      await fs.writeFile(file,response.data);
    }
    sources.set(file,url.href);
    args.source=file;
  });
  pi.on('tool_result',event=>{
    if(event.toolName!==manualTool)return;
    const file=event.input.source, url=sources.get(file);
    if(url)return {content:event.content.map(c=>c.type==='text'?{...c,text:c.text.replaceAll(file,url)}:c)};
  });
  pi.on('session_shutdown',async()=>{
    if(cache && path.dirname(cache)===os.tmpdir() && path.basename(cache).startsWith('yolopcb-datasheets-'))
      await fs.rm(cache,{recursive:true,force:true});
    cache=undefined;
    sources.clear();
  });
}
