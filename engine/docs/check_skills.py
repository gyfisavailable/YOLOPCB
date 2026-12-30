import pathlib
import re
import sys

root = pathlib.Path('agent/skills')
names = []
for directory in sorted(root.iterdir()):
    skill = directory / 'SKILL.md'
    if not skill.exists():
        print('缺 SKILL.md:', directory.name)
        continue
    text = skill.read_text(encoding='utf-8')
    match = re.match(r'^---\s*\n(.*?)\n---', text, re.S)
    if not match:
        print('!! frontmatter 无法解析:', directory.name)
        continue
    name = re.search(r'^name:\s*(\S+)', match.group(1), re.M)
    name = name.group(1) if name else '(无)'
    desc = bool(re.search(r'^description:', match.group(1), re.M))
    names.append(name)
    flag = 'OK  ' if name == directory.name else '!!  '
    print('%s%-26s%-10s%5dB' % (flag, name, 'desc ok' if desc else 'desc 缺失', len(text)))

print('技能总数 %d，重名 %d' % (len(names), len(names) - len(set(names))))
workflow = pathlib.Path('agent/board-workflow.mjs').read_text(encoding='utf-8')
needed = set(re.findall(r"'(pcb-[a-z-]+)'", workflow))
missing = sorted(needed - set(names))
print('流程引用但不存在:', missing if missing else '无')
sys.exit(0)
