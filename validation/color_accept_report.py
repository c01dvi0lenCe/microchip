"""Portable offline report for the fixed reviewed G4 appearance trial."""
import argparse
from html import escape
import json
from pathlib import Path


def report(run):
    ev = run / "evaluation"
    crops = json.loads((ev / "crops.json").read_text(encoding="utf8"))
    scans = json.loads((ev / "full_chip.json").read_text(encoding="utf8"))
    sections = []
    for rec in scans:
        if rec["field_located"]:
            pairs = []
            for sid in rec["ids"]:
                a, b = (rec[k]["sites"][sid] for k in ("old", "new"))
                if b is None:
                    desc = "超出定位区域，未知"
                elif "best_object_iou" in b:
                    desc = f"主体 IoU {a['best_object_iou']:.3f} → {b['best_object_iou']:.3f}"
                elif "probe_fraction" in b:
                    desc = "探针前景比例 " + " / ".join(f"{x:.0%}" for x in b["probe_fraction"])
                else:
                    desc = f"干扰区前景 {b['foreground_in_negative_window_px']} 像素"
                pairs.append(f"<li>{sid}：{desc}</li>")
            strip = "".join(f'<figure><a href="evaluation/{rec[k]["overview"]}"><img loading="lazy" src="evaluation/{rec[k]["overview"]}"></a><figcaption>{name} · {rec[k]["ms"]:.0f} ms</figcaption></figure>'
                            for k, name in (("old","原 G4"),("new","候选模型")))
            result = "<ul>" + "".join(pairs) + f"</ul><div class='strip two'>{strip}</div>"
        else:
            result = "<p>芯片未定位：本帧不能做整片检测，不能算作没有液滴。</p>"
        sections.append(f'<details><summary>{escape(rec["video"])} · 第 {rec["frame"]} 帧</summary>{result}</details>')
    cards = []
    order = ("W05","W06","R02","G01","G02","B02","T04","N02","T01","T02","T03","N03")
    notes = {"N02": "透明弧线左侧 / 左下深色滴 / 弧线外侧，三个位置分别检查。",
             "T04": "透明液滴，中央探针未被识别；其他深色物体的前景不能代替它。",
             "B02": "蓝滴主体探针；轮廓未获确认，不计算 IoU。"}
    for sid in (*order, *sorted(set(crops) - set(order))):
        r = crops[sid]
        role = "留出录像" if r["role"] != "train" else "训练样本（不计验收）"
        a, b = r["old"], r["new"]
        if "best_object_iou" in b:
            stat = f"已确认主体轮廓 IoU：{a['best_object_iou']:.3f} → {b['best_object_iou']:.3f}"
        elif "probe_fraction" in b:
            stat = "候选模型的探针前景：" + " / ".join(f"{v:.0%}" for v in b["probe_fraction"])
        else:
            stat = f"指定干扰区前景像素：{a['foreground_in_negative_window_px']} → {b['foreground_in_negative_window_px']}"
        strip = "".join(f'<figure><a href="evaluation/{sid}/{name}"><img loading="lazy" src="evaluation/{sid}/{name}"></a><figcaption>{label}</figcaption></figure>'
                        for name,label in (("raw.png","相机原图"),("old_overlay.jpg","原 G4"),("new_overlay.jpg","候选模型")))
        cards.append(f'<article><h3>{sid} · {escape(r["identity"])} <small>{role}</small></h3><p>{escape(r["video"])} · 第 {r["frame"]} 帧</p><div class="strip">{strip}</div><p>{stat}。{notes.get(sid,"")}</p></article>')
    page = """<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>G4 液滴识别验收</title><style>
*{box-sizing:border-box}body{font:16px/1.55 "Microsoft YaHei",sans-serif;color:#203039;background:white;margin:auto;max-width:1040px;padding:18px}h1{font-size:25px}h2{font-size:21px;border-top:1px solid #c1cbd0;padding-top:18px}p,summary{overflow-wrap:anywhere}summary{padding:8px 0;cursor:pointer}figure{margin:0}img{display:block;width:100%;height:auto}figcaption,small{font-size:14px;color:#526269}small{font-weight:400}article{padding:12px 0;border-bottom:1px solid #dce1e4}.strip{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px}.two{grid-template-columns:repeat(2,minmax(0,1fr))}a{color:#135e76}</style>
<h1>G4 液滴识别 · 离线验收</h1>
<p><strong>结论：彩色及白色样本有改善，透明样本仍漏检。这版未部署，不得作为到位或电极切换依据。</strong></p>
<p>4 段未参与本次微调的录像抽查了 5 个源帧，其中 4 帧自动定位到芯片。只评估有确认记录的主体，未标注区域不算背景。不同录像不等于不同装夹；白滴留出录像与训练录像来自同一天。</p>
<nav><a href="#blind">整片盲检</a> · <a href="#roi">逐样本对照</a> · <a href="evaluation/full_chip.json">盲检明细</a> · <a href="evaluation/five_frames.json">相邻五帧输出（无逐帧真值）</a></nav>
<h2 id="blind">整片盲检</h2><p>不提供液滴中心，先自动定位芯片，再按原始像素分块扫描。IoU 为模型前景中最佳单个连通区域与人工确认主体的交并比，按复核窗口计算。整片耗时仅含分块扫描，未包含采集、录像及 GUI。</p>"""
    if (run / "透明样本待核" / "打开对照.html").is_file():
        page += '<p><a href="透明样本待核/打开对照.html">查看其他录像中的透明样品候选位置（未用于训练或计分）</a></p>'
    if (run / "透明样本待核" / "闭合轮廓草稿" / "打开草稿.html").is_file():
        page += '<p><a href="透明样本待核/闭合轮廓草稿/打开草稿.html">透明轮廓草稿与原帧对照（非 G4 识别结果）</a></p>'
    page += "".join(sections) + "<h2 id='roi'>逐样本对照</h2><p>每块为 512 × 512 原始像素；蓝绿色线是分割轮廓。探针仅用于诊断，不是人工轮廓或到达判据。</p>" + "".join(cards)
    (run / "打开验收.html").write_text(page + "</html>", encoding="utf8")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("run", type=Path)
    report(p.parse_args().run)
