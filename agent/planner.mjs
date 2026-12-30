const directions = {右:[1,0],左:[-1,0],上:[0,-1],下:[0,1],right:[1,0],left:[-1,0],up:[0,-1],down:[0,1]};
export function localPlan(text, context) {
  const t = text.trim();
  if (/^(撤销|undo)/i.test(t)) return {action:'undo'};
  if (/^(保存|save)/i.test(t)) return {action:'save'};
  if (/选中|选择|selected|selection/i.test(t) && !/移动|move|右|左|上移|下移/i.test(t)) return {action:'selection'};
  if (/列出|有哪些|查看元件|list|元件列表/i.test(t)) return {action:'inspect'};
  const refs = [...new Set((t.match(/\b[A-Za-z]{1,4}\d+\b/g)||[]).map(x=>x.toUpperCase()))];
  const move = t.match(/(?:向|往)?(右|左|上|下|right|left|up|down)(?:方|侧)?(?:移动|移)?\s*(\d+(?:\.\d+)?)\s*(?:mm|毫米)/i);
  if (move) {
    const [x,y] = directions[move[1].toLowerCase()];
    const targets = refs.length ? refs : (context.selection||[]).map(x=>x.ref).filter(Boolean);
    if (!targets.length) return {action:'reply',text:'请先在右侧选中封装，或在指令中写出位号，例如“把 R1 向右移动 2 mm”。'};
    return {action:'move',refs:targets,dx:x*Number(move[2]),dy:y*Number(move[2])};
  }
  return {action:'reply',text:'当前使用本地指令模式，可读取元件、读取选区、移动、撤销和保存。试试“把 R1 向右移动 2 mm”。在设置中连接模型后，可以用更自由的表达。'};
}

export function validatePlan(plan, context) {
  if (!plan || !['reply','inspect','selection','move','undo','save'].includes(plan.action)) throw new Error('模型返回了不支持的操作。');
  if (plan.action === 'move') {
    if (!Array.isArray(plan.refs) || !plan.refs.length || plan.refs.length>100) throw new Error('移动目标无效。');
    for (const key of ['dx','dy']) if (!Number.isFinite(plan[key]) || Math.abs(plan[key])>100) throw new Error('单次移动必须在 100 mm 以内。');
    const available = new Set(context.components.map(x=>x.ref));
    if (!plan.refs.every(x=>available.has(x))) throw new Error('找不到指定元件，请重新读取工程。');
    plan.refs=[...new Set(plan.refs)];
  }
  if (plan.action==='reply') plan.text=String(plan.text||'请补充要修改的元件和目标。').slice(0,8000);
  return plan;
}

// Offline commands only. All model-driven execution belongs to Pi Coding Agent SDK.
export async function planRequest({text,context,settings}) {
  if (settings?.enabled) throw new Error('Model requests must use the Pi Coding Agent SDK.');
  return {mode:'local',plan:validatePlan(localPlan(text,context),context)};
}
