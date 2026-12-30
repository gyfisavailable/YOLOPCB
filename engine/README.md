# YOLOPCB 布局布线引擎（KiCad 侧）

从 YOLOPCB 嘉立创EDA 版引擎移植而来的**纯 KiCad 版**引擎：保留原理图、布局、布线算法，
去掉 EasyEDA Run-API 桥接、`run-js.sh`、apply JS 生成和 `~/.yolopcb/*.json` 依赖，
改为直接驱动 KiCad 10 的 python（pcbnew）与 Freerouting。

## 目录

| 路径 | 作用 |
|---|---|
| `paths.py` | 运行期路径解析（内置 KiCad、kicad-cli、Freerouting、python-deps） |
| `cli.py` | 统一命令入口：`seed / layout / headers / route / verify / build / selftest` |
| `apply_board.py` | 一次一个进程的落盘器（板框、布线清理、位置、机械孔） |
| `adapter/kicad_io.py` | `.kicad_pcb` ⇄ seed 交换格式（mil、旋转标定、位号丝印避让、courtyard 盒） |
| `adapter/netlist_in.py` | 网表解析（KiCad .net / Protel2 / design.json） |
| `adapter/build_board.py` | 网表 → 板（封装映射、网络绑定、初始摆放） |
| `adapter/gen_netlist.py` | design.json → KiCad 网表 |
| `adapter/verify_pads.py` | 焊盘级回环验收 |
| `layout/engine_v03..v05.py` | 布局引擎（v04 通用功能区；v05 区域化，需 zones.json） |
| `layout/place_headers.py` | 排针外围化（引擎之前预置并冻结） |
| `layout/refit_outline2.py` | 板框收紧 + 四角安装孔（`plan()` 纯算法） |
| `layout/legalize.py` | **新增**：焊盘级消叠，消除引擎留下的短路/压盘 |
| `layout/optimize_headers.py` | 排针重映射（需设计源） |
| `schematic/schbuild.py` | 网表 → `.kicad_sch`：符号解析、A4 布局、引脚标签、NC、PWR_FLAG、网表比对 |
| `schematic/symbols.py` | 从 `share/kicad/symbols/*.kicad_sym` 切片符号定义与引脚几何（含 extends 继承） |
| `schematic/emit.py` | `.kicad_sch` 写盘器（KiCad 10 格式） |
| `schematic/sch_layout.py` | 原理图布局引擎（从工作区移植，纯算法） |
| `schematic/label_connect.py` | 连线/标签/NC 计划（从工作区移植，纯算法） |
| `route/route_v05.py` | 布线全流程：FR 两遍 + 迷宫补线 + GND 铺铜/缝合/孤岛桥接 |
| `route/route_edit.py` | 单件删除（独立进程，规避 pcbnew 批量删除崩溃） |
| `route/profiles/` | 板级预布表示例（原 STM32F103 Type-C 板） |
| `docs/kicad-engine.md` | 原工作区的 KiCad 侧说明（标定、实测结论、坑清单） |

## 已修：kipy 客户端落后于运行库

现象：板上没有封装时 `read_board` 正常，一旦同步进几十个封装就必报

```
NotImplementedError: Missing type mapping for type.googleapis.com/kiapi.board.types.ReferencePoint
```

根因不是板子，是客户端与运行库的 API 版本差：`runtime/python-deps/kipy`
按 **10.0.6** 生成（`kipy/kicad_api_version.py`），而 `runtime/kicad/bin/pcbnew.exe` 是 **10.0.8**。
10.0.7 起 `GetItems` / `GetSelection` 会捎带 `kiapi.board.types.ReferencePoint`，
`_any_urls` 表里没有它 → `board.get_footprints()` / `get_selection()` 整批解包失败 →
`Editor.context()` 拿不到 revision → 所有需要 `expectedRevision` 的工具（含 `optimize_layout`）全部无法提交。
空板能读，是因为没有任何实例。

修法（已落地，改的是 kipy 而非 KiCad）：

- `kipy/util/proto.py`：把"未知类型"单独立为 `UnknownAnyType(NotImplementedError)`；
- `kipy/board_types.py`：新增 `unwrap_all()`，逐个解包、跳过未知类型，并把类型 URL 记进
  `SKIPPED_TYPE_URLS`；
- `kipy/board.py`：8 处 `[unwrap(item) for item in ...items]`（get_items 系列、get_selection、
  add/remove_from_selection、Group 成员）改用 `unwrap_all`；
- `desktop/editor.py::context()`：如果跳过过东西，就在返回里带 `skippedItemTypes`，
  下次一眼能看出是版本差而不是丢数据。

回归：`engine/docs/test_kipy_unknown.py`（未知类型单独抛错 / 批量跳过 / 全未知返回空 / 记录 URL）。

代价：被跳过的 `ReferencePoint` 是 KiCad 的参考点标记，布局布线用不到；真正新增的**字段**
由 protobuf 兼容（未知字段自动忽略），所以这个补丁能撑到下一次 API 结构变化为止。
根治仍是把 kipy 换成与 pcbnew 同源生成的版本。

## 打包发布

```bash
runtime/kicad/bin/python.exe scripts/package_release.py ../release/YOLOPCB-<日期>-win64.zip
runtime/kicad/bin/python.exe engine/docs/verify_release.py ../release/YOLOPCB-<日期>-win64.zip
```

- 整个便携目录压成一个 ZIP（解压即用），排除 `workspace/`（工程、会话、设置含 API Key、WebView 缓存）、
  `evidence/`（日志）、`__pycache__`、`*.pyc/*.pyo/*.orig`、`node_modules/.cache`。
  实测 64 894 个文件、5.56 GB → 1.42 GB（25%）。
- 用 Python 的 `zipfile` 而不是 Info-ZIP：后者在 Windows 上按本地代码页写文件名、不带 UTF-8 标记，
  换到非中文系统解压会乱码；`zipfile` 对非 ASCII 名字会自动置 UTF-8 位。
- `verify_release.py` 是发布门禁：必需入口、运行时依赖、本版补丁（kipy 容错 / 前端滚动 / 交接确认 /
  组块布局）、禁止项（用户数据与缓存）逐项核对。

发布前值得跑一遍的回归（都在 `engine/docs/`）：

| 脚本 | 覆盖 |
|---|---|
| `test_passive_board.py` | 无芯片板（纯阻容/纯按键）建板→v05/v04 布局→DRC |
| `test_zones_groups.py` | zones.json 三种写法、groups、row/grid/matrix、去重与兜底 |
| `test_kipy_unknown.py` | 客户端遇到运行库新增类型时不整批失败 |
| `test_stage_pause.mjs` | 布局交接后的确认门槛（继续 / 改意见） |
| `test_guard_write.mjs` | 各阶段文件写权限（设计源可写、EDA 文档禁写） |
| `test_stale_stage.mjs` | 网表/分区变更导致的阶段回退 |
| `check_agent.mjs` | agent 模块真实加载 + 系统提示完整性 |
| `check_skills.py` | 技能清单与流程引用一致性 |

换成新的 KiCad / 重新构建前端时注意：`runtime/python-deps/kipy` 的未知类型容错和
`dist/assets/*.js` 的滚动补丁都会丢，需要重新打一次（见上文两节）。

## 给 AI 的手册

引擎的用法手册是一个技能：`agent/skills/pcb-engine/SKILL.md`。整板工作流在
**布局 / 布线 / 验收**三个阶段会把这份手册和阶段技能一起注入提示，AI 不需要自己去翻。
手册里写了：硬规则（写板只能走工具）、两个工具的完整参数、CLI 只读诊断命令、
标准流程与验收标准、`zones.json` / `route_cfg.json` 的字段、报告字段含义、
失败回滚语义和 9 条已知坑。

改引擎行为时，先同步改这份手册——它是 AI 的唯一依据。

## 运行

必须用内置 KiCad 的 python（要 `pcbnew`）：

```bash
export PYTHONPATH="<包根>/runtime/python-deps"
./runtime/kicad/bin/python.exe engine/cli.py layout --project <工程目录>
```

依赖已随包提供：`pcbnew`（KiCad 10.0.8）、`shapely 2.1.2`、`numpy`（已补进
`runtime/python-deps`），Freerouting 2.5.1 原生 CLI（`runtime/freerouting/`）。

## 命令

```bash
# 设计源 ⇄ 网表
cli.py netlist --project <dir> --design design.json --out board.net    # design.json → 网表
cli.py netlist --project <dir> --import-net board.net --out design.json # 网表 → design.json

# 网表 → 原理图（网表是唯一依据；--verify 会导出网表逐连接比对）
cli.py schematic --project <dir> --netlist board.net [--out board.kicad_sch] [--verify]

# 导出 seed（mil 坐标、焊盘、网络、板框），只读
cli.py seed    --project <dir> [--out f.json]

# 整板重排：排针前置 → 引擎 → 消叠 → 板框收紧/加孔 → 落盘 → 回读复核
cli.py layout  --project <dir> [--engine v04|v05] [--zones z.json] [--keep J1,J2]
               [--no-headers] [--no-outline] [--no-legalize]
               [--allow-routed]        # 板上已有走线时必须显式确认（会先清空）
               [--dry-run]             # 只算不落盘

# 排针重映射（需要 design.json 或 .net）
cli.py headers --project <dir> --netlist <file> [--headers J3,J4] [--apply]

# 整轮布线（从布局基线开始，可重放）
cli.py route   --project <dir> [--mp 30] [--skip-fr] [--no-gap]
               [--resnapshot | --baseline <布局板>]

# 官方 DRC（不修改设计）
cli.py verify  --project <dir>

# 网表 → 板
cli.py build   --netlist <file> --out <board.kicad_pcb>

# 几何回归自测
cli.py selftest
```

每个命令写 `<工程>/.yolopcb/engine/<命令>.json`（报告）与 `<命令>.log`（日志）。

## 占位边界用 courtyard，不猜尺寸

seed 里每个器件多了一个 `crt`（courtyard 的本地盒，mil）：由 `kicad_io.courtyard_local()`
用 `BuildCourtyardCaches()` + `GetCourtyard()` 取 F/B 两面并集，再换算到封装本地坐标系。
`engine_v04.Placer.aabb()` 与 `engine_v03.Board.bbox()` 都优先用它：

- courtyard 本身就是"本体 + 焊接/贴装余量"，也是 DRC 判 `courtyards_overlap` 的依据；
- 以前的近似是"焊盘外扩 28mil + 按封装名查表猜本体"，对官方库命名会猜错
  （SOIC-16 被当成 5.0×4.0mm，实际 3.9×9.9mm；0603 的占位虚胖到 3.7mm，courtyard 实际 3.0mm）；
- 没有 courtyard 的封装自动退回旧路径，不影响老库。

实测（20 器件板）：v05 与 v04 的 DRC 都从"2 条 courtyard 重叠 + 丝印告警"降到 **0 error / 0 warning**，
板框没有变大（v05 56.7×42.4mm，v04 62.4×72.9mm）。L3 会给交互件重新定向，旋转后的 courtyard
可能与邻件相撞，所以 `legalize_all` 不再跳过 UI 对。

## 网表驱动的原理图

流程是 **网表 → 区域 → 原理图 → 布局 → 布线 → 验收**：网表决定器件与连接，原理图由它生成、
只负责展示。`schematic` 子命令（工作台里是 `build_schematic` 工具）做四件事：

1. 解析网表（`libsource` 提供 `lib_id`；`design.json` 需要显式 `lib_id`）。
2. 从 KiCad 官方符号库取符号几何（`extends` 继承会展开成自包含定义）。
3. 在 A4 上用移植来的 `sch_layout` 摆位，每个引脚压一个网络标签，未用脚打 NC，
   未被驱动的电源网补 `PWR_FLAG`（LDO 输出等已有 `power_out` 的网不加，否则 ERC 报错）。
4. 写 `.kicad_sch`，再用 `kicad-cli sch export netlist` 导出，按**引脚连通分区**与输入
   网表比对——网络名不同不影响判定。

实测（20 器件 USB-TTL 板）：`verify.ok=true`（17 个多脚网络全一致，0 缺失 0 多余），
ERC 0 违规。限界：单页 A4；多单元符号按 unit 1 处理；手改原理图会在下次重建时被覆盖。

### 为什么原理图的"画布回读"按设计内容比对

工作台的批次校验在回读后会重新保存一次文件，再和写入内容比对。PCB 这边没问题——`.kicad_pcb`
本来就是 `pcbnew.Save()` 写的，跟 KiCad 自己的序列化一致。原理图是这里手写的序列化结果，
KiCad 回读时会**自动重排符号字段位置、把嵌入的 lib_symbols 按当前方言重写、归一化 justify**，
所以整棵语法树必然不同，早先会因此把正确的写入判成"回读不一致"并回滚。

现在原理图这一路改用 `native_sync.schematic_design()`：只哈希设计内容——符号（位号/值/封装/
lib_id/位姿/单元/引脚）、标签（文本+锚点）、NC、导线几何、纸张；忽略序列化表现。真实改动
（挪件、改位号、删标签、少符号）仍会被判失败，错误信息里带当前各项计数。
回归用例：`engine/docs/test_schematic_signature.py`。

写入成功后还会从最终文件再导一次网表比对（`cli.py schcheck`），结果放在工具返回的
`verifyAfterReload` 里；不一致只报告不抛错——此时批次已提交，硬抛会把编辑器留在锁定状态。

## v05 为什么在移植后"效果不好"（已修）

v05 的算法代码与原工作区**逐字节相同**，问题全在输入与外围流程：

| 现象 | 原因 | 修法 |
|---|---|---|
| 没分区就散架（面积 +70%，HPWL +17%） | 缺 `zones.json` 时走"每器件一区"兜底，再按 150mil 区间距摆开 | 分区属于方案阶段；`cli` 现在会自动读工程内 `zones.json`（之前必须显式 `--zones`，工作台工具根本传不进去） |
| 有分区但整板被撑到 113×97mm | 分区里没有 `CORE` 时，引擎临时建 `CORE=[主芯片]`，**却没把它从原分区里摘掉**——同一颗芯片被两个区各布局一次，两个区包围盒互跨 | 建 CORE 时先从其它区移除该芯片 |
| 板框比内容大一圈（内容 48×31mm → 框 78×96mm） | `refit_outline2` 重建板模型时直接改器件 x/y，焊盘仍是导出姿态的绝对坐标 → 包围盒全错。`legalize.py` 里早修过同一处，这里漏了 | 用 `legalize._pose_offsets/_board_at` 按目标姿态重算焊盘 |
| 连接器/排针离群 | v05 之前先跑 `place_headers` 并冻结，排针被钉在旧板边，v05 又把别的件收紧到别处 | v05 跳过 `place_headers`，由自身 L3 贴边放置 |
| 交互件不贴边 | `UI_FP_RE` 用 `^SW_`/`^HDR` 锚点，KiCad 封装名是 `Button_Switch_SMD:SW_…`、`Connector_PinHeader…`，永不命中 | 改为按位号前缀（`EDGE_PREFIX`）+ 冒号后匹配 |
| USB-C 口朝板内 | `YOLOPCB_USB_FLIP` 原来只在原版 runner 里设置 | `cli layout` 跑 v05 时自动置 1 |
| 从网表建板直接失败 | `build_board` 强制要求 EasyEDA→KiCad 封装映射表 | 已是 `Lib:Name` 且库里有该封装的直接透传 |
| 建板自带 101.6×127mm 占位框被继承 | 旧框只是初始摆放的占位，与内容差几十毫米 | 旧框任一边离内容超过 8mm 即视为过期、忽略 |
| **芯片的外围件被排成一行、离芯片 13~26mm** | 分区没写 `CORE` 时，临时核心里只放主芯片、又把它从原区摘掉 → 原区主力件退化成一颗电容（实测 C2），外围件围着那颗电容排开，芯片自己孤零零 | 主芯片在哪个区，就把**整个区**当核心（不再拆散）；只有芯片不属于任何区时才新建 CORE |
| **芯片的外围件被排成一行、离芯片 13~26mm** | 分区没写 `CORE` 时，临时核心里只放主芯片、又把它从原区摘掉 → 原区主力件退化成一颗电容（实测 C2），外围件围着那颗电容排开，芯片自己孤零零 | 主芯片在哪个区，就把**整个区**当核心（不再拆散）；只有芯片不属于任何区时才新建 CORE |

修完实测（20 器件 USB-TTL 板，同一网表）：

| 输入 | 面积 | 板框 | HPWL |
|---|---|---|---|
| v04（通用功能区） | 3276 mm² | 54×60 | 507 mm |
| v05 + 分区（手调板起点） | **2290 mm²** | 59×39 | **358 mm** |
| v05 + 分区（网表新建板） | 2255 mm² | 35×65 | 546 mm |
| v05 无分区 | 5141 mm² | 77×67 | 593 mm |

结论：v05 的优势要"分区 + 从网表新建的板 + 不预置排针"三者齐备才体现；缺分区时它比不上 v04。
同一输入连跑三次结果一致（单程确定性成立）。

## v05 为什么在移植后"效果不好"（已修）

v05 的算法代码与原工作区**逐字节相同**，问题全在输入与外围流程：

| 现象 | 原因 | 修法 |
|---|---|---|
| 没分区就散架（面积 +70%，HPWL +17%） | 缺 `zones.json` 时走"每器件一区"兜底，再按 150mil 区间距摆开 | 分区属于方案阶段；`cli` 现在会自动读工程内 `zones.json`（之前必须显式 `--zones`，工作台工具根本传不进去） |
| 有分区但整板被撑到 113×97mm | 分区里没有 `CORE` 时，引擎临时建 `CORE=[主芯片]`，**却没把它从原分区里摘掉**——同一颗芯片被两个区各布局一次，两个区包围盒互跨 | 建 CORE 时先从其它区移除该芯片 |
| 板框比内容大一圈（内容 48×31mm → 框 78×96mm） | `refit_outline2` 重建板模型时直接改器件 x/y，焊盘仍是导出姿态的绝对坐标 → 包围盒全错。`legalize.py` 里早修过同一处，这里漏了 | 用 `legalize._pose_offsets/_board_at` 按目标姿态重算焊盘 |
| 连接器/排针离群 | v05 之前先跑 `place_headers` 并冻结，排针被钉在旧板边，v05 又把别的件收紧到别处 | v05 跳过 `place_headers`，由自身 L3 贴边放置 |
| 交互件不贴边 | `UI_FP_RE` 用 `^SW_`/`^HDR` 锚点，KiCad 封装名是 `Button_Switch_SMD:SW_…`、`Connector_PinHeader…`，永不命中 | 改为按位号前缀（`EDGE_PREFIX`）+ 冒号后匹配 |
| USB-C 口朝板内 | `YOLOPCB_USB_FLIP` 原来只在原版 runner 里设置 | `cli layout` 跑 v05 时自动置 1 |
| 从网表建板直接失败 | `build_board` 强制要求 EasyEDA→KiCad 封装映射表 | 已是 `Lib:Name` 且库里有该封装的直接透传 |
| 建板自带 101.6×127mm 占位框被继承 | 旧框只是初始摆放的占位，与内容差几十毫米 | 旧框任一边离内容超过 8mm 即视为过期、忽略 |
| **芯片的外围件被排成一行、离芯片 13~26mm** | 分区没写 `CORE` 时，临时核心里只放主芯片、又把它从原区摘掉 → 原区主力件退化成一颗电容（实测 C2），外围件围着那颗电容排开，芯片自己孤零零 | 主芯片在哪个区，就把**整个区**当核心（不再拆散）；只有芯片不属于任何区时才新建 CORE |
| **芯片的外围件被排成一行、离芯片 13~26mm** | 分区没写 `CORE` 时，临时核心里只放主芯片、又把它从原区摘掉 → 原区主力件退化成一颗电容（实测 C2），外围件围着那颗电容排开，芯片自己孤零零 | 主芯片在哪个区，就把**整个区**当核心（不再拆散）；只有芯片不属于任何区时才新建 CORE |

修完实测（20 器件 USB-TTL 板，同一网表）：

| 输入 | 面积 | 板框 | HPWL |
|---|---|---|---|
| v04（通用功能区） | 3276 mm² | 54×60 | 507 mm |
| v05 + 分区（手调板起点） | **2290 mm²** | 59×39 | **358 mm** |
| v05 + 分区（网表新建板） | 2255 mm² | 35×65 | 546 mm |
| v05 无分区 | 5141 mm² | 77×67 | 593 mm |

结论：v05 的优势要"分区 + 从网表新建的板 + 不预置排针"三者齐备才体现；缺分区时它比不上 v04。
同一输入连跑三次结果一致（单程确定性成立）。

## 与 EasyEDA 侧的差异

| 原实现 | 现在 |
|---|---|
| `~/.yolopcb/kicad.json` + `runtime.json` | `paths.py` 解析包内路径，可用 `YOLOPCB_KICAD_ROOT` / `YOLOPCB_FREEROUTING` 覆盖 |
| apply JS → `run-js.sh` 桥接 | JSON `placements` → `apply_board.py` 直接写 pcbnew |
| `java -jar freerouting.jar` | 内置 `freerouting-cli.exe`，`--user_data_path` 按工程隔离 |
| `-mp / -oit` 旧参数 | `--router.autorouter.max_passes=` / `--router.optimizer.improvement_threshold=` / `--router.scoring.via_costs=300` / `--router.copper_to_edge_clearance_um=500` |
| 板级预布表写死在脚本里 | 默认清空，按工程放 `route_cfg.json`（示例见 `route/profiles/`） |
| 渲染必跑（缺 pymupdf 就崩） | 渲染 best-effort，报告先落盘 |
| refit 写 `tests/` 固定路径 | `plan()` 返回结果，文件由调用方决定 |
| 未消叠 | `legalize.py` 按真实焊盘矩形消叠（15 mil） |

## 板级配置

`<工程>/route_cfg.json`（坐标与板文件一致，单位 mm）：

```json
{
  "power_star": {"net": "+3V3", "hub": [51.0, 51.0, "B"], "spokes": [["U1", "1"]]},
  "fix_tracks": [["PA5", "F", [49.05, 54.96], [49.05, 57.3], 0.254]],
  "solid_pads": [["U1", "8"]],
  "gnd_stub_pads": [["U1", "35"]],
  "gnd_prelinks": [[["U1", "23"], ["C7", "2"]]],
  "pre_routes": [],
  "post_fix_targets": []
}
```

`<工程>/zones.json`（engine v05 用，方案阶段写定）。三种写法：`["R1","C1"]`、
`{"refs": [...], "side": "W"}`、`{"groups": [["SW1","R5"], ["SW2","R6"]], "side": "S"}`。
`groups` 在读入时被拆成同边的兄弟区（id `UI_KEYS#1`），L1 各自把按键和它的 R/C 摆成一簇，
L3 再按 `order`（= 声明次序）沿同一条边等距排开；`side` 强制贴边方向，`UI_` 前缀标记交互区。

它是电气意图（电源岛、隔离区、连接器侧、贴边交互件），不是排版分组；交接时会核对
未知位号/重复位号并记录未覆盖器件。缺它时 v05 会退化成"每器件一区"，只能算能跑。

**写入权限**：`design.json` / `board.net` / `zones.json` / `route_cfg.json` 属设计源文本，
任何阶段都能直接写；`.kicad_pcb` / `.kicad_sch` / `.kicad_pro` / `.kicad_dru` 只能走设计工具。
改网表会让原理图及之后阶段作废，改分区只让布局及之后阶段作废。

`v05_layout_baseline.kicad_pcb`：布线基线。`cli.py route` 默认用当前板生成一次，
`--resnapshot` 强制刷新。

## 已知限界

- **pcbnew 批量删除会崩**：所有删除按每进程 ≤4 个图元分批（`apply_board.py`），
  布线重置走整文件拷贝（基线），不是循环 `Remove`。
- **板框替换**依赖"先清空 Edge.Cuts 再画"两步；`apply_board.py` 会在同一进程里
  先记录数量，避免删除后再次枚举图元容器（会抛 `SwigPyObject is not iterable`）。
- **布局质量**取决于 `zones.json` 与 `--keep`。v04 是通用启发式，手调过的板重排后
  面积通常会变大；要贴近手调结果，需要按功能区给 zones 并冻结关键器件。
- **mesh**：`legalize.py` 只保证焊盘不重叠（电气安全），courtyard 压边属于外观问题，
  布局时会把它降级为 warning（与原工作区一致）。

## 移植时修掉的通用性问题（可回灌上游）

原实现只在一套命名环境下验证过，接到任意 KiCad 工程时暴露了几个硬编码假设：

1. **网络名带层级前缀**：KiCad 导出 `/GND`、`/VBUS_IN`，而脚本按 `GND`、`+3V3` 精确匹配。
   影响：DSN 里 GND 没被剥掉（FR 变慢、封死信号口）、PWR 类创建断言失败、铺铜前置检查找不到
   GND、死铜清理把整层铜当死铜删掉。修法：`same_net()` / `find_net()` 统一按裸名比对。
2. **DSN 线宽不是 200**：取决于工程 `min_track_width`（0.127/0.2/0.25）。修法：归一化
   `(width N)` 到目标值，PWR 类的 508 保持。
3. **默认优化阈值 0.0**：会跑满十几轮（实测 20 器件板 6 分钟以上）。改为 0.05，
   `--thorough` 可切回 0.0。
4. **`-mt 1` 单线程**：为可复现性写死，交互场景太慢。改为自动线程数，`--threads 1` 可复现。
5. **渲染依赖 pymupdf**：缺失会让整轮布线在最后一步被判失败。改为 best-effort，报告先落盘。
6. **板级预布表写在源码里**：已清空，改由 `route_cfg.json` 提供（示例见 `route/profiles/`）。
