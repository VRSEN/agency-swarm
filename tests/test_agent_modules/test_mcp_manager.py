from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from mcp.shared.auth import AuthorizationCodeResult

import agency_swarm.tools.mcp_manager as mcp_manager
import agency_swarm.tools.mcp_persistence as mcp_persistence
from agency_swarm.mcp import MCPServerOAuth, MCPServerOAuthClient
from agency_swarm.mcp.oauth import FileTokenStorage, OAuthRuntimeContext, set_oauth_runtime_context, set_oauth_user_id
from agency_swarm.mcp.oauth_user import build_oauth_user_segment
from agency_swarm.tools.mcp_manager import (
    LoopAffineAsyncProxy,
    PersistentMCPServerManager,
    _build_persistence_key,
    _sync_oauth_client_handlers,
    attach_persistent_mcp_servers,
    cleanup_oauth_runtime_mcp_servers,
    default_mcp_manager,
)


class _DummyServer:
    def __init__(self, name: str = "dummy") -> None:
        self.name = name
        self.session = None
        self.connect_calls = 0

    async def connect(self) -> None:
        self.connect_calls += 1
        self.session = object()

    async def cleanup(self) -> None:
        self.session = None


class _SlowCleanupServer(_DummyServer):
    def __init__(self, delay: float) -> None:
        super().__init__()
        self.delay = delay

    async def cleanup(self) -> None:
        await asyncio.sleep(self.delay)
        await super().cleanup()


class _FailingCleanupServer(_DummyServer):
    async def cleanup(self) -> None:
        raise RuntimeError("cleanup failed")


class _AsyncContextServer(_DummyServer):
    def __init__(self) -> None:
        super().__init__()
        self.context_entered = 0
        self.context_exited = 0

    async def __aenter__(self) -> _AsyncContextServer:
        self.context_entered += 1
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:  # noqa: ANN001
        self.context_exited += 1
        return False


class _SyncContextServer(_DummyServer):
    def __init__(self) -> None:
        super().__init__()
        self.context_entered = 0
        self.context_exited = 0
        self.value = 42

    def __aenter__(self) -> _SyncContextServer:
        self.context_entered += 1
        return self

    def __aexit__(self, exc_type, exc, tb) -> bool:  # noqa: ANN001
        self.context_exited += 1
        return False

    async def ping(self, payload: str) -> str:
        return f"pong:{payload}"


class _LoopAffinityServer(_DummyServer):
    def __init__(self) -> None:
        super().__init__()
        self.loop_ids: list[int] = []

    async def get_loop_id(self) -> int:
        loop = asyncio.get_running_loop()
        loop_id = id(loop)
        self.loop_ids.append(loop_id)
        return loop_id


class _ContextAwareServer(_DummyServer):
    def __init__(self, cache_dir: Path) -> None:
        super().__init__()
        self.storage = FileTokenStorage(cache_dir=cache_dir, server_name="ctx-server")

    async def get_user_bucket(self) -> str:
        return self.storage._get_user_cache_dir().name


class _NoCleanupServer:
    def __init__(self, name: str = "dummy") -> None:
        self.name = name
        self.session = None
        self.connect_calls = 0

    async def connect(self) -> None:
        self.connect_calls += 1
        self.session = object()


@pytest.mark.asyncio
async def test_ensure_connected_reuses_driver_for_proxy() -> None:
    manager = PersistentMCPServerManager()
    server = _DummyServer()

    await manager.ensure_connected(server)
    proxy = LoopAffineAsyncProxy(server, manager)

    await manager.ensure_connected(proxy)

    try:
        assert len(manager._bindings) == 1
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_reconnect_replaces_driver_and_resets_session() -> None:
    manager = PersistentMCPServerManager()
    server = _DummyServer()
    await manager.ensure_connected(server)
    old_state = manager._bindings[server]

    try:
        proxy = LoopAffineAsyncProxy(server, manager)
        await manager.reconnect(proxy)

        assert server.session is not None
        assert manager._bindings[server] is not old_state
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_shutdown_handles_cleanup_timeout() -> None:
    manager = PersistentMCPServerManager()
    server = _SlowCleanupServer(delay=0.1)

    manager._timeouts["cleanup"] = 0.01

    await manager.ensure_connected(server)

    try:
        await manager.shutdown()
    except TimeoutError as exc:  # pragma: no cover - current behavior under test
        pytest.fail(f"shutdown should not propagate TimeoutError: {exc}")

    assert manager._bindings == {}


@pytest.mark.asyncio
async def test_shutdown_logs_cleanup_exception(caplog: pytest.LogCaptureFixture) -> None:
    manager = PersistentMCPServerManager()
    server = _FailingCleanupServer()
    await manager.ensure_connected(server)

    with caplog.at_level(logging.WARNING):
        await manager.shutdown()

    assert "Error during MCP server 'dummy' shutdown" in caplog.text


@pytest.mark.asyncio
async def test_shutdown_skips_servers_without_cleanup(caplog: pytest.LogCaptureFixture) -> None:
    manager = PersistentMCPServerManager()
    server = _NoCleanupServer()
    await manager.ensure_connected(server)

    with caplog.at_level(logging.WARNING):
        await manager.shutdown()

    assert "Error during MCP server 'dummy' shutdown" not in caplog.text


@pytest.mark.asyncio
async def test_proxy_supports_async_context_manager() -> None:
    manager = PersistentMCPServerManager()
    server = _AsyncContextServer()

    await manager.ensure_connected(server)
    proxy = LoopAffineAsyncProxy(server, manager)

    try:
        async with proxy as acquired:
            assert acquired is server
            assert server.context_entered == 1
            assert server.context_exited == 0
    finally:
        await manager.shutdown()

    assert server.context_entered == 1
    assert server.context_exited == 1


@pytest.mark.asyncio
async def test_proxy_rejects_missing_context_methods() -> None:
    manager = PersistentMCPServerManager()
    proxy = LoopAffineAsyncProxy(_DummyServer(), manager)

    with pytest.raises(TypeError, match="does not support asynchronous context management"):
        await proxy.__aenter__()

    with pytest.raises(TypeError, match="does not support asynchronous context management"):
        await proxy.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_proxy_supports_sync_context_and_method_proxying() -> None:
    manager = PersistentMCPServerManager()
    server = _SyncContextServer()

    await manager.ensure_connected(server)
    proxy = LoopAffineAsyncProxy(server, manager)

    try:
        acquired = await proxy.__aenter__()
        assert acquired is server
        assert server.context_entered == 1

        assert await proxy.ping("ok") == "pong:ok"
        assert proxy.value == 42

        await proxy.__aexit__(None, None, None)
        assert server.context_exited == 1
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_proxy_coroutine_calls_stay_on_background_loop() -> None:
    """Method calls run on the manager's background loop; lifecycle calls run in the
    server's SDK worker task (see test_oauth_lazy_connect_and_cleanup_share_worker_task
    for the same-task connect/cleanup assertion)."""
    manager = PersistentMCPServerManager()
    server = _LoopAffinityServer()

    await manager.ensure_connected(server)
    proxy = LoopAffineAsyncProxy(server, manager)

    try:
        first = await proxy.get_loop_id()
        second = await proxy.get_loop_id()
    finally:
        await manager.shutdown()

    assert first == second
    assert len(set(server.loop_ids)) == 1


@pytest.mark.asyncio
async def test_oauth_lazy_connect_and_cleanup_share_worker_task() -> None:
    """OAuth consent may outlast the connect timeout; the session must still be created
    and cleaned up inside the same SDK worker task (cancel-scope affinity), and the
    connect must run exactly once — a capped connect would force a second consent."""

    class _SlowConsentOAuthClient(MCPServerOAuthClient):
        def __init__(self, config: Any) -> None:
            super().__init__(config)
            self.connect_attempts = 0
            self.connect_tasks: list[int] = []
            self.cleanup_tasks: list[int] = []

        async def connect(self) -> None:
            self.connect_attempts += 1
            self.connect_tasks.append(id(asyncio.current_task()))
            if self.session is not None:
                return
            await asyncio.sleep(0.2)  # slower than the connect timeout below
            self.session = object()

        async def list_tools(self, run_context: object | None = None) -> list[str]:
            if self.session is None:
                await self.connect()
            return ["tool"]

        async def cleanup(self) -> None:
            self.cleanup_tasks.append(id(asyncio.current_task()))
            self.session = None

    manager = PersistentMCPServerManager()
    manager._timeouts["connect"] = 0.05  # must not cap the OAuth-bound connect
    client = _SlowConsentOAuthClient(MCPServerOAuth(url="http://localhost:8001/mcp", name="github"))
    proxy = LoopAffineAsyncProxy(client, manager)
    try:
        assert await proxy.list_tools() == ["tool"]
    finally:
        await manager.shutdown()

    assert client.connect_attempts == 1
    assert client.connect_tasks
    assert client.cleanup_tasks
    assert client.connect_tasks[0] == client.cleanup_tasks[0]


@pytest.mark.asyncio
async def test_cleanup_does_not_reraise_stale_connect_error() -> None:
    """A recorded connect failure must not propagate out of a later cleanup."""

    class _FailingConnectServer(_DummyServer):
        def __init__(self) -> None:
            super().__init__()
            self.cleanup_calls = 0

        async def connect(self) -> None:
            raise RuntimeError("boom during connect")

        async def cleanup(self) -> None:
            self.cleanup_calls += 1
            self.session = None

    manager = PersistentMCPServerManager()
    server = _FailingConnectServer()
    proxy = LoopAffineAsyncProxy(server, manager)
    try:
        manager._ensure_driver(server)  # connect fails; recorded, not raised
        await proxy.cleanup()
        assert server.cleanup_calls == 1
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_ensure_driver_does_not_reconnect_caller_connected_server() -> None:
    """A server the caller connected before registration must not be connected twice,
    but the binding must still release its session on cleanup."""
    manager = PersistentMCPServerManager()
    server = _DummyServer()
    server.session = object()  # connected by the caller before registration
    try:
        manager._ensure_driver(server)
        assert server.connect_calls == 0
    finally:
        await manager.shutdown()
    assert server.session is None


@pytest.mark.asyncio
async def test_proxy_aenter_does_not_tear_down_live_connection() -> None:
    """Entering the proxy context runs ``__aenter__`` in the worker without forcing a
    cleanup+reconnect that would tear down the live persistent connection."""

    class _SessionlessContextServer:
        name = "sessionless"

        def __init__(self) -> None:
            self.events: list[str] = []

        async def connect(self) -> None:
            self.events.append("connect")

        async def cleanup(self) -> None:
            self.events.append("cleanup")

        async def __aenter__(self) -> _SessionlessContextServer:
            self.events.append("aenter")
            await self.connect()
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            self.events.append("aexit")
            await self.cleanup()
            return None

    manager = PersistentMCPServerManager()
    server = _SessionlessContextServer()
    proxy = LoopAffineAsyncProxy(server, manager)
    try:
        await manager.ensure_connected(server)
        acquired = await proxy.__aenter__()
        assert acquired is server
        assert server.events == ["connect", "aenter", "connect"]
    finally:
        await manager.shutdown()


def test_register_get_all_and_mark_atexit() -> None:
    manager = PersistentMCPServerManager()
    named = _DummyServer(name="persisted")
    duplicate = _DummyServer(name="persisted")
    unnamed = _DummyServer(name="")

    assert manager.register(named) is named
    assert manager.register(duplicate) is named
    assert manager.register(unnamed) is unnamed

    assert manager.get("persisted") is named
    assert manager.get("missing") is None
    assert manager.all() == [named]

    assert manager.mark_atexit_registered() is True
    assert manager.mark_atexit_registered() is False


def test_shutdown_sync_noop_when_lock_already_held() -> None:
    manager = PersistentMCPServerManager()
    assert manager._sync_shutdown_lock.acquire(blocking=False) is True
    try:
        manager.shutdown_sync()
    finally:
        manager._sync_shutdown_lock.release()


def test_shutdown_sync_logs_non_loop_runtime_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    manager = PersistentMCPServerManager()

    def fake_run(coro: Any) -> None:
        coro.close()
        raise RuntimeError("other runtime")

    monkeypatch.setattr(mcp_persistence.asyncio, "run", fake_run)

    with caplog.at_level(logging.WARNING):
        manager.shutdown_sync()

    assert "Error during persistent MCP manager shutdown: other runtime" in caplog.text


def test_shutdown_sync_schedules_shutdown_when_loop_running(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = PersistentMCPServerManager()
    scheduled: list[Any] = []

    def fake_run(coro: Any) -> None:
        coro.close()
        raise RuntimeError("asyncio.run() cannot be called from a running event loop")

    class _FakeLoop:
        def create_task(self, coro: Any) -> None:
            scheduled.append(coro)
            coro.close()

    monkeypatch.setattr(mcp_persistence.asyncio, "run", fake_run)
    monkeypatch.setattr(mcp_persistence.asyncio, "get_running_loop", lambda: _FakeLoop())

    manager.shutdown_sync()

    assert len(scheduled) == 1


def test_shutdown_sync_logs_when_loop_lookup_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    manager = PersistentMCPServerManager()

    def fake_run(coro: Any) -> None:
        coro.close()
        raise RuntimeError("asyncio.run() cannot be called from a running event loop")

    def fake_get_running_loop() -> Any:
        raise RuntimeError("no running loop")

    monkeypatch.setattr(mcp_persistence.asyncio, "run", fake_run)
    monkeypatch.setattr(mcp_persistence.asyncio, "get_running_loop", fake_get_running_loop)

    with caplog.at_level(logging.WARNING):
        manager.shutdown_sync()

    assert "Error during persistent MCP manager shutdown: no running loop" in caplog.text


def test_shutdown_sync_logs_unexpected_exception(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    manager = PersistentMCPServerManager()

    def fake_run(coro: Any) -> None:
        coro.close()
        raise ValueError("boom")

    monkeypatch.setattr(mcp_persistence.asyncio, "run", fake_run)

    with caplog.at_level(logging.WARNING):
        manager.shutdown_sync()

    assert "Error during persistent MCP manager shutdown: boom" in caplog.text


@pytest.mark.asyncio
async def test_attach_persistent_mcp_servers_handles_invalid_shapes(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_manager = SimpleNamespace(
        get=lambda _name: None,
        register=lambda server: server,
        ensure_connected=lambda _server: asyncio.sleep(0),
    )
    monkeypatch.setattr(mcp_manager, "default_mcp_manager", fake_manager)

    await mcp_manager.attach_persistent_mcp_servers(SimpleNamespace(agents=None))
    await mcp_manager.attach_persistent_mcp_servers(
        SimpleNamespace(agents={"agent": SimpleNamespace(mcp_servers="not-a-list")})
    )


@pytest.mark.asyncio
async def test_attach_persistent_mcp_servers_rejects_missing_name(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_manager = SimpleNamespace(
        get=lambda _name: None,
        register=lambda server: server,
        ensure_connected=lambda _server: asyncio.sleep(0),
    )
    monkeypatch.setattr(mcp_manager, "default_mcp_manager", fake_manager)

    agency = SimpleNamespace(agents={"agent": SimpleNamespace(mcp_servers=[SimpleNamespace(name="")])})

    with pytest.raises(ValueError, match="has no name provided"):
        await mcp_manager.attach_persistent_mcp_servers(agency)


@pytest.mark.asyncio
async def test_attach_persistent_mcp_servers_registers_and_connects(monkeypatch: pytest.MonkeyPatch) -> None:
    connected: list[Any] = []
    store: dict[str, Any] = {}

    class _FakeManager:
        def get(self, name: str) -> Any | None:
            return store.get(name)

        def register(self, server: Any, *, key: str | None = None) -> Any:
            store[server.name] = server
            return server

        async def ensure_connected(self, server: Any) -> None:
            connected.append(server)

    monkeypatch.setattr(mcp_manager, "default_mcp_manager", _FakeManager())

    server_a = _DummyServer(name="a")
    server_b = _DummyServer(name="b")
    agent = SimpleNamespace(mcp_servers=[server_a, server_b])
    agency = SimpleNamespace(agents={"agent": agent})

    await mcp_manager.attach_persistent_mcp_servers(agency)

    assert all(isinstance(server, LoopAffineAsyncProxy) for server in agent.mcp_servers)
    assert len(connected) == 2


def test_register_and_connect_agent_servers_validates_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    ensure_driver_calls: list[Any] = []

    class _FakeManager:
        def get(self, _name: str) -> None:
            return None

        def register(self, server: Any, *, key: str | None = None) -> Any:
            return server

        def _ensure_driver(self, server: Any) -> None:
            ensure_driver_calls.append(server)

    monkeypatch.setattr(mcp_manager, "default_mcp_manager", _FakeManager())

    mcp_manager.register_and_connect_agent_servers(SimpleNamespace(mcp_servers=None))
    assert ensure_driver_calls == []

    with pytest.raises(ValueError, match="duplicate name"):
        mcp_manager.register_and_connect_agent_servers(
            SimpleNamespace(mcp_servers=[_DummyServer(name="same"), _DummyServer(name="same")])
        )

    with pytest.raises(ValueError, match="has no name provided"):
        mcp_manager.register_and_connect_agent_servers(SimpleNamespace(mcp_servers=[SimpleNamespace(name="")]))


def test_register_and_connect_agent_servers_reuses_persistent_instances(monkeypatch: pytest.MonkeyPatch) -> None:
    existing = _DummyServer(name="existing")
    registered: list[Any] = []
    ensured: list[Any] = []

    class _FakeManager:
        def get(self, name: str) -> Any | None:
            if name == "existing":
                return existing
            return None

        def register(self, server: Any, *, key: str | None = None) -> Any:
            registered.append(server)
            return server

        def _ensure_driver(self, server: Any) -> None:
            ensured.append(server)

    monkeypatch.setattr(mcp_manager, "default_mcp_manager", _FakeManager())

    agent = SimpleNamespace(mcp_servers=[_DummyServer(name="existing"), _DummyServer(name="new")])
    mcp_manager.register_and_connect_agent_servers(agent)

    assert all(isinstance(server, LoopAffineAsyncProxy) for server in agent.mcp_servers)
    assert len(registered) == 1
    assert registered[0].name == "new"
    assert ensured == [existing, registered[0]]


def test_register_and_connect_agent_servers_rebuilds_oauth_client_when_same_agent_is_reused_across_users(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registered: dict[str, Any] = {}
    ensured: list[Any] = []

    class _FakeManager:
        def get(self, key: str) -> Any | None:
            return registered.get(key)

        def register(self, server: Any, *, key: str | None = None) -> Any:
            assert key is not None
            registered[key] = server
            return server

        def _ensure_driver(self, server: Any) -> None:
            ensured.append(server)

    monkeypatch.setattr(mcp_manager, "default_mcp_manager", _FakeManager())

    agent = SimpleNamespace(mcp_servers=[MCPServerOAuth(url="http://localhost:8001/mcp", name="github")])

    try:
        set_oauth_user_id("user-a")
        mcp_manager.register_and_connect_agent_servers(agent)
        key_a = _build_persistence_key(agent.mcp_servers[0], "user-a")
        client_a = registered[key_a]

        set_oauth_user_id("user-b")
        mcp_manager.register_and_connect_agent_servers(agent)
        key_b = _build_persistence_key(agent.mcp_servers[0], "user-b")
        client_b = registered[key_b]

        assert client_a is not client_b
        assert getattr(agent.mcp_servers[0], "_server", agent.mcp_servers[0]) is client_b
        assert ensured == [client_a, client_b]
    finally:
        set_oauth_user_id(None)


def test_convert_mcp_servers_to_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    added_tools: list[str] = []
    agent = SimpleNamespace(
        mcp_servers=["server"],
        mcp_config={"convert_schemas_to_strict": True},
        add_tool=lambda tool: added_tools.append(tool),
    )

    with patch("agency_swarm.tools.tool_factory.ToolFactory.from_mcp", return_value=["a", "b"]) as mock_from_mcp:
        converted_tools = mcp_manager.convert_mcp_servers_to_tools(agent)

    assert mock_from_mcp.call_count == 1
    assert mock_from_mcp.call_args.kwargs == {
        "convert_schemas_to_strict": True,
        "context": None,
        "agent": agent,
    }
    assert converted_tools == ["a", "b"]
    assert added_tools == ["a", "b"]
    assert agent.mcp_servers == []


def test_convert_mcp_servers_to_tools_can_stage_before_atomic_replacement() -> None:
    added_tools: list[str] = []
    agent = SimpleNamespace(
        mcp_servers=["server"],
        mcp_config={},
        add_tool=lambda tool: added_tools.append(tool),
    )

    with patch("agency_swarm.tools.tool_factory.ToolFactory.from_mcp", return_value=["a", "b"]):
        converted_tools = mcp_manager.convert_mcp_servers_to_tools(agent, add_to_agent=False)

    assert converted_tools == ["a", "b"]
    assert added_tools == []
    assert agent.mcp_servers == []


@pytest.mark.asyncio
async def test_proxy_propagates_oauth_user_context_to_driver(tmp_path: Path) -> None:
    manager = PersistentMCPServerManager()
    server = _ContextAwareServer(tmp_path)

    await manager.ensure_connected(server)
    proxy = LoopAffineAsyncProxy(server, manager)

    set_oauth_user_id("user_ctx")
    try:
        bucket = await proxy.get_user_bucket()
    finally:
        set_oauth_user_id(None)
        await manager.shutdown()

    assert bucket == build_oauth_user_segment("user_ctx", max_prefix_length=120)


def test_update_oauth_cache_dir_updates_clients(tmp_path: Path) -> None:
    manager = PersistentMCPServerManager()
    server = MCPServerOAuth(url="http://localhost:8001/mcp", name="github")
    client = MCPServerOAuthClient(server)
    client._oauth_provider = SimpleNamespace(storage=SimpleNamespace(base_cache_dir=Path("/default-cache")))

    manager.register(server)
    manager._ensure_binding(client)

    manager.update_oauth_cache_dir(tmp_path)

    assert server.cache_dir == tmp_path
    assert client.oauth_config.cache_dir == tmp_path
    assert client._oauth_provider.storage.base_cache_dir == tmp_path


def test_update_oauth_cache_dir_replaces_previous_managed_path(tmp_path: Path) -> None:
    manager = PersistentMCPServerManager()
    old_path = tmp_path / "old"
    new_path = tmp_path / "new"
    server = MCPServerOAuth(url="http://localhost:8001/mcp", name="github")
    mcp_manager.apply_managed_oauth_cache_dir(server, old_path)
    client = MCPServerOAuthClient(server)

    manager.register(client)
    manager.update_oauth_cache_dir(new_path)

    assert client.oauth_config.cache_dir == new_path


def test_update_oauth_cache_dir_preserves_explicit_server_path(tmp_path: Path) -> None:
    manager = PersistentMCPServerManager()
    explicit_path = tmp_path / "explicit"
    new_path = tmp_path / "new"
    server = MCPServerOAuth(url="http://localhost:8001/mcp", name="github", cache_dir=explicit_path)
    client = MCPServerOAuthClient(server)

    manager.register(client)
    manager.update_oauth_cache_dir(new_path)

    assert client.oauth_config.cache_dir == explicit_path


def test_resolve_method_timeout_keeps_short_list_tools_for_non_oauth_servers() -> None:
    manager = PersistentMCPServerManager()
    timeout = manager._resolve_method_timeout(_DummyServer(), "list_tools")
    assert timeout == 10.0


def test_resolve_method_timeout_extends_list_tools_for_oauth_servers() -> None:
    manager = PersistentMCPServerManager()
    oauth_server = MCPServerOAuth(url="http://localhost:8001/mcp", name="github")
    oauth_client = MCPServerOAuthClient(oauth_server)
    timeout = manager._resolve_method_timeout(oauth_client, "list_tools")
    assert timeout == 620.0


def test_resolve_method_timeout_prefers_runtime_timeout_for_oauth_servers() -> None:
    manager = PersistentMCPServerManager()
    oauth_server = MCPServerOAuth(url="http://localhost:8001/mcp", name="github")
    oauth_client = MCPServerOAuthClient(oauth_server)
    set_oauth_runtime_context(
        OAuthRuntimeContext(
            mode="saas_stream",
            user_id="user-1",
            timeout=123.0,
        )
    )
    try:
        timeout = manager._resolve_method_timeout(oauth_client, "list_tools")
    finally:
        set_oauth_runtime_context(None)
        set_oauth_user_id(None)
    assert timeout == 143.0


@pytest.mark.asyncio
async def test_oauth_list_tools_outer_timeout_allows_inner_timeout_to_surface() -> None:
    class _InnerTimeoutOAuthClient(MCPServerOAuthClient):
        async def connect(self) -> None:
            self.session = object()

        async def list_tools(self, run_context: object | None = None) -> None:
            await asyncio.sleep(0.05)
            raise RuntimeError("inner OAuth callback timeout")

        async def cleanup(self) -> None:
            return None

    manager = PersistentMCPServerManager()
    oauth_client = _InnerTimeoutOAuthClient(MCPServerOAuth(url="http://localhost:8001/mcp", name="github"))
    proxy = LoopAffineAsyncProxy(oauth_client, manager)
    set_oauth_runtime_context(
        OAuthRuntimeContext(
            mode="saas_stream",
            user_id="user-1",
            timeout=0.01,
        )
    )
    try:
        with pytest.raises(RuntimeError, match="inner OAuth callback timeout"):
            await proxy.list_tools()
    finally:
        set_oauth_runtime_context(None)
        set_oauth_user_id(None)
        await manager.shutdown()


def test_sync_oauth_client_handlers_refreshes_runtime_handlers() -> None:
    oauth_config = MCPServerOAuth(url="http://localhost:8001/mcp", name="github")

    async def first_redirect(_auth_url: str) -> None:
        return None

    async def first_callback() -> AuthorizationCodeResult:
        return AuthorizationCodeResult(code="code-1", state=None)

    async def second_redirect(_auth_url: str) -> None:
        return None

    async def second_callback() -> AuthorizationCodeResult:
        return AuthorizationCodeResult(code="code-2", state=None)

    persistent = MCPServerOAuthClient(
        oauth_config,
        {"redirect": first_redirect, "callback": first_callback},
    )
    persistent.session = object()
    persistent._oauth_provider = SimpleNamespace(
        context=SimpleNamespace(
            redirect_handler=first_redirect,
            callback_handler=first_callback,
        )
    )

    candidate = MCPServerOAuthClient(oauth_config)

    set_oauth_runtime_context(
        OAuthRuntimeContext(
            mode="saas_stream",
            user_id="user-1",
            redirect_handler_factory=lambda _server_name: second_redirect,
            callback_handler_factory=lambda _server_name: second_callback,
        )
    )
    try:
        _sync_oauth_client_handlers(persistent, candidate)

        assert persistent._redirect_handler is second_redirect
        assert persistent._callback_handler is second_callback
        assert persistent._oauth_provider is not None
        assert persistent._oauth_provider.context.redirect_handler is second_redirect
        assert persistent._oauth_provider.context.callback_handler is second_callback
        assert persistent.session is not None
    finally:
        set_oauth_runtime_context(None)
        set_oauth_user_id(None)


def test_sync_oauth_client_handlers_allows_static_server_handlers() -> None:
    async def first_redirect(_auth_url: str) -> None:
        return None

    async def first_callback() -> AuthorizationCodeResult:
        return AuthorizationCodeResult(code="code-1", state=None)

    async def second_redirect(_auth_url: str) -> None:
        return None

    async def second_callback() -> AuthorizationCodeResult:
        return AuthorizationCodeResult(code="code-2", state=None)

    persistent = MCPServerOAuthClient(
        MCPServerOAuth(
            url="http://localhost:8001/mcp",
            name="github",
            redirect_handler=first_redirect,
            callback_handler=first_callback,
        ),
        {"redirect": first_redirect, "callback": first_callback},
    )
    persistent._oauth_provider = SimpleNamespace(
        context=SimpleNamespace(
            redirect_handler=first_redirect,
            callback_handler=first_callback,
        )
    )

    candidate = MCPServerOAuthClient(
        MCPServerOAuth(
            url="http://localhost:8001/mcp",
            name="github",
            redirect_handler=second_redirect,
            callback_handler=second_callback,
        ),
        {"redirect": second_redirect, "callback": second_callback},
    )

    _sync_oauth_client_handlers(persistent, candidate)

    assert persistent._redirect_handler is second_redirect
    assert persistent._callback_handler is second_callback
    assert persistent._oauth_provider.context.redirect_handler is second_redirect
    assert persistent._oauth_provider.context.callback_handler is second_callback


@pytest.mark.asyncio
async def test_attach_persistent_does_not_cache_request_scoped_oauth_handlers() -> None:
    """Request-scoped OAuth handlers should come from contextvars, not cached clients."""
    await default_mcp_manager.shutdown()

    try:
        set_oauth_runtime_context(
            OAuthRuntimeContext(
                mode="saas_stream",
                user_id="user-1",
                timeout=123.0,
            )
        )
        first_agent = SimpleNamespace(
            mcp_servers=[MCPServerOAuth(url="http://localhost:8001/mcp", name="github")],
            mcp_oauth_handler_factory=lambda server_name: {
                "redirect": lambda auth_url: ("req1", auth_url, server_name),
                "callback": lambda: ("code1", server_name),
            },
        )
        first_agency = SimpleNamespace(agents={"a": first_agent})
        await attach_persistent_mcp_servers(first_agency)

        key = _build_persistence_key(first_agent.mcp_servers[0], "user-1")
        first_client = default_mcp_manager.get(key)
        assert first_client is not None
        first_redirect = getattr(first_client, "_redirect_handler", None)
        first_callback = getattr(first_client, "_callback_handler", None)

        second_agent = SimpleNamespace(
            mcp_servers=[MCPServerOAuth(url="http://localhost:8001/mcp", name="github")],
            mcp_oauth_handler_factory=lambda server_name: {
                "redirect": lambda auth_url: ("req2", auth_url, server_name),
                "callback": lambda: ("code2", server_name),
            },
        )
        second_agency = SimpleNamespace(agents={"a": second_agent})
        await attach_persistent_mcp_servers(second_agency)

        reused_client = default_mcp_manager.get(key)
        assert reused_client is not None
        reused_redirect = getattr(reused_client, "_redirect_handler", None)
        reused_callback = getattr(reused_client, "_callback_handler", None)

        assert reused_client is first_client
        assert first_redirect is None
        assert first_callback is None
        assert reused_redirect is None
        assert reused_callback is None
    finally:
        set_oauth_runtime_context(None)
        await default_mcp_manager.shutdown()


@pytest.mark.asyncio
async def test_attach_persistent_isolates_oauth_clients_by_user_id() -> None:
    """OAuth persistent clients should be keyed by (server_name, user_id)."""
    await default_mcp_manager.shutdown()

    try:
        user_a_agent = SimpleNamespace(
            mcp_servers=[MCPServerOAuth(url="http://localhost:8001/mcp", name="github")],
        )
        user_a_agency = SimpleNamespace(agents={"a": user_a_agent})
        set_oauth_user_id("user-a")
        await attach_persistent_mcp_servers(user_a_agency)

        user_b_agent = SimpleNamespace(
            mcp_servers=[MCPServerOAuth(url="http://localhost:8001/mcp", name="github")],
        )
        user_b_agency = SimpleNamespace(agents={"b": user_b_agent})
        set_oauth_user_id("user-b")
        await attach_persistent_mcp_servers(user_b_agency)

        key_a = _build_persistence_key(user_a_agent.mcp_servers[0], "user-a")
        key_b = _build_persistence_key(user_b_agent.mcp_servers[0], "user-b")
        client_a = default_mcp_manager.get(key_a)
        client_b = default_mcp_manager.get(key_b)

        assert client_a is not None
        assert client_b is not None
        assert client_a is not client_b
    finally:
        set_oauth_user_id(None)
        await default_mcp_manager.shutdown()


@pytest.mark.asyncio
async def test_attach_persistent_rebuilds_oauth_client_when_same_agent_is_reused_across_users() -> None:
    """Reusing one agent instance across users must not alias the first user's OAuth client."""
    await default_mcp_manager.shutdown()

    try:
        agent = SimpleNamespace(
            mcp_servers=[MCPServerOAuth(url="http://localhost:8001/mcp", name="github")],
        )
        agency = SimpleNamespace(agents={"a": agent})

        set_oauth_user_id("user-a")
        await attach_persistent_mcp_servers(agency)
        key_a = _build_persistence_key(agent.mcp_servers[0], "user-a")
        client_a = default_mcp_manager.get(key_a)

        set_oauth_user_id("user-b")
        await attach_persistent_mcp_servers(agency)
        key_b = _build_persistence_key(agent.mcp_servers[0], "user-b")
        client_b = default_mcp_manager.get(key_b)

        assert client_a is not None
        assert client_b is not None
        assert client_a is not client_b
        assert getattr(agent.mcp_servers[0], "_server", agent.mcp_servers[0]) is client_b
    finally:
        set_oauth_user_id(None)
        await default_mcp_manager.shutdown()


def test_build_persistence_key_keeps_distinct_user_ids_separate() -> None:
    oauth_server = MCPServerOAuth(url="http://localhost:8001/mcp", name="github")
    oauth_client = MCPServerOAuthClient(oauth_server)

    key_plus = _build_persistence_key(oauth_client, "alice+bob")
    key_underscore = _build_persistence_key(oauth_client, "alice_bob")

    assert key_plus != key_underscore
    assert key_plus.startswith("github::oauth::")
    assert key_underscore.startswith("github::oauth::")


def test_build_persistence_key_separates_oauth_cache_dirs(tmp_path: Path) -> None:
    server_a = MCPServerOAuth(url="http://localhost:8001/mcp", name="github", cache_dir=tmp_path / "a")
    server_b = MCPServerOAuth(url="http://localhost:8001/mcp", name="github", cache_dir=tmp_path / "b")

    key_a = _build_persistence_key(MCPServerOAuthClient(server_a), "user-a")
    key_b = _build_persistence_key(MCPServerOAuthClient(server_b), "user-a")

    assert key_a != key_b
    assert key_a.startswith("github::oauth::")
    assert key_b.startswith("github::oauth::")


def test_build_persistence_key_separates_oauth_server_urls() -> None:
    server_a = MCPServerOAuth(url="http://localhost:8001/mcp", name="github")
    server_b = MCPServerOAuth(url="http://localhost:8002/mcp", name="github")

    key_a = _build_persistence_key(MCPServerOAuthClient(server_a), "user-a")
    key_b = _build_persistence_key(MCPServerOAuthClient(server_b), "user-a")

    assert key_a != key_b
    assert key_a.startswith("github::oauth::")
    assert key_b.startswith("github::oauth::")


def test_build_persistence_key_separates_oauth_client_ids() -> None:
    server_a = MCPServerOAuth(url="http://localhost:8001/mcp", name="github", client_id="client-a")
    server_b = MCPServerOAuth(url="http://localhost:8001/mcp", name="github", client_id="client-b")

    key_a = _build_persistence_key(MCPServerOAuthClient(server_a), "user-a")
    key_b = _build_persistence_key(MCPServerOAuthClient(server_b), "user-a")

    assert key_a != key_b
    assert key_a.startswith("github::oauth::")
    assert key_b.startswith("github::oauth::")


def test_build_persistence_key_separates_saas_oauth_requests() -> None:
    oauth_server = MCPServerOAuth(url="http://localhost:8001/mcp", name="github")
    oauth_client = MCPServerOAuthClient(oauth_server)

    set_oauth_runtime_context(OAuthRuntimeContext(mode="saas_stream", user_id="user-a", request_id="request-a"))
    try:
        key_a = _build_persistence_key(oauth_client, "user-a")
    finally:
        set_oauth_runtime_context(None)

    set_oauth_runtime_context(OAuthRuntimeContext(mode="saas_stream", user_id="user-a", request_id="request-b"))
    try:
        key_b = _build_persistence_key(oauth_client, "user-a")
    finally:
        set_oauth_runtime_context(None)
        set_oauth_user_id(None)

    assert key_a != key_b
    assert key_a.startswith("github::oauth::")
    assert key_b.startswith("github::oauth::")


@pytest.mark.asyncio
async def test_cleanup_oauth_runtime_mcp_servers_removes_request_scoped_clients() -> None:
    await default_mcp_manager.shutdown()
    runtime = OAuthRuntimeContext(mode="saas_stream", user_id="user-a", request_id="request-a")

    try:
        set_oauth_runtime_context(runtime)
        agent = SimpleNamespace(mcp_servers=[MCPServerOAuth(url="http://localhost:8001/mcp", name="github")])
        agency = SimpleNamespace(agents={"a": agent})

        await attach_persistent_mcp_servers(agency)

        key = _build_persistence_key(agent.mcp_servers[0], "user-a")
        assert default_mcp_manager.get(key) is not None

        await cleanup_oauth_runtime_mcp_servers()

        assert default_mcp_manager.get(key) is None
    finally:
        set_oauth_runtime_context(None)
        set_oauth_user_id(None)
        await default_mcp_manager.shutdown()


@pytest.mark.asyncio
async def test_unregister_keys_ending_with_cleans_up_bound_server() -> None:
    manager = PersistentMCPServerManager()
    server = _DummyServer("busy")
    key = "busy::oauth::url::user::store::request_suffix"
    manager._servers[key] = server
    await manager.ensure_connected(server)
    assert server.session is not None

    await manager.unregister_keys_ending_with("::request_suffix")

    assert manager.get(key) is None
    assert server.session is None
    assert server not in manager._bindings


def test_build_persistence_key_separates_custom_storage(tmp_path: Path) -> None:
    storage_a = FileTokenStorage(cache_dir=tmp_path / "a", server_name="github")
    storage_b = FileTokenStorage(cache_dir=tmp_path / "b", server_name="github")
    server_a = MCPServerOAuth(url="http://localhost:8001/mcp", name="github", storage=storage_a)
    server_b = MCPServerOAuth(url="http://localhost:8001/mcp", name="github", storage=storage_b)

    key_a = _build_persistence_key(MCPServerOAuthClient(server_a), "user-a")
    key_b = _build_persistence_key(MCPServerOAuthClient(server_b), "user-a")

    assert key_a != key_b


def test_atexit_shutdown_closes_stdio_mcp_server_without_error(tmp_path: Path) -> None:
    server_script = tmp_path / "tiny_stdio_server.py"
    server_script.write_text(
        "from fastmcp import FastMCP\n"
        "mcp = FastMCP('tiny')\n"
        "@mcp.tool\n"
        "def add(a: int, b: int) -> int:\n"
        "    return a + b\n"
        "mcp.run(transport='stdio', show_banner=False)\n",
        encoding="utf-8",
    )
    runner_script = (
        "import logging, sys\n"
        "logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format='%(levelname)s %(name)s: %(message)s')\n"
        "from agents.mcp import MCPServerStdio\n"
        "from agency_swarm import Agency, Agent\n"
        f"srv = MCPServerStdio(name='tiny', params={{'command': sys.executable, 'args': [{str(server_script)!r}]}})\n"
        "agent = Agent(name='A', instructions='test', mcp_servers=[srv])\n"
        "Agency(agent)\n"
        "print('tools:', [t.name for t in agent.tools], flush=True)\n"
    )
    env = {
        **os.environ,
        "OPENAI_API_KEY": "sk-test-no-network",
        "OPENAI_AGENTS_DISABLE_TRACING": "1",
    }
    proc = subprocess.run(
        [sys.executable, "-c", runner_script],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    combined = proc.stdout + "\n" + proc.stderr
    assert proc.returncode == 0, combined
    assert "tools: ['add']" in proc.stdout, combined
    assert "Error during MCP server" not in combined, combined
    assert "cannot schedule new futures after interpreter shutdown" not in combined, combined


def _pid_is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@pytest.mark.asyncio
async def test_cleanup_timeout_cancels_stuck_stdio_server_and_keeps_other_servers_working(tmp_path: Path) -> None:
    from agents.mcp import MCPServerStdio

    pid_file = tmp_path / "hang_child.pid"
    hang_script = tmp_path / "hang_stdio_server.py"
    hang_script.write_text(
        "import os, sys, time\nopen(sys.argv[1], 'w', encoding='utf-8').write(str(os.getpid()))\ntime.sleep(60)\n",
        encoding="utf-8",
    )

    manager = PersistentMCPServerManager()
    manager._timeouts["cleanup"] = 0.2
    hang_server = MCPServerStdio(
        name="hang",
        params={"command": sys.executable, "args": [str(hang_script), str(pid_file)]},
        client_session_timeout_seconds=60.0,
    )
    healthy = _DummyServer("healthy")
    orig_connect_timeout_for = manager._connect_timeout_for
    manager._connect_timeout_for = lambda srv: None if srv is hang_server else orig_connect_timeout_for(srv)

    manager.register(hang_server, key="hang::stuck")
    manager.register(healthy, key="healthy")
    await manager.ensure_connected(healthy)

    hang_state = manager._ensure_binding(hang_server)
    connect_fut = manager._submit_connect(hang_state)

    deadline = time.monotonic() + 10.0
    while not pid_file.exists() and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    assert pid_file.exists(), "hanging stdio server never started"
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())

    try:
        await manager.unregister_keys_ending_with("::stuck")

        assert manager.get("hang::stuck") is None
        assert connect_fut.done()

        kill_deadline = time.monotonic() + 3.0
        while _pid_is_alive(child_pid) and time.monotonic() < kill_deadline:
            await asyncio.sleep(0.05)
        assert not _pid_is_alive(child_pid), f"stuck stdio server pid {child_pid} still alive after cleanup timeout"

        # Other registered servers keep working.
        assert manager.get("healthy") is healthy
        assert healthy.session is not None
        healthy_proxy = LoopAffineAsyncProxy(healthy, manager)
        assert await healthy_proxy.connect() is None
    finally:
        if _pid_is_alive(child_pid):
            os.kill(child_pid, signal.SIGKILL)
        await manager.shutdown()


@pytest.mark.asyncio
async def test_unregister_keys_ending_with_cancels_busy_request_scoped_driver() -> None:
    connect_started = threading.Event()
    connect_cancelled = False

    class _BusyOAuthClient(MCPServerOAuthClient):
        async def connect(self) -> None:
            nonlocal connect_cancelled
            connect_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                connect_cancelled = True
                raise

        async def list_tools(self, run_context: object | None = None) -> list[Any]:
            return []

        async def cleanup(self) -> None:
            self.session = None

    manager = PersistentMCPServerManager()
    manager._timeouts["cleanup"] = 0.05
    busy_server = _BusyOAuthClient(MCPServerOAuth(url="http://localhost:8001/mcp", name="busy"))
    healthy = _DummyServer("healthy")

    key = "busy::oauth::url::user::store::request_suffix"
    manager.register(busy_server, key=key)
    manager.register(healthy, key="healthy")
    await manager.ensure_connected(healthy)

    busy_proxy = LoopAffineAsyncProxy(busy_server, manager)
    call_task = asyncio.create_task(busy_proxy.list_tools())

    try:
        deadline = time.monotonic() + 5.0
        while not connect_started.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert connect_started.is_set(), "busy OAuth connect never started"

        await manager.unregister_keys_ending_with("::request_suffix")

        assert manager.get(key) is None
        assert connect_cancelled is True
        with pytest.raises((RuntimeError, asyncio.CancelledError)):
            await asyncio.wait_for(call_task, timeout=2.0)

        assert manager.get("healthy") is healthy
        assert healthy.session is not None
    finally:
        if not call_task.done():
            call_task.cancel()
            try:
                await call_task
            except BaseException:
                pass
        await manager.shutdown()
