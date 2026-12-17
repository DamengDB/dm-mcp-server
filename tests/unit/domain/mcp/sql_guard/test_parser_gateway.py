"""解析网关的公开接缝测试（checklist §2）。

只测 ParserGateway.inspect(sql) 的行为：事实提取、IN 右侧补取、诊断、
输入检查与长度上限、原生失败收敛、解析单元的释放、解析调用的进程级串行化。
原因码不属于本接缝（判定策略，§4）。
"""

from __future__ import annotations

import logging
import threading
from contextlib import AbstractContextManager
from types import SimpleNamespace
from typing import Any, NoReturn

import dmparser
import pytest

from dm_mcp.domain.mcp.sql_guard.parser_gateway import (
    MAX_SQL_BYTES,
    ParserGateway,
    ParserUnavailable,
    SqlInvalidText,
    SqlTooLong,
)
from tests.sql_guard_support import (
    CONCURRENT_INSPECTS_PER_THREAD,
    CONCURRENT_THREADS,
    WORKER_TIMEOUT_CONCURRENCY,
    run_worker,
)


class _FailingUnit:
    """读取诊断就出错的解析单元替身，并记录离开 with 块的次数（即释放次数）。

    真实解析器产不出遍历到一半出错的输入，出错路径只能用替身核对。
    """

    def __init__(self) -> None:
        self.released = 0

    def __enter__(self) -> _FailingUnit:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.released += 1

    @property
    def diagnostics(self) -> list[object]:
        raise RuntimeError("遍历中途失败模拟")


class _RecordingUnit:
    """记录 with 块出口释放次数的替身解析单元，可带假诊断（有诊断只返回、不遍历）。

    替身不带 __del__：真实 ParseUnit 被 GC 回收时 __del__ 会再 dispose 一次
    （0608adc0 构建起如此），拿真实单元计数会混入析构释放；不带 __del__，
    计数就只含守卫在 with 块出口的显式释放。
    """

    def __init__(self, diagnostics: int = 0) -> None:
        self.released = 0
        self._diagnostics = [
            SimpleNamespace(location=SimpleNamespace(offset=0), message="替身诊断")
            for _ in range(diagnostics)
        ]

    def __enter__(self) -> _RecordingUnit:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.released += 1

    @property
    def diagnostics(self) -> list[object]:
        return self._diagnostics

    @property
    def root(self) -> Any:
        return SimpleNamespace(children=[])


class TestParserGateway:
    """ParserGateway.inspect 测试类"""

    def setup_method(self):
        """创建被测网关（真实解析器）"""
        self.gateway = ParserGateway()

    def test_fact_extraction(self):
        """事实提取：普通/限定/带引号调用、PIVOT 聚合调用、序列取值、行锁 kind、多语句顶层 kind"""
        analysis = self.gateway.inspect(
            'SELECT f(1), a.b.c(2), "mixed_case"(3), s."Mixed"(4), seq.NEXTVAL FROM t'
        )
        assert analysis.function_calls == ["f", "a.b.c", "mixed_case", "s.Mixed"]
        assert analysis.qualified_calls == {"a.b.c": 1, "s.Mixed": 1}
        assert analysis.mixed_case_calls == ["mixed_case", "s.Mixed"]
        assert analysis.sequence_refs == {"NEXTVAL": 1}

        # PIVOT 聚合位置不产生 FUNC_PATH 节点，调用名同样计入事实（spec 4.3.1）
        pivot = self.gateway.inspect("SELECT * FROM t PIVOT (zz_agg(x) FOR p IN ('a'))")
        assert pivot.function_calls == ["zz_agg"]
        assert pivot.qualified_calls == {}

        # CONVERT 首位上带实参、来源不是内建 SQL 类型的名字不产生调用节点，网关按
        # 类型名的形状取出来：记入调用名，并标为名单外（spec 4.3.1「调用的形状」）
        convert_head = self.gateway.inspect("SELECT CONVERT(pkg.evil(1), 'UTF8') FROM DUAL")
        assert convert_head.function_calls == ["pkg.evil"]
        assert convert_head.qualified_calls == {"pkg.evil": 1}
        assert convert_head.type_name_shaped_calls == ["pkg.evil"]

        # 首位没有实参（类型名或列引用），或来源是内建 SQL 类型（带长度的内建
        # 类型）：不是调用
        for sql in (
            "SELECT CONVERT(col, 'GBK', 'UTF8') FROM DUAL",
            "SELECT CONVERT(VARCHAR(10), 123) FROM DUAL",
        ):
            not_a_call = self.gateway.inspect(sql)
            assert not_a_call.function_calls == [], sql
            assert not_a_call.type_name_shaped_calls == [], sql

        # CONVERT 首位上的序列取值：这一位不产生列引用节点，网关从类型名的名字末段取。
        # 带引号的写法文本层看不到，语法树这一侧必须报出来；有无实参都计入
        convert_sequence = self.gateway.inspect("SELECT CONVERT(seq.\"NEXTVAL\", 'UTF8') FROM DUAL")
        assert convert_sequence.sequence_refs == {"NEXTVAL": 1}
        assert convert_sequence.function_calls == []
        with_arguments = self.gateway.inspect("SELECT CONVERT(seq.\"CURRVAL\"(1), 'UTF8') FROM DUAL")
        assert with_arguments.sequence_refs == {"CURRVAL": 1}

        # 行锁子句的 kind 在遍历过的 kind 里（FOR UPDATE 全套子句，spec 4.3.2）
        locked = self.gateway.inspect("SELECT * FROM t FOR UPDATE")
        assert (
            dmparser.CursorKind.DM_CLAUSE_LOCKING_CLAUSE_LIST.value in locked.present_kinds
        )
        assert dmparser.CursorKind.DM_CLAUSE_LOCKING.value in locked.present_kinds

        # 多语句：顶层 kind 按语句顺序排列
        multi = self.gateway.inspect("SELECT 1 FROM DUAL; SELECT 2 FROM DUAL")
        assert multi.top_level_kinds == [dmparser.CursorKind.DM_STMT_SELECT.value] * 2

    def test_in_right_hand_side_is_traversed(self):
        """IN 右侧按字段补取：五个位置与嵌套 IN 中的调用全部进入事实（spec 4.3.1）"""
        in_positions = [
            "SELECT 1 FROM t WHERE x IN (zzsentinel(1))",
            "SELECT 1 FROM t WHERE x NOT IN (zzsentinel(1))",
            "SELECT 1 FROM t WHERE (a, b) IN ((zzsentinel(1), 2))",
            "SELECT 1 FROM t WHERE x IN (SELECT zzsentinel(1) FROM t2)",
            "SELECT 1 FROM t WHERE (a, b) IN (SELECT zzsentinel(1), 2 FROM t2)",
            # 嵌套 IN：外层 IN 的右侧子查询里再有一个 IN
            "SELECT 1 FROM t WHERE x IN (SELECT 1 FROM t2 WHERE y IN (zzsentinel(1)))",
        ]
        for sql in in_positions:
            analysis = self.gateway.inspect(sql)
            assert analysis.function_calls == ["zzsentinel"], sql

    def test_diagnostics_carry_message_and_byte_offset(self):
        """诊断：解析失败时事实携带解析器的消息与输入中的字节偏移；有诊断就不遍历，
        残缺语法树里的语句、调用与序列取值不进入事实"""
        analysis = self.gateway.inspect("SELECT * FRM t")
        assert len(analysis.diagnostics) == 1
        diagnostic = analysis.diagnostics[0]
        assert diagnostic.message == "syntax error"
        assert diagnostic.offset == 9  # 偏移 9 指向写错的 FRM 起始字节

        # 语法错误之前已经成形的部分（一条 SELECT 语句与一个调用）不被报告
        partial = self.gateway.inspect("SELECT zzsentinel(1) FRM t")
        assert partial.diagnostics  # 前提：这条输入有诊断
        assert partial.top_level_kinds == []
        assert partial.present_kinds == set()
        assert partial.function_calls == []
        assert partial.qualified_calls == {}
        assert partial.sequence_refs == {}

    def test_input_checks_and_length_limit(self):
        """输入检查与上限边界：不可见字符/不可编码拒绝；上限两侧；上限内的密链与深嵌套正常返回"""
        assert MAX_SQL_BYTES == 16000  # 哨兵：上限取值出自 spec 4.3.4，漂移应红

        # 输入检查在调用解析器之前完成：注入必须不被调用的解析入口来核实
        def must_not_parse(sql: str) -> NoReturn:
            raise AssertionError("输入检查不应触达解析器")

        checking_gateway = ParserGateway(parse=must_not_parse)
        with pytest.raises(SqlInvalidText):
            self.gateway.inspect("\ufeffSELECT 1 FROM DUAL")
        with pytest.raises(SqlInvalidText):
            self.gateway.inspect("SELECT 1 FROM DUAL\x00")
        with pytest.raises(SqlInvalidText):
            self.gateway.inspect("SELECT '\ud800' FROM DUAL")
        with pytest.raises(SqlInvalidText):
            checking_gateway.inspect("\ufeffSELECT 1 FROM DUAL")
        with pytest.raises(SqlTooLong):
            checking_gateway.inspect("x" * (MAX_SQL_BYTES + 1))

        # 上限两侧：恰好 16000 字节返回事实，再多 1 字节拒绝
        base_sql = "SELECT 1 FROM DUAL"
        exact = base_sql + " " * (MAX_SQL_BYTES - len(base_sql.encode("utf-8")))
        assert len(exact.encode("utf-8")) == MAX_SQL_BYTES
        assert self.gateway.inspect(exact).top_level_kinds
        with pytest.raises(SqlTooLong):
            self.gateway.inspect(exact + " ")

        # 上限以内能容纳的最密链（约 7900 项加法）与 6000 层括号嵌套正常返回（spec 4.3.4）
        dense_chain = "SELECT " + "+".join(["1"] * 7900) + " FROM DUAL"
        assert self.gateway.inspect(dense_chain).top_level_kinds
        deep_nesting = "SELECT " + "(" * 6000 + "1" + ")" * 6000 + " FROM DUAL"
        assert self.gateway.inspect(deep_nesting).top_level_kinds

    def test_parser_failure_converges_to_unavailable(self, caplog):
        """原生失败收敛：解析入口抛出的异常收敛为 ParserUnavailable，并记录带异常类型的错误日志"""

        def broken_parse(sql: str) -> NoReturn:
            raise OSError("共享库崩溃模拟")

        gateway = ParserGateway(parse=broken_parse)
        with caplog.at_level(
            logging.ERROR, logger="dm_mcp.domain.mcp.sql_guard.parser_gateway"
        ):
            with pytest.raises(ParserUnavailable):
                gateway.inspect("SELECT 1 FROM DUAL")
        assert "OSError" in caplog.text

    def test_parse_unit_is_released(self):
        """解析单元的释放：守卫在离开 inspect 之前显式释放解析单元，正常返回
        （含有诊断只返回）与遍历中途出错两条路径都显式释放（评审项 M1 的回归保护）

        dmparser.ParseUnit 的原生堆内存只能经 dispose 释放，不释放时每次判定
        永久占用内存。0608adc0 构建起 ParseUnit 还有 __del__，拿真实单元数
        dispose 会混入析构释放，替身计数改用不带 __del__ 的单元（见
        _RecordingUnit 的 docstring）：守卫若退回靠 GC 或漏掉释放的实现，
        计数为 0，测试红。
        """
        # 正常返回：遍历提取事实，inspect 返回时单元已释放，不等 GC
        normal_unit = _RecordingUnit()
        gateway = ParserGateway(parse=lambda sql: normal_unit)
        gateway.inspect("SELECT 1 FROM DUAL")
        assert normal_unit.released == 1

        # 有诊断的返回：只带回诊断不遍历，单元同样已释放
        diagnosed_unit = _RecordingUnit(diagnostics=1)
        gateway = ParserGateway(parse=lambda sql: diagnosed_unit)
        gateway.inspect("SELECT * FRM t")
        assert diagnosed_unit.released == 1

        # 遍历中途出错：离开 with 块时同样释放（真实解析器产不出这条输入）
        unit = _FailingUnit()
        failing_gateway = ParserGateway(parse=lambda sql: unit)
        with pytest.raises(ParserUnavailable):
            failing_gateway.inspect("SELECT 1 FROM DUAL")
        assert unit.released == 1

    def test_parse_is_serialized_across_gateway_instances(self):
        """解析调用的串行化是进程级的：多个独立构造的网关并发 inspect 时，解析入口
        不会被两个线程同时进入，真实解析器下 4 线程各 200 次零错误完成

        解析库维护进程级的全局上下文；锁如果是实例级的，独立网关会并发进入共享库
        （访问冲突、堆损坏）。机制用一个会合用的替身解析入口确定性地核对；结果在
        子进程里用真实解析器复现评审的并发用例（4 个独立网关、4 线程各 200 次），
        带超时。
        """
        # 机制：先进入的线程在解析入口里等另一个线程来会合。串行化成立时另一个
        # 线程被挡在锁外，会合等到超时；失效时两个线程同时进入，会合成功
        meeting = threading.Barrier(2)
        overlap = threading.Event()
        first_entered = threading.Event()

        def parse(sql: str) -> AbstractContextManager[Any]:
            first_entered.set()
            try:
                meeting.wait(timeout=1.0)
            except threading.BrokenBarrierError:
                pass  # 等不到另一个线程：另一个线程被挡在锁外
            else:
                overlap.set()  # 两个线程同时进入了解析入口
            raise RuntimeError("替身解析入口")

        def inspect_later() -> None:
            with pytest.raises(ParserUnavailable):
                ParserGateway(parse=parse).inspect("SELECT 1 FROM DUAL")

        later = threading.Thread(target=inspect_later)
        later.start()
        assert first_entered.wait(timeout=5.0), "先进入的线程没有到达解析入口"
        try:
            with pytest.raises(ParserUnavailable):
                ParserGateway(parse=parse).inspect("SELECT 1 FROM DUAL")
        finally:
            later.join(timeout=5.0)
        assert not later.is_alive()
        assert not overlap.is_set(), "两个独立网关的解析入口被同时进入"

        # 结果：真实解析器，子进程，带超时；崩溃、挂起、异常退出在 payload() 里抛出
        payload = run_worker(
            "concurrent-inspect", timeout=WORKER_TIMEOUT_CONCURRENCY
        ).payload()
        assert payload["threads"] == CONCURRENT_THREADS
        assert payload["inspects_per_thread"] == CONCURRENT_INSPECTS_PER_THREAD
        assert payload["errors"] == []
