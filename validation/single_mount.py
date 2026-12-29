"""Prepare/review one new apparatus photo. No camera acquisition or electrical I/O."""
import argparse
import json
import math
import shutil
from pathlib import Path

import cv2
import numpy as np

from dmf.vision.auto_move import locate_field
from dmf.vision.calibration import ArrayGridCalibration
from dmf.vision.design_registration import evaluate_registration, file_hash, load_design_map, seal_catalog
from dmf.vision.image_io import read_image
from dmf.vision.registration_audit import CONDITION_FIELDS, validate_final_binding
from dmf.vision.registration_workspace import load_workspace, point_catalog


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def write(path,obj):
    with path.open("x",encoding="utf8") as f:json.dump(obj,f,ensure_ascii=False,indent=2)


def prepare(photo,design,settings,dest):
    spec=read(settings);cond=spec["conditions"];limits=spec["thresholds_px"]
    if spec.get("operator_verified_final_setup") is not True or not all(k in cond and cond[k] not in (None,"") for k in CONDITION_FIELDS):
        raise ValueError("需先记录并核实实际装夹和光学条件")
    if any(not math.isfinite(limits[k]) or limits[k]<=0 for k in ("p95_px","max_px","rmse_px")):
        raise ValueError("请在检查前声明误差限，不使用自动推荐阈值")
    if cond["acquisition_id"]!="live" or spec["reference_sha256"]!=file_hash(photo):
        raise ValueError("须绑定当前装夹拍摄的原始全幅照片")
    m=load_design_map(design,spec["design_map_sha256"])
    approved=read(Path(__file__).resolve().parents[1]/"configs/electrode_design_fbc6_3.json")
    if m.get("source_sha256")!=approved["source_sha256"]:raise ValueError("Gerber 版本不符")
    im=read_image(photo,cv2.IMREAD_COLOR)
    if im is None or list(im.shape[1::-1])!=cond["resolution"] or cond["roi"]!=[0,0,*cond["resolution"]]:
        raise ValueError("本轮仅支持未裁切原始参考图")
    field=locate_field(im)
    if field is None:raise ValueError("无法定位阵列，检查整片是否入镜并对焦")
    grid=ArrayGridCalibration(tuple(field.corners),pitch_mm=3.2)
    h=np.diag([3.2,3.2,1.])@grid._pixel_to_grid
    original="reference"+photo.suffix
    ws=dict(schema="dmf_design_registration_review_v1",simulation=False,
        resource_id=cond["mounting_id"],use_scope="final_apparatus",image_path=original,
        image_sha256=file_hash(photo),image_size=cond["resolution"],design_map_path="design.json",
        design_map_sha256=file_hash(design),design_map_version=m["version"],
        source=dict(kind="native_current_mount_photo",source_image=str(photo.resolve())),
        initial_core_corners_px=np.asarray(field.corners).tolist(),initial_image_to_design_mm=h.tolist(),
        settings_sha256=file_hash(settings),points=point_catalog(m,np.linalg.inv(h)),fit_freeze=None)
    seal_catalog(ws);dest.mkdir(parents=True,exist_ok=False)
    for p,name in ((photo,original),(design,"design.json"),(settings,"settings.json")):shutil.copyfile(p,dest/name)
    write(dest/"workspace.json",ws)
    return dest/"workspace.json"


def export(workspace,reviewer):
    ws=load_workspace(workspace);base=workspace.parent;settings=base/"settings.json"
    if (ws.get("use_scope")!="final_apparatus" or not ws.get("evaluation_freeze") or not reviewer.strip()
            or ws.get("settings_sha256")!=file_hash(settings)):
        raise ValueError("必须先封存本装夹的独立检查，不能采用旧照片或更改误差限")
    result=evaluate_registration(ws)
    if result["status"]!="checked_design_consistency":raise ValueError("检查点未通过")
    spec=read(settings)
    if ws["image_sha256"]!=spec["reference_sha256"] or ws["design_map_sha256"]!=spec["design_map_sha256"]:
        raise ValueError("预声明的图像或地图身份改变")
    conditions=spec["conditions"]
    manifest=dict(schema="dmf_final_calibration_manifest_v1",status="accepted_final_calibration",
        source_scope="final_apparatus",final_height_fixed=True,independently_checked=True,reviewer=reviewer,
        conditions=conditions,reference_sha256=ws["image_sha256"],design_map_sha256=ws["design_map_sha256"],
        image_to_design_mm=result["image_to_design_mm"],acceptance=dict(declared_before_check_review=True,
        thresholds_px=spec["thresholds_px"],measured_px={k:result[k] for k in ("p95_px","max_px","rmse_px")}))
    validate_final_binding(manifest,conditions,ws["image_sha256"],ws["design_map_sha256"])
    write(base/"calibration.json",manifest)
    def asset(p):return dict(path=p.name,sha256=file_hash(p))
    profile=dict(schema="dmf_e1_profile_v1",current_conditions=conditions,reference=asset(base/ws["image_path"]),
        design=asset(base/ws["design_map_path"]),manifest=asset(base/"calibration.json"),checkpoints=asset(workspace))
    write(base/"geometry_only.json",profile)
    return base/"geometry_only.json"


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__);sub=p.add_subparsers(dest="cmd",required=True)
    a=sub.add_parser("prepare")
    for k in ("photo","design","settings","dest"):a.add_argument(k,type=Path)
    b=sub.add_parser("export");b.add_argument("workspace",type=Path);b.add_argument("--reviewer",required=True)
    args=p.parse_args()
    print(prepare(args.photo,args.design,args.settings,args.dest) if args.cmd=="prepare"
          else export(args.workspace,args.reviewer))
