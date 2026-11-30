"""Configuration package (profiles, merging, validation)."""
from infrastructure.config.profiles import (
    DEFAULTS,
    ConfigError,
    EffectiveProfile,
    build_effective_profile,
    deep_merge,
    load_profile,
    profile_hash,
    validate_profile,
)

__all__ = [
    'DEFAULTS', 'ConfigError', 'EffectiveProfile', 'build_effective_profile',
    'deep_merge', 'load_profile', 'profile_hash', 'validate_profile',
]
