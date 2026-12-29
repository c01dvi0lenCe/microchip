"""Offline full-resolution masks, one original AVI frame at a time."""
import argparse
from pathlib import Path
import time

from dmf.experiment.sources import VideoSource
from dmf.vision.g4_model import G4UNetPredictor
from dmf.vision.whole_chip import WholeChipDetector


def review(video,output,factory,limit=None):
    source=VideoSource(dict(video=video,max_frames=limit))
    try:
        detector=WholeChipDetector(factory,output,save_masks=True)
        try:
            for packet in source:
                if not detector.submit(packet):raise RuntimeError(detector.error or 'frame rejected')
                while True:
                    result=detector.poll_result()
                    if result is not None:break
                    if not detector.worker.is_alive():raise RuntimeError(detector.error or 'worker stopped')
                    time.sleep(.005)
                if result.error or result.packet.frame_id!=packet.frame_id:
                    raise RuntimeError(result.error or 'source frame mismatch')
        finally:
            detector.finish();detector.worker.join()
        if detector.error or detector.log.error:raise RuntimeError(detector.error or detector.log.error)
        return detector.completed
    finally:source.close()


if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('video',type=Path);cli.add_argument('output',type=Path)
    cli.add_argument('--model',type=Path,default=Path('models/g4_unet'))
    cli.add_argument('--limit',type=int)
    args=cli.parse_args()
    if args.limit is not None and args.limit<1:cli.error('--limit must be positive')
    print('Saved full-frame masks:',review(args.video,args.output,lambda:G4UNetPredictor(args.model,batch_size=1),args.limit))
