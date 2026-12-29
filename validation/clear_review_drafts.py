"""Prepare closed-rim outline suggestions only. Never treat an arc as proof of liquid."""
import argparse
from html import escape
import json
from pathlib import Path

import cv2
import numpy as np

from dmf.vision.image_io import read_image
from .color_tuning_acceptance import contour, save_image
from .color_tuning_trial import dump


def outline(im):
    gray = cv2.cvtColor(cv2.GaussianBlur(im, (5,5), 1.1),cv2.COLOR_BGR2GRAY)
    edge = cv2.Canny(gray, 14, 48)
    dist = cv2.distanceTransform(255-edge,cv2.DIST_L2,5)
    cs,_ = cv2.findContours(edge, cv2.RETR_LIST, cv2.CHAIN_APPROX_NONE)
    angle = np.radians(np.arange(360))
    best, best_score = None, 0.
    for c in cs:
        if len(c)<130:
            continue
        for seg in (c, *(c[t:t+k] for k in (160,280,400) for t in range(0,len(c)-k+1,80))):
            (x,y),(a,b),rot = cv2.fitEllipse(seg)
            if not (80<x<420 and 80<y<415 and 170<min(a,b) and max(a,b)<395 and min(a,b)/max(a,b)>.7):
                continue
            u,v = a/2*np.cos(angle), b/2*np.sin(angle)
            sn,co = np.sin(np.radians(rot)), np.cos(np.radians(rot))
            xs,ys = np.rint(x+u*co-v*sn).astype(int), np.rint(y+u*sn+v*co).astype(int)
            if min(xs.min(),ys.min())<2 or max(xs.max(),ys.max())>509:
                continue
            ds=dist[ys,xs]
            # Require edge evidence around the entire perimeter, not one electrode line.
            quadrants = (ds<6).reshape(8,45).mean(axis=1)
            if quadrants.min()<.30 or (ds<4).mean()<.69:
                continue
            score = float(np.exp(-ds/4).mean())
            if score>best_score:
                best_score,best=score,np.column_stack((xs,ys)).astype(np.int32)
    if best is None:
        return None
    mask=np.zeros_like(edge)
    cv2.fillPoly(mask,[best],255)
    return mask


def build(folder):
    records = json.loads((folder/"sources.json").read_text("utf8"))
    dest = folder/"闭合轮廓草稿"
    dest.mkdir(exist_ok=False)
    results = []
    blocks = []
    for i,r in enumerate(records):
        for j,s in enumerate(r["samples"]):
            site=s["sites"].get("T04")
            if not site:
                continue
            im = read_image(folder/site["file"],cv2.IMREAD_COLOR)
            draft = outline(im)
            entry = dict(video=r["video"],avi_index=s["avi_index"],xywh=site["xywh"],input=site["file"],
                         found_closed_rim=draft is not None, identity="unknown", label_status="not_approved")
            detail="未提取，不猜测。"
            if draft is not None:
                stem=f"{i}_{j}"
                save_image(dest/(stem+".png"),draft)
                save_image(dest/(stem+".jpg"),contour(im,draft))
                entry["draft"]=stem+".png"
                detail=f'<a href="{stem}.jpg"><img src="{stem}.jpg"></a>'
            blocks.append(f'<section><h3>{escape(Path(r["video"]).stem)} · 第 {s["avi_index"]} 帧</h3>'
                          f'<a href="../{site["file"]}"><img src="../{site["file"]}"></a>{detail}</section>')
            results.append(entry)
    dump(dest/"drafts.json",results)
    (dest/"打开草稿.html").write_text("""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>透明外观 · 轮廓草稿</title><style>body{font:16px/1.5 "Microsoft YaHei",sans-serif;max-width:850px;margin:auto;padding:16px;color:#203039}img{width:46%;height:auto}section{border-top:1px solid #ddd}h3{overflow-wrap:anywhere}</style>
<h1>透明外观 · 闭合轮廓草稿</h1><p>左侧为相机原图，右侧为边缘拟合草稿，不是 G4 输出。气泡也可能形成闭合轮廓。未标注液滴身份，不用于训练、到位或计算识别率。N02 跨画面的弧边不能用闭合椭圆代替。</p>"""+
        "".join(blocks)+"</html>",encoding="utf8")
    print(f"closed-rim suggestions {sum(r['found_closed_rim'] for r in results)}/{len(results)}")


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("folder",type=Path)
    build(p.parse_args().folder)
