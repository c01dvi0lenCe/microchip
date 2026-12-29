# 数字微流控视觉平台 · P2H1 双路高压背板

在 `main.py` 的主窗口输入主母线目标，ITO 顶板目标自动取一半。状态栏分别显示两路反馈和半桥请求，红色全关同时撤销双路高压请求与阵列选通。连接、启动软件、视觉检测、故障复位和重新连接都不会自动开启高压。

**先读[双路版使用说明与离线联调](docs/p2h1.md)**。本版可以向配套固件发出真实的硬件控制请求。目前仅有软件验证。未经参考电源、反馈和独立保护核验，不进行实物高压联调。可用 `python -m validation.dual_preview --firmware ../DropLet-code` 在本机离线练习。

| 识别结果 | 界面行为 |
| --- | --- |
| [配套 P2H1 固件](https://github.com/c01dvi0lenCe/DropLet-code/tree/codex/backplane-dual-hv-1229) | 支持双路联动、阵列与状态记录。两端分支均为 `codex/backplane-dual-hv-1229`。 |
| [P1M1 监测版](docs/p1m1.md) | 保留数字监测和阵列控制，锁定高压操作。 |
| 无背板版、关断诊断版或未知固件 | 无法通过配对，禁止进入控制会话。 |

本分支从监测版 `ef8739d` 开发。工业相机留在电脑端，电极阵列仍有 420 个逻辑地址。

## 系统边界

- 所有自动任务、路径规划、视觉识别、稳定到达判断和异常恢复均在 PC 上位机运行。
- STM32F407 执行电极状态、双路反馈调节、半桥时序和故障停机。
- P2H1 使用无屏固件，由上位机操作。
- 工业相机通过 USB3/厂商 SDK 直接连接 PC；已有MVS采集接口，SDK路径和设备序列号在相机电脑本地配置，实机验收与软件回放分开。
- P2H1 支持半桥激励频率设定。阵列刷新独立计时，固定标称 300 Hz。

STM32 固件是独立仓库：`https://github.com/c01dvi0lenCe/DropLet-code`。不要把固件文件放入本仓库。

## 运行

默认界面有手动电极和路径规划两个页签。相机录像工作流另见[逐步操作卡](docs/camera-pc-two-recordings.md)。

```powershell
python -m pip install -r requirements.txt
python main.py
```

## 架构

- `controllers/power_panel.py` 管理目标、确认和回读。
- `controllers/dual_link.py` 与 `controllers/dual_power.py` 负责配对、串口会话、回执检查与通信超时。
- `dmf/p1_journal.py` 在上位机日志中一并记录高压请求、反馈、故障与阵列事务。

**相机电脑第一次安装或更新：**见[代码、模型下载与无硬件自检](docs/camera-pc-quickstart.md)。已安装的电脑先核对分支，不要覆盖本地 SDK 配置。随后按[30 秒空载录像验收](docs/camera-recording-30s.md)验证实际取帧。默认`main.py`是纯实物操控界面；U-Net 只显示和记录，不自动切换电极。[完整检测部署说明](docs/whole-chip-realtime-vision.md)

**日常拍摄：**开启预览即自动查找芯片和移动液滴，随后局部跟踪；无需框选、点滴或切换显示。录像可中途独立启停，完整原片不带标记。每段从“打开本次实验”查看。检测只读，不据此切换电极。见[操作和验收](docs/implementation-status.md)。

- `main.py`：Tkinter 程序入口。
- `app_controller.py`：上位机装配入口，仅保留公共类、领域常量和初始化状态。
- `controllers/ui_controller.py`：窗口、页签和操作控件构建。
- `controllers/canvas_controller.py`：电极画布几何、绘制和点击交互。
- `controllers/operation_planning.py`：移动、循环、混合、分裂和多液滴任务规划。
- `controllers/task_control.py`：任务启停、复位、步进调试和故障注入入口。
- `controllers/multi_runtime.py`：多液滴并行调度、视觉健康检查和安全保持。
- `controllers/closed_loop_controller.py`：移动、循环、混合与分裂的闭环状态推进和恢复。
- `controllers/simulation_controller.py`：仿真参数、手动液滴和指标统计。
- `controllers/persistence_controller.py`：设置快照、撤销和预设导入导出。
- `controllers/hardware_runtime.py`：STM32 串口、电极命令和生命周期管理。
- `controllers/electrode_transaction.py`：自动任务的原子批量电极事务、ACK 和重试。
- `controllers/arrival_confirmation.py`：连续 5 帧且至少 0.25 s 的视觉稳定到达门。
- `controllers/camera_controller.py`：仿真画面和 PC 侧工业相机适配接口。
- `dmf_simulation.py`：兼容入口，保证既有导入不变。
- `dmf/layout.py`：阵列拓扑、电极编号、储液池与废液池定义。
- `dmf/planning/`：A*、液滴分配和多液滴冲突安全调度。
- `dmf/motion.py`：液滴运动模型。
- `dmf/vision/`：仿真视觉兼容层及独立离线视觉实验框架。
- `controllers/`：STM32 串口命令适配。
- `simulation/`：仿真参数和实验指标。
- `validation/closed_loop_chain/`：独立的软件链路验证器，不进入 GUI。

领域词汇见 `CONTEXT.md`，硬件与仿真实现状态见 `docs/implementation-status.md`。

## 验证

```powershell
python -m py_compile main.py app_controller.py dmf_simulation.py droplet_video_analysis.py
python -m unittest discover -s tests -v
python -m validation.closed_loop_chain.run_validation
python -m validation.dual_pair --firmware ../DropLet-code
python -m validation.p1_pair --firmware ../DropLet-code
```

链路验证器重放移动、混合、分裂、循环、CSE、ZJU 和 CSC，并输出：

- `validation/closed_loop_chain/output/closed_loop_chain_summary.csv`
- `validation/closed_loop_chain/output/closed_loop_chain_summary.md`

软件 PASS 不等于实物 PASS。Keil 编译/烧录、示波器、逻辑分析仪、相机标定和真实液滴实验仍需在硬件到位后完成。

## 离线视觉实验

第一阶段统一框架支持阈值分割和显式空白背景差分，输出同构的Mask、质心、覆盖率、距离、基于时间戳的速度及评测数据。它不改变现有GUI闭环流程，也不预设U-Net或五状态阈值。

```powershell
python -m dmf.vision extract-frames --video input.mp4 --video-id pilot01 --output-dir data/frames/pilot01
python -m dmf.vision validate-dataset --manifest data/splits/manifest.csv --annotations data/annotations/pilot.csv
python -m dmf.vision run-baseline --config configs/experiment.yaml
python -m dmf.vision evaluate --results results/pilot/frame_results.csv --ground-truth data/annotations/pilot.csv --electrode-map configs/electrode_map.yaml --output-dir results/pilot/evaluation
python -m dmf.vision render-map --image chip.png --electrode-map configs/electrode_map.yaml --output results/electrode_map_overlay.png --zoom-electrodes 1,20,190,191,381,400
python -m dmf.vision export-timeseries --results results/pilot/frame_results.csv --output results/pilot/transport_timeseries.csv
```

配置和数据格式见 `docs/vision-experiment-framework.md`。原始视频、帧、Mask和运行结果默认不提交Git。

## 在另一台电脑同步

在新的父目录分别获取两个仓库，保留原有项目和本地 SDK 配置。

```powershell
git clone --single-branch --branch codex/backplane-dual-hv-1229 https://github.com/c01dvi0lenCe/microchip.git
git clone --single-branch --branch codex/backplane-dual-hv-1229 https://github.com/c01dvi0lenCe/DropLet-code.git
git -C microchip status -sb
git -C DropLet-code status -sb
```

## 单液滴实验命令行

`main.py` 保留日常操控界面，研究用单滴实验通过 `run_experiment.py` 启动。先在空结果目录运行[离线合成示例](docs/p1m1.md#离线自检)。实验算法与 [记录格式](docs/chapter2-experiment.md) 沿用原研究版本。它与便携平台硬件验证的实测要求分开。
