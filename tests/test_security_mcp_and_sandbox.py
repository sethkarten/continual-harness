"""Security regression tests for issue #52:
- /mcp/process_{memory,skill,subagent} enforce _require_state_api_key before parsing body
- CORSMiddleware disables allow_credentials with wildcard allow_origins
- _execute_run_skill and _execute_run_code omit __import__ from sandbox __builtins__
- MCPToolAdapter forwards X-Internal-API-Key when POKEMON_STATE_API_KEY is set
"""

import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).parent.parent


def _extract_method_source(file_path: Path, method_name: str) -> str:
    source = file_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == method_name:
            return ast.get_source_segment(source, node) or ""
    raise AssertionError(f"{method_name} not found in {file_path}")


class TestMcpProcessAuthContract:
    """Verify /mcp/process_* handlers gate on _require_state_api_key before parsing JSON."""

    @pytest.mark.parametrize(
        "handler_name",
        [
            "mcp_process_memory",
            "mcp_process_skill",
            "mcp_process_subagent",
        ],
    )
    def test_handler_requires_api_key_before_json(self, handler_name: str):
        app_path = REPO_ROOT / "server" / "app.py"
        src = _extract_method_source(app_path, handler_name)
        assert "request: Request" in src, f"{handler_name} must accept FastAPI Request"
        auth_idx = src.find("_require_state_api_key(request)")
        body_idx = src.find("await request.json()")
        assert auth_idx != -1, f"{handler_name} must call _require_state_api_key(request)"
        assert body_idx != -1, f"{handler_name} must parse request body via await request.json()"
        assert auth_idx < body_idx, f"{handler_name} must check API key before parsing JSON body"

    def test_require_state_api_key_uses_compare_digest(self):
        app_path = REPO_ROOT / "server" / "app.py"
        src = _extract_method_source(app_path, "_require_state_api_key")
        assert "hmac.compare_digest" in src

    def test_cors_disables_credentials_with_wildcard_origin(self):
        app_path = REPO_ROOT / "server" / "app.py"
        source = app_path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        found = False
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "add_middleware"
                and node.args
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id == "CORSMiddleware"
            ):
                found = True
                kwargs = {kw.arg: kw.value for kw in node.keywords}
                creds = kwargs.get("allow_credentials")
                assert isinstance(creds, ast.Constant) and creds.value is False, (
                    "CORSMiddleware must not set allow_credentials=True with wildcard allow_origins"
                )
        assert found, "CORSMiddleware registration not found in server/app.py"

    def test_mcp_tool_adapter_forwards_internal_api_key(self, monkeypatch):
        """MCPToolAdapter.call_tool should forward X-Internal-API-Key when configured."""
        agent_path = REPO_ROOT / "agents" / "PokeAgent.py"
        src = _extract_method_source(agent_path, "call_tool")
        assert "POKEMON_STATE_API_KEY" in src
        assert "X-Internal-API-Key" in src


class TestSkillAndCodeSandboxNoImport:
    """Verify neither run_skill nor run_code exposes __import__ in __builtins__."""

    @pytest.mark.parametrize(
        "method_name",
        ["_execute_run_skill", "_execute_run_code"],
    )
    def test_builtins_dict_omits_dunder_import(self, method_name: str):
        agent_path = REPO_ROOT / "agents" / "PokeAgent.py"
        src = _extract_method_source(agent_path, method_name)
        assert "__import__" not in src, f"{method_name} must not expose __import__ in sandbox __builtins__"

    @pytest.mark.parametrize(
        "payload",
        [
            "__import__('os').listdir('.')",
            "import os\nresult = os.name",
        ],
    )
    def test_run_code_blocks_import_escape(self, payload: str):
        """Execute extracted sandbox_globals dict against import payloads."""
        # Confirm via direct import if dependencies are present, else execute AST-verified builtins
        import collections
        import functools
        import heapq
        import itertools
        import math
        import random
        import re

        agent_path = REPO_ROOT / "agents" / "PokeAgent.py"
        source = agent_path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        builtins_node = None
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "_execute_run_code":
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Dict):
                        for k, v in zip(sub.keys, sub.values, strict=False):
                            if isinstance(k, ast.Constant) and k.value == "__builtins__" and isinstance(v, ast.Dict):
                                builtins_node = v
                                break
        assert builtins_node is not None, "Could not locate __builtins__ dict in _execute_run_code"
        builtin_keys = {k.value for k in builtins_node.keys if isinstance(k, ast.Constant)}
        assert "__import__" not in builtin_keys

        # Simulate the exact allowlist keys built in _execute_run_code
        allowed_builtins = {
            "range": range, "len": len, "int": int, "float": float,
            "str": str, "list": list, "dict": dict, "tuple": tuple,
            "set": set, "frozenset": frozenset, "type": type,
            "bool": bool, "print": lambda *a, **kw: None,
            "abs": abs, "min": min, "max": max, "sum": sum,
            "enumerate": enumerate, "zip": zip, "sorted": sorted,
            "reversed": reversed, "isinstance": isinstance,
            "map": map, "filter": filter, "any": any, "all": all,
            "True": True, "False": False, "None": None,
        }
        assert set(allowed_builtins.keys()) == builtin_keys
        sandbox_globals = {
            "__builtins__": allowed_builtins,
            "random": random,
            "collections": collections,
            "math": math,
            "json": json,
            "re": re,
            "heapq": heapq,
            "itertools": itertools,
            "functools": functools,
            "tools": {},
            "args": {},
        }
        with pytest.raises((NameError, ImportError)):
            exec(payload, sandbox_globals)  # noqa: S102

        # Pre-injected safe modules still work
        exec("result = math.sqrt(16)", sandbox_globals)  # noqa: S102
        assert sandbox_globals["result"] == 4.0

    def test_live_route_auth_if_fastapi_available(self, monkeypatch):
        """If fastapi/starlette are available, smoke-test _require_state_api_key directly."""
        fastapi = pytest.importorskip("fastapi")
        from starlette.datastructures import Headers

        app_path = REPO_ROOT / "server" / "app.py"
        src = _extract_method_source(app_path, "_require_state_api_key")
        import hmac
        import logging
        import os
        from typing import Optional

        from fastapi.responses import JSONResponse

        ns = {
            "os": os,
            "hmac": hmac,
            "logger": logging.getLogger("test_auth"),
            "Optional": Optional,
            "JSONResponse": JSONResponse,
            "Request": fastapi.Request,
        }
        exec(src, ns)
        require_fn = ns["_require_state_api_key"]

        # Unset -> allowed (preserves opt-in behavior)
        monkeypatch.delenv("POKEMON_STATE_API_KEY", raising=False)
        assert require_fn(SimpleNamespace(headers=Headers({}))) is None

        # Set + missing header -> 403
        monkeypatch.setenv("POKEMON_STATE_API_KEY", "s3cr3t-token")
        resp = require_fn(SimpleNamespace(headers=Headers({})))
        assert resp is not None and resp.status_code == 403

        # Set + wrong header -> 403
        resp_bad = require_fn(SimpleNamespace(headers=Headers({"X-Internal-API-Key": "wrong"})))
        assert resp_bad is not None and resp_bad.status_code == 403

        # Set + matching header -> allowed
        assert require_fn(SimpleNamespace(headers=Headers({"X-Internal-API-Key": "s3cr3t-token"}))) is None
