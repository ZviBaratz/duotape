# Stands for any module PyGObject builds from GObject introspection data: every name in it is Any. See __init__.pyi.
from typing import Any

def __getattr__(name: str) -> Any: ...
