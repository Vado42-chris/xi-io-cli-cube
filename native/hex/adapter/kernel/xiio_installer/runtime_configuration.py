"""Typed declared runtime configuration for an installed product.

An optional runtime-profile configuration section declares value types and
required settings. Declared profiles fail closed before any configuration write.
Legacy profiles with no section preserve the existing generic writer contract.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

KEY = re.compile(r"^[A-Z][A-Z0-9_]{1,127}$")
TYPES = frozenset({"origin", "origin-list", "https-url", "identifier", "absolute-file", "absolute-path", "generation"})
_ORIGIN = re.compile(r"^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?$")
_HTTPS = re.compile(r"^https://[^\s/]+[^\s]*$")
_IDENT = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_GEN = re.compile(r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")


class RuntimeConfigurationError(RuntimeError):
    pass


@dataclass(frozen=True)
class ConfigSetting:
    key: str
    value_type: str
    required: bool


def parse_configuration(rows: Any) -> tuple[ConfigSetting, ...]:
    if rows is None:
        return ()
    if not isinstance(rows, list):
        raise RuntimeConfigurationError("RUNTIME_CONFIGURATION_ARRAY_REQUIRED")
    seen: set[str] = set()
    out: list[ConfigSetting] = []
    for row in rows:
        if not isinstance(row, dict):
            raise RuntimeConfigurationError("RUNTIME_CONFIGURATION_ROW_OBJECT_REQUIRED")
        key, value_type, required = row.get("key"), row.get("type"), row.get("required")
        if not isinstance(key, str) or not KEY.fullmatch(key):
            raise RuntimeConfigurationError("RUNTIME_CONFIGURATION_KEY_INVALID")
        if key in seen:
            raise RuntimeConfigurationError("RUNTIME_CONFIGURATION_KEY_DUPLICATE:" + key)
        if value_type not in TYPES:
            raise RuntimeConfigurationError("RUNTIME_CONFIGURATION_TYPE_UNKNOWN:" + key)
        if not isinstance(required, bool):
            raise RuntimeConfigurationError("RUNTIME_CONFIGURATION_REQUIRED_FLAG_INVALID:" + key)
        seen.add(key)
        out.append(ConfigSetting(key, value_type, required))
    return tuple(out)


def _valid(value_type: str, value: str) -> bool:
    if value_type == "origin":
        return bool(_ORIGIN.fullmatch(value))
    if value_type == "origin-list":
        parts = [p.strip() for p in value.split(",")]
        return bool(parts) and all(_ORIGIN.fullmatch(p) for p in parts)
    if value_type == "https-url":
        return bool(_HTTPS.fullmatch(value))
    if value_type == "identifier":
        return bool(_IDENT.fullmatch(value))
    if value_type in ("absolute-file", "absolute-path"):
        return value.startswith("/") and ".." not in value.split("/") and "\n" not in value
    if value_type == "generation":
        return bool(_GEN.fullmatch(value))
    return False


def validate_configuration_values(settings: tuple[ConfigSetting, ...], values: Mapping[str, str]) -> dict[str, str]:
    declared = {s.key: s for s in settings}
    for key in values:
        if key not in declared:
            raise RuntimeConfigurationError("RUNTIME_CONFIGURATION_KEY_UNDECLARED:" + key)
    for setting in settings:
        if setting.required and setting.key not in values:
            raise RuntimeConfigurationError("RUNTIME_CONFIGURATION_REQUIRED:" + setting.key)
    for key, value in values.items():
        if not isinstance(value, str) or not value or not _valid(declared[key].value_type, value):
            raise RuntimeConfigurationError("RUNTIME_CONFIGURATION_VALUE_INVALID:" + key)
    return dict(values)
