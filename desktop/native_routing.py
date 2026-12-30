"""Use the running KiCad PNS tool and verify the requested electrical connection."""
import time
from pathlib import Path

from gui_driver import send_owned
from kipy.board_types import ArcTrack, Pad, Track, Via
from kipy.errors import ApiError
from kipy.proto.common import ApiStatusCode
from kipy.proto.common.types import KIID


def endpoints(board, args):
    if 'fromId' in args:
        ids = [args['fromId'], args['toId']]
        if ids[0] == ids[1]:raise ValueError('断点两端属于同一对象，不能按飞线补线。')
        found = {item.id.value: item for item in board.get_items_by_id([KIID(value=i) for i in ids])}
        pair = [found.get(i) for i in ids]
        if not all(isinstance(item, (Pad, Track, ArcTrack, Via)) for item in pair):
            raise ValueError('断点已变化或包含不支持的对象；原生补线支持焊盘、走线和过孔。')
        if isinstance(pair[1], Pad) and not isinstance(pair[0], Pad):pair.reverse()
        return pair

    pads = {}
    for footprint in board.get_footprints():
        for pad in footprint.definition.pads:
            pads.setdefault((footprint.reference_field.text.value, pad.number), []).append(pad)

    def endpoint(side):
        key = (args[side + 'Ref'], args[side + 'Pad'])
        matches = pads.get(key, [])
        if len(matches) != 1:raise ValueError('焊盘不存在或不唯一：' + '.'.join(key))
        return matches[0]

    return endpoint('from'), endpoint('to')


def route_pads(editor, args, cancelled):
    board = editor.connect()
    start, end = endpoints(board, args)
    if start.id == end.id or not start.net.name or start.net.name != end.net.name:
        raise ValueError('起点和终点必须是同一网络的两个不同对象。')

    original = board.get_connected_items(start)
    result = {'net': start.net.name, **args}
    if any(x.id == end.id for x in original):return {**result, 'alreadyConnected': True}
    allowed = {x.id.value for x in [start, end, *original, *board.get_connected_items(end)] if isinstance(x, Pad)}
    previous = board.get_selection()
    filename = Path(editor.project['board']).resolve()
    def invoke(command):
        reply = send_owned(editor.work / 'mcp-context.json', filename.parent,
                           {'cmd': command, 'board': str(filename), 'pad': start.id.value})
        if not reply.get('ok'):raise RuntimeError(reply.get('error', '原生布线工具不可用。'))

    attempted = False
    try:
        board.clear_selection()
        board.add_to_selection(start)
        if cancelled.is_set():raise RuntimeError('已停止布线。')
        attempted = True
        invoke('route_selected_pad')
        # KiCad posts AttemptFinish behind the initial selection action. Its acknowledgement
        # alone says nothing about whether a path was found or manual input is pending.
        deadline = time.monotonic() + 3
        while True:
            if cancelled.is_set():raise RuntimeError('已停止布线。')
            try:
                now = board.get_connected_items(start)
            except ApiError as error:
                if error.code != ApiStatusCode.AS_BUSY:raise
                now = []
            if any(isinstance(x, Pad) and x.id.value not in allowed for x in now):
                raise RuntimeError('原生布线器连接了指定范围外的焊盘。')
            if any(x.id == end.id for x in now):break
            if time.monotonic() >= deadline:raise RuntimeError('原生布线器未能连通指定的两个端点。')
            time.sleep(.1)
    except Exception:
        # PNS can be waiting for manual input and reject IPC, including RunAction.
        if attempted:invoke('cancel_pad_route')
        raise
    finally:
        board.clear_selection()
        if previous:board.add_to_selection(previous)
    return {**result, 'alreadyConnected': False}
