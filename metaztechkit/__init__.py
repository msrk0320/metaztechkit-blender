"""MetaZtech Kit — Blender 5.2+ Extension."""
import importlib
from . import alignment, apps, captures, hygiene, links, setup, spec_loader, validator, ui

_SUBMODULES = (spec_loader, alignment, hygiene, captures, validator, links, setup, ui, apps)


def register():
    for mod in _SUBMODULES:
        importlib.reload(mod)
    ui.register()
    apps.register()


def unregister():
    apps.unregister()
    ui.unregister()
