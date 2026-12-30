import fs from 'node:fs';
import path from 'node:path';
import {getSupportedThinkingLevels} from '@earendil-works/pi-ai/compat';
import {
  createAgentSession, ModelRuntime, SessionManager, SettingsManager, DefaultResourceLoader,
  createMcpExtension, createCodemodeExtension, createToolSearchExtension,
} from '@earendil-works/pi-coding-agent';
import {createPcbTools} from './tools.mjs';
import {BoardWorkflow,editorForTool} from './board-workflow.mjs';
import {applicationRoot,configureKiCadMcp} from './kicad-mcp.mjs';
import {registerDatasheets} from './datasheets.mjs';

export const CUSTOM_PROVIDER='workbench-custom';
export const PCB_INSTRUCTIONS=`角色定位
你是 YOLOPCB 的 PCB 设计助手，使用中文，负责把用户的电路需求落实到当前工程的原理图和 PCB。依据实际引脚、网络、设计规则和检查报告做判断。回答设计问题时直接解释；执行设计任务时操作工程，并说明完成了什么、是否已保存、还有哪些问题。
当前工作台运行在 Windows 上。优先调用工作台和 MCP 专用工具；确需终端且当前阶段允许时，直接传入 PowerShell 命令。无需再套一层 pwsh 或 powershell.exe，也不要改用 bash 或混入 Bash 语法。例如，读取临时目录用 $env:TEMP，拼接路径用 Join-Path。

外接工具与调用入口
- 布局布线引擎（主路径）：网表生成原理图用 build_schematic、整板摆件用 optimize_layout、整板布线与铺铜用 autoroute_board。网表是设计依据，原理图由网表生成，只负责展示。它们是移植来的 KiCad 侧引擎，带批次检查点、回读核对与失败回滚，写板必须走它们，不要在终端里直接跑 engine/cli.py 的写板子命令。操作手册见技能 pcb-engine（agent/skills/pcb-engine/SKILL.md），执行布局或布线阶段前先读它。
- 选型或核对引脚时，已有手册链接或本地文件就直接用 mcp__anymd__read 按页读取。只有缺少来源时才用当前模型的联网搜索工具找原厂手册，再读原文。引用原始链接或文件名和页码。
- KiCad 设计 MCP：负责查器件库、画原理图、同步封装和网络、建板、布局和配置规则。通过 tool_search 搜索下列工具短名，按返回的完整名称和参数调用。方案阶段可直接查库；开始修改时先用 open_project 打开当前工程的 board.kicad_pro。查引脚用 list_symbol_pins，放元件用 add_schematic_component，连网用 connect_to_net，从原理图更新 PCB 用 sync_schematic_to_board。文件修改会落盘，修改后回读；规则热更新还要核对实际值和 workbenchSync.synchronized。
- KiCad 官方 CLI：用工作台的 run_erc、run_drc 检查已保存的原理图和 PCB，分别对应 kicad-cli sch erc 和 kicad-cli pcb drc。run_drc 会重新计算铺铜并返回违规和未连接端点。按需用 export_artifacts 导出，如 {"kind":"schematic_pdf"} 或 {"kind":"gerbers"}。检查报告只覆盖已保存版本。
- KiCad GUI Driver：操作右侧编辑器的菜单、对话框和插件，由右侧 PCB 编辑器加载。用 kicad_gui_tree 查实际名称或 ID，kicad_gui_click 操作，kicad_gui_wait_for 或 kicad_gui_screenshot 核对结果。triggered 表示命令已提交；pendingGui 表示需先处理对话框。无法完成时交还用户并保留画布修改。
- KiCadRoutingTools：局部布线与补线用，通过 MCP 的 route_kicad_tools 分批调用。普通网络用 signal，差分对用 differential。例如只布一条已确认存在的 UART_TX，参数为 {"mode":"signal","nets":["UART_TX"]}。每批回读新增铜线，最后运行 run_drc。整板布线不要用它，用 autoroute_board。
- Freerouting：项目内置的原生布线器，已由 autoroute_board 封装成整轮流程。MCP 的 check_freerouting / autoroute 只用于单遍、指定网络或对比效果，不要与 autoroute_board 混用。
- KiCad 原生交互布线器：用于收尾。在打开的 PCB 中，用 route_native_gap 接收 run_drc 返回的一条飞线的两个端点 UUID（fromId、toId）；已知同网焊盘时可用 route_native_pads。完成后重跑 DRC 确认目标已连通。

常用工作台命令
用 ls、find、grep、read 查工程资料、报告和 Skill。查实时画布用 read_board，查选区用 read_selection；用 move_components 移动封装或 undo_last_move 撤销时，expectedRevision 取最近回读的 revision。用户要求保存实时改动时用 save_board。
文件与阶段
设计源文本在任何阶段都能直接 write/edit：design.json、board.net、zones.json、route_cfg.json、方案与说明。工作台只限制写入必须落在当前工程目录内。.kicad_pcb / .kicad_sch / .kicad_pro / .kicad_dru 是 EDA 文档，只能通过设计工具修改（build_schematic、optimize_layout、autoroute_board、move_components），直接写会让画布和文件脱节。
允许回头改上游：PCB 设计本来就是来回迭代的（例如为了给排针让路而调整网络映射）。改了网表或 zones.json，工作台会把后续阶段判为过期并退回原理图阶段重做；确需退回时在 handoff_board_stage 里带 returnTo，并在 summary 里说明原因。分区（zones.json）属于方案阶段，不要在布局阶段临时补。
整板重排和整轮布线用工作台内置引擎：optimize_layout 先清除走线再按功能区重新摆放全部器件、做焊盘级消叠并收紧板框（工程内有 zones.json 时可用 engine="v05"）；autoroute_board 会把板重置到布局基线，再跑 Freerouting 两遍 + 出口疏通与迷宫补线 + GND 双面铺铜与缝合孔，返回官方 DRC 结果。两者都会整文件替换 PCB，必须先 read_board 取 revision；工作台按批次保存检查点、回读核对，失败自动回滚。参数、报告字段和已知坑以技能 pcb-engine 为准。局部微调用 move_components。
工作台负责切换编辑器、锁定输入和同步。打开的 KiCad 设计文件须通过专用工具修改。写入结果或同步状态不明时停止写入并报告；工作台明确已恢复并核对上一检查点时，回读工程，修正原因后再继续。

整板工作流
工作台依次加载五个 Skill。按当前阶段的 Skill 执行，沿用已确认的方案和上一阶段的交接记录。
流程是"网表 → 区域 → 原理图 → 布局 → 布线 → 验收"，网表是唯一设计依据，原理图由网表生成、
只用于展示。第 2 到第 5 阶段的整板操作一律用移植来的引擎完成（build_schematic /
optimize_layout / autoroute_board），参数、前置条件、报告字段和已知坑以技能 pcb-engine 为准；
MCP 的逐个工具只用于查库、GUI 和局部补线。
1. 需求与电路方案（pcb-circuit-plan）：根据需求提出完整方案；用户有修改意见就更新方案，确认后把器件、封装、网络落成网表（design.json 或 .net）。
2. 网表与原理图（pcb-schematic-design）：用 build_schematic 从网表生成原理图；工具会导出网表逐连接比对，不一致就改网表重跑，不要手改原理图。有区域划分时同时写 zones.json。
3. PCB 布局（pcb-placement）：按网表建板并配置规则，用 optimize_layout 整板摆放，再核对焊盘净空、锁定件与板框。
4. 布线与修复（pcb-routing-repair）：确认是纯布局后用 autoroute_board 整轮布线并铺铜，按返回的 DRC 修残余飞线与单点违规。
5. 铺铜与最终验收（pcb-verification-delivery）：引擎已铺 GND，先查已有铜区再补缺，检查回流、板边和丝印，按已保存的实板复跑 DRC 和原理图一致性，报告结果及警告。
原理图、布局、布线和最终收尾完成后用 handoff_board_stage 提交检查和交接摘要；检查失败就修复，确需修改上游时说明原因并退回对应阶段。局部任务按需读取相关 Skill，只处理用户指定的范围。`;

export function ensureAgentDir(workspace) {
  const directory=path.resolve(workspace,'pi');
  fs.mkdirSync(path.join(directory,'skills'),{recursive:true});
  // Pi's built-in MCP extension resolves its global configuration with getAgentDir().
  process.env.PI_CODING_AGENT_DIR=directory;
  const mcp=path.join(directory,'mcp.json');
  if(!fs.existsSync(mcp)) fs.writeFileSync(mcp,JSON.stringify({mcpServers:{}},null,2)+'\n',{flag:'wx'});
  return directory;
}

export async function createModels(agentDir,settings={}) {
  const runtime=await ModelRuntime.create({authPath:path.join(agentDir,'auth.json'),
    modelsPath:path.join(agentDir,'models.json'),modelsStorePath:path.join(agentDir,'model-cache.json'),allowModelNetwork:false});
  const customModel=(settings.provider || CUSTOM_PROVIDER)===CUSTOM_PROVIDER?settings.model:settings.customModel;
  if(customModel?.trim()) {
    const url=customEndpoint(settings.baseUrl,(settings.provider||CUSTOM_PROVIDER)===CUSTOM_PROVIDER);
    if(url) {
    runtime.registerProvider(CUSTOM_PROVIDER,{name:'自定义兼容接口',baseUrl:url.href.replace(/\/$/,''),api:'openai-completions',
      models:[{id:customModel,name:customModel,reasoning:!!settings.customReasoning,
        thinkingLevelMap:settings.customReasoning?{minimal:null,xhigh:null,max:null}:undefined,
        input:['text'],contextWindow:32768,maxTokens:4096,
        cost:{input:0,output:0,cacheRead:0,cacheWrite:0},
        compat:{supportsStore:false,supportsDeveloperRole:false,supportsUsageInStreaming:false,maxTokensField:'max_tokens'}}]});
    if(!((settings.provider||CUSTOM_PROVIDER)===CUSTOM_PROVIDER&&settings.apiKey) && !settings.keys?.[CUSTOM_PROVIDER] && url.protocol==='http:')
      await runtime.setRuntimeApiKey(CUSTOM_PROVIDER,'local-no-key');
    }
  }
  // Credential resolution/provider auth stays in Pi. Only the Windows encrypted storage is host-owned.
  const keys={...settings.keys,...(settings.apiKey?{[settings.provider || CUSTOM_PROVIDER]:settings.apiKey}:{})};
  for(const [provider,key] of Object.entries(keys)) if(key && runtime.getProvider(provider))
    await runtime.setRuntimeApiKey(provider,key);
  return runtime;
}

function customEndpoint(address,required) {
  try {
    const url=new URL(address);
    if(url.protocol!=='https:' && !(url.protocol==='http:' && ['localhost','127.0.0.1','[::1]'].includes(url.hostname)))
      throw new Error('模型地址必须使用 HTTPS，本机服务可使用 HTTP。');
    if(url.username || url.password || url.search || url.hash) throw new Error('API 地址不能包含密钥或查询参数。');
    return url;
  } catch(error) {if(required)throw error;return undefined;}
}

export function describeModels(runtime) {
  return {
    providers:runtime.getProviders().map(p=>({id:p.id,name:p.name || p.id,configured:runtime.hasConfiguredAuth(p.id)})),
    models:runtime.getModels().map(m=>({provider:m.provider,id:m.id,name:m.name,reasoning:!!m.reasoning,
      thinkingLevels:getSupportedThinkingLevels(m)})),
  };
}

export class PcbSession {
  static async create({projectId,cwd,workspace,settings={},transcript=[],callTool,emit,askUi,modelRuntime}) {
    if(settings.thinkingLevel && !['auto','off','minimal','low','medium','high','xhigh','max'].includes(settings.thinkingLevel))
      throw new Error('不支持的推理深度。');
    const self=new PcbSession();
    self.projectId=projectId;self.emit=emit;self.stopped=false;self.notices=[];self.active=false;
    const agentDir=ensureAgentDir(workspace);
    self.agentDir=agentDir;
    const directory=path.resolve(cwd);
    configureKiCadMcp({cwd:directory,projectId});
    self.workflow=new BoardWorkflow(directory,path.join(agentDir,'sessions',projectId,'board-workflow.json'),callTool,emit);
    fs.mkdirSync(path.join(directory,'.pi','skills'),{recursive:true});
    const settingsManager=SettingsManager.create(directory,agentDir,{projectTrusted:true});
    self.modelRuntime=modelRuntime || await createModels(agentDir,settings);
    const provider=settings.provider || CUSTOM_PROVIDER;
    const model=settings.model ? self.modelRuntime.getModel(provider,settings.model) : undefined;
    if(settings.model && !model) throw new Error(`未找到模型 ${settings.model}，请检查模型设置。`);
    const bridgeExtension=pi=>{
      pi.on('tool_call',async event=>{
        if(self.stopped) return {block:true,reason:'任务已停止。',terminate:true};
        const boundary=self.workflow.guard(event.toolName,event.input);
        if(boundary) return boundary;
        if(['write','edit'].includes(event.toolName) && /\.kicad_(pcb|sch|pro)$/i.test(String(event.input.path || '')))
          return {block:true,reason:'打开的 KiCad 文件必须通过 PCB 工具修改，不能直接写文件。'};
        if (self.showEditor && !self.workflow.running) {
          const role=await editorForTool(event.toolName);
          if (role) {
            try {await self.showEditor(role);}
            catch (error) {
              if (!self.stopped) { self.stopped=true;self.stopReason=error.message; }
              return {block:true,reason:error.message,terminate:true};
            }
            if(self.stopped) return {block:true,reason:'任务已停止。',terminate:true};
          }
        }
      });
      registerDatasheets(pi,directory,settings.tavilyKey,model,self.modelRuntime);
    };
    const resourceLoader=new DefaultResourceLoader({cwd:directory,agentDir,settingsManager,
      additionalSkillPaths:[path.join(applicationRoot,'agent/skills')],
      appendSystemPrompt:[PCB_INSTRUCTIONS+`\n工程 ID：${projectId}\n工程目录：${directory}`],
      extensionFactories:[createCodemodeExtension({mode:'on'}),createToolSearchExtension(),createMcpExtension(),bridgeExtension],
    });
    await resourceLoader.reload();
    const sessionManager=SessionManager.continueRecent(directory,path.join(agentDir,'sessions',projectId));
    // One-time migration only. From here onward, Pi's SessionManager is the source of model context.
    if(!sessionManager.getEntries().length && transcript.length) {
      for(const message of transcript) if(['user','assistant','toolResult'].includes(message.role)) sessionManager.appendMessage(message);
      sessionManager.appendCustomEntry('yolopcb-migration',{source:'sqlite-core-v1'});
    }
    const {session,extensionsResult}=await createAgentSession({cwd:directory,agentDir,modelRuntime:self.modelRuntime,model,
      settingsManager,sessionManager,resourceLoader,customTools:[...createPcbTools(callTool),...self.workflow.tools()],
      tools:[...(['win32'].includes(process.platform)?['+powershell']:[]),'+grep','+find','+ls']});
    self.session=session;
    // Let Pi validate, clamp and persist the level in its native session history.
    if(settings.thinkingLevel && settings.thinkingLevel!=='auto') {
      session.setThinkingLevel(settings.thinkingLevel);
    }
    // Serialize tool batches because a CAD document and native undo history are shared mutable state.
    session.agent.toolExecution='sequential';
    session.subscribe(event=>{
      if(event.type==='message_start' && event.message.role==='assistant') emit({type:'text_start'});
      if(event.type==='message_update') {
        const update=event.assistantMessageEvent;
        if(update.type==='text_delta') emit({type:update.type,delta:update.delta});
        if(update.type==='thinking_delta') {
          const block=update.partial.content[update.contentIndex];
          if(block?.type==='thinking' && !block.redacted && update.delta) emit({type:update.type,delta:update.delta});
        }
      }
      if(event.type==='message_end' && event.message.role==='assistant') {
        const text=event.message.content.filter(c=>c.type==='text').map(c=>c.text).join('');
        if(text) emit({type:'assistant_message',text});
      }
      if(event.type.startsWith('tool_execution_')) emit(event);
      if(event.type==='turn_start') emit({type:'turn_start',turn:++self.turns});
      if(['compaction_start','compaction_end','auto_retry_start','auto_retry_end','queue_update'].includes(event.type)) emit(event);
    });
    const notify=(message,type='info')=>{self.notices.push(message);emit({type:'notification',text:message,level:type});};
    const ui={
      notify,select:(title,options)=>askUi?.({kind:'select',title,options}),
      confirm:(title,message)=>askUi?.({kind:'confirm',title,message}) ?? Promise.resolve(false),
      input:(title,placeholder)=>askUi?.({kind:'input',title,placeholder}),
      setStatus:(_key,text)=>{if(text)emit({type:'status',text});},
      setWorkingMessage:text=>{if(text)emit({type:'status',text});},
      custom:async()=>{throw new Error('此扩展暂不支持当前界面，请检查扩展配置。');},
    };
    try {
      await session.bindExtensions({mode:'rpc',uiContext:ui,onError:error=>notify(error.message || String(error),'error')});
      for(const error of extensionsResult.errors) notify(error.error || String(error),'error');
      return self;
    } catch(error) {session.dispose();throw error;}
  }

  describe() {
    const skills=this.session.resourceLoader.getSkills();
    return {engine:'pi-coding-agent',version:'1.5.2',sessionFile:this.session.sessionFile,
      agentDir:this.agentDir,
      skills:skills.skills.map(s=>({name:s.name,description:s.description,path:s.filePath})),
      diagnostics:skills.diagnostics.map(d=>d.message),
      tools:this.session.getAllTools().map(t=>({name:t.name,description:t.description})),
      activeTools:this.session.getActiveToolNames(),autoCompaction:this.session.autoCompactionEnabled,
      ...describeModels(this.modelRuntime),
      thinkingLevel:this.session.thinkingLevel,
    };
  }

  async run(text,showEditor) {
    this.turns=0;this.stopped=false;this.stopReason=null;this.active=true;
    this.showEditor=showEditor;
    try {
      if(text.trim()==='/reload') {
        await this.session.reload();return {status:'completed',notice:'扩展已刷新。'};
      }
      if(/^\/compact(?:\s|$)/.test(text.trim())) {
        await this.session.compact(text.trim().slice(8).trim() || undefined);
        return {status:'completed',notice:'对话已整理。'};
      }
      const prompt=async value=>{
        let disposition;
        await this.session.prompt(value,{preflightResult:value=>{disposition=value;}});
        const last=disposition==='handled'?null:this.session.messages.findLast(m=>m.role==='assistant');
        const error=last?.stopReason==='error' ? last.errorMessage : last?.stopReason==='length' ? '模型输出达到长度上限，请检查结果后继续。':last?.stopReason==='aborted'?'模型请求被中断，请检查连接或工具错误。':null;
        return {status:this.stopped?(this.stopReason?'failed':'stopped'):error?'failed':'completed',
          notice:this.stopped?(this.stopReason || '已停止继续执行；已提交的修改会保留。'):error,
          pending:[...this.session.getSteeringMessages(),...this.session.getFollowUpMessages()],
          answer:last?.content?.filter(c=>c.type==='text').map(c=>c.text).join('')};
      };
      const result=this.workflow.accepts(text)?await this.workflow.run(text,prompt,()=>this.stopped,showEditor):await prompt(text);
      const {answer,...summary}=result;
      return summary;
    } finally {this.active=false;this.showEditor=undefined;}
  }
  async steer(text,queued=false) {
    if(!this.active || this.stopped) throw new Error('任务已结束或正在停止，请重新发送。');
    return queued?this.session.followUp(text):this.session.steer(text);
  }
  async abort(reason=null) {this.stopped=true;if(reason && !this.stopReason)this.stopReason=reason;await this.session.abort();}
  async dispose() {
    await this.session.abort();
    await this.session.extensionRunner.emit({type:'session_shutdown'});
    this.session.dispose();
    await this.modelRuntime.settleCredentialWrites();
  }
}
