import json
from copy import deepcopy
from unittest.mock import patch

import httpx2
import pytest
from agents import FunctionTool
from agents.exceptions import ModelBehaviorError
from pydantic import BaseModel

from agency_swarm.tools.base_tool import BaseTool
from agency_swarm.tools.tool_factory import ToolFactory


class TestFromOpenapiSchema:
    @pytest.mark.asyncio
    async def test_preserves_openapi_parameter_names_after_validation(self) -> None:
        operation = {
            "operationId": "list_tickets",
            "parameters": [
                {"name": "team-id", "in": "path", "required": True, "schema": {"type": "integer"}},
                {"name": "page-size", "in": "query", "schema": {"type": "integer"}},
            ],
        }
        schema = {
            "openapi": "3.1.0",
            "servers": [{"url": "https://api.test.com"}],
            "paths": {"/teams/{team-id}/tickets": {"get": operation}},
        }
        (tool,) = ToolFactory.from_openapi_schema(schema)

        with patch.object(httpx2.AsyncClient, "request", return_value=httpx2.Response(200, json=[])) as request:
            await tool.on_invoke_tool(None, json.dumps({"parameters": {"team-id": 7, "page-size": "20"}}))

        assert request.await_args.args == ("GET", "https://api.test.com/teams/7/tickets")
        assert request.await_args.kwargs["params"] == {"page-size": 20}

    @pytest.mark.asyncio
    async def test_patch_sends_only_supplied_body_fields_including_explicit_null(self) -> None:
        body = {
            "type": "object",
            "properties": {
                "display-name": {"type": "string"},
                "assignee": {"type": ["string", "null"]},
                "priority": {"type": "integer", "default": 1},
                "description": {"type": "string"},
            },
        }
        operation = {
            "operationId": "update_ticket",
            "requestBody": {"required": True, "content": {"application/json": {"schema": body}}},
        }
        schema = {
            "openapi": "3.1.0",
            "servers": [{"url": "https://api.test.com"}],
            "paths": {"/ticket": {"patch": operation}},
        }
        (tool,) = ToolFactory.from_openapi_schema(schema, strict=False)
        changes = {"display-name": "New title", "assignee": None}

        with patch.object(httpx2.AsyncClient, "request", return_value=httpx2.Response(200, json={})) as request:
            await tool.on_invoke_tool(None, json.dumps({"parameters": {}, "requestBody": changes}))

        assert request.await_args.kwargs["json"] == changes

    def test_converts_simple_openapi_schema(self):
        schema = {
            "openapi": "3.1.0",
            "servers": [{"url": "https://api.test.com"}],
            "paths": {
                "/tickets": {
                    "post": {
                        "operationId": "create_ticket",
                        "description": "Create a support ticket",
                        "parameters": [
                            {
                                "name": "priority",
                                "in": "query",
                                "schema": {"type": "string"},
                                "required": False,
                            }
                        ],
                    }
                }
            },
        }

        tools = ToolFactory.from_openapi_schema(schema, strict=False)

        assert len(tools) == 1
        tool = tools[0]
        assert isinstance(tool, FunctionTool)
        assert tool.name == "create_ticket"
        assert "support ticket" in tool.description.lower()

    @pytest.mark.asyncio
    async def test_validation_errors_raise_model_behavior_error(self):
        schema = {
            "openapi": "3.1.0",
            "servers": [{"url": "https://api.test.com"}],
            "paths": {
                "/tickets": {
                    "post": {
                        "operationId": "create_ticket",
                        "requestBody": {
                            "required": True,
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {"message": {"type": "string"}},
                                        "required": ["message"],
                                    }
                                }
                            },
                        },
                    }
                }
            },
        }

        tools = ToolFactory.from_openapi_schema(schema, strict=False)
        tool = tools[0]

        with pytest.raises(ModelBehaviorError, match="Invalid JSON input in request body"):
            await tool.on_invoke_tool(None, json.dumps({"requestBody": {}}))


class TestGetOpenapiSchema:
    def test_generates_schema_for_base_tools(self):
        class TestTool(BaseTool):
            input_field: str

            def run(self):
                return self.input_field

        result_json = ToolFactory.get_openapi_schema([TestTool], "https://api.test.com")
        result = json.loads(result_json)

        assert result["info"]["title"] == "Agent Tools"
        assert "/tool/TestTool" in result["paths"]
        post_schema = result["paths"]["/tool/TestTool"]["post"]
        assert post_schema["operationId"] == "TestTool"
        assert post_schema["requestBody"]["required"] is True
        assert post_schema["responses"]["200"]["description"] == "Tool executed successfully"
        assert (
            post_schema["responses"]["422"]["content"]["application/json"]["schema"]["$ref"]
            == "#/components/schemas/HTTPValidationError"
        )
        assert post_schema["security"] == [{"HTTPBearer": []}]
        assert set(result["components"]["schemas"].keys()) == {"HTTPValidationError", "TestTool", "ValidationError"}

    def test_generates_schema_for_function_tool(self):
        async def dummy_tool(ctx, input_json: str):
            return "ok"

        function_tool = FunctionTool(
            name="dummy_tool",
            description="Dummy tool",
            params_json_schema={"type": "object", "properties": {}},
            on_invoke_tool=dummy_tool,
        )

        result_json = ToolFactory.get_openapi_schema([function_tool], "https://api.test.com")
        result = json.loads(result_json)

        assert "/tool/dummy_tool" in result["paths"]
        post_schema = result["paths"]["/tool/dummy_tool"]["post"]
        assert post_schema["operationId"] == "dummy_tool"
        assert post_schema["security"] == [{"HTTPBearer": []}]
        assert "requestBody" not in post_schema
        assert "422" not in post_schema["responses"]

    def test_get_openapi_schema_preserves_function_tool_defs(self):
        class Address(BaseModel):
            street: str
            zip_code: int

        class AddressListTool(BaseTool):
            addresses: list[Address]

            def run(self):
                return ",".join(addr.street for addr in self.addresses)

        function_tool = ToolFactory.adapt_base_tool(AddressListTool)
        original_schema = deepcopy(function_tool.params_json_schema)

        ToolFactory.get_openapi_schema([function_tool], "https://api.test.com")

        assert function_tool.params_json_schema == original_schema

    def test_union_function_tool_omits_request_body(self):
        class Contact(BaseModel):
            identifier: str | int

        class ContainerTool(BaseTool):
            contact: Contact

            def run(self):
                return str(self.contact.identifier)

        function_tool = ToolFactory.adapt_base_tool(ContainerTool)
        result = json.loads(ToolFactory.get_openapi_schema([function_tool], "https://api.test.com"))

        post_schema = result["paths"]["/tool/ContainerTool"]["post"]
        assert "requestBody" not in post_schema
        assert "422" not in post_schema["responses"]
        assert result["components"]["schemas"] == {}
