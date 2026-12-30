// Pre-flight for the agent side: actually import the modules the app loads at
// startup, instead of only parsing them. `node --check` cannot see a stray
// backtick inside a template literal (it stays valid tagged-template syntax),
// which once cut the system prompt in half and broke startup with
// "... is not a function".
//
// Entry points (kicad-mcp-server.mjs, local-worker.mjs) are skipped on purpose:
// they expect a project context / start a loop instead of being imported.
//
//   node engine/docs/check_agent.mjs
import path from 'node:path';
import {pathToFileURL} from 'node:url';

const root = path.resolve(import.meta.dirname, '..', '..');
const modules = [
  'datasheets.mjs', 'freerouting-mcp.mjs', 'kicad-mcp.mjs',
  'planner.mjs', 'tools.mjs', 'board-workflow.mjs', 'worker.mjs', 'runtime.mjs',
];

let failures = 0;
let prompt = null;
for (const name of modules) {
  try {
    const module = await import(pathToFileURL(path.join(root, 'agent', name)).href);
    const exports = Object.keys(module);
    if (name === 'runtime.mjs') prompt = module.PCB_INSTRUCTIONS;
    console.log(`OK   ${name.padEnd(20)} ${exports.length} 个导出`);
  } catch (error) {
    failures += 1;
    console.log(`FAIL ${name}: ${error.message}`);
  }
}

// 系统提示被截断时 Pi 仍能启动，但模型只剩半份规则——单独验一下完整性。
if (prompt === null) {
  failures += 1;
  console.log('FAIL 未能读取 PCB_INSTRUCTIONS');
} else {
  const required = ['整板工作流', '文件与阶段', '外接工具与调用入口', 'handoff_board_stage'];
  const missing = required.filter(key => !prompt.includes(key));
  if (missing.length) {
    failures += 1;
    console.log(`FAIL 系统提示缺少段落：${missing.join(', ')}（长度 ${prompt.length}，疑似被截断）`);
  } else {
    console.log(`OK   系统提示完整（${prompt.length} 字，含 ${required.length} 个必备段落）`);
  }
}

console.log(failures ? `结果: FAIL (${failures} 项)` : `结果: PASS（${modules.length} 个模块 + 系统提示）`);
process.exit(failures ? 1 : 0);
