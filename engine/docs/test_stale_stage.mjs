// Regression check: which stage a design-source change sends the run back to.
//   node engine/docs/test_stale_stage.mjs
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const {BoardWorkflow, revisions} = await import('../../agent/board-workflow.mjs');

const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'stale-'));
const write = (name, text) => fs.writeFileSync(path.join(dir, name), text);
write('board.kicad_sch', '(kicad_sch)\n');
write('board.kicad_pcb', '(kicad_pcb)\n');
write('board.kicad_pro', '{}\n');
write('design.json', '{"components":[]}');
write('board.net', '(export)\n');
write('zones.json', '{"A":["U1"]}');

const flow = new BoardWorkflow(dir, path.join(dir, '.pi', 'workflow.json'), async () => ({}), () => {});
const stamp = revisions(dir);
flow.running = true;
flow.state = {index: 3, handoffs: [{revision: stamp}, {revision: stamp}]};

const cases = [
  ['不动', () => {}, null],
  ['改网表 design.json', () => write('design.json', '{"components":[1]}'), 1],
  ['改 net', () => write('board.net', '(export 2)\n'), 1],
  ['改分区 zones.json', () => write('zones.json', '{"A":["U1","C1"]}'), 2],
  ['改原理图', () => write('board.kicad_sch', '(kicad_sch 2)\n'), 1],
];
let failures = 0;
for (const [label, mutate, expected] of cases) {
  const before = revisions(dir);
  mutate();
  flow.state.handoffs = [{revision: before}, {revision: before}];
  const got = flow.staleStage();
  if (got !== expected) { failures += 1; console.log(`FAIL ${label}: 期望 ${expected}，实际 ${got}`); }
  else console.log(`OK   ${label} -> ${got}`);
}

// 布局阶段内部改分区（尚未交接）不应回退
flow.state = {index: 2, handoffs: [{revision: revisions(dir)}]};
write('zones.json', '{"A":["U1"],"B":["C1"]}');
if (flow.staleStage() !== null) { failures += 1; console.log('FAIL 布局阶段内改分区不应回退'); }
else console.log('OK   布局阶段内改分区 -> 不回退');

fs.rmSync(dir, {recursive: true, force: true});
console.log(failures ? `结果: FAIL (${failures} 项)` : '结果: PASS');
process.exit(failures ? 1 : 0);
