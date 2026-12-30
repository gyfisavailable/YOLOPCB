// 布局交接后的确认门槛：说"继续"才布线，说别的就退回布局。
//   node engine/docs/test_stage_pause.mjs
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const {BoardWorkflow} = await import('../../agent/board-workflow.mjs');
const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pause-'));
const flow = new BoardWorkflow(dir, path.join(dir, '.pi', 'workflow.json'), async () => ({}), () => {});

const cases = [
  ['继续', 'resume'], ['继续。', 'resume'], ['开始布线', 'resume'], ['可以', 'resume'], ['OK', 'resume'],
  ['把 U1 往左挪一点', 'rework'], ['继续，但先改下分区', 'rework'], ['布局太散了', 'rework'],
];
let failures = 0;
for (const [text, want] of cases) {
  flow.state = {index: 3, handoffs: [{}, {}], awaitingStageConfirm: {after: 'placement', next: 'routing'}};
  const got = flow.resolveStagePause(text)?.action;
  if (got !== want) { failures += 1; console.log(`FAIL "${text}": 期望 ${want}，实际 ${got}`); }
  else console.log(`OK   "${text}" -> ${got}`);
}

// 没有待确认标记时不应拦截
flow.state = {index: 3, handoffs: [{}, {}]};
if (flow.resolveStagePause('继续')) { failures += 1; console.log('FAIL 无标记时不应拦截'); }
else console.log('OK   无待确认标记时放行');

fs.rmSync(dir, {recursive: true, force: true});
console.log(failures ? `结果: FAIL (${failures} 项)` : '结果: PASS');
process.exit(failures ? 1 : 0);
