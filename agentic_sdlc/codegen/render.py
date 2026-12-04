"""Deterministic, spec-driven code generation from Jinja templates.

This is the *fallback* code generator (and the offline default). It renders the
service from the normalised spec's feature set, so the generated code is a pure
function of the approved design: same spec in, byte-identical code out.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined

TEMPLATES = Path(__file__).parent / "templates"

# file -> feature that must be enabled for the file to exist
CONDITIONAL_FILES = {
    "app/cache.py": "redirect_cache",
    "app/auth.py": "api_key_auth",
}

DEFAULT_PARAMS = {
    "version": "1.0.0",
    "rate_limit_per_minute": 60,
    "default_ttl_days": 90,
    "max_ttl_days": 365,
    "cache_size": 1024,
}


def _env() -> Environment:
    return Environment(loader=FileSystemLoader(str(TEMPLATES)), trim_blocks=True, lstrip_blocks=True,
                       keep_trailing_newline=True, undefined=StrictUndefined)


class _P(dict):
    __getattr__ = dict.__getitem__


def render_tree(subdir: str, features: set[str], params: dict[str, Any] | None = None,
                prefixes: tuple[str, ...] = ("",), **extra: Any) -> dict[str, str]:
    """Render every ``*.j2`` under ``templates/<subdir>`` whose path starts with a prefix."""
    env = _env()
    p = _P({**DEFAULT_PARAMS, **(params or {})})
    out: dict[str, str] = {}
    root = TEMPLATES / subdir
    for tpl in sorted(root.rglob("*.j2")):
        rel = tpl.relative_to(root).as_posix()[:-3]
        if not rel.startswith(prefixes):
            continue
        need = CONDITIONAL_FILES.get(rel)
        if need and need not in features:
            continue
        text = env.get_template(f"{subdir}/{tpl.relative_to(root).as_posix()}").render(
            features=features, p=p, **extra)
        out[rel] = text
    return out
