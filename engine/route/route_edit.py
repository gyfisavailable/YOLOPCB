# -*- coding: utf-8 -*-
"""SWIG 安全的单件编辑工具（每次进程只删 1 件 + 保存，规避 pcbnew 批量删除崩溃）：
  python route_edit.py remove-track <net> <F|B> x1 y1 x2 y2
  python route_edit.py remove-via   <net> x y
坐标 mm。找到匹配项删除、保存；返回 'ok' 或 'not-found'。
"""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import pcbnew as P  # noqa: E402
import route_v05 as R  # noqa: E402


def d(p, x, y):
    return abs(P.ToMM(p.x) - x) < 0.01 and abs(P.ToMM(p.y) - y) < 0.01


def main():
    a = sys.argv[1:]
    b = P.LoadBoard(str(R.BOARD))
    op = a[0]
    if op == 'remove-via':
        net, x, y = a[1], float(a[2]), float(a[3])
        for t in list(b.GetTracks()):
            if isinstance(t, P.PCB_VIA) and t.GetNetname() == net \
                    and d(t.GetPosition(), x, y):
                b.Remove(t)
                b.Save(str(R.BOARD))
                print('ok')
                return
        print('not-found')
        return
    if op == 'remove-track':
        net, lay, x1, y1, x2, y2 = a[1], a[2], *map(float, a[3:7])
        layer = P.F_Cu if lay == 'F' else P.B_Cu
        for t in list(b.GetTracks()):
            if isinstance(t, P.PCB_VIA) or t.GetNetname() != net \
                    or t.GetLayer() != layer:
                continue
            s, e = t.GetStart(), t.GetEnd()
            if (d(s, x1, y1) and d(e, x2, y2)) or (d(s, x2, y2) and d(e, x1, y1)):
                b.Remove(t)
                b.Save(str(R.BOARD))
                print('ok')
                return
        print('not-found')
        return
    raise SystemExit('unknown op %s' % op)


if __name__ == '__main__':
    main()
