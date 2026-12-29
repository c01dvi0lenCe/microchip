# Upper-Computer Handoff

## P2H1 branch scope

On `codex/backplane-dual-hv-1229`, read [the P2H1 operator notes](docs/p2h1.md).
Only the paired operator window may request dual high voltage. P1M1 stays
monitor-only. Keep the 2:1 target constraint and keep camera, experiment,
simulation and test paths free of automatic power activation.
The P1M1 and external-supply notes below refer to their own targets.

## P1M1 branch scope

Read docs/p1m1.md for the paired monitor branch. The local paths and external-supply assumptions below are legacy context. Use the operator-only main.py and the shared P1 link. The single-drop research UI is opt-in for tests. Matrix acknowledgements, vision evidence and digital backplane signals do not establish the actual voltage.

## Workspace boundary

This repository contains only the PC upper computer:

`D:\Learn\ZJU\有源矩阵\上位机`

STM32 firmware is a separate repository:

`D:\Learn\ZJU\有源矩阵\Droplet代码\Droplet-20x21`

Never mix commits or files between these workspaces.

## Control ownership

- PC: all automatic tasks, camera acquisition, detection, planning, stable-arrival decisions, recovery, logging, and reports.
- STM32: atomic electrode execution and fixed 300 Hz 20 x 21 scanning only.
- STM32 LCD/touch: disconnected manual electrode test only.
- Industrial camera: direct PC USB3/SDK connection; never send camera commands over STM32 serial.
- External DC_PULSE/VREF supplies are recorded, not controlled by the upper computer.

## Closed-loop contract

1. Submit one delta transaction with `BEGIN/SET/COMMIT`.
2. Wait for `ACK:<sequence>:APPLIED`; retry the same sequence at most twice.
3. Treat `APPLIED` as electrical confirmation only.
4. Keep the target electrode active while waiting for vision.
5. Advance only after five consecutive target detections spanning at least 0.25 s.
6. Single-droplet transport uses an 8 s initial wait, a 4 s extension, one replan, then protective pause near 20 s. Multi-droplet, mixing, and splitting use their operation-specific identity-safe hold/retry logic instead of a blind global replan.
7. Use `ALL_OFF` only as an immediate emergency/release operation.

## Key modules

### Chapter 2 experiment mode

`main.py` (chapter 2 tab) / `run_experiment.py` / `dmf/experiment/` is a single-droplet mode specified
by the user on 2026-10-04. It intentionally uses bounded Retry and local source
Recovery instead of the legacy GUI's 8+4-second global replan policy. Do not add
A*, multi-droplet scheduling, or automatic failed-electrode rerouting here.
Read `docs/chapter2-experiment.md` before changing it. Never enable real serial
output in offline/dry_run. State thresholds remain centralized in YAML.
The existing GUI contract above continues to apply to the legacy simulation controller.
`controllers/experiment_controller.py` owns the experiment tab; `experiment_session.py`
runs the engine off the Tk thread and passes the latest frame and final report back.
Close/stop must allow AM release and log flush to finish. Never permit simultaneous
manual/legacy and experiment serial or camera ownership. Chapter 1 scope-test controls
were removed at the user's request; do not restore them when merging older branches.

2026-11-08 exception explicitly authorized by the user: one manual-page
single-electrode cyclic ON/OFF start/stop button (250 ms each) is allowed.
It uses existing atomic transactions and shared timed-task ownership; it is not
a restored Chapter 1 test tab and must not control the external high-voltage supply.

- `app_controller.py`: composition root and shared state.
- `controllers/electrode_transaction.py`: serial atomic transaction client.
- `controllers/arrival_confirmation.py`: stable vision gate.
- `controllers/closed_loop_controller.py`: single/mix/split state machines.
- `controllers/multi_runtime.py`: concurrent droplet runtime.
- `dmf/planning/`: A*, assignment, conflict-safe scheduling.
- `validation/closed_loop_chain/`: independent validator used by Codex, not GUI.

## Before changing code

Read `CONTEXT.md`, `docs/implementation-status.md`, and the design documents under `docs/superpowers/specs/`. Preserve the existing domain language and add tests before protocol or scheduling changes.

## Verification

```powershell
python -m compileall -q main.py app_controller.py controllers dmf simulation validation
python -m unittest discover -s tests -v
python -m validation.closed_loop_chain.run_validation
```

Do not claim physical closed-loop completion until the user runs firmware build/flash, logic-analyzer, oscilloscope, camera-calibration, and real-droplet tests.
