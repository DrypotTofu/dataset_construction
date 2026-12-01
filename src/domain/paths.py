"""Portable lexical constraints for names used in session artifacts."""
from pathlib import PureWindowsPath
import re

_INVALID_COMPONENT = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def path_component(name: str) -> str:
    """Validate a single portable filename component."""
    if (not isinstance(name, str) or not name or name.endswith((' ', '.'))
            or _INVALID_COMPONENT.search(name) or PureWindowsPath(name).is_reserved()):
        raise ValueError(f'invalid path component: {name!r}')
    return name


def session_relative_path(value: str) -> str:
    """Validate a lexical path relative to the session root."""
    if not isinstance(value, str):
        raise ValueError('session path must be a string')
    if value not in ('', '.'):
        for name in re.split(r'[/\\]', value):
            path_component(name)
    return value
