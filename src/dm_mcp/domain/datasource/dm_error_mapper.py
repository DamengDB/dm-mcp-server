"""将达梦驱动异常映射为 DmMCPError，供 MCP 与 REST 统一展示。"""

from __future__ import annotations

import re
from typing import Any

from dm_mcp.common import messages
from dm_mcp.core.exceptions import ConnectionPoolError, DmMCPError, QueryExecutionError

_DM_CODE_RE = re.compile(r"\[CODE:\s*(-?\d+)\]", re.IGNORECASE)

# 建连 / 网络类错误码（非完整列表，未知码走通用文案）
_CONNECTION_CODES: frozenset[int] = frozenset(
    {
        -70028,  # Create SOCKET connection failure
        -70011,
        -70012,
        -70013,
    }
)

_SCHEMA_ERROR_CODE = -7018
_TABLE_ERROR_CODE = -7019


def extract_dm_error_code(exc: BaseException) -> int | None:
    """从异常对象或文案中解析达梦 [CODE:xxxx]。"""
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return code
    match = _DM_CODE_RE.search(str(exc))
    if match:
        return int(match.group(1))
    return None


def _datasource_hint(source: str | None) -> str:
    if source:
        return f"（数据源「{source}」）"
    return ""


def map_dm_driver_error(
    exc: BaseException,
    *,
    source: str | None = None,
    sql: str | None = None,
) -> DmMCPError | None:
    """将 dmPython / 达梦驱动异常映射为业务异常；无法识别时返回 None。"""
    if isinstance(exc, DmMCPError):
        return exc

    code = extract_dm_error_code(exc)
    detail = str(exc).strip()
    hint = _datasource_hint(source)

    if code in _CONNECTION_CODES or _looks_like_connection_failure(detail):
        return ConnectionPoolError(
            messages.MSG_DB_DRIVER_CONNECTION_FAILED.format(
                datasource_hint=hint,
                code=code if code is not None else "unknown",
            ),
            source=source,
        )

    if code == _SCHEMA_ERROR_CODE:
        return QueryExecutionError(
            messages.MSG_DB_DRIVER_INVALID_SCHEMA.format(detail=detail),
            sql=sql,
        )

    if code == _TABLE_ERROR_CODE:
        return QueryExecutionError(
            messages.MSG_DB_DRIVER_INVALID_TABLE.format(detail=detail),
            sql=sql,
        )

    if code is not None:
        return QueryExecutionError(
            messages.MSG_DB_DRIVER_ERROR.format(code=code, detail=detail),
            sql=sql,
        )

    if _looks_like_dm_driver_error(exc, detail):
        return QueryExecutionError(detail or messages.MSG_DB_DRIVER_ERROR_GENERIC, sql=sql)

    return None


def translate_dm_driver_error(
    exc: BaseException,
    *,
    source: str | None = None,
    sql: str | None = None,
) -> BaseException:
    """映射驱动异常；无法识别时原样返回。"""
    mapped = map_dm_driver_error(exc, source=source, sql=sql)
    if mapped is None:
        return exc
    return mapped


def _looks_like_connection_failure(detail: str) -> bool:
    lowered = detail.lower()
    return any(
        token in lowered
        for token in (
            "socket connection failure",
            "connection failure",
            "connection refused",
            "connection reset",
            "network is unreachable",
            "timed out",
            "timeout",
            "returned a result with an exception set",
        )
    )


def _looks_like_dm_driver_error(exc: BaseException, detail: str) -> bool:
    exc_name = type(exc).__name__
    if exc_name == "DatabaseError" and type(exc).__module__.startswith("dmPython"):
        return True
    return "[CODE:" in detail or "dmPython" in detail
