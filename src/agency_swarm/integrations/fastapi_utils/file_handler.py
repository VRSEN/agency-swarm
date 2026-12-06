import asyncio
import logging
import ntpath
import os
import shutil
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import unquote, urlparse

import aiofiles
import filetype
import httpx2
from openai import AsyncOpenAI

logger = logging.getLogger(__name__)

# Largest remote file a file_urls download accepts. It matches the OpenAI Files API upload
# limit, so no file the upload could accept is refused here.
MAX_REMOTE_FILE_BYTES = 512 * 1024 * 1024


# ============================================================
# Public API
# ============================================================


async def upload_from_urls(
    file_map: dict[str, str],
    allowed_local_dirs: Sequence[str | Path] | None = None,
    openai_client: AsyncOpenAI | None = None,
) -> dict[str, str]:
    """
    Upload files from URLs or local absolute paths to OpenAI.

    Args:
        file_map: {"filename": "url_or_absolute_path"}
        allowed_local_dirs: Optional allowlist of directories for local files.

    Returns:
        Mapping of filename → OpenAI file_id
    """
    allowed_remote_schemes = {"http", "https"}
    names_order = list(file_map.keys())
    allowed_dirs: list[Path] | None = None
    allowed_dirs_initialized = False

    def _get_allowed_dirs() -> list[Path] | None:
        nonlocal allowed_dirs, allowed_dirs_initialized
        if not allowed_dirs_initialized:
            if allowed_local_dirs is None:
                allowed_dirs = None
            else:
                allowed_dirs = _normalize_allowed_dirs(allowed_local_dirs, skip_missing=True)
            allowed_dirs_initialized = True
        return allowed_dirs

    local_files: dict[str, Path] = {}
    remote_files: dict[str, str] = {}

    for name, path_or_url in file_map.items():
        parsed = urlparse(path_or_url)

        # Windows UNC paths (//server/share or \\server\share) before protocol-relative check
        if sys.platform == "win32" and path_or_url.startswith(("//", "\\\\")):
            path = Path(path_or_url)
            _ensure_path_allowed(path, _get_allowed_dirs())
            _validate_local_file(path, path_or_url)
            local_files[name] = path
            continue

        # Protocol-relative URLs
        if parsed.netloc and not parsed.scheme:
            remote_files[name] = path_or_url
            continue

        # file:// URI
        if parsed.scheme == "file":
            path = _file_uri_to_path(path_or_url)
            _ensure_path_allowed(path, _get_allowed_dirs())
            _validate_local_file(path, path_or_url)
            local_files[name] = path
            continue

        # Windows drive-letter paths (c:/...)
        if parsed.scheme and len(parsed.scheme) == 1 and parsed.scheme.isalpha():
            path = Path(path_or_url)
            _ensure_path_allowed(path, _get_allowed_dirs())
            _validate_local_file(path, path_or_url)
            local_files[name] = path
            continue

        # Absolute filesystem paths
        path = Path(path_or_url)
        if path.is_absolute():
            _ensure_path_allowed(path, _get_allowed_dirs())
            _validate_local_file(path, path_or_url)
            local_files[name] = path
            continue

        # Everything else → remote
        remote_files[name] = path_or_url

    # Validate remote URLs
    for remote_url in remote_files.values():
        parsed = urlparse(remote_url)
        if parsed.netloc and not parsed.scheme:
            raise ValueError(f"URL scheme is required for remote file: {remote_url}")
        if parsed.scheme not in allowed_remote_schemes:
            raise ValueError(f"Unsupported URL scheme: {parsed.scheme or 'none'}")

    # Download + upload remote files
    remote_file_ids: dict[str, str] = {}
    if remote_files:
        with tempfile.TemporaryDirectory() as tmp:
            paths = await asyncio.gather(*[download_file(url, name, tmp) for name, url in remote_files.items()])
            if openai_client is None:
                ids = await asyncio.gather(*[upload_to_openai(p) for p in paths])
            else:
                ids = await asyncio.gather(*[upload_to_openai(p, openai_client=openai_client) for p in paths])
            remote_file_ids = dict(zip(remote_files.keys(), ids, strict=True))

    # Upload local files
    local_file_ids: dict[str, str] = {}
    if local_files:
        if openai_client is None:
            ids = await asyncio.gather(*[upload_to_openai(str(p)) for p in local_files.values()])
        else:
            ids = await asyncio.gather(
                *[upload_to_openai(str(p), openai_client=openai_client) for p in local_files.values()]
            )
        local_file_ids = dict(zip(local_files.keys(), ids, strict=True))

    all_ids = {**remote_file_ids, **local_file_ids}
    ordered_ids = [all_ids[name] for name in names_order]

    if openai_client is None:
        await asyncio.gather(*[_wait_for_file_processed(fid) for fid in ordered_ids])
    else:
        await asyncio.gather(*[_wait_for_file_processed(fid, openai_client=openai_client) for fid in ordered_ids])

    return dict(zip(names_order, ordered_ids, strict=True))


# ============================================================
# OpenAI helpers
# ============================================================


def _get_openai_client(openai_client: AsyncOpenAI | None = None) -> AsyncOpenAI:
    return openai_client if openai_client is not None else AsyncOpenAI()


async def upload_to_openai(file_path: str, openai_client: AsyncOpenAI | None = None) -> str:
    client = _get_openai_client(openai_client=openai_client)
    try:
        with open(file_path, "rb") as f:
            uploaded = await client.files.create(file=f, purpose="assistants")
        return uploaded.id
    except Exception as exc:  # pragma: no cover
        logger.error("Upload failed for %s: %s", file_path, exc)
        raise


async def _wait_for_file_processed(file_id: str, timeout: int = 60, openai_client: AsyncOpenAI | None = None) -> None:
    client = _get_openai_client(openai_client=openai_client)
    for _ in range(timeout):
        try:
            info = await client.files.retrieve(file_id)
        except Exception as e:  # pragma: no cover - retry on any transient error
            logger.warning("Error retrieving status for file %s: %s", file_id, e)
            await asyncio.sleep(1)
            continue
        if getattr(info, "status", None) == "processed":
            return
        if getattr(info, "status", None) == "error":
            raise RuntimeError(f"File processing failed: {file_id}")
        await asyncio.sleep(1)
    raise TimeoutError(f"File processing timed out: {file_id}")


# ============================================================
# Download helpers
# ============================================================


def get_extension_from_name(name: str) -> str | None:
    ext = os.path.splitext(name)[1]
    return ext or None


def get_extension_from_url(url: str) -> str | None:
    ext = os.path.splitext(urlparse(url).path)[1]
    return ext or None


def get_extension_from_filetype(file_path: Path) -> str | None:
    kind = filetype.guess(str(file_path))
    return f".{kind.extension}" if kind else None


async def _stream_to_file(url: str, path: Path, max_bytes: int) -> None:
    """Stream a remote file to ``path``, failing once it passes ``max_bytes``."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
    }
    size_error = f"Remote file exceeds the {max_bytes}-byte size limit: {url}"
    async with httpx2.AsyncClient(timeout=30.0) as client:
        async with client.stream("GET", url, headers=headers) as r:
            r.raise_for_status()
            content_length = r.headers.get("content-length")
            if content_length is not None and content_length.isdigit() and int(content_length) > max_bytes:
                raise ValueError(size_error)
            received = 0
            async with aiofiles.open(path, "wb") as f:
                async for chunk in r.aiter_bytes():
                    received += len(chunk)
                    if received > max_bytes:
                        raise ValueError(size_error)
                    await f.write(chunk)


def _validate_download_name(name: str) -> str:
    if "/" in name or "\\" in name or ntpath.splitdrive(name)[0]:
        raise ValueError("Remote filename must not contain path components")
    return name


async def download_file(url: str, name: str, save_dir: str, max_bytes: int = MAX_REMOTE_FILE_BYTES) -> str:
    validated_name = _validate_download_name(name)
    ext = get_extension_from_name(validated_name) or get_extension_from_url(url)
    base = os.path.splitext(validated_name)[0]

    # Truncate prefix to avoid exceeding the 255-byte filename limit on most
    # filesystems (mkstemp appends a random suffix + ".tmp" on top of the prefix).
    tmp_fd, tmp_str = tempfile.mkstemp(dir=save_dir, prefix=f"{base[:50]}_", suffix=".tmp")
    os.close(tmp_fd)
    tmp_path = Path(tmp_str)

    try:
        await _stream_to_file(url, tmp_path, max_bytes)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    if not ext:
        ext = get_extension_from_filetype(tmp_path)
    if not ext:
        tmp_path.unlink(missing_ok=True)
        raise ValueError(f"No extension detected for {url}")

    # Derive the final path from the unique tmp path so concurrent downloads
    # with the same base+ext never overwrite each other's output.
    final_path = tmp_path.with_suffix(ext)
    shutil.move(str(tmp_path), str(final_path))
    return str(final_path)


# ============================================================
# Path / allowlist helpers
# ============================================================


def _normalize_allowed_dirs(
    allowed_local_dirs: Sequence[str | Path] | None,
    *,
    skip_missing: bool = True,
) -> list[Path] | None:
    if allowed_local_dirs is None:
        return None

    normalized: list[Path] = []
    for entry in allowed_local_dirs:
        path = Path(entry).expanduser().resolve()
        if not path.exists():
            if skip_missing:
                logger.warning("Allowed directory not found (skipping): %s", entry)
                continue
            raise FileNotFoundError(f"Allowed directory not found: {entry}")
        if not path.is_dir():
            raise NotADirectoryError(f"Allowed path must be a directory: {entry}")
        normalized.append(path)
    return normalized


def _ensure_path_allowed(path: Path, allowed_dirs: list[Path] | None) -> None:
    if not allowed_dirs:
        raise PermissionError("Local file access is disabled for this server.")

    resolved = path.resolve()
    for base in allowed_dirs:
        try:
            resolved.relative_to(base)
            return
        except ValueError:
            pass

    raise PermissionError(f"Local file not in allowed directories: {path}")


def _validate_local_file(path: Path, original: str) -> None:
    if not path.exists():
        raise FileNotFoundError(f"Local file not found: {original}")
    if not path.is_file():
        raise IsADirectoryError(f"Local path must be a file: {original}")


def _file_uri_to_path(uri: str) -> Path:
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        raise ValueError(f"Not a file URI: {uri}")

    path = unquote(parsed.path or "")
    if os.name == "nt" and path.startswith("/") and len(path) > 3 and path[2] == ":":
        path = path.lstrip("/")

    return Path(path)
