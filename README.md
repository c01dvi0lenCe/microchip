# 数字微流控视觉平台

面向 20 x 20 核心电极阵列及 20 个外围储液池/废液池（共 420 个逻辑电极）的上位机仿真、路径规划和视觉闭环验证平台。

## 系统边界

- 所有自动任务、路径规划、视觉识别、稳定到达判断和异常恢复均在 PC 上位机运行。
- STM32F407 只执行电极状态，不处理工业相机图像。
- STM32 板载 LCD/触摸仅用于脱离电脑时的手动电极测试，不承载自动实验。
- 工业相机通过 USB3/厂商 SDK 直接连接 PC；已有MVS采集接口，SDK路径和设备序列号在相机电脑本地配置，实机验收与软件回放分开。
- 外部电源参数固定记录为 `DC_PULSE=0..400 V, 300 Hz`、`VREF/ITO=200 V`；上位机不调节电源，也不设置 STM32 扫描频率。

STM32 固件是独立仓库：`https://github.com/c01dvi0lenCe/DropLet-code`。不要把固件文件放入本仓库。

## 运行

**相机电脑本次要录两段视频：先看[逐步操作卡与交回文件清单](docs/camera-pc-two-recordings.md)。** 文末包含可直接交给另一台电脑 Chat 的接手任务。

```powershell
python -m pip install -r requirements.txt
python main.py
```

## 架构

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

两个仓库必须分别克隆到不同目录，不要互相复制文件。新电脑首次获取上位机：

```powershell
git clone https://github.com/c01dvi0lenCe/microchip.git
cd microchip
git fetch origin
git switch codex/closed-loop-chain-validation
python -m pip install -r requirements.txt
```

新电脑首次获取 STM32 固件：

```powershell
git clone https://github.com/c01dvi0lenCe/DropLet-code.git
cd DropLet-code
git fetch origin
git switch codex/closed-loop-chain-validation
```

已有仓库时，在各自目录分别执行：

```powershell
git status
git fetch origin
git switch codex/closed-loop-chain-validation
git pull --ff-only
```

另一台电脑的 Codex 应先阅读两个仓库各自的 `AGENTS.md`。上位机还需阅读 `CONTEXT.md` 和 `docs/implementation-status.md`；固件还需阅读 `README.md` 与协议设计文档。两边都明确规定：LCD 只做手动测试，所有自动任务均由 PC 上位机执行。

## 第二章单液滴实验入口

统一从 `python main.py` 启动，打开 **第二章单液滴实验** 页。

1. 首次使用可点击 **运行离线合成示例（无需硬件）**，观察右侧画面及状态/动作。
2. 正式运行先复制并填写 `configs/chapter2_experiment.yaml`，点击 **选择配置**。
3. 选择 `offline`（视频）、`dry_run`（相机试运行）或 `experiment`（相机及 AM 输出）。
4. 点击 **开始实验**；需要结束时点击 **停止并释放输出**。
5. 完成后点击 **打开结果目录** 查看 CSV、配置副本和可选图像。每次生成独立运行目录。

实验使用配置中的串口；先关闭手动页的串口连接。实验期间其他控制入口锁定。
原“第一章硬件测试”页及专属控制代码已删除，手动电极和原有仿真保留。

`run_experiment.py` 保留同一实验引擎的命令行入口，默认不发送 AM 命令。
配置、U-Net 导出模型接口、相机 SDK 接口、五状态规则、四动作逻辑与日志说明见
[第二章实验模式](docs/chapter2-experiment.md)。原有多液滴仿真和第二章单液滴策略分别运行。

```powershell
python scripts/create_chapter2_demo.py --output results/chapter2-demo
python run_experiment.py --config results/chapter2-demo/transport.yaml
```

该示例仅验证软件链路，不代表真实 U-Net 或实物闭环已通过验证。
