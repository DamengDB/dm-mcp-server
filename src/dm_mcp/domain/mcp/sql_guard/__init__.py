"""SQL 只读守卫（基于 dm-sql-parser 的 AST 判定，spec 4.3）。

包入口只做导出：判定策略在 guard、解析网关在 parser_gateway、kind 名字
集合在 kinds、允许名单资源与加载在 builtin_functions。旧的关键词与正则
实现已整体删除（spec 删除清单），判定依据是语法树事实。
"""

from dm_mcp.domain.mcp.sql_guard.guard import (
    GuardReason,
    RiskLevel,
    SqlGuard,
    SqlRiskReport,
)
from dm_mcp.domain.mcp.sql_guard.parser_gateway import SqlDiagnostic

__all__ = [
    "GuardReason",
    "RiskLevel",
    "SqlDiagnostic",
    "SqlGuard",
    "SqlRiskReport",
]
