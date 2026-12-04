"""Log ids must not let a request read, write or delete files outside the logs directory."""

import logging
import os
from pathlib import Path

import httpx2
import pytest
from fastapi import FastAPI

os.environ.setdefault("OPENAI_AGENTS_DISABLE_TRACING", "1")

from agency_swarm import Agency, Agent, run_fastapi
from agency_swarm.integrations.fastapi_utils.logging_middleware import (
    ConditionalFileHandler,
    FileFormatter,
    RequestTracker,
    get_logs_endpoint_impl,
    log_to_file_context,
    request_id_context,
)

INVALID_LOG_IDS = [
    pytest.param("{outside}/target", id="absolute"),
    pytest.param("../outside/target", id="dot-dot"),
    pytest.param("a" * 65, id="too-long"),
    pytest.param("bad id!", id="odd-characters"),
    pytest.param("target.part", id="dot"),
]


@pytest.fixture
def dirs(tmp_path: Path) -> tuple[Path, Path]:
    logs_dir = tmp_path / "logs"
    outside_dir = tmp_path / "outside"
    logs_dir.mkdir()
    outside_dir.mkdir()
    return logs_dir, outside_dir


def _log_id(template: str, outside_dir: Path) -> str:
    return template.format(outside=outside_dir)


def _all_files(root: Path) -> list[Path]:
    return sorted(path for path in root.rglob("*") if path.is_file())


@pytest.mark.parametrize("template", INVALID_LOG_IDS)
def test_file_handler_writes_nothing_for_invalid_log_id(template: str, dirs: tuple[Path, Path]) -> None:
    logs_dir, outside_dir = dirs
    handler = ConditionalFileHandler(str(logs_dir))
    handler.setFormatter(FileFormatter())
    record = logging.LogRecord("test", logging.INFO, __file__, 1, "message", (), None)

    request_token = request_id_context.set(_log_id(template, outside_dir))
    log_token = log_to_file_context.set(True)
    try:
        handler.emit(record)
    finally:
        request_id_context.reset(request_token)
        log_to_file_context.reset(log_token)

    assert _all_files(logs_dir.parent) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("template", INVALID_LOG_IDS)
async def test_middleware_ignores_invalid_log_id_header(template: str, dirs: tuple[Path, Path]) -> None:
    logs_dir, outside_dir = dirs
    handler = ConditionalFileHandler(str(logs_dir))
    handler.setFormatter(FileFormatter())
    route_logger = logging.getLogger("test_log_id_validation.route")
    route_logger.addHandler(handler)
    route_logger.setLevel(logging.INFO)

    app = FastAPI()
    app.add_middleware(RequestTracker)

    @app.get("/ping")
    async def ping() -> dict[str, bool]:
        route_logger.info("handled")
        return {"logged_to_file": log_to_file_context.get()}

    transport = httpx2.ASGITransport(app=app)
    try:
        async with httpx2.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get("/ping", headers={"x-agency-log-id": _log_id(template, outside_dir)})
    finally:
        await transport.aclose()
        route_logger.removeHandler(handler)

    assert response.status_code == 200
    assert response.json() == {"logged_to_file": False}
    assert _all_files(logs_dir.parent) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("template", INVALID_LOG_IDS)
async def test_get_logs_rejects_invalid_log_id(template: str, dirs: tuple[Path, Path]) -> None:
    logs_dir, outside_dir = dirs
    target = outside_dir / "target.jsonl"
    target.write_text('{"secret": true}\n', encoding="utf-8")

    response = await get_logs_endpoint_impl(_log_id(template, outside_dir), str(logs_dir))

    assert response.status_code == 400
    assert "Invalid log ID" in response.body.decode()
    assert target.read_text(encoding="utf-8") == '{"secret": true}\n'


@pytest.mark.asyncio
async def test_get_logs_rejects_symlink_out_of_logs_dir(dirs: tuple[Path, Path]) -> None:
    logs_dir, outside_dir = dirs
    target = outside_dir / "target.jsonl"
    target.write_text('{"secret": true}\n', encoding="utf-8")
    (logs_dir / "linked.jsonl").symlink_to(target)

    response = await get_logs_endpoint_impl("linked", str(logs_dir))

    assert response.status_code == 400
    assert target.exists()


@pytest.mark.asyncio
async def test_get_logs_route_returns_400_and_leaves_no_file(dirs: tuple[Path, Path]) -> None:
    logs_dir, _outside_dir = dirs

    def create_agency(load_threads_callback=None) -> Agency:
        agent = Agent(name="LogIdAgent", instructions="Test agent.")
        return Agency(agent, load_threads_callback=load_threads_callback)

    app = run_fastapi(
        agencies={"test_agency": create_agency},
        logs_dir=str(logs_dir),
        return_app=True,
        enable_agui=False,
        enable_logging=True,
    )
    assert app is not None

    transport = httpx2.ASGITransport(app=app)
    try:
        async with httpx2.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post("/get_logs", json={"log_id": "../x"}, headers={"x-agency-log-id": "../x"})
    finally:
        await transport.aclose()

    assert response.status_code == 400
    assert not (logs_dir.parent / "x.jsonl").exists()
    assert _all_files(logs_dir.parent) == []
