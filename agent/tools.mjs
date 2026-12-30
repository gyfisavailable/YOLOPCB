import {arr, num, obj, opt, str} from '@earendil-works/pi-schema';

export const TOOL_LABELS = {
  read_board: '读取电路板', read_selection: '读取选区',
  move_components: '移动封装', undo_last_move: '撤销移动', save_board: '保存电路板',
  build_schematic: '网表生成原理图',
  optimize_layout: '引擎重排布局', autoroute_board: '引擎自动布线',
  run_erc:'原理图 ERC 检查',run_drc:'PCB DRC 检查',export_artifacts:'导出设计文件',
};

export function createPcbTools(call) {
  const revision = str({minLength:64, maxLength:64, description:'最近一次读取结果中的 revision；不要猜测。'});
  const definitions = [
    ['read_board', '读取当前工程的实时封装位置、锁定状态、选区和文档版本。开始任务及修改后都应读取。', obj({})],
    ['read_selection', '读取 KiCad 当前选中的封装，以及当前电路板状态。', obj({})],
    ['move_components', '按毫米相对移动封装；X 正数向右，Y 正数向下。拒绝锁定封装和过期版本；返回实际回读结果。', obj({
      refs:arr(str({minLength:1,maxLength:64}), {minItems:1,maxItems:100,uniqueItems:true}),
      dx:num({minimum:-100,maximum:100}), dy:num({minimum:-100,maximum:100}), expectedRevision:revision,
    })],
    ['undo_last_move', '通过 KiCad 撤销当前进程中最近一次 Agent 移动。若之后有其他编辑则拒绝。', obj({expectedRevision:revision})],
    ['save_board', '保存当前实时电路板到本工程文件。只在用户要求保存时使用。', obj({expectedRevision:revision})],
    ['build_schematic', '按网表重建原理图。网表是唯一依据，原理图只负责展示：解析网表 → 匹配 KiCad 符号 → A4 自动布局 → 引脚标签 / 未用脚 NC / 电源旗标 → 写 .kicad_sch → 导出网表逐连接比对。网表与原理图不一致会直接失败。', obj({
      netlist:opt(str({description:'工程目录内的网表文件名，默认 board.net'})),
    })],
    ['optimize_layout', '用内置布局引擎整板重排：清除现有走线 → 功能区/连线长度分组布局 → 焊盘级消叠 → 收紧板框并放四角安装孔。所有器件位置都会改变，只在用户要求重排布局或整板重建时使用；结果按已保存文件回读复核。', obj({
      engine:opt(str({enum:['v04','v05'], description:'v04 通用功能区布局（默认）；v05 区域化布局，需工程目录下 zones.json'})),
      keep:opt(arr(str({minLength:1,maxLength:64}), {description:'保持不动的位号，例如排针或手工定位的连接器'})),
      expectedRevision:revision,
    })],
    ['autoroute_board', '用内置 Freerouting 整轮自动布线：先把板重置到布局基线（v05_layout_baseline，已有走线会丢弃）→ 两遍布线 → 出口疏通与迷宫补线 → GND 双面铺铜与缝合孔 → 官方 DRC。只用于纯布局板，且不要与 route_kicad_tools 分批布线混用；跑完后仍需按 DRC 报告修残余。', obj({
      mp:opt(num({minimum:1,maximum:200, description:'Freerouting 最大轮次，默认 30'})),
      expectedRevision:revision,
    })],
    ['run_erc','使用官方 KiCad CLI 检查本工程已保存原理图，返回 ERC 报告。未保存改动不参与；不自动保存。',obj({})],
    ['run_drc','用官方 KiCad CLI 对已保存的 PCB 重新计算铺铜并检查，返回报告、DRC 错误数 drcErrors、未连接数 unconnectedCount 和端点列表 unconnectedItems。检查不改写源文件。',obj({})],
    ['export_artifacts','使用官方 KiCad CLI 将已保存设计导出到工程 artifacts 的独立目录。未保存改动不参与；不覆盖设计文件。',obj({
      kind:str({enum:['schematic_pdf','bom','netlist','gerbers','drill','positions','pcb_svg','step']}),
    })],
  ];
  return definitions.map(([name,description,parameters]) => ({
    name, label:TOOL_LABELS[name], description, parameters, executionMode:'sequential',
    async execute(id,args,signal) {
      signal?.throwIfAborted();
      const result=await call(name,args,id,signal);
      return {content:[{type:'text',text:JSON.stringify(result)}],details:result};
    },
  }));
}
