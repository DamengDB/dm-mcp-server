"""QueryExec MCP Provider测试模块"""

import pytest
from unittest.mock import MagicMock, AsyncMock
from uuid import uuid4

from dm_mcp.domain.mcp.providers.query_exec import QueryExecMCPProvider
from dm_mcp.domain.datasource.services.datasource import DataSourceService
from dm_mcp.domain.datasource.services.pool import AsyncPoolService
from dm_mcp.core.mcp.context import MCPContext
from dm_mcp.infra.persistence.datasource_context import DatasourceContext
from dm_mcp.core.auth.auth_context import AuthContext
from dm_mcp.infra.metrics.metrics_context import MetricsContext
from dm_mcp.core.exceptions import MCPExecutionError

# analyze_sql_risk 输出的 10 个字段（spec 4.3.7 的字段处理表与新增字段）
RISK_REPORT_FIELDS = frozenset(
    {
        "risk_level",
        "reason_code",
        "reason",
        "statement_type",
        "is_select",
        "has_for_update",
        "function_calls",
        "disallowed_calls",
        "sequence_refs",
        "diagnostics",
    }
)


class TestQueryExecMCPProvider:
    """QueryExecMCPProvider测试类"""

    @pytest.fixture
    def mock_datasource_service(self):
        """创建Mock DataSourceService"""
        service = MagicMock(spec=DataSourceService)
        return service

    @pytest.fixture
    def mock_pool_service(self):
        """创建Mock AsyncPoolService"""
        service = MagicMock(spec=AsyncPoolService)
        service.execute_query = AsyncMock()
        return service

    @pytest.fixture
    def provider(self, mock_datasource_service, sql_guard):
        """创建QueryExecMCPProvider实例"""
        return QueryExecMCPProvider(mock_datasource_service, sql_guard)

    @pytest.fixture
    def mock_mcp_context(self):
        """创建Mock MCPContext并设置为当前上下文"""
        datasource_id = uuid4()
        ctx = MCPContext(
            auth=AuthContext(user_id="test_user", auth_type="token"),
            metrics=MetricsContext(),
            datasource=DatasourceContext(datasource_id=datasource_id),
        )
        return ctx, datasource_id

    def _mock_datasource(self, mock_datasource_service):
        """让数据源服务返回可用的数据源与查询结果"""
        mock_datasource = MagicMock()
        mock_datasource.name = "test_db"
        mock_datasource_service.get_datasource_by_id = AsyncMock(
            return_value=mock_datasource
        )
        mock_datasource_service.execute_query = AsyncMock(
            return_value={
                "result": [{"ID": 1, "NAME": "test"}],
                "summary": "1 row",
            }
        )

    def test_init(self, provider, mock_datasource_service, mock_pool_service):
        """测试初始化"""
        assert provider.datasource_service is mock_datasource_service
        assert hasattr(provider, "mcp")

    @pytest.mark.asyncio
    async def test_exec_query_basic(
        self, provider, mock_mcp_context, mock_datasource_service, mock_pool_service
    ):
        """测试_exec_query基本功能"""
        ctx, datasource_id = mock_mcp_context

        # Mock datasource_service返回数据源名称
        mock_datasource = MagicMock()
        mock_datasource.name = "test_db"
        mock_datasource_service.get_datasource_by_id = AsyncMock(
            return_value=mock_datasource
        )

        # Mock execute_query返回结果
        mock_datasource_service.execute_query = AsyncMock(
            return_value={
                "result": [{"id": 1, "name": "test"}],
                "summary": "1 row affected",
            }
        )

        with MCPContext.as_current(ctx):
            result = await provider._exec(sql="SELECT * FROM users")

        assert isinstance(result, list)
        assert result[0]["id"] == 1
        mock_datasource_service.get_datasource_by_id.assert_called_once_with(
            datasource_id
        )
        mock_datasource_service.execute_query.assert_called_once()

    @pytest.mark.asyncio
    async def test_exec_query_with_params(
        self, provider, mock_mcp_context, mock_datasource_service, mock_pool_service
    ):
        """测试_exec_query带参数"""
        ctx, datasource_id = mock_mcp_context

        mock_datasource = MagicMock()
        mock_datasource.name = "test_db"
        mock_datasource_service.get_datasource_by_id = AsyncMock(
            return_value=mock_datasource
        )

        mock_datasource_service.execute_query = AsyncMock(
            return_value={"result": [], "summary": "0 rows"}
        )

        with MCPContext.as_current(ctx):
            await provider._exec(
                sql="SELECT * FROM users WHERE ID = ?",
                params=(1,),
                max_rows=100,
                timeout=30.0,
            )

        mock_datasource_service.execute_query.assert_called_once()
        call_kwargs = mock_datasource_service.execute_query.call_args.kwargs
        assert call_kwargs["params"] == (1,)
        assert call_kwargs["max_rows"] == 100
        assert call_kwargs["timeout"] == 30.0

    def test_tools_registered(self, provider):
        """测试工具已注册"""
        tools = provider.mcp.list_tools()
        tool_names = [t.name for t in tools]

        assert "exec_query" in tool_names
        assert "analyze_sql_risk" in tool_names
        assert "exec_readonly_query" in tool_names

    @pytest.mark.asyncio
    async def test_exec_readonly_query_by_verdict(
        self, provider, mock_mcp_context, mock_datasource_service
    ):
        """测试exec_readonly_query：守卫放行的执行，拒绝的抛 SQL_BLOCKED 且不触达数据源

        表驱动：拒绝组覆盖语法错误、多语句、行锁子句、名单外的函数调用与 CONVERT
        首位上带引号的序列取值（这一位不产生列引用节点，文本层也看不到带引号
        的写法，只能靠语法树报出来）；放行组覆盖简单查询与带连接排序的复杂查询
        （原复杂 SQL 用例并入）。
        """
        complex_sql = """
            SELECT u.ID, u.NAME, o.ORDER_ID
            FROM users u
            LEFT JOIN orders o ON u.ID = o.USER_ID
            WHERE u.STATUS = 'active'
            ORDER BY u.CREATED_AT DESC
            LIMIT 100
        """
        allowed_cases = [
            ("简单查询", "SELECT 1 FROM DUAL"),
            ("带连接排序的复杂查询", complex_sql),
        ]
        # 编造的 zz_guard_probe 不在随包名单里（名单内容的权威来源见 spec 4.3.6）
        denied_cases = [
            ("非查询语句", "UPDATE USERS SET NAME = 'test'"),
            ("多条语句", "SELECT 1 FROM DUAL; SELECT 2 FROM DUAL"),
            ("行锁子句", "SELECT * FROM USERS FOR UPDATE"),
            ("名单外函数调用", "SELECT zz_guard_probe(1) FROM DUAL"),
            (
                "CONVERT 首位带引号的序列取值",
                "SELECT CONVERT(seq.\"NEXTVAL\", 'UTF8') FROM DUAL",
            ),
        ]

        for name, sql in allowed_cases:
            ctx, _datasource_id = mock_mcp_context
            self._mock_datasource(mock_datasource_service)
            with MCPContext.as_current(ctx):
                result = await provider.mcp.call_tool("exec_readonly_query", {"sql": sql})
            assert result == {"columns": ["ID", "NAME"], "records": [[1, "test"]]}, name
            mock_datasource_service.execute_query.assert_called_once(), name

        for name, sql in denied_cases:
            ctx, _datasource_id = mock_mcp_context
            self._mock_datasource(mock_datasource_service)
            with MCPContext.as_current(ctx):
                with pytest.raises(MCPExecutionError) as exc_info:
                    await provider.mcp.call_tool("exec_readonly_query", {"sql": sql})
            assert exc_info.value.error_code == "SQL_BLOCKED", name
            assert exc_info.value.message, name
            # 被拒绝的 SQL 不触达数据源（checklist §4）
            mock_datasource_service.execute_query.assert_not_called(), name

    @pytest.mark.asyncio
    async def test_analyze_sql_risk_report_and_no_mode(
        self, provider, mock_mcp_context, mock_datasource_service
    ):
        """测试analyze_sql_risk：输出 10 个字段、拒绝不抛异常、输入不再接受 mode"""
        ctx, _datasource_id = mock_mcp_context

        with MCPContext.as_current(ctx):
            # 放行的查询：输出恰好是新契约的 10 个字段
            result = await provider.mcp.call_tool(
                "analyze_sql_risk", {"sql": "SELECT 1 FROM DUAL"}
            )
            assert set(result.keys()) == RISK_REPORT_FIELDS
            assert result["risk_level"] == "LOW"
            assert result["reason_code"] == "OK"
            assert result["statement_type"] == "SELECT"
            assert result["is_select"] is True

            # 拒绝的语句不抛异常，返回 BLOCK 与原因
            blocked = await provider.mcp.call_tool(
                "analyze_sql_risk", {"sql": "UPDATE USERS SET NAME = 'test'"}
            )
            assert set(blocked.keys()) == RISK_REPORT_FIELDS
            assert blocked["risk_level"] == "BLOCK"
            assert blocked["reason_code"] == "SYNTAX_ERROR"
            assert blocked["reason"]

            # mode 参数取消（spec 兼容性）：对 MCP 客户端可见的输入 schema 只有 sql
            tools = {t.name: t for t in provider.mcp.list_tools()}
            input_schema = tools["analyze_sql_risk"].inputSchema
            assert set(input_schema["properties"].keys()) == {"sql"}

    def test_list_tools(self, provider):
        """测试列出所有工具"""
        tools = provider.list_tools()
        assert len(tools) >= 3  # 至少3个工具


class TestQueryExecMCPProviderEdgeCases:
    """QueryExecMCPProvider边界情况测试类"""

    @pytest.fixture
    def mock_datasource_service(self):
        service = MagicMock(spec=DataSourceService)
        return service

    @pytest.fixture
    def mock_pool_service(self):
        """创建Mock AsyncPoolService"""
        service = MagicMock(spec=AsyncPoolService)
        service.execute_query = AsyncMock()
        return service

    @pytest.mark.asyncio
    async def test_exec_query_datasource_not_found(
        self, mock_datasource_service, mock_pool_service,
        sql_guard,
    ):
        """测试数据源不存在时的错误处理"""
        provider = QueryExecMCPProvider(mock_datasource_service, sql_guard)

        datasource_id = uuid4()
        ctx = MCPContext(
            auth=AuthContext(user_id="test_user", auth_type="token"),
            metrics=MetricsContext(),
            datasource=DatasourceContext(datasource_id=datasource_id),
        )

        mock_datasource_service.get_datasource_by_id = AsyncMock(return_value=None)

        with MCPContext.as_current(ctx):
            with pytest.raises(ValueError, match="数据源未找到"):
                await provider._exec(sql="SELECT 1")

    @pytest.mark.asyncio
    async def test_exec_query_max_rows_default(
        self, mock_datasource_service, mock_pool_service,
        sql_guard,
    ):
        """测试 exec_query 工具默认 max_rows"""
        provider = QueryExecMCPProvider(mock_datasource_service, sql_guard)

        datasource_id = uuid4()
        ctx = MCPContext(
            auth=AuthContext(user_id="test_user", auth_type="token"),
            metrics=MetricsContext(),
            datasource=DatasourceContext(datasource_id=datasource_id),
        )

        mock_datasource = MagicMock()
        mock_datasource.name = "test_db"
        mock_datasource_service.get_datasource_by_id = AsyncMock(
            return_value=mock_datasource
        )
        mock_datasource_service.execute_query = AsyncMock(return_value={"result": []})

        with MCPContext.as_current(ctx):
            await provider.mcp.call_tool("exec_query", {"sql": "SELECT 1"})

        call_kwargs = mock_datasource_service.execute_query.call_args.kwargs
        assert call_kwargs["max_rows"] == 200  # 工具层面默认值
