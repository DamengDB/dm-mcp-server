"""Inspection MCP Provider测试模块"""

import pytest
from typing import Any
from unittest.mock import MagicMock, AsyncMock, patch
from uuid import uuid4

from dm_mcp.domain.mcp.providers.inspection import InspectionMCPProvider
from dm_mcp.domain.datasource.services.datasource import DataSourceService
from dm_mcp.domain.datasource.services.pool import AsyncPoolService
from dm_mcp.core.mcp.context import MCPContext
from dm_mcp.infra.persistence.datasource_context import DatasourceContext
from dm_mcp.core.auth.auth_context import AuthContext
from dm_mcp.infra.metrics.metrics_context import MetricsContext
from dm_mcp.core.exceptions import MCPExecutionError


class TestInspectionMCPProvider:
    """InspectionMCPProvider测试类"""

    @pytest.fixture
    def mock_datasource_service(self):
        service = MagicMock(spec=DataSourceService)
        return service

    @pytest.fixture
    def mock_pool_service(self):
        service = MagicMock(spec=AsyncPoolService)
        service.execute_query = AsyncMock()
        return service

    @pytest.fixture
    def provider(self, mock_datasource_service, mock_pool_service, sql_guard):
        return InspectionMCPProvider(mock_datasource_service, sql_guard)

    @pytest.fixture
    def mock_mcp_context(self):
        datasource_id = uuid4()
        ctx = MCPContext(
            auth=AuthContext(user_id="test_user", auth_type="token"),
            metrics=MetricsContext(),
            datasource=DatasourceContext(datasource_id=datasource_id),
        )
        return ctx, datasource_id

    def test_init(self, provider, mock_datasource_service, mock_pool_service):
        """测试初始化"""
        assert provider.datasource_service is mock_datasource_service

    def test_tools_registered(self, provider):
        """测试工具已注册"""
        tools = provider.mcp.list_tools()
        tool_names = [t.name for t in tools]

        assert "get_sql_explain_plan" in tool_names
        assert "find_long_active_sessions" in tool_names
        assert "find_sql_resource_hotspots" in tool_names
        assert "find_long_waiting_threads" in tool_names
        assert "get_blocking_chain" in tool_names
        assert "get_session_context" in tool_names
        assert "get_sql_execution_stats" in tool_names
        assert "get_buffer_pool_stats" in tool_names

    @pytest.mark.asyncio
    async def test_get_sql_explain_plan(
        self,
        mock_mcp_context,
        mock_datasource_service,
        mock_pool_service,
        sql_guard,
    ):
        """测试获取SQL执行计划"""
        ctx, datasource_id = mock_mcp_context

        mock_datasource = MagicMock()
        mock_datasource.name = "test_db"
        mock_datasource_service.get_datasource_by_id = AsyncMock(
            return_value=mock_datasource
        )
        with patch(
            "dm_mcp.domain.mcp.providers.inspection.InspectionMCPProvider._collect_explain_trace",
            new_callable=AsyncMock,
            return_value={
                "explain_text": "1   #NSET2: [1, 1, 0]",
                "exec_id": 1,
                "sql_stat": {"LOGICAL_READS": 10, "EXEC_TIME_MS": 2},
                "et_rows": [],
            },
        ):
            provider = InspectionMCPProvider(mock_datasource_service, sql_guard)

            with MCPContext.as_current(ctx):
                result = await provider.mcp.call_tool(
                    "get_sql_explain_plan", {"sql": "SELECT * FROM users"}
                )

        assert result["exec_id"] == 1
        assert "origin_plan" in result
        assert result["statistics"]["statement"]["logical_reads"] == 10

    @pytest.mark.asyncio
    async def test_get_sql_explain_plan_with_schema(
        self,
        mock_mcp_context,
        mock_datasource_service,
        sql_guard,
    ):
        """测试带 schema 时 _exec 透传 schema 至 execute_query"""
        ctx, _ = mock_mcp_context

        mock_datasource = MagicMock()
        mock_datasource.name = "test_db"
        mock_datasource_service.get_datasource_by_id = AsyncMock(
            return_value=mock_datasource
        )
        mock_datasource_service.execute_query = AsyncMock(
            return_value={"result": [{"1": 1}]},
        )
        mock_collect = AsyncMock(
            return_value={
                "explain_text": "plan",
                "exec_id": 2,
                "sql_stat": {"LOGICAL_READS": 1},
                "et_rows": [],
            }
        )
        with patch(
            "dm_mcp.domain.mcp.providers.inspection.InspectionMCPProvider._collect_explain_trace",
            mock_collect,
        ):
            provider = InspectionMCPProvider(mock_datasource_service, sql_guard)

            with MCPContext.as_current(ctx):
                result = await provider.mcp.call_tool(
                    "get_sql_explain_plan",
                    {"sql": "SELECT * FROM users", "schema": "DSTEST"},
                )

        assert "origin_plan" in result
        mock_collect.assert_awaited_once()
        assert mock_collect.await_args.kwargs["schema"] == "DSTEST"

    @pytest.mark.asyncio
    async def test_get_sql_explain_plan_error(
        self,
        mock_mcp_context,
        mock_datasource_service,
        mock_pool_service,
        sql_guard,
    ):
        """测试获取SQL执行计划失败"""
        ctx, datasource_id = mock_mcp_context

        mock_datasource = MagicMock()
        mock_datasource.name = "test_db"
        mock_datasource_service.get_datasource_by_id = AsyncMock(
            return_value=mock_datasource
        )
        with patch(
            "dm_mcp.domain.mcp.providers.inspection.InspectionMCPProvider._collect_explain_trace",
            new_callable=AsyncMock,
            side_effect=Exception("SQL error"),
        ):
            provider = InspectionMCPProvider(mock_datasource_service, sql_guard)

            with MCPContext.as_current(ctx):
                with pytest.raises(Exception, match="SQL error"):
                    await provider.mcp.call_tool(
                        "get_sql_explain_plan", {"sql": "SELECT * FROM users"}
                    )

    @staticmethod
    def _explain_trace() -> dict[str, Any]:
        """get_sql_explain_plan 采集结果的固定夹具（单一来源，只含工具输出需要的键）"""
        return {
            "explain_text": "1   #NSET2: [1, 1, 0]",
            "exec_id": 1,
            "sql_stat": {"LOGICAL_READS": 10, "EXEC_TIME_MS": 2},
            "et_rows": [],
            "node_rows": [],
            "session_parameter_rows": [],
        }

    @pytest.mark.asyncio
    async def test_get_sql_explain_plan_rejected_by_guard(
        self,
        mock_mcp_context,
        mock_datasource_service,
        sql_guard,
    ):
        """测试 get_sql_explain_plan：被守卫拒绝的 SQL 抛 EXPLAIN_REJECTED 且不采集

        表驱动覆盖 spec 4.3.8 的拒绝形态：行锁子句、包方法调用（名单外限定
        调用）、多语句与解析失败的行级共享锁；判定与 exec_readonly_query 相同。
        """
        ctx, _datasource_id = mock_mcp_context
        denied_cases = [
            ("行锁子句", "SELECT * FROM USERS FOR UPDATE"),
            ("包方法调用", "SELECT DBMS_OUTPUT.PUT_LINE('ok') FROM DUAL"),
            ("多语句", "SELECT 1 FROM DUAL; SELECT 2 FROM DUAL"),
            ("行级共享锁", "SELECT * FROM USERS LOCK IN SHARE MODE"),
        ]

        for name, sql in denied_cases:
            mock_collect = AsyncMock()
            with patch(
                "dm_mcp.domain.mcp.providers.inspection.InspectionMCPProvider._collect_explain_trace",
                mock_collect,
            ):
                provider = InspectionMCPProvider(mock_datasource_service, sql_guard)
                with MCPContext.as_current(ctx):
                    with pytest.raises(MCPExecutionError) as exc_info:
                        await provider.mcp.call_tool(
                            "get_sql_explain_plan", {"sql": sql}
                        )
            assert exc_info.value.error_code == "EXPLAIN_REJECTED", name
            assert exc_info.value.message, name
            # 被拒绝的 SQL 不采集执行计划、不触达数据源（spec 4.3.8）
            mock_collect.assert_not_awaited(), name
            mock_datasource_service.execute_query.assert_not_called(), name

    @pytest.mark.asyncio
    async def test_get_sql_explain_plan_accepts_hints_comments_and_escapes(
        self,
        mock_mcp_context,
        mock_datasource_service,
        sql_guard,
    ):
        """测试带优化器 Hint、行注释与 '' 转义的查询经守卫放行并采集"""
        ctx, _datasource_id = mock_mcp_context
        allowed_cases = [
            (
                "优化器 Hint",
                "SELECT /*+ USE_HASH(a, b) */ a.ID FROM T a, T2 b WHERE a.ID = b.ID",
            ),
            ("行注释", "SELECT ID -- 主键\nFROM T"),
            ("'' 转义", "SELECT * FROM T WHERE NAME = 'It''s'"),
        ]

        for name, sql in allowed_cases:
            mock_collect = AsyncMock(return_value=self._explain_trace())
            with patch(
                "dm_mcp.domain.mcp.providers.inspection.InspectionMCPProvider._collect_explain_trace",
                mock_collect,
            ):
                provider = InspectionMCPProvider(mock_datasource_service, sql_guard)
                with MCPContext.as_current(ctx):
                    result = await provider.mcp.call_tool(
                        "get_sql_explain_plan", {"sql": sql}
                    )
            assert "origin_plan" in result, name
            mock_collect.assert_awaited_once(), name

    @pytest.mark.asyncio
    async def test_get_sql_explain_plan_accepts_cte_and_parenthesized_set_query(
        self,
        mock_mcp_context,
        mock_datasource_service,
        sql_guard,
    ):
        """测试以 WITH 开头与括号包裹的集合查询经守卫放行并采集

        顶层 kind 判定比旧的前缀检查准确（spec 4.3.8）：括号包裹的集合查询
        以 "(" 开头，旧检查会误拒，守卫按 kind 放行。
        """
        ctx, _datasource_id = mock_mcp_context
        allowed_cases = [
            ("WITH 开头的 CTE 查询", "WITH t AS (SELECT 1 FROM DUAL) SELECT * FROM t"),
            ("括号包裹的集合查询", "(SELECT 1 FROM DUAL) UNION ALL (SELECT 2 FROM DUAL)"),
        ]

        for name, sql in allowed_cases:
            mock_collect = AsyncMock(return_value=self._explain_trace())
            with patch(
                "dm_mcp.domain.mcp.providers.inspection.InspectionMCPProvider._collect_explain_trace",
                mock_collect,
            ):
                provider = InspectionMCPProvider(mock_datasource_service, sql_guard)
                with MCPContext.as_current(ctx):
                    result = await provider.mcp.call_tool(
                        "get_sql_explain_plan", {"sql": sql}
                    )
            assert "origin_plan" in result, name
            mock_collect.assert_awaited_once(), name

    @pytest.mark.asyncio
    async def test_find_long_active_sessions(
        self,
        mock_mcp_context,
        mock_datasource_service,
        mock_pool_service,
        sql_guard,
    ):
        """测试检索长活跃会话"""
        ctx, datasource_id = mock_mcp_context

        mock_datasource = MagicMock()
        mock_datasource.name = "test_db"
        mock_datasource_service.get_datasource_by_id = AsyncMock(
            return_value=mock_datasource
        )
        mock_datasource_service.execute_query = AsyncMock(
            return_value={
                "result": [{"SESS_ID": 1, "SQL_TEXT": "SELECT * FROM users"}]
            }
        )

        provider = InspectionMCPProvider(mock_datasource_service, sql_guard)

        with MCPContext.as_current(ctx):
            result = await provider.mcp.call_tool(
                "find_long_active_sessions", {"threshold_ms": 1000}
            )

        assert result is not None

    @pytest.mark.asyncio
    async def test_find_sql_resource_hotspots(
        self,
        mock_mcp_context,
        mock_datasource_service,
        mock_pool_service,
        sql_guard,
    ):
        """测试检索 SQL 资源热点"""
        ctx, datasource_id = mock_mcp_context

        mock_datasource = MagicMock()
        mock_datasource.name = "test_db"
        mock_datasource_service.get_datasource_by_id = AsyncMock(
            return_value=mock_datasource
        )
        mock_datasource_service.execute_query = AsyncMock(
            return_value={
                "result": [{"SQL_ID": 1, "SQL_TEXT": "SELECT * FROM users"}]
            }
        )

        provider = InspectionMCPProvider(mock_datasource_service, sql_guard)

        with MCPContext.as_current(ctx):
            result = await provider.mcp.call_tool(
                "find_sql_resource_hotspots", {"top_n": 10}
            )

        assert result is not None

    @pytest.mark.asyncio
    async def test_get_sql_execution_stats(
        self,
        mock_mcp_context,
        mock_datasource_service,
        mock_pool_service,
        sql_guard,
    ):
        """测试按 SQL ID 获取执行统计"""
        ctx, datasource_id = mock_mcp_context

        mock_datasource = MagicMock()
        mock_datasource.name = "test_db"
        mock_datasource_service.get_datasource_by_id = AsyncMock(
            return_value=mock_datasource
        )
        mock_datasource_service.execute_query = AsyncMock(
            return_value={"result": [{"SQL_ID": 123, "EXEC_TIME": 100}]}
        )

        provider = InspectionMCPProvider(mock_datasource_service, sql_guard)

        with MCPContext.as_current(ctx):
            result = await provider.mcp.call_tool(
                "get_sql_execution_stats", {"sql_id": 123}
            )

        assert result is not None

    @pytest.mark.asyncio
    async def test_get_blocking_chain(
        self,
        mock_mcp_context,
        mock_datasource_service,
        mock_pool_service,
        sql_guard,
    ):
        """测试获取阻塞链"""
        ctx, datasource_id = mock_mcp_context

        mock_datasource = MagicMock()
        mock_datasource.name = "test_db"
        mock_datasource_service.get_datasource_by_id = AsyncMock(
            return_value=mock_datasource
        )
        mock_datasource_service.execute_query = AsyncMock(
            return_value={"result": [{"TRX_ID": 1, "WAIT_FOR_ID": 2}]}
        )

        provider = InspectionMCPProvider(mock_datasource_service, sql_guard)

        with MCPContext.as_current(ctx):
            result = await provider.mcp.call_tool("get_blocking_chain", {})

        assert result is not None

    @pytest.mark.asyncio
    async def test_get_buffer_pool_stats(
        self,
        mock_mcp_context,
        mock_datasource_service,
        mock_pool_service,
        sql_guard,
    ):
        """测试获取缓冲池统计"""
        ctx, datasource_id = mock_mcp_context

        mock_datasource = MagicMock()
        mock_datasource.name = "test_db"
        mock_datasource_service.get_datasource_by_id = AsyncMock(
            return_value=mock_datasource
        )
        mock_datasource_service.execute_query = AsyncMock(return_value={"result": []})

        provider = InspectionMCPProvider(mock_datasource_service, sql_guard)

        with MCPContext.as_current(ctx):
            result = await provider.mcp.call_tool("get_buffer_pool_stats", {})

        assert result is not None

    @pytest.mark.asyncio
    async def test_get_session_context(
        self,
        mock_mcp_context,
        mock_datasource_service,
        mock_pool_service,
        sql_guard,
    ):
        """测试获取会话上下文"""
        ctx, datasource_id = mock_mcp_context

        mock_datasource = MagicMock()
        mock_datasource.name = "test_db"
        mock_datasource_service.get_datasource_by_id = AsyncMock(
            return_value=mock_datasource
        )
        mock_datasource_service.execute_query = AsyncMock(
            return_value={"result": [{"SESS_ID": 1, "STATE": "ACTIVE"}]}
        )

        provider = InspectionMCPProvider(mock_datasource_service, sql_guard)

        with MCPContext.as_current(ctx):
            result = await provider.mcp.call_tool(
                "get_session_context", {"session_id": 1}
            )

        assert result is not None


class TestInspectionMCPProviderEdgeCases:
    """InspectionMCPProvider边界情况测试类"""

    @pytest.fixture
    def mock_datasource_service(self):
        service = MagicMock(spec=DataSourceService)
        return service

    @pytest.fixture
    def mock_pool_service(self):
        service = MagicMock(spec=AsyncPoolService)
        service.execute_query = AsyncMock()
        return service

    @pytest.mark.asyncio
    async def test_find_long_waiting_threads(
        self, mock_datasource_service, mock_pool_service,
        sql_guard,
    ):
        """测试检索长等待线程"""
        ctx = MCPContext(
            auth=AuthContext(user_id="test_user"),
            metrics=MetricsContext(),
            datasource=DatasourceContext(datasource_id=uuid4()),
        )

        mock_datasource = MagicMock()
        mock_datasource.name = "test_db"
        mock_datasource_service = MagicMock(spec=DataSourceService)
        mock_datasource_service.get_datasource_by_id = AsyncMock(
            return_value=mock_datasource
        )
        mock_datasource_service.execute_query = AsyncMock(
            return_value={"result": [{"THREAD_ID": 1, "WAIT_TIME": 5000}]}
        )

        provider = InspectionMCPProvider(mock_datasource_service, sql_guard)

        with MCPContext.as_current(ctx):
            result = await provider.mcp.call_tool(
                "find_long_waiting_threads", {"threshold_ms": 1000}
            )

        assert result is not None

    @pytest.mark.asyncio
    async def test_find_long_active_sessions_error(
        self, mock_datasource_service, mock_pool_service,
        sql_guard,
    ):
        """测试检索长活跃会话失败"""
        ctx = MCPContext(
            auth=AuthContext(user_id="test_user"),
            metrics=MetricsContext(),
            datasource=DatasourceContext(datasource_id=uuid4()),
        )

        mock_datasource = MagicMock()
        mock_datasource.name = "test_db"
        mock_datasource_service = MagicMock(spec=DataSourceService)
        mock_datasource_service.get_datasource_by_id = AsyncMock(
            return_value=mock_datasource
        )
        mock_datasource_service.execute_query = AsyncMock(
            side_effect=Exception("DB error")
        )

        provider = InspectionMCPProvider(mock_datasource_service, sql_guard)

        with MCPContext.as_current(ctx):
            with pytest.raises(Exception, match="DB error"):
                await provider.mcp.call_tool(
                    "find_long_active_sessions", {"threshold_ms": 1000}
                )


class TestInspectionMCPProviderTools:
    """InspectionMCPProvider工具方法测试类"""

    def test_list_tools_count(self, sql_guard):
        """测试工具数量"""
        mock_datasource_service = MagicMock(spec=DataSourceService)
        provider = InspectionMCPProvider(mock_datasource_service, sql_guard)
        tools = provider.list_tools()
        assert len(tools) >= 13
