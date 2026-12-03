"""Load the release scripts in ``packaging/`` by path, since they are not part of the ``duotape`` package."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

PACKAGING_DIR = Path(__file__).resolve().parent.parent / "packaging"


def load_packaging_script(relative_path: str, module_name: str) -> ModuleType:
    """Import ``packaging/<relative_path>`` as ``module_name``; registered, so its dataclasses resolve their module."""
    script_path = PACKAGING_DIR / relative_path
    spec = importlib.util.spec_from_file_location(module_name, script_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {script_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module
