"""Keep processing persistence off the application wall clock."""

from __future__ import annotations

import ast
from pathlib import Path


BACKEND_ROOT = Path(__file__).resolve().parents[1]


def _application_clock_calls(source: str, path: str) -> list[str]:
    module = ast.parse(source)
    imports = {}
    clock_modules = {"datetime", "time"}
    for node in ast.walk(module):
        if isinstance(node, ast.Import):
            imports.update(
                (alias.asname or alias.name, alias.name)
                for alias in node.names if alias.name in clock_modules
            )
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module in clock_modules:
            imports.update(
                (alias.asname or alias.name, f"{node.module}.{alias.name}") for alias in node.names
            )
    violations = []
    for definition in module.body:
        startup = path == "app/workers/recovery.py" and getattr(definition, "name", None) == "recover_startup"
        for node in ast.walk(definition):
            if not isinstance(node, ast.Call):
                continue
            function = ast.unparse(node.func)
            if startup and function == "reap_expired_processing_attempts":
                recovery_now = next((kw.value for kw in node.keywords if kw.arg == "now"), None)
                if not isinstance(recovery_now, ast.Name) or recovery_now.id != "now":
                    violations.append(f"{path}:{node.lineno}: reaper must receive the caller's now")
            root, separator, suffix = function.partition(".")
            qualified = f"{imports.get(root, root)}{separator}{suffix}"
            if qualified in {"_utc_now", "datetime.now", "datetime.datetime.now", "time.time"} or qualified.rsplit(".", 1)[-1] == "utcnow":
                violations.append(f"{path}:{node.lineno}: {function}")
    return violations


def test_application_wall_clock_guard_detects_import_alias():
    for import_line, call in (
        ("from datetime import datetime as WallClock", "WallClock.now"),
        ("import datetime as dates", "dates.datetime.now"),
        ("from time import time as wall_time", "wall_time"),
    ):
        source = f"{import_line}\n{call}()\n"
        assert _application_clock_calls(source, "example.py") == [f"example.py:2: {call}"]


def test_processing_persistence_has_no_application_wall_clock():
    paths = (
        "app/persistence/clock.py",
        "app/persistence/repositories/processing.py",
        "app/workers/claims.py",
        "app/workers/heartbeat.py",
        "app/workers/recovery.py",
        "app/workers/dispatcher.py",
        "app/health/runtime.py",
    )
    violations = []
    for path in paths:
        violations.extend(_application_clock_calls((BACKEND_ROOT / path).read_text(encoding="utf-8"), path))
    assert not violations, "\n".join(violations)
