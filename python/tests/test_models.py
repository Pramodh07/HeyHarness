"""Pydantic boundary models for JSON-RPC envelopes and tool schemas."""

from __future__ import annotations

import json

import pytest
from hx.models import RpcRequest, RpcResponse, ToolSpec
from hx.prompt import TOOLS
from pydantic import ValidationError


def test_rpc_request_defaults_and_serialisation():
    request = RpcRequest(id=1, method="read", params={"path": "a"})
    assert json.loads(request.model_dump_json()) == {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "read",
        "params": {"path": "a"},
    }


def test_rpc_response_parses_result_and_error():
    ok = RpcResponse.model_validate({"jsonrpc": "2.0", "id": 1, "result": {"path": "a"}})
    assert ok.result == {"path": "a"}
    assert ok.error is None
    err = RpcResponse.model_validate(
        {"jsonrpc": "2.0", "id": 1, "error": {"code": -32001, "message": "denied"}}
    )
    assert err.error is not None
    assert (err.error.code, err.error.message) == (-32001, "denied")
    with pytest.raises(ValidationError):
        RpcResponse.model_validate({"id": "not-an-int", "result": {}})


def test_tool_schemas_validate_as_tool_specs_and_have_stable_names():
    names = [ToolSpec.model_validate(tool).function.name for tool in TOOLS]
    assert names == ["read", "edit", "search", "bash", "delegate", "broker"]
    for tool in TOOLS:
        assert tool["function"]["parameters"]["additionalProperties"] is False
