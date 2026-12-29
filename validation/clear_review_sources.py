"""Collect unlabelled time-separated evidence at corresponding chip sites in other recordings."""
import argparse
from html import escape
import json
from pathlib import Path

import cv2
import numpy as np

from dmf.vision.auto_move import locate_field
from .color_tuning_acceptance import save_image
from .color_tuning_trial import dump
from .prepare_g4_color_review import take


def build(root, out):
    rows = json.loads((root/"人工复核归档"/"复核归档_v2.json").read_text("utf8"))["items"]
    refs = {r["id"]:r for r in rows if r["id"] in ("T04","N02")}
    source = Path(refs["T04"]["source"])
    cap = cv2.VideoCapture(str(source))
    try:
        ref = locate_field(take(cap, refs["T04"]["frame"]))
    finally:
        cap.release()
    if not ref:
        raise ValueError("reference field not found")
    points = np.float32([[r["roi"][0]+256, r["roi"][1]+256] for r in refs.values()])
    dest = out/"透明样本待核"
    dest.mkdir(exist_ok=False)
    records = []
    articles = []
    for i, video in enumerate(p for p in sorted(source.parent.parent.rglob("camera_*.avi")) if p != source):
        cap = cv2.VideoCapture(str(video))
        try:
            n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            if n < 3:
                continue
            indices = sorted(set((n//4,n//2,3*n//4)))
            record = {"video":str(video),"automatic_labels":False,"samples":[]}
            strip = []
            for j, idx in enumerate(indices):
                im = take(cap, idx)
                field = locate_field(im)
                thumb = cv2.resize(im,(840,round(im.shape[0]*840/im.shape[1])),interpolation=cv2.INTER_AREA)
                row = {"avi_index":idx,"field_located":field is not None,"sites":{}}
                images = []
                if field:
                    H = cv2.getPerspectiveTransform(np.float32(ref.corners), np.float32(field.corners))
                    mapped = cv2.perspectiveTransform(points[None], H)[0]
                    for sid,(x,y) in zip(refs,mapped):
                        x,y = int(round(x))-256,int(round(y))-256
                        if not (0<=x<=im.shape[1]-512 and 0<=y<=im.shape[0]-512):
                            continue
                        file = f"{i}_{j}_{sid}.png"
                        save_image(dest/file, im[y:y+512,x:x+512])
                        row["sites"][sid] = {"xywh":[x,y,512,512],"file":file}
                        scale = 840/im.shape[1]
                        cv2.rectangle(thumb,(round(x*scale),round(y*scale)),(round((x+512)*scale),round((y+512)*scale)),(255,200,0),2)
                        images.append((file, f"{sid} 对应区域"))
                file = f"{i}_{j}_context.jpg"
                save_image(dest/file,thumb)
                row["overview"] = file
                images.insert(0,(file,"整幅原图定位"))
                strip.append(f"<h3>第 {idx} 帧</h3><div>"+"".join(
                    f'<figure><a href="{f}"><img loading="lazy" src="{f}"></a><figcaption>{title}</figcaption></figure>' for f,title in images)+"</div>")
                record["samples"].append(row)
            records.append(record)
            articles.append("<details><summary>"+escape(video.name)+"</summary>"+"".join(strip)+"</details>")
        finally:
            cap.release()
    dump(dest/"sources.json", records)
    (dest/"打开对照.html").write_text("""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>原始录像 · 透明样本候选</title><style>body{font:16px/1.55 "Microsoft YaHei",sans-serif;color:#203039;max-width:1050px;margin:auto;padding:16px}div{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px}figure{margin:0}img{width:100%}summary{cursor:pointer;padding:8px 0;overflow-wrap:anywhere}</style>
<h1>透明样本候选 · 其他原始录像</h1><p>各取四分之一、中点、四分之三帧。蓝框按芯片位置映射，不代表模型检测到液滴，也不能据此认定不同录像里是独立样品。未定位时仅保留整幅图。未将任何一张用于本次训练或计分。</p>"""+
        "".join(articles)+"</html>",encoding="utf8")
    print(f"{len(records)} additional recordings; {sum(len(r['samples']) for r in records)} source frames")


if __name__ == "__main__":
    p=argparse.ArgumentParser()
    p.add_argument("root",type=Path)
    p.add_argument("out",type=Path)
    args=p.parse_args()
    build(args.root,args.out)
