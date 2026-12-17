"""达梦驱动错误映射单元测试"""

from dm_mcp.core.exceptions import ConnectionPoolError, QueryExecutionError
from dm_mcp.domain.datasource.dm_error_mapper import (
    extract_dm_error_code,
    map_dm_driver_error,
    translate_dm_driver_error,
)


def test_extract_dm_error_code_from_message():
    exc = Exception("dmPython.DatabaseError: [CODE:-70028]Create SOCKET connection failure")
    assert extract_dm_error_code(exc) == -70028


def test_map_connection_failure_to_pool_error():
    exc = Exception("dmPython.DatabaseError: [CODE:-70028]Create SOCKET connection failure")
    mapped = map_dm_driver_error(exc, source="benchmark")
    assert isinstance(mapped, ConnectionPoolError)
    assert mapped.error_code == "DB_POOL_ERROR"
    assert "无法连接数据库" in mapped.message
    assert "benchmark" in mapped.message
    assert "-70028" in mapped.message


def test_map_invalid_schema():
    exc = Exception("[CODE:-7018]无效的模式名")
    mapped = map_dm_driver_error(exc)
    assert isinstance(mapped, QueryExecutionError)
    assert mapped.error_code == "DB_QUERY_ERROR"
    assert "-7018" in mapped.message


def test_map_invalid_table():
    exc = Exception("[CODE:-7019]Invalid table name")
    mapped = map_dm_driver_error(exc)
    assert isinstance(mapped, QueryExecutionError)
    assert "-7019" in mapped.message


def test_map_unknown_dm_code():
    exc = Exception("[CODE:-99999]some vendor error")
    mapped = map_dm_driver_error(exc)
    assert isinstance(mapped, QueryExecutionError)
    assert "-99999" in mapped.message


def test_translate_returns_original_for_generic_error():
    exc = ValueError("bad param")
    assert translate_dm_driver_error(exc) is exc


def test_map_opaque_dm_python_connection_wrapper():
    exc = Exception(
        "<class 'dmPython.Connection'> returned a result with an exception set"
    )
    mapped = map_dm_driver_error(exc, source="benchmark")
    assert isinstance(mapped, ConnectionPoolError)
    assert "无法连接数据库" in mapped.message


def test_translate_dm_python_database_error_without_code():
    dm_database_error = type(
        "DatabaseError",
        (Exception,),
        {"__module__": "dmPython"},
    )
    exc = dm_database_error("driver failed without code")
    mapped = map_dm_driver_error(exc)
    assert isinstance(mapped, QueryExecutionError)
