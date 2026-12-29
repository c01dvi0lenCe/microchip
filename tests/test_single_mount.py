import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import numpy as np

from dmf.vision.design_registration import file_hash, freeze_fit, record_observation
from dmf.vision.e1_session import load_profile
from dmf.vision.image_io import write_image
from dmf.vision.registration_audit import CONDITION_FIELDS
from dmf.vision.registration_workspace import build_report, load_workspace, save_workspace
from tests.test_registration_workspace import design_fixture
from validation import single_mount as mount


class MountTest(unittest.TestCase):
    def test_held_out_review_binds_only_geometry_and_rejects_drift(self):
        # Rectangles and exact synthetic clicks ONLY test provenance/gates, not accuracy.
        field=NS(corners=((60,60),(260,60),(260,260),(60,260)))
        with tempfile.TemporaryDirectory() as folder:
            base=Path(folder);im=np.zeros((320,320,3),np.uint8)
            image=base/"native.png";write_image(image,im)
            m=design_fixture();approved=mount.read(Path(__file__).resolve().parents[1]/"configs/electrode_design_fbc6_3.json")
            m["source_sha256"]=approved["source_sha256"];design=base/"map.json";mount.write(design,m)
            cond=dict.fromkeys(CONDITION_FIELDS,"unit-test")
            cond.update(acquisition_id="live",resolution=[320,320],roi=[0,0,320,320])
            settings=base/"settings.json"
            mount.write(settings,dict(conditions=cond,reference_sha256=file_hash(image),design_map_sha256=file_hash(design),
                operator_verified_final_setup=True,thresholds_px=dict(rmse_px=1,p95_px=1,max_px=1)))
            with patch.object(mount,"locate_field",return_value=field):
                ws=mount.prepare(image,design,settings,base/"run")
            with self.assertRaises(ValueError):mount.export(ws,"fixture")
            w=load_workspace(ws)
            for role in ("fit","check"):
                for p in w["points"]:
                    if p["role"]==role:record_observation(w,p["point_id"],p["suggested_px"],"test-only")
                if role=="fit":freeze_fit(w)
            save_workspace(ws,w);build_report(ws,figures=False)
            profile=mount.export(ws,"reviewer_fixture")
            packet=NS(image_bgr=im,video_id="live",capture_key=(1,2),
                timing=NS(sensor_offset_x=0,sensor_offset_y=0))
            device=dict(serial_number="unit-test",PixelFormat="unit-test")
            with patch("dmf.vision.e1_session.locate_field",return_value=field):
                geometry,rule,_=load_profile(profile,packet,field,device)
                self.assertEqual(len(geometry.shapes),420);self.assertIsNone(rule)
                with self.assertRaises(ValueError):
                    load_profile(profile,packet,NS(corners=np.asarray(field.corners)+5),device)
                with self.assertRaises(ValueError):
                    load_profile(profile,packet,field,dict(device,serial_number="different"))
