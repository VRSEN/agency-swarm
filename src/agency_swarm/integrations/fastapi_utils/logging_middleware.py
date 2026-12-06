import json
import logging
import os
import re
import traceback
import uuid
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

# Context variables for request tracking
request_id_context: ContextVar[str] = ContextVar("request_id", default="")
log_to_file_context: ContextVar[bool] = ContextVar("log_to_file", default=False)

# A log id names a file inside the logs directory, so it may hold only safe filename characters.
LOG_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")


def resolve_log_file(logs_dir: str, log_id: str) -> Path | None:
    """Return the log file path for a valid log id, or None when the id is invalid.

    The id must match ``LOG_ID_PATTERN`` and the resolved path must stay inside ``logs_dir``.
    """
    if not LOG_ID_PATTERN.fullmatch(log_id):
        return None
    base_dir = Path(logs_dir).resolve()
    log_file = (base_dir / f"{log_id}.jsonl").resolve()
    if not log_file.is_relative_to(base_dir):
        return None
    return log_file


class ConsoleFormatter(logging.Formatter):
    """Custom console formatter that includes request ID and enhanced location info."""

    def format(self, record):
        request_id = request_id_context.get("")
        if request_id:
            request_id_str = f"[{request_id}] "
        else:
            request_id_str = ""

        if hasattr(record, "funcName") and hasattr(record, "module"):
            location = f"{record.module}.{record.funcName}:{record.lineno}"
        elif hasattr(record, "filename"):
            location = f"{record.filename}:{record.lineno}"
        else:
            location = "unknown"

        formatted = f"{request_id_str}[{record.levelname}] {location} - {record.getMessage()}"

        if record.exc_info:
            formatted += "\n" + self.formatException(record.exc_info)
        elif record.levelno >= logging.ERROR:
            current_traceback = traceback.format_stack()
            if len(current_traceback) > 1:
                formatted += "\n" + "-" * 40 + " CALL STACK " + "-" * 40 + "\n" + "".join(current_traceback[:-1])

        return formatted


class FileFormatter(logging.Formatter):
    """JSON formatter for file logging with structured data."""

    def format(self, record):
        log_entry = {
            "message": record.getMessage(),
            "details": {
                "timestamp": datetime.fromtimestamp(record.created).isoformat(),
                "level": record.levelname,
                "location": {
                    "file": getattr(record, "filename", "unknown"),
                    "function": getattr(record, "funcName", "unknown"),
                    "line": getattr(record, "lineno", 0),
                },
            },
        }

        if record.exc_info:
            log_entry["details"]["exception"] = {
                "type": record.exc_info[0].__name__,
                "message": str(record.exc_info[1]),
                "traceback": self.formatException(record.exc_info).split("\n"),
            }
        elif record.levelno >= logging.ERROR:
            current_traceback = traceback.format_stack()
            if len(current_traceback) > 1:
                log_entry["details"]["call_stack"] = [line.strip() for line in current_traceback[:-1] if line.strip()]

        return json.dumps(log_entry, ensure_ascii=False)


class ConditionalFileHandler(logging.Handler):
    """Handler that only logs to file when enabled via context variable."""

    def __init__(self, logs_dir: str):
        super().__init__()
        self.logs_dir = logs_dir
        os.makedirs(logs_dir, exist_ok=True)

    def emit(self, record):
        if log_to_file_context.get(False):
            log_file = resolve_log_file(self.logs_dir, request_id_context.get(""))
            if log_file is not None:
                try:
                    formatted_message = self.format(record)

                    with open(log_file, "a", encoding="utf-8") as f:
                        f.write(formatted_message + "\n")
                except Exception:
                    pass


def setup_enhanced_logging(logs_dir: str = "activity-logs"):
    """Setup custom logging configuration with request tracking."""

    # Create logs directory
    os.makedirs(logs_dir, exist_ok=True)

    # Clear existing handlers
    logger = logging.getLogger()
    logger.handlers.clear()

    # Console handler
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(ConsoleFormatter())
    console_handler.name = "custom_console"

    # File handler
    file_handler = ConditionalFileHandler(logs_dir)
    file_handler.setFormatter(FileFormatter())
    file_handler.name = "custom_file"

    # Add handlers
    logger.addHandler(console_handler)
    logger.addHandler(file_handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False

    return logger


def get_log_id_from_headers(request: Request) -> tuple[str, bool]:
    """Extract log ID from request headers or generate a new one.

    A header value that does not match ``LOG_ID_PATTERN`` is ignored, so nothing is logged to file.
    """
    log_id = request.headers.get("x-agency-log-id")

    if log_id and LOG_ID_PATTERN.fullmatch(log_id):
        return log_id, True

    return str(uuid.uuid4())[:8], False


class RequestTracker(BaseHTTPMiddleware):
    """Middleware that tracks requests and enables conditional file logging."""

    async def dispatch(self, request: Request, call_next):
        request_id, should_log_to_file = get_log_id_from_headers(request)
        request_token = request_id_context.set(request_id)
        log_token = log_to_file_context.set(should_log_to_file)

        try:
            response = await call_next(request)
        finally:
            request_id_context.reset(request_token)
            log_to_file_context.reset(log_token)

        return response


async def get_logs_endpoint_impl(log_id: str, logs_dir: str = "activity-logs"):
    """Implementation to retrieve and delete log files."""
    try:
        if not log_id:
            return Response(
                status_code=400,
                content='{"error": "Log ID is required"}',
                media_type="application/json",
            )

        log_file = resolve_log_file(logs_dir, log_id)
        if log_file is None:
            return Response(
                status_code=400,
                content='{"error": "Invalid log ID"}',
                media_type="application/json",
            )

        if not os.path.exists(log_file):
            return Response(
                status_code=404,
                content='{"error": "Log file not found"}',
                media_type="application/json",
            )

        log_entries = []
        with open(log_file, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        log_entry = json.loads(line)
                        log_entries.append(log_entry)
                    except json.JSONDecodeError:
                        pass

        # Remove the log file after reading
        os.remove(log_file)

        # Return JSON format (same as original script)
        return Response(
            status_code=200,
            content=json.dumps(log_entries, ensure_ascii=False, indent=2),
            media_type="application/json",
        )

    except Exception:
        return Response(
            status_code=500,
            content='{"error": "Internal server error"}',
            media_type="application/json",
        )
