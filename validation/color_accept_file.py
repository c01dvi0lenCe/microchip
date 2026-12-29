"""Compare a photo or an indexed AVI frame offline, without giving G4 a droplet center."""
import argparse
from datetime import datetime
from pathlib import Path
import queue
import threading

import cv2

from dmf.vision.auto_move import locate_field
from dmf.vision.image_io import read_image
from .color_tuning_acceptance import contour, load_pair, save_image, scan
from .color_tuning_trial import dump
from .prepare_g4_color_review import take


def inspect_file(path, index, predictors, output):
    if not path.is_file():
        raise ValueError("找不到原文件。")
    if path.suffix.lower() in {".png", ".bmp", ".jpg", ".jpeg", ".tif", ".tiff"}:
        frame = read_image(path, cv2.IMREAD_COLOR)
        if index != 0 or frame is None:
            raise ValueError("照片请用第 0 帧；文件须为可读取的相机原图。")
    else:
        cap = cv2.VideoCapture(str(path))
        try:
            if not cap.isOpened() or not 0 <= index < int(cap.get(cv2.CAP_PROP_FRAME_COUNT)):
                raise ValueError("打不开录像，或所选帧超出了录像范围。帧号从 0 起算。")
            frame = take(cap, index)
        finally:
            cap.release()
    field = locate_field(frame)
    dest = output / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    dest.mkdir(parents=True, exist_ok=False)
    save_image(dest / "source.png", frame)
    rec = {"source": str(path.resolve()), "avi_index_zero_based": index,
           "source_shape": list(frame.shape), "field_located": field is not None,
           "scope": "segmentation only; outside field unknown; no arrival or electrode command"}
    if field is not None:
        rec["field_xywh"] = list(field.roi)
        for name, predictor in zip(("old", "new"), predictors, strict=True):
            mask, ms, tiles = scan(frame, field, predictor)
            save_image(dest / (name + "_mask.png"), mask)
            save_image(dest / (name + "_overlay.jpg"), contour(frame, mask))
            rec[name] = {"milliseconds": ms, "native_tiles": tiles}
    dump(dest / "result.json", rec)
    return dest, rec


def main():
    import os
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from PIL import Image, ImageOps, ImageTk

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("run", type=Path)
    args = parser.parse_args()
    root = tk.Tk()
    root.title("液滴识别验收 · 离线")
    root.geometry("1040x620")
    toolbar = ttk.Frame(root, padding=10)
    toolbar.pack(fill="x")
    path = tk.StringVar()
    index = tk.StringVar(value="0")
    status = tk.StringVar(value="打开相机原图或原始录像。无需画框，不连接设备。")
    ttk.Button(toolbar, text="选择文件", command=lambda: choose()).pack(side="left")
    ttk.Entry(toolbar, textvariable=path).pack(side="left", fill="x", expand=True, padx=8)
    ttk.Label(toolbar, text="帧号（从 0 起）").pack(side="left")
    ttk.Entry(toolbar, textvariable=index, width=8).pack(side="left", padx=6)
    test = ttk.Button(toolbar, text="检测这一帧", command=lambda: start())
    test.pack(side="left")
    ttk.Label(root, textvariable=status, padding=8, wraplength=950).pack(fill="x")
    body = ttk.Frame(root)
    body.pack(fill="both", expand=True)
    panels = []
    for j, title in enumerate(("原图", "原 G4", "候选模型")):
        body.columnconfigure(j, weight=1, uniform="p")
        ttk.Label(body, text=title, anchor="center").grid(row=0, column=j, sticky="ew")
        lab = ttk.Label(body, anchor="center")
        lab.grid(row=1, column=j, sticky="nsew")
        panels.append(lab)
    body.rowconfigure(1, weight=1)
    result_dir = [None]
    buttons = ttk.Frame(root, padding=8)
    buttons.pack(fill="x")
    open_folder = ttk.Button(buttons, text="打开原尺寸结果", state="disabled",
                             command=lambda: os.startfile(result_dir[0]))
    open_folder.pack(side="left")
    ttk.Button(buttons, text="查看已测样本", command=lambda: os.startfile(args.run / "打开验收.html")).pack(side="right")
    msgs = queue.Queue()
    cached = []

    def choose():
        selected = filedialog.askopenfilename(filetypes=[("相机照片或录像", "*.avi *.mp4 *.mov *.mkv *.png *.jpg *.jpeg *.bmp *.tif *.tiff"), ("所有文件", "*")])
        if selected:
            path.set(selected)
            index.set("0")

    def work(p, i):
        try:
            if not cached:
                cached.extend(load_pair(args.base, args.run))
            msgs.put((inspect_file(p, i, cached, args.run / "自选样本"), None))
        except Exception as exc:
            msgs.put((None, str(exc)))

    def start():
        try:
            p, i = Path(path.get()), int(index.get())
            if not p.is_file() or i < 0:
                raise ValueError
        except ValueError:
            messagebox.showwarning("无法检测", "请选择原文件，并填写非负整数帧号。")
            return
        test.configure(state="disabled")
        open_folder.configure(state="disabled")
        for lab in panels:
            lab.configure(image="")
            lab.image = None
        status.set("正在定位芯片并比较两个模型……")
        threading.Thread(target=work, args=(p, i), daemon=True).start()
        root.after(100, poll)

    def poll():
        try:
            result, error = msgs.get_nowait()
        except queue.Empty:
            root.after(100, poll)
            return
        test.configure(state="normal")
        if error:
            status.set("本次未得到可用结果：" + error)
            return
        dest, rec = result
        result_dir[0] = dest
        open_folder.configure(state="normal")
        files = ["source.png"]
        if rec["field_located"]:
            files += ["old_overlay.jpg", "new_overlay.jpg"]
        for lab, filename in zip(panels, files):
            with Image.open(dest / filename) as im:
                if "field_xywh" in rec:
                    x, y, w, h = rec["field_xywh"]
                    im = im.crop((x, y, x+w, y+h))
                preview = ImageTk.PhotoImage(ImageOps.contain(im, (max(100, body.winfo_width() // 3 - 8), 450)))
            lab.configure(image=preview)
            lab.image = preview
        status.set((f"第 {rec['avi_index_zero_based']} 帧：蓝绿色线是模型轮廓。候选模型整片扫描 {rec['new']['milliseconds']:.0f} ms。"
                    if rec["field_located"] else "未定位到芯片。本帧结果未知，不代表没有液滴。"))

    root.mainloop()


if __name__ == "__main__":
    main()
