// Regression check for BoardWorkflow.guard(): design sources are writable in
// every stage, EDA documents are not.
//   node engine/docs/test_guard_write.mjs
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const {BoardWorkflow} = await import('../../agent/board-workflow.mjs');

const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'guard-'));
const flow = new BoardWorkflow(dir, path.join(dir, '.pi', 'workflow.json'), async () => ({}), () => {});
const cases = [
  ['zones.json', {}, undefined],
  ['route_cfg.json', {}, undefined],
  ['design.json', {}, undefined],
  ['board.net', {}, undefined],
  ['notes.md', {}, undefined],
  [path.join('sub', 'zones.json'), {}, undefined],
  ['board.kicad_sch', {}, 'block'],
  ['board.kicad_pcb', {}, 'block'],
  ['board.kicad_pro', {}, 'block'],
  [path.join('..', 'outside.json'), {}, 'block'],
  [path.join('.yolopcb', 'sync', 'batch.json'), {}, 'block'],
  ['', {}, 'block'],
];

let failures = 0;
for (const stage of ['plan', 'schematic', 'placement', 'routing', 'verification']) {
  flow.running = true;
  flow.state = {index: ['plan', 'schematic', 'placement', 'routing', 'verification'].indexOf(stage), handoffs: []};
  for (const [file, extra, expected] of cases) {
    for (const tool of ['write', 'edit']) {
      const verdict = flow.guard(tool, {file_path: file, content: '', ...extra}) ? 'block' : 'allow';
      if (verdict !== (expected || 'allow')) {
        failures += 1;
        console.log(`FAIL ${stage} ${tool} ${file || '(空)'}: 期望 ${expected || 'allow'}，实际 ${verdict}`);
      }
    }
  }
}

// 非文件工具仍按阶段放行：布局阶段不能布线
flow.state = {index: 2, handoffs: []};
const blockedRoute = flow.guard('autoroute_board', {}) ? 'block' : 'allow';
if (blockedRoute !== 'block') { failures += 1; console.log('FAIL 布局阶段不应放行 autoroute_board'); }

flow.state = {index: 3, handoffs: []};
const allowedRoute = flow.guard('autoroute_board', {}) ? 'block' : 'allow';
if (allowedRoute !== 'allow') { failures += 1; console.log('FAIL 布线阶段应放行 autoroute_board'); }

fs.rmSync(dir, {recursive: true, force: true});
console.log(failures ? `结果: FAIL (${failures} 项)` : '结果: PASS（5 阶段 × 2 工具 × 11 目标 + 阶段工具校验）');
process.exit(failures ? 1 : 0);
