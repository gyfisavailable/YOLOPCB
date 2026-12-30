import fs from 'node:fs';
import path from 'node:path';
import {fileURLToPath} from 'node:url';

export const applicationRoot=path.resolve(fileURLToPath(new URL('..',import.meta.url)));
export const KICAD_SERVER='yolopcb_kicad';

// Each SDK session gets its own stdio process and board state. Never put this
// stateful server in the shared, user-level MCP configuration.
export function configureKiCadMcp({cwd,projectId,root=applicationRoot}) {
  if(!fs.existsSync(path.join(cwd,'board.kicad_pro'))) return false;
  if(!/^[a-zA-Z0-9_-]+$/.test(projectId)) throw new Error('无效的工程 ID。');
  const upstream=path.join(root,'runtime','kicad-mcp-server');
  for(const required of ['dist/server.js','python/yolopcb_interface.py','python/sync_client.py']) {
    if(!fs.existsSync(path.join(upstream,required)))
      throw new Error('设计工具尚未安装，请运行 scripts/setup-kicad-mcp.ps1。');
  }
  const directory=path.join(cwd,'.pi');fs.mkdirSync(directory,{recursive:true});
  const filename=path.join(directory,'mcp.json');
  const config=fs.existsSync(filename)?JSON.parse(fs.readFileSync(filename,'utf8')):{mcpServers:{}};
  const previous=config.mcpServers?.[KICAD_SERVER] || {};
  config.mcpServers={...config.mcpServers,[KICAD_SERVER]:{
    command:process.execPath,args:[path.join(root,'agent','kicad-mcp-server.mjs'),path.resolve(cwd),projectId],
    // Inactivity timeout. Active autorouting sends MCP progress and has no deadline.
    cwd:path.resolve(cwd),timeout:600,exposure:previous.exposure || 'deferred',
    ...(previous.enabled===false?{enabled:false}:{}),
    ...(previous.toolExposure?{toolExposure:previous.toolExposure}:{}),
    description:'KiCad 原理图、符号与封装库、网络、PCB 布局和布线工具。先打开本工程；工作台自动保存并同步已打开的原生编辑器。ERC、DRC 和生产导出优先使用工作台官方 CLI 工具。',
  }};
  const serialized=JSON.stringify(config,null,2)+'\n';
  if(!fs.existsSync(filename)||fs.readFileSync(filename,'utf8')!==serialized) {
    fs.writeFileSync(filename+'.tmp',serialized);fs.renameSync(filename+'.tmp',filename);
  }
  return true;
}
