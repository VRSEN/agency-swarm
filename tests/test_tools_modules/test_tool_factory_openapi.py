import json
from copy import deepcopy

import httpx2
import pytest
from agents import FunctionTool
from agents.exceptions import ModelBehaviorError
from pydantic import BaseModel

from agency_swarm import Agent
from agency_swarm.tools.base_tool import BaseTool
from agency_swarm.tools.tool_factory import ToolFactory


class TestFromOpenapiSchema:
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

    def test_path_level_parameters_apply_to_each_operation(self):
        schema = {
            "openapi": "3.1.0",
            "servers": [{"url": "https://api.test.com"}],
            "paths": {
                "/users/{id}": {
                    "summary": "A single user",
                    "parameters": [
                        {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}},
                        {"name": "fields", "in": "query", "schema": {"type": "string"}},
                    ],
                    "get": {
                        "operationId": "get_user",
                        "parameters": [{"name": "fields", "in": "query", "schema": {"type": "integer"}}],
                    },
                    "delete": {"operationId": "delete_user"},
                }
            },
        }

        tools = ToolFactory.from_openapi_schema(schema, strict=False)

        assert [tool.name for tool in tools] == ["get_user", "delete_user"]
        get_params, delete_params = (tool.params_json_schema["properties"]["parameters"] for tool in tools)
        assert get_params["required"] == ["id"]
        assert get_params["properties"]["fields"]["type"] == "integer"
        assert delete_params["required"] == ["id"]
        assert delete_params["properties"]["fields"]["type"] == "string"

    def test_path_level_parameter_resolves_nested_ref(self):
        ids = {"name": "ids", "in": "query", "schema": {"type": "array", "items": {"$ref": "#/components/schemas/Id"}}}
        schema = {
            "openapi": "3.1.0",
            "servers": [{"url": "https://api.test.com"}],
            "components": {"schemas": {"Id": {"type": "string"}}},
            "paths": {"/users": {"parameters": [ids], "get": {"operationId": "list_users"}}},
        }

        (tool,) = ToolFactory.from_openapi_schema(schema)

        assert "ids" in tool.params_json_schema["properties"]["parameters"]["properties"]

    def test_uppercase_http_method_is_loaded(self):
        schema = {
            "openapi": "3.1.0",
            "servers": [{"url": "https://api.test.com"}],
            "paths": {"/users": {"GET": {"operationId": "list_users"}}},
        }

        assert [tool.name for tool in ToolFactory.from_openapi_schema(schema)] == ["list_users"]

    @pytest.mark.asyncio
    async def test_schemas_folder_sends_path_level_parameter(self, tmp_path, monkeypatch):
        spec = {
            "openapi": "3.1.0",
            "servers": [{"url": "https://api.test.com"}],
            "components": {
                "parameters": {"UserId": {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}}
            },
            "paths": {
                "/users/{id}": {
                    "parameters": [{"$ref": "#/components/parameters/UserId"}],
                    "get": {"operationId": "get_user", "description": "Get a user"},
                }
            },
        }
        (tmp_path / "users.json").write_text(json.dumps(spec))
        captured = {}

        async def fake_request(self, method, url, **kwargs):
            captured.update({"method": method, "url": url})
            return httpx2.Response(200, json={"ok": True})

        monkeypatch.setattr(httpx2.AsyncClient, "request", fake_request)

        agent = Agent(name="test", instructions="test", schemas_folder=str(tmp_path))
        tool = next(tool for tool in agent.tools if tool.name == "get_user")
        result = await tool.on_invoke_tool(None, json.dumps({"parameters": {"id": "42"}}))

        assert result == {"ok": True}
        assert captured == {"method": "GET", "url": "https://api.test.com/users/42"}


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
