"""Locate existing offline research fixtures without copying raw experiments."""
from __future__ import annotations

import os
from pathlib import Path


def research_file(relative: str) -> Path:
    """Resolve an exact fixture in either the consolidated or legacy layout."""
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("expected a project-relative fixture path")
    category = "05_仿真/单滴仿真" if path.parts[0] == "仿真结果" else "02_共享数据"
    configured = os.getenv("DMF_RESEARCH_ROOT")
    if configured:
        # Never silently mix an explicit dataset with another one.
        roots = (Path(configured),)
    else:
        roots = (*Path(__file__).resolve().parents[1:],
                 Path("D:/Learn/ZJU/第二章 单液滴视觉闭环"))
    for root in roots:
        for candidate in (root / category / path, root / path):
            if candidate.exists():
                return candidate
    raise FileNotFoundError(
        f"Missing {path}. Set DMF_RESEARCH_ROOT to the corresponding research data root."
    )
