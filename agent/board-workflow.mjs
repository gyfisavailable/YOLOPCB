import fs from 'node:fs';
import path from 'node:path';
import {createHash, randomUUID} from 'node:crypto';
import {arr, obj, opt, str} from '@earendil-works/pi-schema';
import {applicationRoot} from './kicad-mcp.mjs';
import {searchTool,deepSeekSearch,manualTool} from './datasheets.mjs';

const stages = [
  ['plan', 'pcb-circuit-plan', '需求与电路方案'],
  ['schematic', 'pcb-schematic-design', '网表与原理图'],
  ['placement', 'pcb-placement', 'PCB 布局'],
  ['routing', 'pcb-routing-repair', '布线与修复'],
  ['verification', 'pcb-verification-delivery', '铺铜与最终验收'],
];
const skillText = skill => fs.readFileSync(path.join(applicationRoot,'agent/skills',skill,'SKILL.md'),'utf8');
// 这三个阶段的整板操作由移植引擎完成，提示里额外注入引擎手册。
const ENGINE_STAGES = new Set(['schematic', 'placement', 'routing', 'verification']);
const sha = bytes => createHash('sha256').update(bytes).digest('hex');
const approved = /^(?:确认(?:此|这个)?方案|确认|同意(?:方案)?|可以|好的|(?:可以[，,]\s*)?(?:就)?按(?:此|这个)方案(?:执行|设计|做)|approve(?: plan)?)[。.!！\s]*$/i;
// 这些阶段交接后先停下来让人看一眼，再进下一步（布线会整轮重排/塞满铜，回头改布局代价大）
const CONFIRM_AFTER = new Set(['placement']);
const continueStage = /^(?:继续|开始布线|可以布线|布线|确认|可以|好的|没问题|行|ok|go)[。.!！\s]*$/i;
// 这些是 EDA 文档：只能由设计工具写，绕过会让画布与文件脱节。
const DESIGN_DOCS = new Set(['.kicad_pcb', '.kicad_sch', '.kicad_pro', '.kicad_prl', '.kicad_dru', '.kicad_wks']);
const schematicTools = /schematic|hierarchical|^(add_sheet_pin|set_sheet_property|add_no_connect|connect_to_net|connect_passthrough|batch_(add_components|add_no_connects|connect|add_and_connect)|snap_to_grid|update_symbol_from_library|replace_instance_lib_ids)$/;
const placementTools = /component|footprint|board_(size|origin|outline|text)|layer|graphic|mounting_hole|design_rules|netclass|net_to_class|hierarchical_place|save_project|sync_schematic_to_board|create_board_from_schematic/;
const routingTools = /route|routing|trace|copper_pour|zone|via|import_ses|save_project/;

export async function editorForTool(name) {
  if (['read_board','read_selection','move_components','undo_last_move','save_board'].includes(name)) return 'pcb';
  if (!name.startsWith('mcp__yolopcb_kicad__')) return;
  const tool = name.slice('mcp__yolopcb_kicad__'.length);
  const {READ_ONLY_TOOLS,EXPORT_TOOLS} = await import('../runtime/kicad-mcp-server/dist/tools/operating-mode.js');
  if (READ_ONLY_TOOLS.has(tool) || EXPORT_TOOLS.has(tool)) return;
  const {getToolCategory} = await import('../runtime/kicad-mcp-server/dist/tools/registry.js');
  const category = getToolCategory(tool);
  if (['sync_schematic_to_board','create_board_from_schematic'].includes(tool)) return 'pcb';
  if (category?.startsWith('schematic') || ['update_symbol_from_library','replace_instance_lib_ids'].includes(tool)) return 'schematic';
  if (['board','routing','autoroute','component','drc'].includes(category) ||
      ['place_component','move_component','batch_move_components','add_net','route_trace','set_board_size',
       'add_board_outline','replace_board_outline','clear_board_outline','save_board','save_project','add_component_3d_model',
       'import_pcb','route_kicad_tools','route_native_pads','route_native_gap'].includes(tool)) return 'pcb';
}

export function revisions(dir) {
  const sheets = [];
  function collect(folder) {
    for (const f of fs.readdirSync(folder, {withFileTypes:true})) {
      if (f.name.startsWith('.') || f.name === 'artifacts' || f.name.endsWith('-backups')) continue;
      const file = path.join(folder, f.name);
      if (f.isDirectory()) collect(file);
      else if (f.isFile() && f.name.endsWith('.kicad_sch')) sheets.push([path.relative(dir,file),sha(fs.readFileSync(file))]);
    }
  }
  collect(dir);
  // 两类设计源：改网表要重画原理图；改分区/预布表只需重排布局。
  const digest = names => sha(JSON.stringify(names.map(name => {
    const file = path.join(dir, name);
    return [name, fs.existsSync(file) ? sha(fs.readFileSync(file)) : null];
  })));
  const board = ['board.kicad_pcb','board.kicad_pro','board.kicad_dru'].map(name => {
    const file = path.join(dir,name);
    return fs.existsSync(file) ? sha(fs.readFileSync(file)) : null;
  });
  return {schematic:sha(JSON.stringify(sheets.sort())),board:sha(JSON.stringify(board)),project:board[1],
          design:digest(['design.json', 'board.net']),
          layout:digest(['zones.json', 'route_cfg.json'])};
}

export class BoardWorkflow {
  constructor(dir, file, call, emit) {
    Object.assign(this, {dir, file, call, emit});
    this.state = fs.existsSync(file) ? JSON.parse(fs.readFileSync(file,'utf8')) : null;
  }
  save() {
    fs.mkdirSync(path.dirname(this.file),{recursive:true});
    const tmp = this.file + '.' + randomUUID() + '.tmp';
    fs.writeFileSync(tmp,JSON.stringify(this.state,null,2));
    fs.renameSync(tmp,this.file);
  }
  accepts(text) {
    if (this.state && this.state.index < stages.length) return true;
    if (this.resumeFinishing(text)) return true;
    if (text.startsWith('/') && !/^\/board(?:\s|$)/i.test(text)) return false;
    if (!fs.existsSync(path.join(this.dir,'board.kicad_pro'))) return false;
    if (/^\/board(?:\s|$)|^(?:请)?(?:开始)?整板设计/i.test(text)) return true;
    // The blank project's composer accepts a brief even when it only lists specifications.
    if (this.state || ['列出当前工程的元件','读取选中的元件','把 R1 向右移动 2 mm','撤销','保存'].includes(text.trim())) return false;
    const sch = path.join(this.dir,'board.kicad_sch'), pcb = path.join(this.dir,'board.kicad_pcb');
    return fs.existsSync(sch) && fs.existsSync(pcb) && !/\(lib_id\s/.test(fs.readFileSync(sch,'utf8'))
      && !/\(footprint\s/.test(fs.readFileSync(pcb,'utf8'));
  }
  resolveStagePause(text) {
    // 交接后暂停的那一步：续写就往下走，其它都当作对上一阶段的修改意见
    const held = this.state?.awaitingStageConfirm;
    if (!held) return null;
    return {action: continueStage.test(String(text || '').trim()) ? 'resume' : 'rework', held};
  }
  resumeFinishing(text) {
    return this.state?.index===stages.length && this.state.handoffs[2]?.stage==='routing' &&
      !this.state.handoffs.some(h=>h.stage==='verification') && /^(?:继续|(?:请)?(?:继续|开始)?(?:收尾|铺铜|最终验收))[。！!\s]*$/.test(text.trim());
  }
  guardSource(name,args,label) {
    // 设计源文本（网表、分区、预布表、说明）任何阶段都可改：PCB 设计本来就是来回迭代的，
    // 布线阶段为了绕开障碍回头改排针映射是常态。限制的是"不能直接写 EDA 文档"——
    // 那些必须走工作台的设计工具，否则画布与文件会悄悄不一致。
    const raw = String(args?.file_path || args?.path || args?.filePath || '').trim();
    if (!raw) return {block:true,reason:'写入目标为空。'};
    const target = path.resolve(this.dir, raw);
    const relative = path.relative(this.dir, target);
    if (!relative || relative.startsWith('..') || path.isAbsolute(relative))
      return {block:true,reason:'只能修改当前工程目录内的文件。'};
    const suffix = path.extname(target).toLowerCase();
    if (DESIGN_DOCS.has(suffix))
      return {block:true,reason:`${suffix} 是 EDA 设计文档，必须用工作台的设计工具修改（原理图 build_schematic、布局 optimize_layout、布线 autoroute_board），直接写会与画布失去同步。`};
    if (relative.split(path.sep)[0] === '.yolopcb' && relative.split(path.sep)[1] === 'sync')
      return {block:true,reason:'同步批次目录由工作台维护，不能直接写。'};
    return;
  }
  guard(name,args) {
    if (!this.running) return;
    const [stage,,label] = stages[this.state.index];
    if (name === 'write' || name === 'edit') return this.guardSource(name,args,label);
    const mcp = name.replace(/^mcp__yolopcb_kicad__/,'');
    let allowed = ['read','ls','grep','find','tool_search','read_board','read_selection'].includes(name);
    if (stage==='plan' || stage==='schematic') allowed ||= [searchTool,deepSeekSearch,manualTool].includes(name);
    if (mcp !== name) {
      allowed = this.readOnly.has(mcp);
      // Opening a document can flush pending native edits to disk during sync.
      if (stage === 'plan' && ['open_project','open_board','reload_board'].includes(mcp)) allowed = false;
      if (!this.sealed && !allowed) {
        if (stage === 'schematic') allowed = schematicTools.test(mcp) && !/export|to_board|from_schematic/.test(mcp);
        if (stage === 'placement') allowed = placementTools.test(mcp) && !/^(export|route)|schematic_component|schematic_property|backannotate|^batch_add_components$/.test(mcp);
        if (stage === 'routing') allowed = routingTools.test(mcp) && !/^export/.test(mcp);
        if (stage === 'verification') allowed = ['add_zone','add_copper_pour','refill_zones','save_project','add_via','add_board_text','move_footprint_text'].includes(mcp);
      }
    }
    if (!this.sealed && stage !== 'plan') {
      allowed ||= ['handoff_board_stage','run_erc','run_drc'].includes(name);
      allowed ||= stage === 'schematic' && name === 'build_schematic';
      allowed ||= stage === 'placement' && ['move_components','undo_last_move','save_board','optimize_layout'].includes(name);
      allowed ||= stage === 'routing' && ['autoroute_board','save_board','move_components'].includes(name);
      allowed ||= name === 'export_artifacts' && ['netlist','schematic_pdf','pcb_svg'].includes(args?.kind);
    }
    if (!allowed) return {block:true,reason:`当前为「${label}」。请完成本阶段交接，仅使用当前阶段的专用工具。`};
  }
  tools() {
    const wrap = (name,description,parameters,execute) => ({name,label:description,description,parameters,
      executionMode:'sequential',execute:async(id,args,signal)=>{
        if (!this.running || this.sealed) throw new Error('当前没有可交接的整板阶段。');
        const value = await execute(id,args,signal);
        return {content:[{type:'text',text:JSON.stringify(value)}],details:value};
      }});
    return [
      wrap('handoff_board_stage','按当前已保存版本核对阶段结果。成功后结束本阶段，由工作台继续。',
        obj({stage:str({enum:stages.slice(1).map(s=>s[0])}),summary:str({minLength:1}),
          pours:opt(arr(obj({net:str({minLength:1}),layer:str({minLength:1})}),{description:'布线交接时，逐项列出本板应铺铜的实际网络名和铜层，如 /GND、B.Cu。'})),
          noPourReason:opt(str({minLength:1,description:'仅在设计确实不需要铺铜时说明电气理由。'})),
          returnTo:opt(str({enum:['plan','schematic','placement','routing'],description:'上游确需修改时指定负责阶段，并在 summary 中给出原因。'}))}), async (id,args,signal)=>{
          const [stage] = stages[this.state.index];
          if (stage !== args.stage) throw new Error('交接阶段与工作台不一致。');
          this.attempted = true;
          if (args.returnTo) {
            const index = stages.findIndex(s=>s[0] === args.returnTo);
            if (index < 0 || index >= this.state.index) throw new Error('只能退回先前的阶段。');
            this.sealed = {returnTo:index,summary:args.summary};
            return {returned:args.returnTo};
          }
          this.checkUpstream();
          let copper;
          if (stage==='routing' || stage==='verification') {
            copper=(stage==='verification' && this.state.handoffs[2]?.evidence.copper) ||
              {pours:args.pours||[],noPourReason:args.noPourReason?.trim()};
            if (Boolean(copper.pours.length)===Boolean(copper.noPourReason))
              throw new Error('请按确认方案列出应铺铜的网络和层；确实不需要铜区的板子，请说明设计理由。');
          }
          const evidence = await this.check(stage,id,signal,copper);
          if(copper)evidence.copper=copper;
          this.sealed = {stage,summary:args.summary,evidence,revision:revisions(this.dir)};
          return {accepted:true,evidence};
        })
    ];
  }
  async check(stage,id,signal,copper) {
    const before = revisions(this.dir);
    // The workbench journals both the SDK tool and its nested CLI check.
    const recheckErc = ['routing','verification'].includes(stage) && this.state.handoffs[0].revision.project !== before.project;
    const evidence = await this.call('workflow_check',{stage,recheckErc,...(copper&&{copper})},id + ':check',signal);
    signal?.throwIfAborted();
    if (JSON.stringify(before) !== JSON.stringify(revisions(this.dir))) throw new Error('检查期间设计有变，请重新核对。');
    return evidence;
  }
  staleStage() {
    const {index,handoffs} = this.state;
    if (index < 2) return null;
    const current = revisions(this.dir);
    // 网表变了 → 原理图和板子都要重做；分区/预布表变了 → 只要重排。
    // 缺字段的是旧状态（升级前存下的），不据此回退，避免误伤进行中的任务。
    if (handoffs[0].revision.design !== undefined &&
        handoffs[0].revision.design !== current.design) return 1;
    if (handoffs[0].revision.schematic !== current.schematic) return 1;
    if (index >= 3 && handoffs[1]?.revision?.layout !== undefined &&
        handoffs[1].revision.layout !== current.layout) return 2;
    return null;
  }
  checkUpstream() {
    if (this.staleStage() !== null) throw new Error('上游设计已变化，结束本阶段，让工作台回到对应阶段复查。');
  }
  async run(text, prompt, stopped, showEditor) {
    if(this.resumeFinishing(text)) {
      this.state.index=4;this.state.handoffs.length=3;delete this.state.delivery;this.save();
    }
    if (!this.state || this.state.index === stages.length) {
      this.state = {index:0,brief:text,proposal:null,handoffs:[]};
      this.save();
    }
    const state = this.state;
    const {READ_ONLY_TOOLS} = await import('../runtime/kicad-mcp-server/dist/tools/operating-mode.js');
    this.readOnly = READ_ONLY_TOOLS;
    this.running = true;
    try {
      const held = this.resolveStagePause(text);
      if (held) {
        delete state.awaitingStageConfirm;
        if (held.action === 'rework') {
          state.index = 2;
          state.handoffs.length = Math.min(state.handoffs.length, 1);
          state.rework = text;
        }
        this.save();
      }
      if (!state.index && state.proposal && state.awaitingConfirmation !== false && approved.test(text.trim())) {
        state.approval = {digest:sha(state.proposal),reply:text,date:new Date().toISOString()};
        state.awaitingConfirmation = false;
        state.index = 1;
        this.save();
      } else if (!state.index) {
        state.awaitingConfirmation = false;
        this.save();
      }
      while (state.index < stages.length && !stopped()) {
        const stale = this.staleStage();
        if (stale !== null) {
          state.index = stale;state.handoffs.length = stale-1;delete state.delivery;this.save();
        }
        const [stage,skill,label] = stages[state.index];
        this.sealed = null;
        this.attempted = false;
        this.emit({type:'workflow_stage',stage,skill});
        // 布局、布线、验收都由移植来的引擎完成：把引擎手册一并注入，
        // 不依赖模型自己想起来去读。
        const instructions = ENGINE_STAGES.has(stage)
          ? skillText(skill) + '\n\n---\n\n' + skillText('pcb-engine')
          : skillText(skill);
        if (showEditor && stage !== 'plan') {
          try { await showEditor(stage === 'schematic' ? 'schematic' : 'pcb'); }
          catch (error) { if (stopped()) break; throw error; }
          if (stopped()) break;
        }
        const guide = stage === 'plan' ? '本阶段形成完整方案并落成文件：design.json（或 board.net，器件带 lib_id/value/footprint，网络列到引脚）和 zones.json（多块功能必须给，见 pcb-circuit-plan）。分区是电路设计的一部分，别留到布局阶段再补。可查厂商手册和器件库；工作台在用户确认后才打开设计文档。最后提示用户回复“确认方案”或给出修改意见。'
          : stage === 'schematic' ? `只执行本阶段。先确认网表齐全（每个器件有 lib_id、footprint、value，网络列到引脚），再用 build_schematic 从网表生成原理图；工具会导出网表逐连接比对，不一致就改网表重跑，不要手改原理图。完成后调用 handoff_board_stage(stage="${stage}", summary=网表规模与比对结果)。`
          : stage === 'placement' ? `只执行本阶段。整板摆放用 optimize_layout（先 read_board 取 revision），需要固定件就传 keep；不要手工逐个摆。完成后调用 handoff_board_stage(stage="${stage}", summary=具体交接依据)。交接后工作台会停下来等用户确认：请在总结里说明分区/间距/关键器件的摆法，并提示用户回复“继续”开始布线。若检查失败，请根据报告修复再交接。`
          : stage === 'routing' ? `只执行本阶段。确认板是纯布局后用 autoroute_board 整轮布线（先 read_board 取 revision），按返回的 DRC 修残余；不要与 route_kicad_tools 混用，也不要重复跑。完成后调用 handoff_board_stage(stage="${stage}", summary=具体交接依据，pours 按实际铺铜填写)。`
          : stage === 'verification' ? `只执行本阶段。引擎已铺 GND，先用 query_zones 查已有铜区，缺了才补，同网同层不要再加；然后复跑 run_drc 与原理图一致性检查。完成后调用 handoff_board_stage(stage="${stage}", summary=具体交接依据)。`
          : `只执行本阶段。用专用工具直接操作。完成后调用 handoff_board_stage(stage="${stage}", summary=具体交接依据)。若检查失败，请根据报告修复再交接。成功后结束本轮。`;
        const prior = state.handoffs.at(-1);
        const context = [state.brief, state.proposal, prior && JSON.stringify(prior), state.rework, text].filter(Boolean);
        let result = await prompt(`${instructions}\n\n工作台已加载「${label}」。${guide}\n工程需求、方案和交接记录：\n${[...new Set(context)].join('\n')}`);
        if (stage !== 'plan' && !this.attempted && !stopped() && result.status === 'completed') {
          result = await prompt(`「${label}」还没有交接记录。工作完成后请调用 handoff_board_stage。若确有阻断，请报告具体文件和原因。`);
        }
        if (stopped() || result.status !== 'completed') return result;
        if (stage === 'plan') {
          if (!result.answer?.trim()) throw new Error('尚无可确认的方案，请重新生成。');
          state.proposal = result.answer;state.awaitingConfirmation = true;this.save();
          return {...result,notice:'方案待确认。回复“确认方案”开始绘制，或直接提出修改意见。'};
        }
        if (this.sealed?.returnTo !== undefined) {
          state.index = this.sealed.returnTo;
          state.handoffs.length = Math.max(0,state.index-1);
          state.rework = this.sealed.summary;
          delete state.delivery;
          if (!state.index) {state.proposal = null;delete state.approval;}
          this.save();
          continue;
        }
        if (this.staleStage() !== null) continue;
        if (!this.sealed || JSON.stringify(this.sealed.revision) !== JSON.stringify(revisions(this.dir)))
          return {...result,status:'failed',notice:`「${label}」当前版本尚未通过交接，已保留当前阶段。`};
        state.handoffs.push(this.sealed);
        delete state.rework;
        state.index++;
        if (CONFIRM_AFTER.has(stage) && stages[state.index]) {
          state.awaitingStageConfirm = {after: stage, next: stages[state.index][0]};
          this.save();
          return {...result, notice:'本阶段已交接。回复“继续”开始下一步，或直接说明要改的地方。'};
        }
        this.save();
      }
      return stopped() ? {status:'stopped'} : {status:'completed',notice:'PCB 收尾与最终验收通过。'};
    } finally {this.running=false;this.sealed=null;}
  }
}
