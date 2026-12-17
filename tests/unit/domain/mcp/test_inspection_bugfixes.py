import asyncio
from unittest.mock import AsyncMock, MagicMock

from dm_mcp.domain.datasource.services.datasource import DataSourceService
from dm_mcp.domain.mcp.mappers import inspection_mapper
from dm_mcp.domain.mcp.providers.inspection import InspectionMCPProvider
from dm_mcp.domain.mcp.providers.sql import inspection_sql


def test_hotspot_score_uses_decimal_division():
    sql = inspection_sql.find_sql_resource_hotspots()

    for numerator, denominator in (
        ("IO_WAIT_TIME", "MAX_IO"),
        ("LOGIC_READ_CNT", "MAX_READ"),
        ("EXEC_CPU", "MAX_CPU"),
        ("PARSE_ELAPSD", "MAX_PARSE"),
    ):
        assert f"C.{numerator} * 1.0 / NULLIF(MV.{denominator}, 0)" in sql


def test_session_context_maps_public_aliases_and_keeps_zero():
    row = {
        "SESSION_ID": 999968896,
        "STATE": "ACTIVE",
        "USER_NAME": "SYSDBA",
        "CLIENT_IP": "::1:51617",
        "AUTO_COMMIT": "Y",
        "TRX_ID": 81957,
        "TRX_STATUS": "ACTIVE",
        "LOCK_COUNT": 0,
        "N_UNDO_PAGES": 0,
        "SQL_ID": 155,
        "SQL_TEXT": "CALL SLEEP(6)",
        "EXEC_TIME_MS": 0,
        "THREAD_ID": 21796,
        "CPU_ID": 65535,
        "WAIT_STATUS": "NOTHING TO WAIT",
        "THREAD_WAIT_TIME_MS": -1,
    }

    result = inspection_mapper.map_session_context(
        row,
        inspection_mapper.compact_table([]),
        inspection_mapper.compact_table([]),
        delta_seconds=0,
        mode="cumulative",
    )

    assert result["session"]["sess_id"] == 999968896
    assert result["session"]["clnt_ip"] == "::1:51617"
    assert result["session"]["auto_commit"] == "Y"
    assert result["transaction"] == {
        "trx_id": 81957,
        "status": "ACTIVE",
        "lock_cnt": 0,
        "n_undo_pages": 0,
    }
    assert result["current_sql"]["sql_text"] == "CALL SLEEP(6)"
    assert result["current_sql"]["exec_time_ms"] == 0
    assert result["thread"]["thread_id"] == 21796
    assert result["thread"]["cpu_id"] == 65535


def test_delta_stats_accept_uppercase_source_and_delta_fields():
    previous = [
        {
            "SOURCE": "CURRENT",
            "SQL_TEXT": "CALL SLEEP(10)",
            "PARSE_COUNT": 2,
            "NET_BYTES_RECV": 32,
        }
    ]
    current = [
        {
            "SOURCE": "CURRENT",
            "SQL_TEXT": "CALL SLEEP(10)",
            "PARSE_COUNT": 3,
            "NET_BYTES_RECV": 96,
        }
    ]

    result = inspection_mapper.map_sql_execution_stats(
        current,
        previous,
        delta_seconds=2,
        sql_id=7269,
    )

    assert result["mode"] == "delta"
    assert result["sql_text"] == "CALL SLEEP(10)"
    assert result["stats"][0]["source"] == "CURRENT"
    assert result["stats"][0]["execution"]["parse_cnt"] == 1
    assert result["stats"][0]["network"]["bytes_recv"] == 64


def test_transaction_context_maps_public_aliases_and_keeps_zero():
    row = {
        "TRX_ID": 123456789,
        "TRX_STATUS": "ACTIVE",
        "READ_ONLY": "N",
        "LOCK_COUNT": 0,
        "N_UNDO_PAGES": 0,
        "SESSION_ID": 456,
        "USER_NAME": "SYSDBA",
        "CURRENT_SQL": "UPDATE T SET C = 1",
    }

    result = inspection_mapper.map_transaction_context(row, [], [], [])

    assert result["transaction"] == {
        "trx_id": 123456789,
        "status": "ACTIVE",
        "read_only": "N",
        "lock_cnt": 0,
        "n_undo_pages": 0,
    }
    assert result["session"]["sess_id"] == 456


def test_recent_history_is_queried_after_delta_sample(sql_guard):
    async def run_test():
        provider = InspectionMCPProvider(MagicMock(spec=DataSourceService), sql_guard)
        call_order: list[str] = []

        async def fake_exec(*, sql, params=None, max_rows=2000, **kwargs):
            if sql == inspection_sql.get_session_context_info():
                call_order.append("session")
                return [{"SESSION_ID": 7}]
            if sql == inspection_sql.get_session_wait_history():
                call_order.append("history")
                return [{"EVENT": "trxid lock wait"}]
            raise AssertionError(f"unexpected SQL: {sql}")

        async def fake_two_point_sample(**kwargs):
            call_order.append("sample_start")
            await asyncio.sleep(0)
            call_order.append("sample_end")
            return (
                [
                    {
                        "EVENT": "trxid lock wait",
                        "TOTAL_WAITS": 1,
                        "TIME_WAITED_SEC": 0.1,
                    }
                ],
                [],
                "delta",
            )

        provider._exec = fake_exec
        provider._two_point_sample = fake_two_point_sample

        result = await provider._tool_get_session_context(7, delta_seconds=3)

        assert call_order.index("sample_end") < call_order.index("history")
        history = result["wait_events"]["recent_history"]
        assert history["records"] == [["trxid lock wait"]]

    asyncio.run(run_test())


def test_explain_plan_forwards_schema_to_datasource_service(sql_guard):
    async def run_test():
        datasource_service = MagicMock(spec=DataSourceService)
        datasource_service.execute_query = AsyncMock(
            return_value={"result": [{"SCHEMA_NAME": "TZ_AGENT_PLAN_01"}]}
        )
        provider = InspectionMCPProvider(datasource_service, sql_guard)
        provider._get_current_datasource_name = AsyncMock(return_value="test_db")
        provider._collect_explain_trace = AsyncMock(
            return_value={
                "explain_text": "INDEX UNIQUE SCAN",
                "sql_stat": None,
                "exec_id": 1,
                "et_rows": [],
                "node_rows": [],
                "session_parameter_rows": [],
            }
        )

        result = await provider._tool_get_sql_explain_plan(
            "SELECT ID, ORDER_CODE FROM AGENT_EXPLAIN_T "
            "WHERE ORDER_CODE = 'ORDER_A001'",
            schema="TZ_AGENT_PLAN_01",
        )

        check_call = datasource_service.execute_query.await_args_list[0]
        assert check_call.kwargs["params"] == ["TZ_AGENT_PLAN_01"]
        provider._collect_explain_trace.assert_awaited_once()
        assert (
            provider._collect_explain_trace.await_args.kwargs["schema"]
            == "TZ_AGENT_PLAN_01"
        )
        assert result["exec_id"] == 1
        assert result["origin_plan"] == "INDEX UNIQUE SCAN"

    asyncio.run(run_test())
