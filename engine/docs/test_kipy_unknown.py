"""kipy 客户端遇到"运行库新增类型"时不能整批失败。

KiCad 10.0.7+ 的 GetItems/GetSelection 会带回 kiapi.board.types.ReferencePoint，
而 kipy 是按 10.0.6 生成的，类型表里没有它。以前 unpack_any 直接抛
NotImplementedError，get_footprints()/get_selection() 一有封装就炸，
read_board 拿不到 revision，后面的引擎工具全部无法提交。

    python runtime/kicad/bin/python.exe engine/docs/test_kipy_unknown.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'runtime' / 'python-deps'))

from google.protobuf.any_pb2 import Any  # noqa: E402
import kipy.board  # noqa: E402,F401  （导入即验证语法/依赖）
from kipy.board_types import SKIPPED_TYPES, unwrap, unwrap_all  # noqa: E402
from kipy.proto.board import board_types_pb2  # noqa: E402
from kipy.util.proto import UnknownAnyType, pack_any  # noqa: E402

MISSING = 'type.googleapis.com/kiapi.board.types.ReferencePoint'

pad = board_types_pb2.Pad()
pad.number = '1'
known = pack_any(pad)

unknown = Any()
unknown.type_url = MISSING
unknown.value = b'\x0a\x03abc'

failures = 0

# 1) 未知类型仍然能单独报错（保留旧行为，方便定位）
try:
    unwrap(unknown)
    failures += 1
    print('FAIL 未知类型应抛 UnknownAnyType')
except UnknownAnyType:
    print('OK   单独解包未知类型 -> UnknownAnyType')
except Exception as error:
    failures += 1
    print('FAIL 抛错类型不对:', type(error).__name__)

# 2) 批量解包跳过未知、保留已知
SKIPPED_TYPES.clear()
got = unwrap_all([known, unknown, known])
if len(got) != 2:
    failures += 1
    print('FAIL 应保留 2 个已知对象，实际 %d' % len(got))
else:
    print('OK   批量解包保留已知对象 %d 个' % len(got))
if MISSING in SKIPPED_TYPES:
    print('OK   未知类型被记录:', sorted(SKIPPED_TYPES)[0].split('.')[-1])
else:
    failures += 1
    print('FAIL 未知类型未被记录')

# 3) 只有未知类型时返回空列表而不是抛异常
if unwrap_all([unknown]) == []:
    print('OK   全是未知类型 -> 空列表')
else:
    failures += 1
    print('FAIL 全是未知类型时应返回空列表')

print('结果: ' + ('PASS' if not failures else 'FAIL (%d 项)' % failures))
sys.exit(1 if failures else 0)
