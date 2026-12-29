"""Index unedited sample videos for appearance review without opening any devices."""
import argparse
import csv
from pathlib import Path
import cv2
from PIL import Image,ImageDraw


def index(root,out):
    videos=sorted(root.rglob("camera*.avi"))
    out.mkdir(parents=True,exist_ok=True);rows=[]
    for j,path in enumerate(videos):
        if j%12==0:
            page=Image.new("RGB",(4*255,3*198),"white");draw=ImageDraw.Draw(page)
        cap=cv2.VideoCapture(str(path))
        try:
            n=int(cap.get(cv2.CAP_PROP_FRAME_COUNT));i=n//2
            cap.set(cv2.CAP_PROP_POS_FRAMES,i);ok,im=cap.read()
            rows.append((j,path.name,n,i,ok))
            x=(j%4)*255;y=(j%12//4)*198
            draw.text((x+3,y+3),f"{j:02d} {path.stem[7:22]} / {i}",fill="black")
            if ok:
                view=Image.fromarray(cv2.cvtColor(cv2.resize(im,(249,170)),cv2.COLOR_BGR2RGB))
                page.paste(view,(x+2,y+20))
        finally:cap.release()
        if j%12==11 or j==len(videos)-1:page.save(out/f"sample_{j//12}.jpg",quality=94)
    with (out/"video_index.csv").open("w",encoding="utf-8-sig",newline="") as f:
        w=csv.writer(f);w.writerow(("sample","video","frame_count","avi_index","decoded"));w.writerows(rows)


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument("source",type=Path);p.add_argument("out",type=Path)
    args=p.parse_args();index(args.source,args.out)
