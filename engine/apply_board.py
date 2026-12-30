# -*- coding: utf-8 -*-
"""Apply one board patch in a fresh process.

pcbnew's SWIG bindings are known to crash when several objects are removed from
one board in a single session, so every destructive step runs in its own
process: the caller (cli.py) loops until the Edge.Cuts layer is empty, then
writes the new outline, holes and placements in one small patch.

Patch keys (all optional):
  placements   {ref: {x, y, rot}}   mil, seed convention
  clear_edges  true                 remove up to `limit` Edge.Cuts shapes
  limit        int                  shapes per process (default 4)
  outline      {left, top, right, bottom}
  holes        [{x, y, diameter}]   mil; drawn as Edge.Cuts circles
  save         bool                 default true
"""
import json
import sys
from pathlib import Path

ENGINE = Path(__file__).resolve().parent
sys.path[:0] = [str(ENGINE / 'adapter'), str(ENGINE)]

import kicad_io as K  # noqa: E402
import pcbnew as P  # noqa: E402


def edges(board):
    return [d for d in board.GetDrawings()
            if isinstance(d, P.PCB_SHAPE) and d.GetLayer() == P.Edge_Cuts]


def clear_edges(board, limit):
    shapes = edges(board)
    for shape in shapes[:limit]:
        board.Remove(shape)
    return len(shapes) - min(limit, len(shapes))


def clear_routing(board, limit):
    """Drop tracks, vias and zones so a fresh placement starts from bare copper."""
    items = [t for t in board.GetTracks()] + [z for z in board.Zones()]
    for item in items[:limit]:
        board.Remove(item)
    return len(items) - min(limit, len(items))


def add_holes(board, holes):
    added = 0
    for hole in holes:
        # PCB_SHAPE circle: Start is the centre, End is a point on the outline.
        shape = P.PCB_SHAPE(board)
        shape.SetShape(P.SHAPE_T_CIRCLE)
        radius = K.nm(float(hole['diameter']) / 2.0)
        centre = P.VECTOR2I(K.nm(hole['x']), K.nm(hole['y']))
        shape.SetStart(centre)
        shape.SetEnd(P.VECTOR2I(centre.x + max(radius, K.nm(0.05)), centre.y))
        shape.SetLayer(P.Edge_Cuts)
        shape.SetWidth(P.FromMM(0.1))
        board.Add(shape)
        added += 1
    return added


def main(board_path, patch_path, result_path=None):
    patch = json.loads(Path(patch_path).read_text(encoding='utf-8'))
    board = P.LoadBoard(str(board_path))
    # pcbnew invalidates the drawing container after Remove(); snapshot counts up
    # front and never re-query once this process starts mutating the board.
    started_edges = len(edges(board))
    started_routing = len(list(board.GetTracks())) + len(list(board.Zones()))
    result = {'board': str(board_path), 'edges': started_edges, 'routing': started_routing}
    mutated = False

    if patch.get('clear_edges'):
        result['edges_remaining'] = clear_edges(board, int(patch.get('limit', 4)))
        mutated = True

    if patch.get('clear_routing'):
        result['routing_remaining'] = clear_routing(board, int(patch.get('routing_limit', 200)))
        mutated = True

    if patch.get('placements'):
        result['placements'] = K.apply_placements(board, patch['placements'])

    if patch.get('outline'):
        o = patch['outline']
        if started_edges and not mutated:
            result['outline'] = 'skipped: Edge.Cuts not empty'
        else:
            K.set_outline(board, o['left'], o['top'], o['right'], o['bottom'])
            result['outline'] = 'written'

    if patch.get('holes'):
        result['holes'] = add_holes(board, patch['holes'])

    if patch.get('save', True):
        board.Save(str(board_path))
    # pcbnew writes SWIG leak notices on fd 1 while Python buffers its own
    # writes, so stdout is not a reliable channel: the caller reads this file.
    if result_path:
        Path(result_path).write_text(json.dumps(result, ensure_ascii=False), encoding='utf-8')
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None))
