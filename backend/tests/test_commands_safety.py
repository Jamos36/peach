"""11A static safety: the commands package cannot run an interpreter, deserialize, or write files."""

import ast
from pathlib import Path

import argus.commands
from argus.registry.manifests import MANIFESTS

PKG = Path(argus.commands.__file__).parent
BANNED_MODULES = {"subprocess", "os", "pty", "pickle", "marshal", "shelve", "ctypes", "importlib", "runpy",
                  "code", "codeop", "tempfile", "pathlib", "shutil", "socket", "duckdb", "polars", "webbrowser"}
BANNED_CALLS = {"eval", "exec", "compile", "__import__", "open", "breakpoint", "input"}
BANNED_ATTRS = {"system", "popen", "spawn", "spawnl", "execv", "execve", "startfile", "loads", "load"}


def _violations() -> list[str]:
    out = []
    files = sorted(PKG.rglob("*.py"))
    assert files
    for f in files:
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                out += [f"{f.name}: import {a.name}" for a in node.names if a.name.split(".")[0] in BANNED_MODULES]
            elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in BANNED_MODULES:
                out.append(f"{f.name}: from {node.module}")
            elif isinstance(node, ast.Call):
                fn = node.func
                if isinstance(fn, ast.Name) and fn.id in BANNED_CALLS:
                    out.append(f"{f.name}: {fn.id}()")
                if isinstance(fn, ast.Attribute) and fn.attr in BANNED_ATTRS:
                    out.append(f"{f.name}: .{fn.attr}()")
    return out


def test_no_interpreter_deserialization_or_file_access():
    assert _violations() == []


def test_manifest_registers_parse_capability():
    (m,) = [m for m in MANIFESTS if m.id == "commands"]
    assert m.package == "argus.commands"
    assert "commands.parse" in m.provides
