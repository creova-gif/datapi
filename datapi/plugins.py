"""
Datapi Plugin System.

Plugins are plain Python modules that extend generation. Discovery:

- Entry points in the ``datapi.plugins`` group (installed packages).
- Explicit ``--plugin`` arguments: a ``.py`` file path or dotted module
  name, repeatable.

A plugin module may define any of these hooks (all optional):

- ``name`` / ``version``: str attributes used in CLI output.
- ``plan_hook(plan)``: called with the APIPlan after ``create_api_plan``
  and before project emission; may mutate the plan.
- ``generate_hook(plan, output_dir)``: called after ``generate_project``;
  should write extra artifacts under ``output_dir`` and return an
  iterable of project-relative paths it emitted (or None).

Plugin code runs with the user's privileges — only load plugins you
trust. Entry-point plugin failures warn and skip; explicit ``--plugin``
failures are fatal so a typo doesn't silently produce a partial project.
"""

import importlib
import importlib.metadata
import importlib.util
import sys
import warnings
from pathlib import Path
from typing import Any, List, Tuple

ENTRY_POINT_GROUP = "datapi.plugins"

Plugin = Tuple[str, Any]


def _iter_entrypoint_plugins() -> List[Plugin]:
    try:
        eps = importlib.metadata.entry_points()
        if hasattr(eps, "select"):
            eps = eps.select(group=ENTRY_POINT_GROUP)
        else:
            eps = eps.get(ENTRY_POINT_GROUP, [])
    except Exception:
        return []
    plugins: List[Plugin] = []
    for ep in eps:
        try:
            plugins.append((ep.name, ep.load()))
        except Exception as exc:
            warnings.warn(
                f"datapi plugin '{ep.name}' failed to load and was skipped: {exc}",
                RuntimeWarning,
                stacklevel=2,
            )
    return plugins


def _load_module_source(spec: str) -> Any:
    """Loads a plugin from a .py file path or a dotted module name."""
    candidate = Path(spec)
    if candidate.suffix == ".py" and candidate.is_file():
        module_name = f"datapi_plugin_{candidate.stem}"
        mod_spec = importlib.util.spec_from_file_location(module_name, candidate)
        if mod_spec is None or mod_spec.loader is None:
            raise ValueError(f"Cannot load plugin file '{spec}'")
        module = importlib.util.module_from_spec(mod_spec)
        sys.modules[module_name] = module
        mod_spec.loader.exec_module(module)
        return module
    return importlib.import_module(spec)


def load_plugins(explicit: List[str]) -> List[Plugin]:
    """Entry-point plugins plus explicit --plugin sources, in order."""
    plugins = _iter_entrypoint_plugins()
    for spec in explicit or []:
        try:
            module = _load_module_source(spec)
        except Exception as exc:
            raise ValueError(f"Failed to load datapi plugin '{spec}': {exc}") from exc
        plugins.append((spec, module))
    return plugins


def plugin_label(plugin: Plugin) -> str:
    name, module = plugin
    return str(getattr(module, "name", None) or name)


def apply_plan_hooks(plan: Any, plugins: List[Plugin]) -> None:
    for plugin in plugins:
        hook = getattr(plugin[1], "plan_hook", None)
        if callable(hook):
            hook(plan)


def run_generate_hooks(plan: Any, output_dir: Path, plugins: List[Plugin]) -> List[str]:
    """Runs generate hooks; returns project-relative paths they emitted."""
    emitted: List[str] = []
    for plugin in plugins:
        hook = getattr(plugin[1], "generate_hook", None)
        if not callable(hook):
            continue
        result = hook(plan, Path(output_dir))
        if result:
            emitted.extend(str(p) for p in result)
    return emitted
