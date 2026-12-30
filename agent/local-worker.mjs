import {localPlan,validatePlan} from './planner.mjs';
let input='';
for await (const chunk of process.stdin) input+=chunk;
try {
  const {text,context}=JSON.parse(input);
  process.stdout.write(JSON.stringify({plan:validatePlan(localPlan(text,context),context)}));
} catch(error) {process.stdout.write(JSON.stringify({error:error.message}));process.exitCode=1;}
