"""Daily real-experiment operator entry; no simulated observations or motion."""

from __future__ import annotations

if __name__ == "__main__":
    import os
    from pathlib import Path
    import subprocess
    import sys

    # IDE "Run file" may use the system Python. Select the project environment
    # before importing Tk, OpenCV or any camera bindings; imports stay side-effect free.
    entry = Path(__file__).resolve()
    env = entry.parent / ".venv-vision"
    if os.name == "nt" and Path(sys.prefix).resolve() != env.resolve():
        exe = "pythonw.exe" if Path(sys.executable).stem.lower() == "pythonw" else "python.exe"
        interpreter = env / "Scripts" / exe
        if interpreter.is_file():
            raise SystemExit(subprocess.call([str(interpreter), str(entry), *sys.argv[1:]]))

    if sys.argv[1:] == ["--check-environment"]:
        from scripts.vision_preflight import main as check_environment
        raise SystemExit(check_environment([]))

import tkinter as tk

from app_controller import STM32MatrixController


def main() -> None:
    import cv2
    # Independent JPEG workers already parallelize across full-size frames.
    cv2.setNumThreads(2)
    root = tk.Tk()
    STM32MatrixController(root, operator_only=True)
    root.mainloop()


if __name__ == "__main__":
    main()
