"""Durable JSON state for the Gold Analysis Bot.

The bot keeps its existing JSON files as a local mirror and one-time bootstrap
source. When GOLD_BOT_STATE_BACKEND=postgres, PostgreSQL is authoritative.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
_CACHE: dict[str, Any] = {}
_CACHE_LOCK = threading.RLock()
_MISSING = object()


class StateStoreError(RuntimeError):
    """A durable state operation could not be completed safely."""


def _database_enabled() -> bool:
    backend = os.getenv("GOLD_BOT_STATE_BACKEND", "files").strip().lower()
    if backend not in {"files", "postgres"}:
        raise StateStoreError("GOLD_BOT_STATE_BACKEND must be 'files' or 'postgres'.")
    return backend == "postgres"


def _database_url() -> str:
    value = os.getenv("DATABASE_URL", "").strip()
    if not value:
        raise StateStoreError(
            "PostgreSQL state storage is required, but DATABASE_URL is unavailable."
        )
    return value


def _document_key(path: str | os.PathLike[str]) -> str:
    resolved = Path(path).resolve()
    try:
        relative = resolved.relative_to(_DATA_DIR.resolve())
    except ValueError:
        raise StateStoreError("Bot state path is outside the data directory.") from None
    return relative.as_posix()


def _connect():
    try:
        import psycopg

        return psycopg.connect(_database_url(), connect_timeout=5, autocommit=True)
    except StateStoreError:
        raise
    except Exception:
        raise StateStoreError("Could not connect to the bot's PostgreSQL state store.") from None


def _read_database(key: str) -> Any:
    try:
        with _connect() as connection:
            row = connection.execute(
                "SELECT payload FROM gold_bot_state WHERE state_key = %s",
                (key,),
            ).fetchone()
        return row[0] if row else _MISSING
    except StateStoreError:
        raise
    except Exception:
        raise StateStoreError("Could not read durable bot state from PostgreSQL.") from None


def _insert_database_if_missing(key: str, payload: Any) -> bool:
    try:
        json.dumps(payload, allow_nan=False)
        from psycopg.types.json import Jsonb

        with _connect() as connection:
            row = connection.execute(
                """
                INSERT INTO gold_bot_state (state_key, payload)
                VALUES (%s, %s)
                ON CONFLICT (state_key) DO NOTHING
                RETURNING state_key
                """,
                (key, Jsonb(payload)),
            ).fetchone()
        return row is not None
    except StateStoreError:
        raise
    except Exception:
        raise StateStoreError("Could not import legacy bot state into PostgreSQL.") from None


def _write_database(key: str, payload: Any) -> None:
    try:
        json.dumps(payload, allow_nan=False)
        from psycopg.types.json import Jsonb

        with _connect() as connection:
            connection.execute(
                """
                INSERT INTO gold_bot_state (state_key, payload)
                VALUES (%s, %s)
                ON CONFLICT (state_key)
                DO UPDATE SET payload = EXCLUDED.payload, updated_at = now()
                """,
                (key, Jsonb(payload)),
            )
    except StateStoreError:
        raise
    except Exception:
        raise StateStoreError("Could not save durable bot state to PostgreSQL.") from None


def _read_local_json(path: Path, default: Any) -> Any:
    try:
        with path.open("r", encoding="utf-8") as file:
            return json.load(file)
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return copy.deepcopy(default)


def _write_local_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_name(f"{path.name}.tmp")
    with temporary_path.open("w", encoding="utf-8") as file:
        json.dump(payload, file, indent=2, allow_nan=False)
    os.replace(temporary_path, path)


def _mirror_json_if_changed(path: Path, payload: Any, key: str) -> None:
    """Avoid rewriting equivalent JSONB data just because PostgreSQL sorts keys."""
    try:
        if path.exists():
            with path.open("r", encoding="utf-8") as file:
                if json.load(file) == payload:
                    return
        _write_local_json(path, payload)
    except OSError:
        logger.warning("Could not refresh local mirror for bot state %s.", key)
    except (json.JSONDecodeError, TypeError, ValueError):
        try:
            _write_local_json(path, payload)
        except OSError:
            logger.warning("Could not refresh local mirror for bot state %s.", key)


def _read_local_text(path: Path, default: str) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return default


def _write_local_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_name(f"{path.name}.tmp")
    temporary_path.write_text(value, encoding="utf-8")
    os.replace(temporary_path, path)


def load_json(path: str | os.PathLike[str], default: Any) -> Any:
    """Load a JSON document, bootstrapping PostgreSQL from the legacy file."""
    state_path = Path(path)
    if not _database_enabled():
        return _read_local_json(state_path, default)

    key = _document_key(state_path)
    with _CACHE_LOCK:
        if key in _CACHE:
            return copy.deepcopy(_CACHE[key])
        payload = _read_database(key)
        if payload is _MISSING:
            legacy_payload = _read_local_json(state_path, default)
            _insert_database_if_missing(key, legacy_payload)
            payload = _read_database(key)
            if payload is _MISSING:
                payload = legacy_payload
        _CACHE[key] = copy.deepcopy(payload)
        _mirror_json_if_changed(state_path, payload, key)
        return copy.deepcopy(payload)


def save_json(path: str | os.PathLike[str], payload: Any) -> None:
    """Persist a JSON document before updating its local recovery mirror."""
    state_path = Path(path)
    if not _database_enabled():
        _write_local_json(state_path, payload)
        return

    key = _document_key(state_path)
    with _CACHE_LOCK:
        _write_database(key, payload)
        _CACHE[key] = copy.deepcopy(payload)
        _mirror_json_if_changed(state_path, payload, key)


def load_text(path: str | os.PathLike[str], default: str = "") -> str:
    """Load a text state document, using PostgreSQL when configured."""
    state_path = Path(path)
    if not _database_enabled():
        return _read_local_text(state_path, default)

    key = _document_key(state_path)
    with _CACHE_LOCK:
        if key in _CACHE:
            value = _CACHE[key]
        else:
            value = _read_database(key)
            if value is _MISSING:
                legacy_value = _read_local_text(state_path, default)
                _insert_database_if_missing(key, legacy_value)
                value = _read_database(key)
                if value is _MISSING:
                    value = legacy_value
            _CACHE[key] = value
            try:
                if _read_local_text(state_path, "") != str(value):
                    _write_local_text(state_path, str(value))
            except OSError:
                logger.warning("Could not refresh local mirror for bot state %s.", key)
        return str(value)


def save_text(path: str | os.PathLike[str], value: str) -> None:
    """Persist a text state document before updating its local recovery mirror."""
    state_path = Path(path)
    text_value = str(value)
    if not _database_enabled():
        _write_local_text(state_path, text_value)
        return

    key = _document_key(state_path)
    with _CACHE_LOCK:
        _write_database(key, text_value)
        _CACHE[key] = text_value
        try:
            if _read_local_text(state_path, "") != text_value:
                _write_local_text(state_path, text_value)
        except OSError:
            logger.warning("Could not refresh local mirror for bot state %s.", key)


def verify_database_ready() -> None:
    """Fail before polling if the configured durable store is not usable."""
    if not _database_enabled():
        return
    try:
        with _connect() as connection:
            connection.execute("SELECT 1 FROM gold_bot_state LIMIT 0")
    except StateStoreError:
        raise
    except Exception:
        raise StateStoreError(
            "The bot's PostgreSQL state table is missing or unavailable. "
            "Apply the project schema before starting the bot."
        ) from None


def bootstrap_legacy_files() -> int:
    """Copy existing local JSON/text state into empty PostgreSQL keys only."""
    if not _database_enabled():
        return 0

    imported = 0
    legacy_paths = sorted(_DATA_DIR.glob("*.json"))
    startup_stamp = _DATA_DIR / "startup_last.txt"
    if startup_stamp.exists():
        legacy_paths.append(startup_stamp)

    for path in legacy_paths:
        key = _document_key(path)
        existing = _read_database(key)
        if existing is not _MISSING:
            continue
        payload = (
            _read_local_json(path, {})
            if path.suffix == ".json"
            else _read_local_text(path, "")
        )
        if _insert_database_if_missing(key, payload):
            imported += 1

    return imported


def clear_cache_for_tests() -> None:
    """Clear only the process cache; used by isolated unit tests."""
    with _CACHE_LOCK:
        _CACHE.clear()
