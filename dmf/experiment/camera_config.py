"""Shared camera settings with machine-local overrides; no hardware access."""
from copy import deepcopy
from pathlib import Path

from dmf.vision.config import load_yaml


def load_camera_config(path=None):
    path = Path(path) if path else Path(__file__).resolve().parents[2] / 'configs/camera_mvs.yaml'
    config = load_yaml(path)
    if not isinstance(config, dict):
        raise ValueError('camera configuration must be a mapping')
    config = deepcopy(config)
    local = path.with_name(path.stem + '.local' + path.suffix)
    if local.exists():
        override = load_yaml(local)
        if not isinstance(override, dict):
            raise ValueError('local camera configuration must be a mapping')

        def merge(base, values):
            for key, value in values.items():
                if isinstance(value, dict) and isinstance(base.get(key), dict):
                    merge(base[key], value)
                else:
                    base[key] = deepcopy(value)

        merge(config, override)
    source = config.get('source')
    if not isinstance(source, dict):
        raise ValueError('camera source must be a mapping')
    if not isinstance(source.get('parameters', {}), dict):
        raise ValueError('camera source.parameters must be a mapping')
    return config
