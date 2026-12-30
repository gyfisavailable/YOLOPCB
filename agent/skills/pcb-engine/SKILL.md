---
name: pcb-engine
description: >-
  移植的布局布线引擎操作手册（engine/ 目录）。整板重排、整轮自动布线、铺铜、seed 导出与 DRC 复查
  都按这份手册执行。Use when the board must be placed or routed end to end with the bundled
  engine. 触发词：引擎布局、引擎布线、跑引擎、重排布局、自动布线、铺铜、seed、route_cfg、
  zones.json、布局基线、移植的脚本。
---

# YOLOPCB 引擎手册

本工作台的布局、布线、铺铜由**移植来的引擎**负责，不是 MCP 的逐个工具。引擎是一组
KiCad 侧的 python 脚本（`engine/`），跑在本包内置的 KiCad 10 python（pcbnew）上。

## 0. 流程与唯一设计源

整板流程是：**网表 → 区域 → 原理图 → 布局 → 布线 → 验收**。

**网表是唯一的设计依据**。器件、位号、网络连接都由它决定；原理图由网表生成，
只负责给用户看，改动原理图不会回改网表。所以：

1. 需求确认后先落网表（`design.json` 或 KiCad `.net`），里面每个器件要带
   `lib_id`（如 `Device:C`）、`value`、`footprint`；网络列到引脚（`U1.16`）。
2. 分区（`zones.json`）属于方案阶段：它决定哪几块电路该聚在一起，是电气意图不是排版。
   多块功能的板必须在方案阶段就写好；到布局阶段才发现缺分区，应退回方案阶段补，
   不要接受 v05 的"每器件一区"兜底（那个结果只是能跑，不可读也不可布）。
   `route_cfg.json`（板级预布表）按需再加。
3. 用 `build_schematic` 从网表生成原理图，工具内部会导出网表逐连接比对——
   不一致就失败，不要手改原理图绕过。
4. 布局、布线、验收按下面的引擎工具执行。

| 事情 | 用什么 |
|---|---|
| 网表 → 原理图 | 工具 `build_schematic` |
| 摆件（整板） | 工具 `optimize_layout` |
| 布线 + 铺铜（整板） | 工具 `autoroute_board` |
| 逐封装微调、撤销、保存 | 工具 `move_components` / `undo_last_move` / `save_board` |
| 原理图、查库、GUI 操作 | KiCad MCP（`mcp__yolopcb_kicad__*`） |
| 局部补一根线 | `route_native_gap` / `route_kicad_tools` 单网 |

**引擎工具会整文件替换 PCB**，所以它带着批次检查点、回读核对和失败回滚；不要绕过它们直接改板。

## 1. 硬规则（违反会丢结果）

0. **文件与阶段**：`design.json`、`board.net`、`zones.json`、`route_cfg.json` 这些设计源
   任何阶段都能直接改；`.kicad_pcb`、`.kicad_sch`、`.kicad_pro`、`.kicad_dru` 只能通过
   设计工具写。改了设计源，后续阶段自动作废，要退回上游重做。
1. **写板只能走工具**：`build_schematic`、`optimize_layout`、`autoroute_board`。不要在终端里直接跑
   `engine/cli.py layout|route`——那不会经过工作台的同步批次，右侧 KiCad 画布会与文件不一致。
2. **调用前必须 `read_board` 取 revision**，并把它作为 `expectedRevision` 传入。引擎改完板，
   revision 会变，下一次操作要重新读。
3. **`autoroute_board` 会把板重置到布局基线** `v05_layout_baseline.kicad_pcb`，当前走线全部丢弃。
   所以它只能用在"纯布局板"上，且不能和分批布线（`route_kicad_tools`）混用。
4. **`optimize_layout` 会清除布线并移动所有器件**。只想挪几个件时用 `move_components`。
5. 引擎报告 DRC 有 error 时不要假装通过：交接检查会拦下，先按报告修，再重新 `run_drc`。

## 2. 两个工具的参数

### build_schematic

```json
{ "netlist": "board.net" }
```

- `netlist`：工程目录内的网表文件名，缺省 `board.net`。
- 前置：网表里每个器件都要有 `libsource`（KiCad 网表自带），或 `design.json` 里显式给
  `lib_id`；缺 `lib_id` 会直接报错，不会猜。
- 行为：解析网表 → 从 `runtime/kicad/share/kicad/symbols` 匹配符号 → A4 自动布局
  → 每个引脚压一个网络标签、未用脚打 NC、每个未被驱动的电源网补 PWR_FLAG
  → 写 `.kicad_sch` → 用 `kicad-cli sch export netlist` 导出并**逐连接比对**。
- 校验口径：比对"引脚连通分区"，与网络名无关（KiCad 两个导出器命名不同也不影响）。
- 返回：`counts`（器件/标签/NC）、`powerFlags`、`verify.ok` 与差异明细。
- 限界：单页 A4；器件多时会拥挤。符号只取 unit 1；多单元符号会按 unit 1 处理。

### optimize_layout

```json
{ "engine": "v04", "keep": ["J1", "JP1"], "expectedRevision": "<64 位 revision>" }
```

- `engine`：`v04`（默认，通用功能区布局）或 `v05`（区域化布局）。v05 会自动读取工程目录下的
  `zones.json`，并且**不预置排针**（由 v05 自己贴边放置）；没有分区文件时它按连通性逐件兜底，
  那个结果只算能跑，不要用它评审。
- `keep`：**不要移动**的位号。注意引擎自己会摆排针（`place_headers`），所以不要为了让排针
  不动而先手工摆——直接把它列进 `keep`。锁定（locked）的封装同样保持原位。
- 返回：`context`（新 revision、器件位置、选区）+ `engine.report`（见第 5 节）。

内部流程（了解即可，不要逐步复现）：
`导出 seed → 排针外围化 → 引擎布局 → 焊盘级消叠 → 板框收紧 + 四角安装孔 → 落盘 → 回读复核`。
板框会按焊盘净空自动外扩，保证铜到板边 ≥0.5mm。

### autoroute_board

```json
{ "mp": 30, "expectedRevision": "<64 位 revision>" }
```

- `mp`：Freerouting 最大轮次，默认 30。改进阈值 0.05，通常第 1 轮就收敛；不要为了"更彻底"
  盲目调大，实测 20 器件板一轮约 20 秒，而整轮流程主要耗时在后处理。
- 前置：板上无走线（纯布局）。已有走线且基线不匹配时会被拒绝，先跑 `optimize_layout`。
- 返回：`engine.report.drc`，含 `violations / unconnected / by_rule`。

内部流程：`重置到布局基线 → 剥 GND → Freerouting 两遍 → SES 回导 → 出口疏通 → 迷宫补线 →
GND 双面铺铜 + 缝合孔 + 孤岛桥接 → 官方 DRC`。整轮 10 分钟量级，期间可以停止。

## 3. CLI（只读诊断用）

整板流程进行中，终端不是可用工具（工作台按阶段管住 shell），上面的能力都已包装成工具；
这一节是给人工排障和工程自测用的。

内置 python，必须在包根执行：

```bash
# 环境（终端里跑时）
set PYTHONPATH=<包根>\runtime\python-deps

# 1) 导出 seed：只读，看器件/焊盘/网络/板框
runtime\kicad\bin\python.exe engine\cli.py seed --project <工程目录>

# 2) DRC 复查：只读，等价于 run_drc，但报告在 .yolopcb\engine\verify.json
runtime\kicad\bin\python.exe engine\cli.py verify --project <工程目录>

# 3) 几何自测：改过引擎代码后跑
runtime\kicad\bin\python.exe engine\cli.py selftest
```

报告都落在 `<工程>/.yolopcb/engine/`：`seed.json`、`layout.json`、`route.json`、`verify.json`、
对应的 `.log`。**这些只读命令随时可以跑**，不会碰板。

其余子命令（`layout` / `route` / `build` / `headers`）会写板，只能在工程未打开时由人手动执行；
在会话里一律用工具。

## 4. 标准流程（对应整板五阶段）

| 阶段 | 做什么 | 验收 |
|---|---|---|
| 1 需求与方案 | 定方案，落网表（design.json / .net） | 方案确认、网表齐全（含 lib_id / footprint） |
| 2 网表与原理图 | `build_schematic` 从网表生成，必要时补 `zones.json` | 网表比对一致、ERC 0 error |
| 3 布局 | 从原理图同步建板 → `optimize_layout`（可先给 `zones.json`） | 板框/安装孔已生成，`run_drc` 无 error，无短路 |
| 4 布线 | `autoroute_board` | `unconnected=0`；有 error 就修（见下） |
| 5 铺铜与验收 | 引擎已铺 GND，先 `query_zones` 确认，缺了才补 → `handoff_board_stage` | DRC 0 error / 0 open / 0 原理图不一致 |

阶段 3 的细节：
1. `read_board` 看当前状态与 revision。
2. 需要区域化布局时，先在工程目录写 `zones.json`（见第 6 节），否则用 `v04`。
3. 调 `optimize_layout`，传 `keep`（固定连接器、按键、需要对齐机械结构的件）。
4. 结束后 `read_board` 确认位置与锁定，再 `run_drc`。

布局交接后工作台会暂停：用户回“继续”才进布线，回别的意见会退回布局并带着那句话重做。
所以第 3 阶段结束时要把分区、间距、`keep` 的取舍说清楚。

阶段 4 的细节：
1. 确认是纯布局（`read_board` 的 components 够、板上没铜）。
2. 调 `autoroute_board`。
3. 读返回的 `engine.report.drc`：
   - `unconnected == 0` 且无 error → 直接进入交接。
   - 有 `copper_edge_clearance` 等单点 error → 用 `route_native_gap` 挪/补，或在 KiCad 里手改，
     然后 `run_drc` 复查。
   - 有 `unconnected` → 按网络分类：同层单缺口用 `route_native_gap`，整网用单网 `repair`，
     差分/等长整组处理。
4. 不要重复跑 `autoroute_board` 来"碰运气"——每次都会重置板子，白丢已修好的部分。

## 5. 报告怎么读

`layout.json`：

- `counts.applied` / `counts.missing`：落盘成功数、找不到的位号（应为 `missing: []`）。
- `outline`：新板框（mil）；`holes`：四角安装孔数量。
- `legalize.residual`：消叠后仍不足 15mil 的焊盘对，**必须为空**，否则人工处理。
- `notes`：排针先行、板框外扩等提示。

`route.json`：

- `drc.unconnected`：未连接数，目标 0。
- `drc.by_rule`：按规则统计，例如 `error/copper_edge_clearance`、`warning/track_dangling`。
- `drc.unconnected_list`：前 20 条未连接明细（网络名 + 端点）。
- `log` / `report`：完整日志与路线报告路径，排查时读这两个文件。

`verify.json`：`drc.errors / warnings / unconnected / passed` + 违规描述列表。

## 6. 工程级配置文件

放在工程目录（与 `board.kicad_pcb` 同级），都是可选：

- `zones.json` —— 方案阶段写定（见第 0 节），`engine=v05` 用，交接时会核对它与板子是否一致
  （未知位号/重复位号直接判失败）。三种写法：
  `["R1","C1"]`、`{"refs":[...],"side":"W"}`、`{"groups":[["SW1","R5"],["SW2","R6"]],"side":"S"}`。
  `groups` = 每个 group 先各自成簇（主力件放第一个），再按 `layout` 拼成 `row`（默认一行）
  或 `grid`（配 `cols`，或 `matrix:[rows,cols]`），整块作为一个刚体参与后面所有阶段。
  `pitch` 可指定组块中心距（mil），不写就取 courtyard 推出的最小值；对齐基准是每组的主力件，
  不是整块外框，所以按键排出来是等距且共线的。
  按键、LED 这类需要排齐的重复件用它；排一行还是矩阵**必须事先与用户确认**并写进文件。
  连接器（Type-C 及其 CC 电阻）写进同一个 `UI_` 区。`{"ZONE": ["R1","C1"], "UI_LED": ["D1","R4"]}`
  （`UI_` 前缀 = 交互区，按信号质心贴边）。没有它时 v05 会退化成"每个器件一个区"，效果差。
- `route_cfg.json` —— 板级预布表，坐标 mm：
  ```json
  {
    "power_star": {"net": "+3V3", "hub": [51.0, 51.0, "B"], "spokes": [["U1","1"]]},
    "fix_tracks": [["PA5","F",[49.05,54.96],[49.05,57.3],0.254]],
    "solid_pads": [["U1","8"]],
    "gnd_stub_pads": [["U1","35"]],
    "gnd_prelinks": [[["U1","23"],["C7","2"]]]
  }
  ```
  示例见 `engine/route/profiles/stm32f103_typec.json`。**只有确有必要时再加**：星形电源、
  口袋 GND 预连是针对密脚 MCU 的补偿手段，普通板留空即可。
- `v05_layout_baseline.kicad_pcb` —— 布线基线，`autoroute_board` 第一次运行会自动从当前
  布局生成。重排布局后再布线，它会自动更新为最新布局。

## 7. 失败与回滚

- 引擎失败（非零退出）时，工作台会**整批回滚**到批次检查点，并原样报告错误尾部。此时不要
  重复提交同一条指令——先读报告和 `.log` 定位原因。
- 原理图回读报"画布回读与修改结果不一致"：说明重存后有符号/标签/NC/导线**真的丢了或变了**，
  错误信息会写当前计数。别重试，先看是不是网表里有引擎不认识的符号或重复位号。
- `verifyAfterReload` 为 false：文件已写入，但回读后的网表与网表源对不上，按网表修，别改图。
- 同步锁未释放（`同步未确认`）：说明有工具进程没退干净。让用户点"恢复同步"，或停止任务后
  重新发起；期间不要继续写板。
- 停止任务会杀 Freerouting / 引擎子进程，已提交的修改保留在最后一个检查点之后。
- 结果不确定（连接中断、超时）时按"未完成"处理：重新 `read_board` 核对实际画布，不要假设成功。

## 8. 已知坑

1. **pcbnew 批量删除会崩**（SWIG）。所有删除已按每进程 ≤4 个图元分批，不要自己在 python 里
   循环 `board.Remove()`。
2. **网络名带层级前缀**：KiCad 存 `/GND`、`/VBUS_IN`。脚本已用 `same_net()` 兜住，自己写脚本
   时不要用 `== 'GND'` 判等。
3. **DSN 线宽随工程规则变化**（0.127/0.2/0.25），不要断言 200。
4. **优化阈值 0.0 会跑十几轮**（20 器件板 6 分钟以上）。默认 0.05 已足够。
5. **布局面积**：v04 是通用启发式，手调过的板重排后通常更大（实测 35×18mm → 51×58mm）。
   要贴近手调结果，必须给 `zones.json` 并用 `keep` 冻结关键件。
6. **不要先手工摆排针再调 `optimize_layout`**：引擎会重算排针位置。要保留就传 `keep`。
7. **不要重复铺铜**：`autoroute_board` 已铺 GND 双面。补铜前先 `query_zones`，同网同层不要再加。
8. **不要重复跑 `autoroute_board`**：每次都从基线重置，之前修的残余会丢。
9. 四角安装孔画在 `Edge.Cuts` 上（φ3mm），不是封装焊盘；改板框时注意别删掉。

## 9. 与其他工具的边界

- 原理图、器件库、GUI 对话框：只能用 KiCad MCP，引擎不碰原理图。
- `route_kicad_tools`（分批选网布线）与 `autoroute_board` 二选一：前者适合"只布 USB 差分对"
  这类局部任务，后者适合整板。已经分批布过线就不要再用 `autoroute_board`。
- `run_drc` / `run_erc` 查的是**已保存文件**；引擎工具会先保存再跑，所以引擎之后直接 `run_drc`
  看到的就是最新结果。
