"""Practice the production operator panel on process pipes only.

Usage: python -m validation.dual_preview --firmware ../DropLet-code
Only use a trusted local checkout. Nothing here enumerates or opens a COM port.
"""
import argparse
from pathlib import Path
import queue
import runpy
import tempfile
import tkinter as tk

from controllers.dual_link import OperatorLink
from controllers.electrode_transaction import ElectrodeTransactionClient
from controllers.power_panel import PowerPanel
from validation.dual_pair import PowerPipe


class Practice:
    offline_practice = True
    font_family = "Microsoft YaHei UI"
    colors = dict(panel="white", panel_alt="#eff4f9", text="#102d49", accent="#145995",
                  muted="#33546c", danger="#b03232", btn_off="#dbe5f0")
    hardware_state_uncertain = auto_running = _timed_mix_owned = _experiment_active = False
    active_channels = 0
    _open_loop_release_required = False

    def __init__(self, root, executable):
        self.root = root
        root.title("离线练习  ·  双路高压联动  |  仅连接本机模拟程序")
        root.configure(bg="#f3f6fa")
        root.minsize(960, 440)
        font = self.font_family
        c = self.colors
        head = tk.Frame(root, bg="#163e63")
        head.pack(fill="x")
        tk.Label(head, text="双路联动练习", bg=head["bg"], fg="white",
                 font=(font, 16, "bold")).pack(side="left", padx=21, pady=12)
        tk.Label(head, text="离线模拟   /   不连接设备   /   不写入实验记录", bg=head["bg"],
                 fg="white", font=(font, 10, "bold")).pack(side="right", padx=21)
        self.hint = tk.StringVar(root, "正在连接本机模拟程序…")
        tk.Label(root, textvariable=self.hint, font=(font, 11), bg=root["bg"],
                 fg=c["text"], anchor="w").pack(fill="x", padx=21, pady=12)
        card = tk.Frame(root, bg="white", highlightthickness=1, highlightbackground="#d4e0eb")
        card.pack(fill="x", padx=20)
        row = tk.Frame(card, bg="white")
        row.pack(fill="x", pady=5)
        self._make_button(row, "全关高压与阵列", self.stop, c["danger"], "white").pack(side="right", padx=8)
        self.ser = None
        self.panel = PowerPanel(self, card, row)
        self.panel.bus.set("300")
        graph = tk.Frame(root, bg="white")
        graph.pack(fill="both", expand=True, padx=20, pady=14)
        tk.Label(graph, text="模拟回读   ·   两路使用相同电压刻度", anchor="w", font=(font, 10, "bold"),
                 bg="white", fg=c["text"]).pack(fill="x", padx=12, pady=(10, 2))
        self.readouts, self.bars = [], []
        for name, color in [("主母线", c["accent"]), ("ITO 顶板", "#528ba8")]:
            band = tk.Frame(graph, bg="white")
            band.pack(fill="x", expand=True, padx=12, pady=8)
            tk.Label(band, text=name, anchor="w", width=9, font=(font, 10), bg="white",
                     fg=c["text"]).pack(side="left")
            value = tk.StringVar(root, "—")
            tk.Label(band, textvariable=value, width=10, font=(font, 15, "bold"), anchor="e",
                     bg="white", fg=color).pack(side="right")
            track = tk.Frame(band, height=15, bg="#edf2f6")
            track.pack(side="left", fill="x", expand=True)
            bar = tk.Frame(track, bg=color)
            bar.place(x=0, y=0, relwidth=0, relheight=1)
            self.readouts.append(value)
            self.bars.append(bar)
        tk.Label(graph, text="条长按 0–400 V 等比例显示。数值由软件生成，不代表样机性能。",
                 anchor="w", font=(font, 9), bg="white", fg=c["muted"]).pack(fill="x", padx=12, pady=(0, 9))
        foot = tk.Frame(root, bg=root["bg"])
        foot.pack(fill="x", padx=20, pady=(0, 15))
        self.notice = tk.StringVar(root)
        tk.Label(foot, textvariable=self.notice, font=(font, 9), fg=c["muted"],
                 bg=root["bg"], anchor="w").pack(side="left", fill="x", expand=True)
        self.fault = self._make_button(foot, "模拟过压保护", self._trip, c["btn_off"], c["text"])
        self.fault.pack(side="right")
        self._events = queue.SimpleQueue()
        port = PowerPipe(executable)
        self.ser = OperatorLink(port, notify=self._events.put)
        self.client = ElectrodeTransactionClient(self.ser.send, ack_timeout_s=.45, max_retries=1)
        self.ser.connect(self.client)
        self._tick()
        root.protocol("WM_DELETE_WINDOW", self.close)

    def _make_button(self, parent, text, command, bg, fg):
        return tk.Button(parent, text=text, command=command, bg=bg, fg=fg, relief="flat",
                         padx=10, pady=3, font=(self.font_family, 9, "bold"))

    def log(self, message):
        self.notice.set(message)

    def stop(self):
        self.panel.dismiss()
        if not self.client.all_off():
            self.log("模拟程序无应答，请关闭练习窗口重试。")
        self.panel.refresh()

    def _trip(self):
        if self.ser.ready:
            self.ser.port.inject("@edge 7")

    def _tick(self):
        self.ser.operator_tick()
        while not self._events.empty():
            self.panel.observe(self._events.get_nowait())
        self.panel.refresh()
        s = self.ser.power
        voltages = (s.main_mv, s.ito_mv) if s and s.valid else (None, None)
        for value, text, bar in zip(voltages, self.readouts, self.bars):
            text.set(f"{value/1000:.1f} V" if value is not None else "—")
            bar.place_configure(relwidth=min(1., (value or 0)/400000))
        if self.ser.error:
            self.hint.set("模拟进程已停止。关闭窗口后可重新练习。")
        elif self.panel._confirming:
            self.hint.set("核对主母线、顶板和频率。取消可返回修改，确认后开始模拟。")
        elif s:
            self.hint.set({
                "OFF": "试着把主母线改成 240 V，顶板会自动变成 120 V。选择「开启双路」后还可以取消。",
                "RAMP": "两路分别升压，达到控制条件前半桥保持禁用。",
                "TUNE": "正在调压。半桥暂停，等待两路反馈稳定。",
                "RUN": "试试改变主母线后点「联动调压」，也可以模拟过压保护，观察两路如何停机。",
                "FAULT": "已撤销双路请求。等待模拟读数回落后可清除故障，清除后仍保持关闭。",
            }[s.state])
        self.fault.config(state="normal" if s and s.energized else "disabled")
        self._after = self.root.after(45, self._tick)

    def close(self):
        self.root.after_cancel(self._after)
        self.panel.dismiss()
        try:
            self.ser.close()
        finally:
            self.root.destroy()


def main():
    if not __debug__:
        raise RuntimeError("Assertions required")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--firmware", required=True, type=Path, help="Trusted paired firmware checkout")
    helper = parser.parse_args().firmware.resolve() / "tests/test_p2_power.py"
    with tempfile.TemporaryDirectory() as tmp:
        executable = Path(tmp) / "adapter.exe"
        runpy.run_path(str(helper))["build"](executable)
        root = tk.Tk()
        root.geometry("1040x470")
        Practice(root, executable)
        root.mainloop()


if __name__ == "__main__":
    main()
