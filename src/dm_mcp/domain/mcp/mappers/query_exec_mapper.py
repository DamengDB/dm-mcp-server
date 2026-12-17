"""QueryExec Mapper — 负责 SQL 执行类数据的格式化输出。"""

from typing import Any

from dm_mcp.core.mcp.format import to_table
from dm_mcp.domain.mcp.sql_guard import SqlRiskReport


def query_result(rows: list[Any]) -> dict[str, Any]:
    """格式化查询结果输出为 table 格式。"""
    return to_table(rows)


def sql_risk_report(report: SqlRiskReport) -> dict[str, Any]:
    """格式化 SQL 风险分析报告输出（spec 4.3.7 的 10 个字段）。"""
    return {
        "risk_level": report.risk_level.value,
        "reason_code": report.reason_code.value,
        "reason": report.reason,
        "statement_type": report.statement_type,
        "is_select": report.is_select,
        "has_for_update": report.has_for_update,
        "function_calls": report.function_calls,
        "disallowed_calls": report.disallowed_calls,
        "sequence_refs": report.sequence_refs,
        "diagnostics": [
            {"offset": diagnostic.offset, "message": diagnostic.message}
            for diagnostic in report.diagnostics
        ],
    }
