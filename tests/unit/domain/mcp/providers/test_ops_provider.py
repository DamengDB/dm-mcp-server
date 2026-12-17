"""OpsMCPProvider 测试模块 —— P0 真缺口工具。"""

import pytest
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from dm_mcp.core.auth.auth_context import AuthContext
from dm_mcp.core.exceptions import MCPExecutionError
from dm_mcp.core.mcp.context import MCPContext
from dm_mcp.domain.datasource.services.datasource import DataSourceService
from dm_mcp.domain.mcp.providers.ops import OpsMCPProvider
from dm_mcp.infra.metrics.metrics_context import MetricsContext
from dm_mcp.infra.persistence.datasource_context import DatasourceContext


class TestOpsMCPProvider:
    @pytest.fixture
    def mock_datasource_service(self):
        return MagicMock(spec=DataSourceService)

    @pytest.fixture
    def provider(self, mock_datasource_service):
        return OpsMCPProvider(mock_datasource_service)

    @pytest.fixture
    def mock_mcp_context(self):
        datasource_id = uuid4()
        ctx = MCPContext(
            auth=AuthContext(user_id="test_user", auth_type="token"),
            metrics=MetricsContext(),
            datasource=DatasourceContext(datasource_id=datasource_id),
        )
        return ctx, datasource_id

    def _bind(self, mock_datasource_service, result_rows):
        ds = MagicMock()
        ds.name = "test_db"
        mock_datasource_service.get_datasource_by_id = AsyncMock(return_value=ds)
        mock_datasource_service.execute_query = AsyncMock(
            return_value={"result": result_rows}
        )

    def test_init(self, provider, mock_datasource_service):
        assert provider.datasource_service is mock_datasource_service

    def test_tools_registered_with_groups(self, provider):
        names = [t.name for t in provider.mcp.list_tools()]
        expected = [
            "get_dm_ini", "get_sessions_detail", "get_instance_info",
            "get_database_info", "get_deadlock_history", "kill_session",
            "get_tablespace_usage", "get_tablespace_files", "get_table_ddl",
        ]
        for name in expected:
            assert name in names, f"missing tool {name}"

        groups = {n: provider.mcp.tools_map[n].group for n in expected}
        for n in expected[:-1]:
            assert groups[n] == "inspect", f"{n} should be inspect, got {groups[n]}"
        assert groups["get_table_ddl"] == "meta"

    @pytest.mark.asyncio
    async def test_get_dm_ini_filter(self, mock_mcp_context, mock_datasource_service):
        """过滤下推到 SQL：验证 WHERE LIKE 与绑定参数，而非在内存里筛。"""
        ctx, _ = mock_mcp_context
        self._bind(mock_datasource_service, [
            {"PARA_NAME": "MAX_SESSIONS", "PARA_VALUE": "10000"},
        ])
        provider = OpsMCPProvider(mock_datasource_service)
        with MCPContext.as_current(ctx):
            result = await provider.mcp.call_tool("get_dm_ini", {"para_name": "MAX"})
        call = mock_datasource_service.execute_query.call_args.kwargs
        # 过滤必须下推到 SQL（先筛后截），而不是取回后再在内存里过滤
        assert "WHERE UPPER(PARA_NAME) LIKE UPPER(?)" in call["sql"]
        assert call["params"] == ["%MAX%"]
        assert result["records"] and result["records"][0][0] == "MAX_SESSIONS"

    @pytest.mark.asyncio
    async def test_get_dm_ini_module_filter_combined(
        self, mock_mcp_context, mock_datasource_service
    ):
        """para_name + para_module 叠加：两条 LIKE 都下推到 SQL，参数按 seq 顺序绑定。"""
        ctx, _ = mock_mcp_context
        self._bind(mock_datasource_service, [
            {"PARA_NAME": "BUFFER_SIZE", "PARA_MODULE": "BUFFER"},
        ])
        provider = OpsMCPProvider(mock_datasource_service)
        with MCPContext.as_current(ctx):
            await provider.mcp.call_tool(
                "get_dm_ini", {"para_name": "BUFFER", "para_module": "mem"}
            )
        call = mock_datasource_service.execute_query.call_args.kwargs
        assert "UPPER(PARA_NAME) LIKE UPPER(?)" in call["sql"]
        assert "UPPER(PARA_MODULE) LIKE UPPER(?)" in call["sql"]
        assert " AND " in call["sql"]
        # 参数顺序与 SQL 拼接顺序一致：name 在前、module 在后；入参已 strip 并补 %
        assert call["params"] == ["%BUFFER%", "%mem%"]

    @pytest.mark.asyncio
    async def test_get_dm_ini_module_only_no_truncation_notice(
        self, mock_mcp_context, mock_datasource_service
    ):
        """仅按模块过滤（有过滤条件）时，即使拉满也不查 COUNT、不给截断提示。"""
        ctx, _ = mock_mcp_context
        rows = [{"PARA_NAME": f"P{i:04d}", "PARA_MODULE": "REDO"} for i in range(200)]
        self._bind(mock_datasource_service, rows)
        provider = OpsMCPProvider(mock_datasource_service)
        with MCPContext.as_current(ctx):
            result = await provider.mcp.call_tool(
                "get_dm_ini", {"para_module": "REDO"}
            )
        # 只有一次查询（无 COUNT 复核），且不带 notice
        assert mock_datasource_service.execute_query.await_count == 1
        assert "notice" not in result

    @pytest.mark.asyncio
    async def test_get_dm_ini_no_filter_uses_200_and_reports_truncation(
        self, mock_mcp_context, mock_datasource_service
    ):
        """无过滤时默认 limit=200；拉满时查询总数并给出截断提示。"""
        ctx, _ = mock_mcp_context
        rows = [{"PARA_NAME": f"P{i:04d}", "PARA_VALUE": "1"} for i in range(200)]
        self._bind(mock_datasource_service, rows)
        # 第二次查询（COUNT）返回总数 910（> 200，模拟数据被截断）
        mock_datasource_service.execute_query = AsyncMock(
            side_effect=[
                {"result": rows},
                {"result": [{"CNT": 910}]},
            ]
        )
        provider = OpsMCPProvider(mock_datasource_service)
        with MCPContext.as_current(ctx):
            result = await provider.mcp.call_tool("get_dm_ini", {})
        call0 = mock_datasource_service.execute_query.call_args_list[0].kwargs
        assert call0["max_rows"] == 200
        assert call0["params"] is None
        assert "notice" in result and "910" in result["notice"]

    @pytest.mark.asyncio
    async def test_get_sessions_detail_binds_filters(self, mock_mcp_context, mock_datasource_service):
        ctx, _ = mock_mcp_context
        self._bind(mock_datasource_service, [
            {"SESS_ID": 1, "USER_NAME": "SYSDBA", "STATE": "ACTIVE"},
        ])
        provider = OpsMCPProvider(mock_datasource_service)
        with MCPContext.as_current(ctx):
            await provider.mcp.call_tool(
                "get_sessions_detail",
                {"user_name": "SYSDBA", "state": "ACTIVE"},
            )
        call = mock_datasource_service.execute_query.call_args.kwargs
        assert call["params"] == ["SYSDBA", "SYSDBA", None, None, "ACTIVE", "ACTIVE"]

    @pytest.mark.asyncio
    async def test_get_sessions_detail_client_ip_prefix_and_strip(
        self, mock_mcp_context, mock_datasource_service
    ):
        """问题1/2：CLNT_IP 存 IP:PORT，传 IP 需转前缀 pattern；user/ip/state 均 strip。"""
        ctx, _ = mock_mcp_context
        self._bind(mock_datasource_service, [
            {"SESS_ID": 2, "USER_NAME": "SYSDBA", "CLNT_IP": "::1:49240"},
        ])
        provider = OpsMCPProvider(mock_datasource_service)
        with MCPContext.as_current(ctx):
            result = await provider.mcp.call_tool(
                "get_sessions_detail",
                {"user_name": "  SYSDBA  ", "client_ip": " ::1 ", "state": " ACTIVE "},
            )
        call = mock_datasource_service.execute_query.call_args.kwargs
        # SQL 侧用 LIKE 前缀匹配，而非精确等值
        assert "CLNT_IP LIKE ?" in call["sql"]
        assert "CLNT_IP = ?" not in call["sql"]
        # 三个入参都被 strip；client_ip 被拼成 'IP%' 前缀；state 也 strip
        assert call["params"] == [
            "SYSDBA", "SYSDBA", "::1%", "::1%", "ACTIVE", "ACTIVE",
        ]
        assert result["records"]

    @pytest.mark.asyncio
    async def test_get_sessions_detail_ipv4_prefix(
        self, mock_mcp_context, mock_datasource_service
    ):
        """IPv4 场景：传 127.0.0.1 应转成 '127.0.0.1%' 命中 '127.0.0.1:5236'。"""
        ctx, _ = mock_mcp_context
        self._bind(mock_datasource_service, [
            {"SESS_ID": 3, "CLNT_IP": "127.0.0.1:5236"},
        ])
        provider = OpsMCPProvider(mock_datasource_service)
        with MCPContext.as_current(ctx):
            await provider.mcp.call_tool(
                "get_sessions_detail", {"client_ip": "127.0.0.1"}
            )
        call = mock_datasource_service.execute_query.call_args.kwargs
        assert call["params"] == [None, None, "127.0.0.1%", "127.0.0.1%", None, None]

    def test_get_database_info_sql_has_semantic_notes(self):
        """MAX_SIZE=0 语义与 TOTAL_SIZE 口径说明必须在 SQL 层给出。"""
        from dm_mcp.domain.mcp.providers.sql import ops_sql
        sql = ops_sql.get_database_info()
        assert "MAX_SIZE_DESC" in sql
        assert "MAX_SIZE = 0" in sql and "UNLIMITED" in sql
        assert "TOTAL_MB_NOTE" in sql
        assert "excludes ROLL" in sql and "includes TEMP" in sql

    def test_get_instance_info_sql_has_cluster_fields(self):
        """DSC/DPC 集群字段必须在 SQL 层返回，单机环境值可为空但不能缺列。"""
        from dm_mcp.domain.mcp.providers.sql import ops_sql
        sql = ops_sql.get_instance_info()
        for field in ("OGUID", "DSC_SEQNO", "DSC_ROLE", "INSTANCE_NUMBER"):
            assert field in sql, f"missing cluster field {field} in get_instance_info"

    def test_get_tablespace_files_uses_group_id_not_id(self):
        """问题2：DM8 的 V$DATAFILE.ID 恒 0，必须用 GROUP_ID（所属表空间 ID）。"""
        from dm_mcp.domain.mcp.providers.sql import ops_sql
        sql = ops_sql.get_tablespace_files()
        assert "GROUP_ID" in sql
        # SELECT 列表首列应是 GROUP_ID，不再是恒 0 的 ID
        assert "SELECT GROUP_ID" in sql
        assert "SELECT ID" not in sql

    def test_get_tablespace_usage_uses_per_tablespace_page_size(self):
        """问题2b：按各表空间自己的 PAGE_SIZE 换算，不用全库 MAX(PAGE_SIZE) 乘所有表空间。"""
        from dm_mcp.domain.mcp.providers.sql import ops_sql
        sql = ops_sql.get_tablespace_usage()
        # 必须按 GROUP_ID 关联各表空间的数据文件页大小（TOTAL/USED/FREE 各一处）
        assert sql.count("SELECT MAX(d.PAGE_SIZE) FROM V$DATAFILE d WHERE d.GROUP_ID = t.ID") == 3
        assert sql.count("COALESCE") == 3  # 三处都带无文件兜底
        # 全库 MAX(PAGE_SIZE) 仅作为 COALESCE 第二参数兜底出现，不是主算法
        assert "COALESCE(" in sql and "(SELECT MAX(PAGE_SIZE) FROM V$DATAFILE))" in sql
        # USED_PCT 是页数之比，算法不变
        assert "USED_SIZE * 100.0 / t.TOTAL_SIZE" in sql

    @pytest.mark.asyncio
    async def test_get_instance_info(self, mock_mcp_context, mock_datasource_service):
        ctx, _ = mock_mcp_context
        self._bind(mock_datasource_service, [
            {"NAME": "DAMENG", "INSTANCE_NAME": "DAMENG", "SVR_VERSION": "DM8"},
        ])
        provider = OpsMCPProvider(mock_datasource_service)
        with MCPContext.as_current(ctx):
            result = await provider.mcp.call_tool("get_instance_info", {})
        assert result["records"][0][0] == "DAMENG"

    @pytest.mark.asyncio
    async def test_get_deadlock_history(self, mock_mcp_context, mock_datasource_service):
        ctx, _ = mock_mcp_context
        self._bind(mock_datasource_service, [
            {"SEQNO": 1, "TRX_ID": 123, "HAPPEN_TIME": "2026-12-11 10:00:00"},
        ])
        provider = OpsMCPProvider(mock_datasource_service)
        with MCPContext.as_current(ctx):
            result = await provider.mcp.call_tool("get_deadlock_history", {})
        assert result["records"][0][0] == 1

    @pytest.mark.asyncio
    async def test_get_deadlock_history_empty_has_columns_and_notice(
        self, mock_mcp_context, mock_datasource_service
    ):
        """问题1：0 行死锁时仍回填完整列定义 + notice，不返回空 columns。"""
        from dm_mcp.domain.mcp.providers.sql import ops_sql
        ctx, _ = mock_mcp_context
        self._bind(mock_datasource_service, [])
        provider = OpsMCPProvider(mock_datasource_service)
        with MCPContext.as_current(ctx):
            result = await provider.mcp.call_tool("get_deadlock_history", {"limit": 50})
        assert result["records"] == []
        assert result["columns"] == list(ops_sql.DEADLOCK_HISTORY_COLUMNS)
        assert "无死锁记录" in result["notice"]
        assert "DMDSC" in result["notice"]

    @pytest.mark.asyncio
    async def test_kill_session_preview(self, mock_mcp_context, mock_datasource_service):
        ctx, _ = mock_mcp_context
        self._bind(mock_datasource_service, [
            {"SESS_ID": 200, "USER_NAME": "BUSINESS", "STATE": "ACTIVE"},
        ])
        provider = OpsMCPProvider(mock_datasource_service)
        with MCPContext.as_current(ctx):
            result = await provider.mcp.call_tool(
                "kill_session", {"sess_id": 200, "confirm": False}
            )
        assert result["confirmed"] is False
        assert "预览模式" in result["notice"]
        sqls = [c.kwargs["sql"] for c in mock_datasource_service.execute_query.call_args_list]
        assert not any("SP_CLOSE_SESSION" in s for s in sqls), "预览不应执行杀会话"

    @pytest.mark.asyncio
    async def test_kill_session_confirmed(self, mock_mcp_context, mock_datasource_service):
        ctx, _ = mock_mcp_context
        session = {"SESS_ID": 200, "USER_NAME": "BUSINESS", "STATE": "ACTIVE"}
        # 先查有、杀、复核无
        mock_ds = MagicMock()
        mock_ds.name = "test_db"
        mock_datasource_service.get_datasource_by_id = AsyncMock(
            return_value=mock_ds
        )
        mock_datasource_service.execute_query = AsyncMock(
            side_effect=[
                {"result": [session]},
                {"result": []},   # CALL SP_CLOSE_SESSION
                {"result": []},   # 复核：会话已消失
            ]
        )
        provider = OpsMCPProvider(mock_datasource_service)
        with MCPContext.as_current(ctx):
            result = await provider.mcp.call_tool(
                "kill_session", {"sess_id": 200, "confirm": True}
            )
        assert result["confirmed"] is True
        assert result["killed"] is True
        sqls = [c.kwargs["sql"] for c in mock_datasource_service.execute_query.call_args_list]
        assert any("SP_CLOSE_SESSION" in s for s in sqls)

    @pytest.mark.asyncio
    async def test_kill_session_self_termination_friendly_notice(
        self, mock_mcp_context, mock_datasource_service
    ):
        """回归：杀掉自身连接后复核抛 InValid handle，应返回友好提示而非 DB_QUERY_ERROR。"""
        ctx, _ = mock_mcp_context
        session = {"SESS_ID": 429816432, "APPNAME": "python.exe", "USER_NAME": "SYSDBA"}
        mock_ds = MagicMock()
        mock_ds.name = "test_db"
        mock_datasource_service.get_datasource_by_id = AsyncMock(return_value=mock_ds)
        # 先查有 → CALL 成功 → 复核抛 InValid handle（自我终止）
        mock_datasource_service.execute_query = AsyncMock(
            side_effect=[
                {"result": [session]},
                {"result": []},
                Exception("-20008 InValid handle"),
            ]
        )
        provider = OpsMCPProvider(mock_datasource_service)
        with MCPContext.as_current(ctx):
            result = await provider.mcp.call_tool(
                "kill_session", {"sess_id": 429816432, "confirm": True}
            )
        assert result["confirmed"] is True
        assert result["killed"] is None  # 无法复核，不谎报
        assert result["verify_status"] == "connection_lost"
        assert "InValid handle" in result["notice"]
        assert "自身" in result["notice"] and "自动重建" in result["notice"]

    @pytest.mark.asyncio
    async def test_kill_session_non_connection_error_reraised(
        self, mock_mcp_context, mock_datasource_service
    ):
        """非连接失效异常（权限/网络）必须照常抛出，不能被自我终止兜底吞掉。"""
        ctx, _ = mock_mcp_context
        session = {"SESS_ID": 200, "USER_NAME": "BUSINESS"}
        mock_ds = MagicMock()
        mock_ds.name = "test_db"
        mock_datasource_service.get_datasource_by_id = AsyncMock(return_value=mock_ds)
        mock_datasource_service.execute_query = AsyncMock(
            side_effect=[
                {"result": [session]},
                Exception("ORA-01031 insufficient privileges"),
            ]
        )
        provider = OpsMCPProvider(mock_datasource_service)
        with MCPContext.as_current(ctx), pytest.raises(Exception) as ei:
            await provider.mcp.call_tool(
                "kill_session", {"sess_id": 200, "confirm": True}
            )
        assert "insufficient privileges" in str(ei.value)

    @pytest.mark.asyncio
    async def test_kill_session_not_found(self, mock_mcp_context, mock_datasource_service):
        ctx, _ = mock_mcp_context
        self._bind(mock_datasource_service, [])
        provider = OpsMCPProvider(mock_datasource_service)
        with MCPContext.as_current(ctx), pytest.raises(MCPExecutionError):
            await provider.mcp.call_tool(
                "kill_session", {"sess_id": 999999, "confirm": True}
            )

    @pytest.mark.asyncio
    async def test_get_tablespace_usage_warning(self, mock_mcp_context, mock_datasource_service):
        ctx, _ = mock_mcp_context
        self._bind(mock_datasource_service, [
            {"NAME": "SYSTEM", "USED_PCT": 92.5},
            {"NAME": "USERS", "USED_PCT": 30.0},
        ])
        provider = OpsMCPProvider(mock_datasource_service)
        with MCPContext.as_current(ctx):
            result = await provider.mcp.call_tool("get_tablespace_usage", {})
        assert "SYSTEM" in result["warning"]
        assert len(result["records"]) == 2

    @pytest.mark.asyncio
    async def test_get_table_ddl(self, mock_mcp_context, mock_datasource_service):
        ctx, _ = mock_mcp_context
        self._bind(mock_datasource_service, [{"DDL": "CREATE TABLE T (...)"}])
        provider = OpsMCPProvider(mock_datasource_service)
        with MCPContext.as_current(ctx):
            result = await provider.mcp.call_tool(
                "get_table_ddl", {"schema_name": "SYSDBA", "table_name": "T"}
            )
        assert "CREATE TABLE" in result["ddl"]
        call = mock_datasource_service.execute_query.call_args.kwargs
        assert call["params"] == ["T", "SYSDBA"]

    @pytest.mark.asyncio
    async def test_get_table_ddl_original_value_first(
        self, mock_mcp_context, mock_datasource_service
    ):
        """回归修复：小写模式名 原值直接命中，不被 upper 破坏；入参 strip 保留。"""
        ctx, _ = mock_mcp_context
        self._bind(mock_datasource_service, [{"DDL": "CREATE TABLE WRITES (...)"}])
        provider = OpsMCPProvider(mock_datasource_service)
        with MCPContext.as_current(ctx):
            result = await provider.mcp.call_tool(
                "get_table_ddl",
                {"schema_name": " u_xff ", "table_name": " WRITES "},
            )
        # 首查即用原值（strip 后）：u_xff.WRITES，不改成 U_XFF
        call = mock_datasource_service.execute_query.call_args.kwargs
        assert call["params"] == ["WRITES", "u_xff"]
        assert mock_datasource_service.execute_query.await_count == 1
        # 回显 strip 后的干净值（原值，非上改值）
        assert result["schema_name"] == "u_xff"
        assert result["table_name"] == "WRITES"

    @pytest.mark.asyncio
    async def test_get_table_ddl_upper_fallback_on_error(
        self, mock_mcp_context, mock_datasource_service
    ):
        """查不到对象抛 -20008 时，按大小写组合兜底；sys.sysobjects → SYS.SYSOBJECTS。"""
        ctx, _ = mock_mcp_context
        self._bind(mock_datasource_service, [])
        # 前 2 次抛异常（原值组合查不到），第 3 次（全大写）命中
        mock_datasource_service.execute_query = AsyncMock(
            side_effect=[
                Exception("-20008 未找到对象"),
                Exception("-20008 未找到对象"),
                {"result": [{"DDL": "CREATE TABLE SYSOBJECTS (...)"}]},
            ]
        )
        provider = OpsMCPProvider(mock_datasource_service)
        with MCPContext.as_current(ctx):
            result = await provider.mcp.call_tool(
                "get_table_ddl", {"schema_name": "sys", "table_name": "sysobjects"}
            )
        calls = mock_datasource_service.execute_query.call_args_list
        assert [c.kwargs["params"] for c in calls] == [
            ["sysobjects", "sys"],
            ["SYSOBJECTS", "sys"],
            ["SYSOBJECTS", "SYS"],
        ]
        assert "CREATE TABLE" in result["ddl"]
        assert result["schema_name"] == "SYS"
        assert result["table_name"] == "SYSOBJECTS"

    @pytest.mark.asyncio
    async def test_get_table_ddl_lowercase_table_fallback(
        self, mock_mcp_context, mock_datasource_service
    ):
        """小写模式名 + 小写表名：模式保持原值，表名大写兜底 → u_xff.WRITES。"""
        ctx, _ = mock_mcp_context
        self._bind(mock_datasource_service, [])
        mock_datasource_service.execute_query = AsyncMock(
            side_effect=[
                Exception("-20008"),
                {"result": [{"DDL": "CREATE TABLE WRITES (...)"}]},
            ]
        )
        provider = OpsMCPProvider(mock_datasource_service)
        with MCPContext.as_current(ctx):
            result = await provider.mcp.call_tool(
                "get_table_ddl", {"schema_name": "u_xff", "table_name": "writes"}
            )
        calls = mock_datasource_service.execute_query.call_args_list
        # 第 2 个候选：(u_xff, WRITES) —— 模式仍小写，只有表名转大写
        assert calls[1].kwargs["params"] == ["WRITES", "u_xff"]
        assert result["schema_name"] == "u_xff"
        assert result["table_name"] == "WRITES"

    @pytest.mark.asyncio
    async def test_get_table_ddl_all_candidates_fail(
        self, mock_mcp_context, mock_datasource_service
    ):
        """所有组合都查不到时抛 TABLE_DDL_NOT_FOUND，并带上底层错误。"""
        ctx, _ = mock_mcp_context
        self._bind(mock_datasource_service, [])
        mock_datasource_service.execute_query = AsyncMock(
            side_effect=Exception("-20008 未找到对象")
        )
        provider = OpsMCPProvider(mock_datasource_service)
        with MCPContext.as_current(ctx), pytest.raises(MCPExecutionError) as ei:
            await provider.mcp.call_tool(
                "get_table_ddl", {"schema_name": "NOPE", "table_name": "MISSING"}
            )
        assert ei.value.error_code == "TABLE_DDL_NOT_FOUND"
        assert "NOPE.MISSING" in str(ei.value)
        assert "-20008" in str(ei.value)  # 底层原因透传
