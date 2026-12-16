"""MetaZtech Kit — Blender 5.2+ Extension."""
import importlib
from . import alignment, captures, hygiene, spec_loader, validator, ui

_SUBMODULES = (spec_loader, alignment, hygiene, captures, validator, ui)


def register():
    for mod in _SUBMODULES:
        importlib.reload(mod)
    ui.register()


def unregister():
    ui.unregister()
