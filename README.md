# YOLOPCB

> **PCB 全流程自动设计平台** —— 让 AI 只做它擅长的设计决策，把几何计算交给确定性算法，把质量把关交给独立验证器。

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Platform](https://img.shields.io/badge/platform-Windows%20x64%20%7C%20KiCad%2010-blue)
![Language](https://img.shields.io/badge/language-Python%20%7C%20Node.js-informational)

YOLOPCB 是一个在真实 EDA 环境中运行的 PCB 全流程自动设计平台：从一句自然语言需求出发，经过 **环境准备 → 原理图 → 确认门① → 布局 → 确认门② → 布线 → 确认门③ → 铺铜 → DRC → 收尾** 八个阶段、三道人工确认门，交付原理图、PCB、BOM 与生产资料；任何一步失败即停止、修复、重放。

项目由华中科技大学电子信息与通信学院的两名大三本科生**郭宇飞、吴一诺**独立开发，无指导教师、无实验室资源依托。

![YOLOPCB 总体架构](docs/assets/architecture.png)

## 核心判断

**不要让 AI 去做它不擅长的事。**

| 角色 | 负责什么 | 不做什么 |
|---|---|---|
| 大模型智能体 | 需求理解、器件选型、电气网表、分区意图、优先级取舍、异常诊断 | 不推算坐标、不直接生成几何 |
| 确定性算法 | 三层区域化布局、五层优先级布线、铺铜与孤岛修复 | 不做开放式设计决策 |
| 独立验证器 | 逐网对账、真实焊盘间隙、几何连通、孤岛全网图、DRC 终检 | 不参与生成，只给通过/不通过 |

## 关键特性

- **AI 决策 + 算法几何**：AI 只输出可验证的设计意图（网表、`zones.json`、优先级），几何全部由算法求解。
- **网表驱动的原理图一键重建**：六个环节完成解析、布局、连线与绘制，逐网对账，100% 通过且重跑零差异。
- **可读可焊的三层区域化布局**：L1 区内细节 → L2 区域全局 → L3 交互人因；支持真实焊盘矩形碰撞、人因件冻结与排针重映射。
- **五层优先级布线 + 双引擎**：自研 A* 电源/信号布线器 + Freerouting 协商式布线，密集板 45/45 网络全部布通。
- **生成-验收分离 + 幂等纪律**：apply → 导出 → 重跑零差异，失败可安全重放。
- **多智能体并行评审**：数据评审员 + 视觉评审员在每道确认门前独立打分，阻断问题清零才放行。
- **RSI 自进化**：知识、标准、测试、模型四条回路，90 余条工程经验清单随使用持续积累。
- **双平台**：嘉立创EDA专业版与 KiCad 10 共享布局、布线与验证内核。

![八阶段流水线](docs/assets/pipeline.png)

## 实测结果

| 工程板 | 规模 | 原理图 | 布局 | 布线 / 铺铜 | 最终结果 |
|---|---|---|---|---|---|
| CS1238 高精度 ADC 板 | 13 网络 | 13/13 通过，重跑 0 差异 | — | — | 原理图重建与校验标杆 |
| STM32F103 最小系统板 | 24 器件 / 45 网络 | 45/45 通过 | 0 焊盘重叠；晶振对称；排针净空 32.9mil | 45/45 布通；GND 铺铜；54 过孔 | 36.2×67.8mm；300 段走线；DRC 零违规 |
| ESP32-C6 最小系统板 | 15 器件 / 28 网络 | 28/28 通过 | 板框 65.9×48.5mm；无小于 12mil 间隙 | 14/14 信号网连通；GND 孤岛 = 1 | 204 段走线 / 82 过孔；DRC 零违规 |

> 以上为嘉立创EDA专业版路径（AIC 2026 参赛版本）实测数据；KiCad 10 路径已完成 26 器件 / 23 网络 / 88 引脚最小系统板的全链路验证，0 未连接、0 DRC 错误，3 条装配 / 丝印告警收尾中。

<p align="center">
  <img src="docs/assets/stm32-board.png" width="330" alt="YOLOPCB 产出的 STM32F103C8T6 最小系统板">
</p>

## 仓库结构

```text
agent/        Node.js 智能体编排、工具定义与技能文档（SKILL.md）
desktop/      Python / wxPython 桌面宿主：KiCad 会话、设计同步、批处理与回滚
engine/       核心算法引擎（Python）
  schematic/    网表驱动的原理图重建流水线
  layout/       三代布局引擎 v03 / v04 / v05、消叠、排针重映射、板框收紧
  route/        布线主流程、参数配置
  adapter/      KiCad 网表/板级 I/O 与校验
  docs/         引擎说明与回归测试
integrations/ KiCad MCP 辅助集成
scripts/      启动与发布打包脚本
docs/         技术报告与架构图
```

算法引擎与桌面宿主以 Python 为主，智能体编排以 Node.js 为主。详细引擎说明见 [`engine/README.md`](engine/README.md) 与 [`engine/docs/kicad-engine.md`](engine/docs/kicad-engine.md)，技术报告见 [`docs/YOLOPCB-技术报告-2026AIC.pdf`](docs/YOLOPCB-技术报告-2026AIC.pdf)。

## 开源状态

本仓库是 **Windows x64 便携版的源码快照（2026-12-30 首次公开）**：

- 已开放：核心算法引擎（原理图 / 布局 / 布线 / 验证）、桌面宿主、Agent 编排与技能文档、技术报告与架构图。
- 暂未随仓库提供：KiCad 10 / Node / WebView2 等运行时（完整便携包约 1.4GB）、构建后的前端界面资源，以及仍在整理中的部分内部开发笔记。
- 路线图：2027 年发布 v2.0，支持四层板、差分对与阻抗辅助、3D 预览与 DFM 检查；同步完善文档、贡献指南、评测基准与教学案例包，并发布公开版本。

完整可运行的 Windows 便携版及演示视频请关注后续 Releases 更新。

## 相关开源项目

- **[SchemJenny](https://github.com/gyfisavailable/SchemJenny)**：面向立创EDA专业版的原理图检查、修改、重建与跨工程搬运 Agent Skill（MIT 许可）。YOLOPCB 的"AI 出电气意图、脚本做几何"思想在原理图审查与受控修正场景中的延伸。

## 许可

本项目采用 [MIT License](LICENSE)。仓库不包含 KiCad、Freerouting 等第三方运行时的二进制分发；使用这些组件时请遵循其各自许可。

## 致谢

感谢 KiCad、Freerouting 等开源项目，以及嘉立创EDA专业版开放接口为本项目提供的工程基础。
