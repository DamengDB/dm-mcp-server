from typing import Annotated, Any

from pydantic import Field
from dm_mcp.core.exceptions import MCPExecutionError
from dm_mcp.domain.datasource.services.datasource import DataSourceService
from dm_mcp.domain.mcp.mappers import query_exec_mapper as _mapper
from dm_mcp.domain.mcp.providers.base import BaseDataSourceMCPProvider
from dm_mcp.domain.mcp.sql_guard import RiskLevel, SqlGuard


class QueryExecMCPProvider(BaseDataSourceMCPProvider):
    """执行类工具 Provider：负责 SQL 执行（通过 DataSourceService）。

    只读判定用的守卫由装配点构造并注入：三个经守卫判定的工具（本类的两个与
    执行计划工具）共用同一个实例（spec 4.3.8）。
    """

    def __init__(
        self,
        datasource_service: DataSourceService,
        sql_guard: SqlGuard,
    ) -> None:
        super().__init__(datasource_service)
        self.sql_guard = sql_guard
        self._register_routes()

    def _register_routes(self) -> None:
        @self.mcp.tool(group="query", requires_token_auth=True)
        async def exec_query(
            sql: Annotated[str, Field(description="要执行的 SQL 语句")],
            params: Annotated[Any | None, Field(description="绑定参数（列表或映射，格式由驱动决定）")] = None,
            max_rows: Annotated[int, Field(description="最大返回行数，默认 200")] = 200,
            timeout: Annotated[float | None, Field(description="超时秒数，None 用默认")] = None,
        ):
            """
            执行任意 SQL（SELECT/INSERT/UPDATE/DELETE 等），不做风险拦截。
            需执行写操作或复杂 SQL；只读场景建议用 exec_readonly_query 更安全。
            """
            rows = await self._exec(
                sql=sql,
                params=params,
                max_rows=max_rows,
                timeout=timeout,
            )
            return _mapper.query_result(rows)

        @self.mcp.tool(group="query", requires_token_auth=True)
        async def analyze_sql_risk(
            sql: Annotated[str, Field(description="要分析的 SQL 语句")],
        ):
            """
            分析 SQL 能否作为只读查询放行（只分析不执行）。
            按只读判定契约返回风险等级、原因码与语法树事实，不触达数据库。
            """
            report = self.sql_guard.analyze(sql)
            return _mapper.sql_risk_report(report)

        @self.mcp.tool(group="query", requires_token_auth=True)
        async def exec_readonly_query(
            sql: Annotated[str, Field(description="要执行的 SQL（仅允许单条只读查询）")],
            max_rows: Annotated[int, Field(description="最大返回行数，默认 200")] = 200,
        ):
            """
            执行只读查询，执行前经 SQL 守卫判定。
            非查询类语句、多语句、行锁子句、SELECT INTO、名单外函数调用等一律拒绝。
            """
            report = self.sql_guard.analyze(sql)
            if report.risk_level is RiskLevel.BLOCK:
                raise MCPExecutionError("SQL_BLOCKED", report.reason)

            rows = await self._exec(
                sql=sql,
                max_rows=max_rows,
                read_only=True,
            )
            return _mapper.query_result(rows)
