"""Regression tests preventing Windows console-window popups from background subprocesses."""

from __future__ import annotations

import ast
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

from backend.core import subprocess_utils

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_hidden_subprocess_kwargs_windows() -> None:
    class _FakeStartupInfo:
        def __init__(self) -> None:
            self.dwFlags = 0
            self.wShowWindow = 1

    with (
        patch.object(subprocess_utils.os, "name", "nt"),
        patch.object(subprocess_utils.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True),
        patch.object(subprocess_utils.subprocess, "STARTUPINFO", _FakeStartupInfo, create=True),
        patch.object(subprocess_utils.subprocess, "STARTF_USESHOWWINDOW", 0x00000001, create=True),
    ):
        kwargs = subprocess_utils.hidden_subprocess_kwargs()

    assert kwargs["creationflags"] == 0x08000000
    si = kwargs["startupinfo"]
    assert si.dwFlags & 0x00000001
    assert si.wShowWindow == 0


def test_hidden_subprocess_kwargs_non_windows() -> None:
    with patch.object(subprocess_utils.os, "name", "posix"):
        assert subprocess_utils.hidden_subprocess_kwargs() == {}


def _is_console_shell_expr(node: ast.AST, list_vars: dict[str, str]) -> bool:
    if isinstance(node, ast.List) and node.elts:
        first = node.elts[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value.lower().replace(".exe", "") in {"powershell", "pwsh", "cmd"}
    if isinstance(node, ast.Name) and node.id in list_vars:
        return list_vars[node.id] in {"powershell", "pwsh", "cmd"}
    return False


def _call_hides_console(call: ast.Call) -> bool:
    for kw in call.keywords:
        if kw.arg is None and isinstance(kw.value, ast.Call):
            if isinstance(kw.value.func, ast.Name) and kw.value.func.id == "hidden_subprocess_kwargs":
                return True
        if kw.arg == "creationflags":
            src = ast.unparse(kw.value)
            if "CREATE_NO_WINDOW" in src or "hidden_subprocess_kwargs" in src:
                return True
    return False


def test_backend_console_subprocess_runs_hide_window() -> None:
    offenders: list[str] = []
    backend_dir = REPO_ROOT / "backend"
    for py_file in sorted(backend_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for func_or_mod in ast.walk(tree):
            if not isinstance(func_or_mod, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            list_vars: dict[str, str] = {}
            for node in ast.walk(func_or_mod):
                if isinstance(node, ast.Assign) and isinstance(node.value, ast.List) and node.value.elts:
                    first = node.value.elts[0]
                    if isinstance(first, ast.Constant) and isinstance(first.value, str):
                        val = first.value.lower().replace(".exe", "")
                        if val in {"powershell", "pwsh", "cmd"}:
                            for target in node.targets:
                                if isinstance(target, ast.Name):
                                    list_vars[target.id] = val
            for node in ast.walk(func_or_mod):
                if not isinstance(node, ast.Call):
                    continue
                if not (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == "run"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "subprocess"
                ):
                    continue
                if node.args and _is_console_shell_expr(node.args[0], list_vars):
                    if not _call_hides_console(node):
                        entry = f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}"
                        if entry not in offenders:
                            offenders.append(entry)

    assert not offenders, (
        "Background console subprocess.run calls missing hidden_subprocess_kwargs() / CREATE_NO_WINDOW: "
        + ", ".join(offenders)
    )


def test_live_hidden_subprocess_kwargs_matches_os() -> None:
    kwargs = subprocess_utils.hidden_subprocess_kwargs()
    if os.name == "nt":
        assert kwargs.get("creationflags") == subprocess.CREATE_NO_WINDOW
        assert kwargs["startupinfo"].wShowWindow == 0
    else:
        assert kwargs == {}
