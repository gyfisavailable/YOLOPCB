import fs from 'node:fs';
import path from 'node:path';
import {pathToFileURL} from 'node:url';
import {applicationRoot as root} from './kicad-mcp.mjs';
import {installRoutingLifecycle} from './freerouting-mcp.mjs';

const [project,projectId]=process.argv.slice(2);
if(!project || !/^[a-zA-Z0-9_-]+$/.test(projectId || '')) throw new Error('Missing project context');
const cwd=path.resolve(project), upstream=path.join(root,'runtime/kicad-mcp-server');
const kicad=path.join(root,'runtime/kicad');
const state=path.join(cwd,'.yolopcb','mcp');fs.mkdirSync(state,{recursive:true});
const temporary=path.join(state,'tmp');fs.mkdirSync(temporary,{recursive:true});
process.chdir(cwd);
Object.assign(process.env,{
  KICAD_PYTHON:path.join(kicad,'bin/python.exe'),
  PYTHONPATH:[path.join(root,'runtime/kicad-mcp-deps'),path.join(root,'desktop')].join(path.delimiter),
  PYTHONIOENCODING:'utf-8',PYTHONUTF8:'1',
  TEMP:temporary,TMP:temporary,
  KICAD_CLI:path.join(kicad,'bin/kicad-cli.exe'),
  KICAD_CONFIG_HOME:path.join(state,'config'),
  KICAD10_SYMBOL_DIR:path.join(kicad,'share/kicad/symbols'),
  KICAD10_FOOTPRINT_DIR:path.join(kicad,'share/kicad/footprints'),
  KICAD10_3DMODEL_DIR:path.join(kicad,'share/kicad/3dmodels'),
  // File authoring has a separate owner from the live editor bridge. Never
  // auto-connect to whichever project's GUI happens to have the default socket.
  KICAD_BACKEND:'swig',KICAD_AUTO_LAUNCH:'false',KICAD_INTERACTIVE_SCHEMATIC:'false',
  KICAD_ALLOW_OPEN_SCHEMATIC_EDITS:'false',KICAD_MCP_DEV:'0',KICAD_MCP_OPERATING_MODE:'write',
  KICAD_MCP_LOG_LEVEL:'warn',
  YOLOPCB_ROOT:root,YOLOPCB_PROJECT:cwd,
  YOLOPCB_EDITOR_CONTEXT:path.join(root,'workspace/editors',projectId,'mcp-context.json'),
});
const moduleAt=relative=>import(pathToFileURL(path.join(upstream,'dist',relative)).href);
const {READ_ONLY_TOOLS,EXPORT_TOOLS}=await moduleAt('tools/operating-mode.js');
process.env.YOLOPCB_MCP_READ_COMMANDS=JSON.stringify([...READ_ONLY_TOOLS,...EXPORT_TOOLS,'_warmup']);
const {logger}=await moduleAt('logger.js');logger.setLogDir(path.join(state,'logs'));logger.setLogLevel('warn');
const {KiCADMcpServer}=await moduleAt('server.js');
const server=new KiCADMcpServer(path.join(upstream,'python/yolopcb_interface.py'),'warn');
const {z}=await import(pathToFileURL(path.join(upstream,'node_modules/zod/index.js')).href);
server.server.tool('route_native_pads','在已打开的 PCB 编辑器中用 KiCad 原生交互布线器尝试连接两个同网焊盘。沿用当前绕障或推挤设置。KiCad 自行选取飞线，工作台核对目标连通性并在失败时回退。',{
  fromRef:z.string().min(1),fromPad:z.string().min(1),toRef:z.string().min(1),toPad:z.string().min(1),
},async args=>{
  const result=await server.callKicadScript('route_native_pads',args);
  return {isError:!result.success,content:[{type:'text',text:JSON.stringify(result)}]};
});
server.server.tool('route_native_gap','使用 KiCad 原生布线器补一条官方 DRC 飞线。传 run_drc 返回的两个端点 UUID，支持焊盘、走线和过孔。在已打开的 PCB 中核对实际连通性并同步，失败回退本批。',{
  fromId:z.string().uuid(),toId:z.string().uuid(),
},async args=>{
  const result=await server.callKicadScript('route_native_pads',args);
  return {isError:!result.success,content:[{type:'text',text:JSON.stringify(result)}]};
});
server.server.tool('route_kicad_tools','使用 KiCadRoutingTools 布线。一次调用是一批，成功后同步至当前 PCB。普通模式可选网络，差分模式支持选择一组差分对。最终批次后运行工作台 run_drc，用 route_native_gap 尝试收尾。',{
  mode:z.enum(['signal','differential']).default('signal'),
  nets:z.array(z.string().min(1).regex(/^[^-]/)).min(1).optional().describe('网络名称或通配符，例如 USB_D*。省略时处理本模式下所有网络。'),
  repair:z.object({
    trackWidth:z.number().positive(),clearance:z.number().positive(),viaDiameter:z.number().positive(),viaDrill:z.number().positive(),
    gridStep:z.number().positive(),viaCost:z.number().int().positive().optional(),
  }).optional().describe('单个普通网络的跨层补线。填已核对的线宽、净距、通孔外径、孔径和搜索网格（mm）；viaCost 为换层代价。使用 KiCad DRC 比较候选和原板，通过后提交。'),
},async args=>{
  const result=await server.callKicadScript('route_kicad_tools',args);
  return {isError:!result.success,content:[{type:'text',text:JSON.stringify(result)}]};
});
server.server._registeredTools.update_graphic.update({description:'按 UUID 修改 PCB 图形。未填充图形线宽必须大于 0；实心矩形、圆和多边形允许 0 表示无描边。无效线宽会在修改前拒绝，避免 KiCad 载入时自动改写。'});
server.server._registeredTools.import_svg_logo.update({description:'将 SVG 导入当前 PCB 图层。filled=true 时 strokeWidth=0 保留无描边填充；filled=false 且 strokeWidth=0 时使用 0.1 mm 描边。正线宽至少 0.000001 mm，保留至纳米精度。'});
server.server._registeredTools.kicad_gui_click.update({description:'操作当前工程的 KiCad 菜单或工具栏，先用 kicad_gui_tree 获取本地化名称或 ID。对话框按钮使用 kind="button"、frame=实际对话框标题、name=按钮文字。操作受工程同步和输入锁保护；pendingGui 表示仍需完成对话框，不能继续文件编辑。'});
server.server._registeredTools.kicad_gui_tree.update({description:'读取当前工程的 KiCad 菜单、工具栏；frame 指定对话框标题时返回对话框控件及按钮。只读，不保存或重载设计。先打开右侧 PCB 编辑器以加载界面工具。'});
server.server._registeredTools.install_gui_driver.update({description:'检查并修复工作台当前工程的界面工具安装；返回 ready 就绪状态。首次更新后保存工程并重启 YOLOPCB，无需修改系统 KiCad 或系统环境变量。'});
// Adapt the two registered tool definitions in our pinned MCP SDK. Keep the
// upstream handlers, DSN/SES implementation, and all routing options intact.
const routing=server.server._registeredTools.autoroute;
const readiness=server.server._registeredTools.check_freerouting;
if(!routing?.inputSchema?.shape || !readiness) throw new Error('Upstream Freerouting registration changed.');
const {freeroutingJar,timeout,...routingShape}=routing.inputSchema.shape;
routingShape.attempts=routingShape.attempts.unwrap().max(5).optional().describe('尝试次数 1–5，默认 1；多次运行保留评分最高的结果。');
routing.update({paramsSchema:routingShape,description:'使用项目内原生 Freerouting 自动布线：导出 DSN、运行布线、导入 SES 并保存当前 PCB。无需 Java 或 Docker。支持选网、排除网络、指定信号层及 1–5 次尝试。无固定运行时限，运行中持续报告状态，可由用户手动停止。先 check_freerouting 和 open_project，完成后回读并使用官方 DRC 检查。工作台会同步已打开的编辑器。'});
readiness.update({paramsSchema:{},description:'检查项目内原生 Freerouting 是否已安装，返回版本和就绪状态；无需系统 Java 或 Docker。'});
const stopRouting=installRoutingLifecycle(server,state);
let stopping=false;
async function stop(code=0) {
  if(stopping)return;stopping=true;
  try {await stopRouting();await server.stop();} finally {process.exit(code);}
}
process.stdin.on('end',()=>void stop());
process.stdin.on('close',()=>void stop());
process.on('SIGINT',()=>void stop());process.on('SIGTERM',()=>void stop());
process.on('uncaughtException',error=>{console.error(error);void stop(1);});
process.on('unhandledRejection',error=>{console.error(error);void stop(1);});
try {await server.start();} catch(error) {console.error(error);await stop(1);}
