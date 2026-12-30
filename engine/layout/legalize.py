# -*- coding: utf-8 -*-
"""Pad-level overlap legaliser.

The layout engines optimize wire length and grouping; they do not guarantee
that two footprints never touch. KiCad then reports real shorts (pads of
different nets closer than the clearance), which is a blocker, not a warning.

This pass uses real pad rectangles (not one merged body box) and pushes the
non-frozen component of every conflicting pair to the nearest free slot on a
5 mil grid. Frozen refs (connectors, hand-placed parts) never move.

Coordinate note: the seed stores absolute pad centres for the pose it was
exported at. Offsets must be normalised BEFORE the target position is applied,
otherwise every pad would be measured against the wrong origin.
"""
import math

import engine_v03 as E

CLEARANCE = 15.0     # mil, pad-to-pad minimum (DRC lower bound 6mil + margin)
STEP = 5.0
MAX_PUSH = 600.0


def _pose_offsets(seed):
    """ref -> offsets normalised to rot 0, plus the rotation they came from."""
    board = E.Board({'components': seed['components'], 'nets': seed.get('nets', {})})
    result = {}
    for ref, comp in board.comps.items():
        result[ref] = {'rot0': comp['rot'],
                       'pads': [(p['dx'], p['dy'], p['hx'], p['hy'], p) for p in board.pads[ref]]}
    return result


def _board_at(seed, moves, offsets):
    comps = []
    for comp in seed['components']:
        ref = comp['ref']
        target = moves.get(ref)
        x, y, rot = (target['x'], target['y'], target['rot']) if target else (comp['x'], comp['y'], comp['rot'])
        pads = []
        for dx, dy, hx, hy, pad in offsets.get(ref, {}).get('pads', []):
            ox, oy = E.rot((dx, dy), rot)
            pads.append({'n': pad['n'], 'net': pad.get('net') or '', 'layer': pad.get('layer'),
                         'x': x + ox, 'y': y + oy, 'hx': hx, 'hy': hy})
        comps.append({'ref': ref, 'x': x, 'y': y, 'rot': rot, 'pads': pads,
                      'fp': comp.get('fp'), 'rot0': offsets[ref]['rot0']})
    return E.Board({'components': comps, 'nets': seed.get('nets', {})})


def _rects(board, ref):
    x, y, rot = board.pos[ref]
    result = []
    base = board.comps[ref].get('rot0', rot)
    for pad in board.pads[ref]:
        px, py = E.pad_pos_p(pad, rot, x, y)
        hx, hy = pad.get('hx') or 0.0, pad.get('hy') or 0.0
        if (rot - base) % 180:
            hx, hy = hy, hx
        result.append((px - hx, py - hy, px + hx, py + hy))
    return result


def _gap(a, b):
    dx = max(a[0] - b[2], b[0] - a[2])
    dy = max(a[1] - b[3], b[1] - a[3])
    if dx < 0 and dy < 0:
        return -min(-dx, -dy)
    return math.hypot(max(dx, 0.0), max(dy, 0.0))


def _min_gap(rects_a, rects_b):
    return min(_gap(a, b) for a in rects_a for b in rects_b)


def _candidates(span):
    yield 0.0, 0.0
    ring = 1
    while ring * STEP <= span:
        d = ring * STEP
        for dx, dy in ((d, 0), (-d, 0), (0, d), (0, -d),
                       (d, d), (d, -d), (-d, d), (-d, -d)):
            yield dx, dy
        ring += 1


def legalize(seed, moves, keep=(), clearance=CLEARANCE, span=MAX_PUSH):
    """Returns (moves, report); moves keeps the seed convention (mil)."""
    offsets = _pose_offsets(seed)
    board = _board_at(seed, moves, offsets)
    frozen = {r for r in keep if r in board.comps}

    rects = {r: _rects(board, r) for r in board.comps}
    order = sorted(board.comps)
    fixed = set(frozen)
    moved, blocked = [], []

    for ref in order:
        if ref in frozen:
            continue
        against = [r for r in fixed if r != ref and _min_gap(rects[ref], rects[r]) < clearance]
        if not against:
            fixed.add(ref)
            continue
        x, y, rot = board.pos[ref]
        placed = False
        for dx, dy in _candidates(span):
            if dx == 0.0 and dy == 0.0:
                continue
            board.pos[ref] = [x + dx, y + dy, rot]
            trial = _rects(board, ref)
            if all(_min_gap(trial, rects[r]) >= clearance for r in fixed if r != ref):
                rects[ref] = trial
                moved.append({'ref': ref, 'dx': dx, 'dy': dy, 'against': sorted(against)})
                placed = True
                break
            board.pos[ref] = [x, y, rot]
        if not placed:
            blocked.append({'ref': ref, 'against': sorted(against)})
        fixed.add(ref)

    # Second pass: push whatever still touches a neighbour, now against everyone.
    for ref in order:
        if ref in frozen:
            continue
        against = [r for r in board.comps if r != ref and _min_gap(rects[ref], rects[r]) < clearance]
        if not against:
            continue
        x, y, rot = board.pos[ref]
        for dx, dy in _candidates(span):
            if dx == 0.0 and dy == 0.0:
                continue
            board.pos[ref] = [x + dx, y + dy, rot]
            trial = _rects(board, ref)
            if all(_min_gap(trial, rects[r]) >= clearance for r in board.comps if r != ref):
                rects[ref] = trial
                moved.append({'ref': ref, 'dx': dx, 'dy': dy, 'against': sorted(against), 'round': 2})
                break
            board.pos[ref] = [x, y, rot]

    for ref in board.comps:
        x, y, rot = board.pos[ref]
        moves[ref] = {'x': round(x, 1), 'y': round(y, 1), 'rot': rot}

    residual = []
    refs = sorted(board.comps)
    for index, a in enumerate(refs):
        for b in refs[index + 1:]:
            gap = _min_gap(rects[a], rects[b])
            if gap < clearance:
                residual.append({'a': a, 'b': b, 'gap': round(gap, 2)})
    return moves, {'moved': moved, 'blocked': blocked, 'residual': residual,
                   'clearance': clearance}
