"""守卫判定策略的公开接缝测试（checklist §4、§5、§6）。

测 SqlGuard.analyze(sql) 的行为：语料一致性、结构性用例（spec「测试接缝」
的判定表行）、报告字段、关键字后跟括号不是调用、解析器不可用收敛、允许名单
规则、文本层复核的拦截与
零误报（§5），以及函数允许名单的两层：随包名单文件的文件头与格式、守卫配置
到生效名单的映射、名单资源非法时加载失败、系统过程不在随包名单里（§6）。
期望结论由 tests.sql_guard_support 的独立实现按推导规则计算，不调用守卫的
判定代码。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from importlib import resources

import pytest

# dm_mcp 包未带 py.typed 标记，mypy 对本仓库自身包的 import 统一报
# import-untyped（项目现状，非本文件引入）
from dm_mcp.domain.mcp.sql_guard import (  # type: ignore[import-untyped]
    GuardReason,
    RiskLevel,
    SqlDiagnostic,
    SqlGuard,
    SqlRiskReport,
)
from dm_mcp.domain.mcp.sql_guard.builtin_functions import (  # type: ignore[import-untyped]
    ALLOWLIST_RESOURCE_NAME,
    InvalidAllowlistResource,
    load_allowlist,
)
from dm_mcp.domain.mcp.sql_guard.parser_gateway import (  # type: ignore[import-untyped]
    MAX_SQL_BYTES,
    ParserGateway,
    ParserUnavailable,
    SqlAnalysis,
)
from dm_mcp.infra.config.sql_guard_config import SqlGuardConfig  # type: ignore[import-untyped]
from tests.sql_guard_support import (
    QUERY_KIND_NAMES,
    FieldFacts,
    derive_expected_conclusion,
    kind_value,
    load_corpus,
)

# spec「测试接缝」结构性用例判定表行 12 的 WITH FUNCTION 用例：语料快照
# tests/sql/select/4.4.jsonl:1，唯一一条语法树含 DM_CLAUSE_WITH_FUNCTION_DEF
# 的查询类用例（定义 f1 并在同一条语句里调用它）
WITH_FUNCTION_SQL = (
    "WITH FUNCTION f1(C INT) RETURN INT AS BEGIN RETURN C * 10; END;\n"
    "SELECT f1(5236) FROM DUAL;"
)


class _CachingGateway(ParserGateway):
    """按输入文本缓存解析事实的真实网关。

    语料一致性要对两份注入名单各判定一遍；判定只消费解析事实，同一输入不必
    解析两次。缓存只对成功返回的事实生效，网关的输入检查异常每次照常抛出。
    """

    def __init__(self) -> None:
        super().__init__()
        self._cache: dict[str, SqlAnalysis] = {}

    def inspect(self, sql_text: str) -> SqlAnalysis:
        analysis = self._cache.get(sql_text)
        if analysis is None:
            analysis = super().inspect(sql_text)
            self._cache[sql_text] = analysis
        return analysis


class _UnavailableGateway(ParserGateway):
    """inspect 恒抛 ParserUnavailable 的替身网关（判定表行 4，spec 结构性用例）。"""

    def inspect(self, sql_text: str) -> SqlAnalysis:
        raise ParserUnavailable("解析器不可用（替身注入）")


class _SilentGateway(ParserGateway):
    """既无诊断也无顶层语句的替身网关（判定表行 6）。

    现有解析器对零条语句的输入总是给出诊断，这一步是防御分支，只能用替身
    到达（spec 结构性用例表行 6 的写明前提）。
    """

    def inspect(self, sql_text: str) -> SqlAnalysis:
        return SqlAnalysis(
            top_level_kinds=[],
            present_kinds=set(),
            function_calls=[],
            qualified_calls={},
            sequence_refs={},
            mixed_case_calls=[],
            type_name_shaped_calls=[],
            diagnostics=[],
        )


class _FactlessGateway(ParserGateway):
    """抹去限定调用与序列取值事实的替身网关（判定表行 13）。

    真实解析后在返回的事实里抹掉 qualified_calls 与 sequence_refs，并从
    function_calls 里去掉对应的调用名，模拟「原文里有、遍历没有报告」的
    盲区；其余事实保持真实，让判定表第 5-12 步照常走到第 13 步。
    """

    def inspect(self, sql_text: str) -> SqlAnalysis:
        analysis = super().inspect(sql_text)
        return SqlAnalysis(
            top_level_kinds=analysis.top_level_kinds,
            present_kinds=analysis.present_kinds,
            function_calls=[
                name
                for name in analysis.function_calls
                if name not in analysis.qualified_calls
            ],
            qualified_calls={},
            sequence_refs={},
            mixed_case_calls=analysis.mixed_case_calls,
            # 以类型名形状出现的调用被记为名单外，会在第 12 步拒绝；这里同样抹掉，
            # 让限定调用在原文里、不在事实里的情形走到第 13 步
            type_name_shaped_calls=[],
            diagnostics=analysis.diagnostics,
        )


def _expected_report(**overrides: object) -> dict[str, object]:
    """期望报告的字段工厂：默认是一条放行的 SELECT，用例只声明自己的差异。"""
    expected: dict[str, object] = {
        "risk_level": RiskLevel.LOW,
        "reason_code": GuardReason.OK,
        "statement_type": "SELECT",
        "is_select": True,
        "has_for_update": False,
        "function_calls": [],
        "disallowed_calls": [],
        "sequence_refs": [],
        "diagnostics": [],
    }
    expected.update(overrides)
    return expected


def _assert_report_matches(report: SqlRiskReport, expected: dict[str, object]) -> None:
    """逐字段比较实际报告与期望工厂；reason 是给人读的说明，只断言非空。"""
    for name, value in expected.items():
        actual = getattr(report, name)
        assert actual == value, f"{name}: 期望 {value!r} 实际 {actual!r}"
    assert report.reason


class TestSqlGuard:
    """SqlGuard.analyze 测试类"""

    def setup_method(self):
        """创建被测网关与守卫（真实解析器）"""
        self.gateway = ParserGateway()

    def test_corpus_consistency(self):
        """语料一致性：快照 14059 条的守卫结论与推导规则逐条一致，两份注入名单各跑一遍

        期望结论由 tests.sql_guard_support 的独立实现按 spec「测试接缝」的推导
        规则机械得出：解析事实取自网关（缓存包装让同一输入只解析一次），推导
        不调用守卫的判定代码。「不在允许名单内的调用」一步取决于名单，用两份
        注入名单各跑一遍——空名单，与语料里出现过的全部不带限定名的调用名；
        两遍只核对判定策略对名单的实现，不对名单的内容下结论（spec 4.3.6）。
        """
        gateway = _CachingGateway()
        corpus = load_corpus()

        def facts_of(record) -> FieldFacts:
            """提取推导所需的语法树事实。

            事实只在（基线 accept 且上限以内）的用例上提取，与推导规则第 3 步
            的消费顺序一致；其余用例的事实不会被推导消费。
            """
            if not record.ok or len(record.sql.encode("utf-8")) > MAX_SQL_BYTES:
                return FieldFacts([], set(), [], {}, {}, [], [])
            analysis = gateway.inspect(record.sql)
            return FieldFacts(
                analysis.top_level_kinds,
                analysis.present_kinds,
                analysis.function_calls,
                analysis.qualified_calls,
                analysis.sequence_refs,
                analysis.mixed_case_calls,
                analysis.type_name_shaped_calls,
            )

        facts_by_index = [facts_of(record) for record in corpus]

        # 第二份名单：语料里出现过的全部不带限定名的调用名（spec「测试接缝」）
        corpus_calls: set[str] = set()
        for facts in facts_by_index:
            corpus_calls.update(
                name.upper() for name in facts.function_calls if "." not in name
            )

        mismatches: list[str] = []
        for allowlist in (frozenset(), frozenset(corpus_calls)):
            guard = SqlGuard(gateway=gateway, allowlist=allowlist)
            for record, facts in zip(corpus, facts_by_index, strict=True):
                expected = derive_expected_conclusion(
                    record.sql, record.ok, facts, allowlist
                )
                actual = guard.analyze(record.sql).reason_code.value
                if actual != expected:
                    mismatches.append(
                        f"{record.file}:{record.line} 期望 {expected} 实际 {actual}"
                    )
        assert not mismatches, (
            f"共 {len(mismatches)} 条不一致，前 10 条：\n" + "\n".join(mismatches[:10])
        )

    def test_structural_cases(self):
        """结构性用例：spec「测试接缝」判定表里语料覆盖不到的行，表驱动"""

        @dataclass(frozen=True)
        class Case:
            """结构性用例表的一行。"""

            table_row: str  # 判定表的行号
            name: str
            expected: GuardReason
            sql: str
            gateway: ParserGateway | None = None  # 缺省用真实网关
            allowlist: frozenset[str] = frozenset()

        def padded_select(total_bytes: int) -> str:
            """用空白把 SELECT 1 FROM DUAL 补到恰好 total_bytes 字节（判定表行 3）。"""
            base = "SELECT 1 FROM DUAL"
            return base + " " * (total_bytes - len(base.encode("utf-8")))

        probe = frozenset({"ZZ_GUARD_PROBE"})
        cases = [
            Case("1", "空串", GuardReason.EMPTY, ""),
            Case("1", "纯空白", GuardReason.EMPTY, " \t\n  "),
            Case("2", "U+FEFF 前置", GuardReason.SYNTAX_ERROR, "\ufeffSELECT 1 FROM DUAL"),
            Case(
                "2",
                "NUL 中缀后接第二条语句",
                GuardReason.SYNTAX_ERROR,
                "SELECT 1 FROM DUAL\x00; DELETE FROM t",
            ),
            Case("2", "孤立代理字符", GuardReason.SYNTAX_ERROR, "SELECT '\ud800' FROM DUAL"),
            Case("3", "恰好 16000 字节放行", GuardReason.OK, padded_select(MAX_SQL_BYTES)),
            Case(
                "3",
                "16001 字节拒绝",
                GuardReason.TOO_LONG,
                padded_select(MAX_SQL_BYTES) + " ",
            ),
            Case(
                "4",
                "解析器不可用",
                GuardReason.PARSER_FAILURE,
                "SELECT 1 FROM DUAL",
                gateway=_UnavailableGateway(),
            ),
            Case(
                "6",
                "零条语句的防御分支",
                GuardReason.EMPTY,
                "SELECT 1 FROM DUAL",
                gateway=_SilentGateway(),
            ),
            Case(
                "7",
                "两条顶层语句",
                GuardReason.MULTI_STATEMENT,
                "SELECT 1 FROM DUAL; SELECT 2 FROM DUAL",
            ),
            Case("7", "尾分号的空语句不产生新语句", GuardReason.OK, "SELECT 1 FROM DUAL;;"),
            Case("11", "序列取值", GuardReason.SEQUENCE_REFERENCE, "SELECT seq.NEXTVAL FROM DUAL"),
            Case(
                "12",
                "编造名单外调用（选择列表）",
                GuardReason.DISALLOWED_CALL,
                "SELECT zz_guard_probe(1) FROM DUAL",
            ),
            Case(
                "12",
                "编造名单外调用（PIVOT 聚合位置）",
                GuardReason.DISALLOWED_CALL,
                "SELECT * FROM t PIVOT (zz_guard_probe(x) FOR p IN ('a'))",
            ),
            Case(
                "12",
                "编造名单外调用（IN 右侧子查询）",
                GuardReason.DISALLOWED_CALL,
                "SELECT 1 FROM t WHERE x IN (SELECT zz_guard_probe(1) FROM t2)",
            ),
            Case(
                "12",
                "WITH FUNCTION 定义即拒（名字在名单）",
                GuardReason.DISALLOWED_CALL,
                WITH_FUNCTION_SQL,
                allowlist=frozenset({"F1"}),
            ),
            Case(
                "12",
                "引号内非全大写（名字在名单）",
                GuardReason.DISALLOWED_CALL,
                'SELECT "zz_guard_probe"(1) FROM DUAL',
                allowlist=probe,
            ),
            Case(
                "12",
                "引号内全大写按普通调用",
                GuardReason.OK,
                'SELECT "ZZ_GUARD_PROBE"(1) FROM DUAL',
                allowlist=probe,
            ),
        ]
        for case in cases:
            guard = SqlGuard(
                gateway=case.gateway if case.gateway is not None else self.gateway,
                allowlist=case.allowlist,
            )
            report = guard.analyze(case.sql)
            assert report.reason_code is case.expected, (
                f"行 {case.table_row} {case.name}: 期望 {case.expected.value} "
                f"实际 {report.reason_code.value}（{report.reason}）"
            )

    def test_report_fields(self):
        """报告字段：放行、行锁拒绝与语法错误的报告与数据模型一致"""
        guard = SqlGuard(gateway=self.gateway, allowlist=frozenset({"COUNT"}))

        # 放行：名单内的调用记入 function_calls，没有名单外调用
        allowed = guard.analyze("SELECT COUNT(*) FROM t")
        _assert_report_matches(allowed, _expected_report(function_calls=["COUNT"]))

        # 行锁子句拒绝：顶层仍是查询类语句
        locked = guard.analyze("SELECT * FROM t FOR UPDATE")
        _assert_report_matches(
            locked,
            _expected_report(
                risk_level=RiskLevel.BLOCK,
                reason_code=GuardReason.LOCKING_CLAUSE,
                has_for_update=True,
            ),
        )

        # 语法错误拒绝：顶层语句未能确定，诊断带消息与字节偏移
        failed = guard.analyze("SELECT * FRM t")
        _assert_report_matches(
            failed,
            _expected_report(
                risk_level=RiskLevel.BLOCK,
                reason_code=GuardReason.SYNTAX_ERROR,
                statement_type="",
                is_select=False,
                diagnostics=[SqlDiagnostic(offset=9, message="syntax error")],
            ),
        )

    def test_keywords_before_parenthesis_are_not_calls(self):
        """关键字后跟括号不是调用：IN / NOT IN / EXISTS 不记入调用，也不因名单被拒

        旧的正则实现把 IN (...) / EXISTS (...) 里的关键字当成例程，只读查询被误拒。
        判定依据换成语法树后这类写法不产生调用节点；名单用随包内置名单，同时守住
        名单外的调用仍被拒、常用内建函数经内置名单放行。
        """
        guard = SqlGuard(gateway=self.gateway)

        keyword_sql = [
            "SELECT PARA_NAME FROM V$DM_INI WHERE PARA_NAME IN ('MAX_SESSIONS', 'TEMP_SIZE')",
            "SELECT * FROM T WHERE EXISTS (SELECT 1 FROM U WHERE U.ID = T.ID)",
            "SELECT * FROM T WHERE PARA_NAME NOT IN ('A', 'B')",
            "SELECT 1 WHERE 1 = 1 AND 2 IN (1, 2, 3)",
        ]
        for sql in keyword_sql:
            _assert_report_matches(guard.analyze(sql), _expected_report())

        _assert_report_matches(
            guard.analyze("SELECT MALICIOUS_FUNC(1) FROM DUAL"),
            _expected_report(
                risk_level=RiskLevel.BLOCK,
                reason_code=GuardReason.DISALLOWED_CALL,
                function_calls=["MALICIOUS_FUNC"],
                disallowed_calls=["MALICIOUS_FUNC"],
            ),
        )
        _assert_report_matches(
            guard.analyze("SELECT COUNT(*), UPPER(NAME) FROM T"),
            _expected_report(function_calls=["COUNT", "UPPER"]),
        )

    def test_parser_unavailable_converges_to_block(self):
        """解析器不可用收敛为 PARSER_FAILURE：注入替身网关后与输入内容无关，一律拒绝"""
        guard = SqlGuard(gateway=_UnavailableGateway())
        for sql in (
            "SELECT 1 FROM DUAL",
            "SELECT * FROM t FOR UPDATE",
            "SELECT 1 FROM DUAL; SELECT 2 FROM DUAL",
        ):
            report = guard.analyze(sql)
            assert report.reason_code is GuardReason.PARSER_FAILURE, sql
            assert report.risk_level is RiskLevel.BLOCK, sql
            assert report.reason, sql

    def test_allowlist_rules(self):
        """允许名单规则：名单内放行、名单外与带限定名拒绝、引号规则、WITH FUNCTION 不豁免

        名单用注入的夹具，调用名用编造的 zz_guard_probe；同一个名字放在选择
        列表、PIVOT 的聚合位置与 IN 右侧子查询里结论相同（spec 4.3.2）。
        """
        probe = frozenset({"ZZ_GUARD_PROBE"})
        allow_guard = SqlGuard(gateway=self.gateway, allowlist=probe)
        deny_guard = SqlGuard(gateway=self.gateway, allowlist=frozenset())

        # 名单内的名字放行：不带引号的写法按大写匹配
        assert (
            allow_guard.analyze("SELECT ZZ_GUARD_PROBE(1) FROM DUAL").reason_code
            is GuardReason.OK
        )
        assert (
            allow_guard.analyze("SELECT zz_guard_probe(1) FROM DUAL").reason_code
            is GuardReason.OK
        )

        # 名单外的名字被拒，拒绝报告给出名单外的调用名
        outside = deny_guard.analyze("SELECT other_name(1) FROM DUAL")
        assert outside.reason_code is GuardReason.DISALLOWED_CALL
        assert outside.disallowed_calls == ["other_name"]

        # 带限定名的调用一律拒绝，即使名字段在名单里
        qualified = allow_guard.analyze("SELECT pkg.zz_guard_probe(1) FROM DUAL")
        assert qualified.reason_code is GuardReason.DISALLOWED_CALL
        assert qualified.disallowed_calls == ["pkg.zz_guard_probe"]

        # 引号内的文本不是全大写时按名单外拒绝；引号内是全大写的按普通调用处理
        assert (
            allow_guard.analyze('SELECT "zz_guard_probe"(1) FROM DUAL').reason_code
            is GuardReason.DISALLOWED_CALL
        )
        assert (
            allow_guard.analyze('SELECT "ZZ_GUARD_PROBE"(1) FROM DUAL').reason_code
            is GuardReason.OK
        )

        # WITH FUNCTION 定义节点即拒，即使调用的名字在名单里
        with_func = SqlGuard(gateway=self.gateway, allowlist=frozenset({"F1"}))
        report = with_func.analyze(WITH_FUNCTION_SQL)
        assert report.reason_code is GuardReason.DISALLOWED_CALL
        # 调用 f1 不带限定名且在名单里，被拒只因 WITH FUNCTION 定义节点
        assert report.disallowed_calls == []

        # 同一个名字放在选择列表、PIVOT 聚合位置与 IN 右侧子查询里结论相同
        positions = [
            "SELECT zz_guard_probe(1) FROM DUAL",
            "SELECT * FROM t PIVOT (zz_guard_probe(x) FOR p IN ('a'))",
            "SELECT 1 FROM t WHERE x IN (SELECT zz_guard_probe(1) FROM t2)",
        ]
        for sql in positions:
            assert (
                deny_guard.analyze(sql).reason_code is GuardReason.DISALLOWED_CALL
            ), sql
            assert allow_guard.analyze(sql).reason_code is GuardReason.OK, sql

    def test_traversal_gap_rejected(self):
        """文本层复核拦截：原文里有而网关事实没有的限定调用与序列取值按 TRAVERSAL_GAP 拒绝

        判定表行 13（spec 4.3.5）：注入抹掉限定调用与序列取值事实的替身网关，
        原文里的 pkg.f( 与 seq.NEXTVAL 不在事实中，说明有出现没进入语法树；
        拒绝说明必须指出多出来的名字。限定调用在原文里的写法表驱动：空白与
        注释只是词法分隔，名字链与类型位的等待不因它们中断，所以名字与括号
        之间、点号两侧隔了空白或注释的调用照样看得见；CAST 与 CONVERT 括号
        内首位是待转换的表达式，那里的调用不是类型位。
        """

        @dataclass(frozen=True)
        class Case:
            """一种原文写法，以及拒绝说明里必须指出的事实名。"""

            name: str
            sql: str
            named: tuple[str, ...]

        cases = [
            Case("选择列表里的限定调用与序列取值", "SELECT pkg.f(1), seq.NEXTVAL FROM DUAL", ("pkg.f", "NEXTVAL")),
            Case("名字与括号之间隔空白", "SELECT pkg.f (1) FROM DUAL", ("pkg.f",)),
            Case("点号之前有块注释", "SELECT pkg/*c*/.f(1) FROM DUAL", ("pkg.f",)),
            Case("点号之后有块注释", "SELECT pkg./*c*/f(1) FROM DUAL", ("pkg.f",)),
            Case("名字与括号之间有块注释", "SELECT pkg.f/*c*/(1) FROM DUAL", ("pkg.f",)),
            Case("CAST 括号内首位的调用", "SELECT CAST(pkg.f(1) AS INT) FROM DUAL", ("pkg.f",)),
            Case("CONVERT 括号内首位的调用", "SELECT CONVERT(pkg.evil(1), 'UTF8') FROM DUAL", ("pkg.evil",)),
        ]
        guard = SqlGuard(gateway=_FactlessGateway(), allowlist=frozenset())
        for case in cases:
            report = guard.analyze(case.sql)
            assert report.reason_code is GuardReason.TRAVERSAL_GAP, (
                f"{case.name}: 期望 TRAVERSAL_GAP，实际 {report.reason_code.value}"
                f"（{report.reason}）"
            )
            assert report.risk_level is RiskLevel.BLOCK, case.name
            for name in case.named:
                assert name in report.reason, f"{case.name}: 拒绝说明没有指出 {name}"

    def test_convert_head_name_with_arguments_is_disallowed(self):
        """CONVERT 首位上带实参的名字：来源不是内建 SQL 类型时按名单外的调用拒绝

        语法树把这一位解析成类型名节点，不产生调用节点（spec 4.3.2「已知
        边界」）；而实例参数 ENABLE_CS_CVT=1 时这一位是表达式。守卫不读实例
        配置，排除不了这一位被当调用求值，所以带实参的名字不当类型名放行：
        按名单外的调用处理，名字在名单里也一样。首位没有实参（类型名或列
        引用），或来源是内建 SQL 类型（VARCHAR(10) 这类带长度的内建类型）时
        不是调用，结论不变。拒绝报告的 disallowed_calls 指出这个名字。
        """

        @dataclass(frozen=True)
        class Case:
            """CONVERT 首位的一种写法；期望拒绝时给出报告应指出的名字。"""

            name: str
            sql: str
            expected: GuardReason
            disallowed: tuple[str, ...] = ()
            allowlist: frozenset[str] = frozenset()

        cases = [
            Case(
                "首位是系统过程",
                "SELECT CONVERT(SP_SET_PARA_VALUE(1, 2), 'UTF8') FROM DUAL",
                GuardReason.DISALLOWED_CALL,
                ("SP_SET_PARA_VALUE",),
            ),
            Case(
                "首位是带限定名的调用",
                "SELECT CONVERT(pkg.evil(1), 'UTF8') FROM DUAL",
                GuardReason.DISALLOWED_CALL,
                ("pkg.evil",),
            ),
            Case(
                "公共表表达式里的包方法",
                "WITH c AS (SELECT CONVERT(DBMS_LOCK.SLEEP(10), 'UTF8') FROM DUAL) "
                "SELECT * FROM c",
                GuardReason.DISALLOWED_CALL,
                ("DBMS_LOCK.SLEEP",),
            ),
            Case(
                "名字在名单里同样拒绝",
                "SELECT CONVERT(ZZ_IN_ALLOWLIST(1), 'UTF8') FROM DUAL",
                GuardReason.DISALLOWED_CALL,
                ("ZZ_IN_ALLOWLIST",),
                frozenset({"ZZ_IN_ALLOWLIST"}),
            ),
            # 对照：首位不是调用的写法，结论不变
            Case("首位是没有实参的类型名", "SELECT CONVERT(VARCHAR, 'abc') FROM DUAL", GuardReason.OK),
            Case(
                "首位是带长度的内建 SQL 类型",
                "SELECT CONVERT(VARCHAR(10), 123) FROM DUAL",
                GuardReason.OK,
            ),
            Case("首位是列引用", "SELECT CONVERT(col, 'GBK', 'UTF8') FROM DUAL", GuardReason.OK),
            Case("首位的字符串常量是语法错误", "SELECT CONVERT('a', 'UTF8') FROM DUAL", GuardReason.SYNTAX_ERROR),
        ]
        for case in cases:
            guard = SqlGuard(gateway=self.gateway, allowlist=case.allowlist)
            report = guard.analyze(case.sql)
            assert report.reason_code is case.expected, (
                f"{case.name}: 期望 {case.expected.value}，实际 {report.reason_code.value}"
                f"（{report.reason}）"
            )
            assert report.disallowed_calls == list(case.disallowed), case.name

    def test_convert_head_sequence_reference_is_rejected(self):
        """CONVERT 首位上的序列取值：名字末段是 NEXTVAL 或 CURRVAL 即按 SEQUENCE_REFERENCE 拒绝

        这一位在语法树里是类型名节点，不产生列引用节点，判定第 11 步读的序列
        事实里原本没有它；带引号的写法文本层也看不到（它跳过带引号的标识符）。
        所以不论有无实参、有无引号、大小写如何，只要名字末段大写后是 NEXTVAL
        或 CURRVAL 就计入序列取值。首位的写法与出现的位置各自表驱动。
        """

        @dataclass(frozen=True)
        class Case:
            """一种写法，以及报告应指出的序列取值名。"""

            name: str
            sql: str
            word: str = "NEXTVAL"

        def in_select_list(head: str) -> str:
            return f"SELECT CONVERT({head}, 'UTF8') FROM DUAL"

        head_writings = [
            ("seq.\"NEXTVAL\"", "NEXTVAL"),
            ("\"seq\".\"NEXTVAL\"", "NEXTVAL"),
            ("sch.seq.\"NEXTVAL\"", "NEXTVAL"),
            ("seq.\"CURRVAL\"", "CURRVAL"),
            ("seq.\"nextval\"", "NEXTVAL"),
            ("\"NEXTVAL\"", "NEXTVAL"),
            ("seq.NEXTVAL", "NEXTVAL"),
            ("seq.\"NextVal\"(1)", "NEXTVAL"),
        ]
        cases = [
            Case(f"首位写作 {head}", in_select_list(head), word)
            for head, word in head_writings
        ]
        cases += [
            Case(
                "IN 右侧的子查询",
                "SELECT 1 FROM t WHERE x IN (SELECT CONVERT(seq.\"NEXTVAL\", 'UTF8') FROM DUAL)",
            ),
            Case(
                "公共表表达式",
                "WITH c AS (SELECT CONVERT(seq.\"NEXTVAL\", 'UTF8') FROM DUAL) SELECT * FROM c",
            ),
            Case(
                "集合运算分支",
                "SELECT 1 FROM DUAL UNION ALL SELECT CONVERT(seq.\"NEXTVAL\", 'UTF8') FROM DUAL",
            ),
            Case(
                "CASE 内",
                "SELECT CASE WHEN 1 = 1 THEN CONVERT(seq.\"NEXTVAL\", 'UTF8') END FROM DUAL",
            ),
        ]
        guard = SqlGuard(gateway=self.gateway, allowlist=frozenset())
        for case in cases:
            report = guard.analyze(case.sql)
            assert report.reason_code is GuardReason.SEQUENCE_REFERENCE, (
                f"{case.name}: 期望 SEQUENCE_REFERENCE，实际 {report.reason_code.value}"
                f"（{report.reason}）"
            )
            assert report.sequence_refs == [case.word], case.name

    def test_text_audit_exclusion_rules(self):
        """文本层复核的排除规则：类型位、外连接标记、CTE 列清单与引号内内容不误拒

        spec 4.3.5 的排除规则：类型位上的限定名（紧跟 AS 之后的）不算调用；Oracle
        外连接标记 列(+) 不算调用；公共表表达式的列清单不构成调用；注释、字符串
        与带引号标识符内部的内容不参与识别。全部用例期望放行。用例写法取自语料
        快照中基线为 accept 的同形用例（qualified_name_multi_segment_test.jsonl）。
        """

        @dataclass(frozen=True)
        class Case:
            """排除规则表的一行。"""

            name: str
            sql: str
            allowlist: frozenset[str] = frozenset()

        cases = [
            Case("类型位：紧跟 AS 之后的限定名", "SELECT CAST(1 AS a.b.c.t(10)) FROM DUAL"),
            Case(
                "类型位：AS 与类型名之间隔块注释",
                "SELECT CAST(1 AS /* c */ a.b.c.t(10)) FROM DUAL",
            ),
            Case("Oracle 外连接标记 t.id(+)", "SELECT t.id FROM t, t2 WHERE t.id = t2.id(+)"),
            Case("公共表表达式的列清单", "WITH v (a, b) AS (SELECT 1, 2 FROM DUAL) SELECT a, b FROM v"),
            Case("字符串里的 pkg.f(", "SELECT 'pkg.f(' FROM DUAL"),
            Case("块注释里的 pkg.f(", "SELECT 1 /* pkg.f( */ FROM DUAL"),
            Case("行注释里的 pkg.f(", "-- pkg.f(\nSELECT 1 FROM DUAL"),
            Case("带引号标识符里的 pkg.f(", 'SELECT "pkg.f(" FROM DUAL'),
            # 对照：不带限定的名单内调用不在复核范围，不因「名字后接左括号」被计数
            Case("名单内的不带限定调用", "SELECT COUNT(*) FROM DUAL", frozenset({"COUNT"})),
        ]
        for case in cases:
            guard = SqlGuard(gateway=self.gateway, allowlist=case.allowlist)
            report = guard.analyze(case.sql)
            assert report.reason_code is GuardReason.OK, (
                f"{case.name}: 期望放行，实际 {report.reason_code.value}（{report.reason}）"
            )

    def test_corpus_text_audit_no_false_positive(self):
        """语料零误报：10197 条查询类用例加入文本层复核后没有一条变成 TRAVERSAL_GAP

        范围是语料快照中基线为 accept、在上限以内、顶层一条查询类语句的全部
        用例（spec 4.3.5「取舍」实测的同一批）。名单注入语料里出现过的全部
        不带限定名的调用名，让名单内调用在第 12 步放行、第 13 步复核真正
        参与判定；期望只断言不出现 TRAVERSAL_GAP（spec「测试接缝」：复核在
        语料上的表现单独断言，不参与期望结论的推导）。
        """
        gateway = _CachingGateway()
        corpus = load_corpus()
        query_kinds = {kind_value(name) for name in QUERY_KIND_NAMES}

        def is_query_case(record) -> bool:
            """基线 accept、上限以内、顶层恰好一条查询类语句的用例。"""
            if not record.ok or len(record.sql.encode("utf-8")) > MAX_SQL_BYTES:
                return False
            analysis = gateway.inspect(record.sql)
            return (
                not analysis.diagnostics
                and len(analysis.top_level_kinds) == 1
                and analysis.top_level_kinds[0] in query_kinds
            )

        # 语料里出现过的全部不带限定名的调用名（与语料一致性测试的第二份名单同源）
        corpus_calls: set[str] = set()
        for record in corpus:
            if not record.ok or len(record.sql.encode("utf-8")) > MAX_SQL_BYTES:
                continue
            for name in gateway.inspect(record.sql).function_calls:
                if "." not in name:
                    corpus_calls.add(name.upper())

        guard = SqlGuard(gateway=gateway, allowlist=frozenset(corpus_calls))
        flagged: list[str] = []
        total = 0
        for record in corpus:
            if not is_query_case(record):
                continue
            total += 1
            if guard.analyze(record.sql).reason_code is GuardReason.TRAVERSAL_GAP:
                flagged.append(f"{record.file}:{record.line}")
        # 哨兵：查询类用例条数是 spec 4.3.5「取舍」记录的实测口径（10197），
        # 语料重新导出后漂移应红，提示对照 spec 重新核实零误报的范围
        assert total == 10197, f"查询类用例条数 {total} 与 spec 记录的 10197 不一致"
        assert not flagged, (
            f"共 {len(flagged)} 条被复核误报，前 10 条：\n" + "\n".join(flagged[:10])
        )

    def test_builtin_allowlist_file(self):
        """随包的内置函数名单：文件头写明来源、导出日期、达梦版本与条数，守卫能按缺省方式加载

        内置名单是数据文件，由脚本从达梦手册的函数章节生成、不手工编辑（spec 4.3.6）。
        这里只检查文件头与格式，不对手册的内容下结论。
        """
        resource = (
            resources.files("dm_mcp.domain.mcp.sql_guard")
            .joinpath(ALLOWLIST_RESOURCE_NAME)
            .read_text(encoding="utf-8")
        )
        lines = resource.splitlines()
        comments = [line[1:].strip() for line in lines if line.startswith("#")]
        names = [line.strip() for line in lines if line.strip() and not line.startswith("#")]

        # 文件头逐项写明来源、导出日期、达梦版本、证明范围与条数；条数与名字数一致
        for label in ("来源", "导出日期", "达梦版本", "证明范围", "条数"):
            assert any(item.startswith(f"{label}：") for item in comments), label
        declared = next(item for item in comments if item.startswith("条数："))
        assert int(declared.removeprefix("条数：")) == len(names)

        # 每行一个全大写的名字：字母、数字、下划线组成的标识符，不含点号，不重复
        identifier = re.compile(r"[A-Z_][A-Z0-9_]*")
        for name in names:
            assert identifier.fullmatch(name), name
        assert len(names) == len(set(names))

        # 守卫缺省加载到的正是这份名单
        assert load_allowlist() == frozenset(names)

    def test_effective_allowlist_follows_config(self, tmp_path):
        """守卫配置到生效名单：生效名单是内置名单与扩展名单的并集（spec 4.3.6）

        扩展名单有两个来源，逗号分隔的函数名与名单文件，可以同时给出。表驱动
        四种配置取值，用编造的 zz_ext_* 名字观察生效名单；内置名单、带限定名的
        调用与序列取值的结论不随配置改变。
        """

        @dataclass(frozen=True)
        class Case:
            """一种配置取值，以及四个候选名字里因此被放行的那些。"""

            name: str
            config: SqlGuardConfig
            allowed: frozenset[str]

        list_file = tmp_path / "extra_allowlist.txt"
        list_file.write_text("# 扩展名单\nzz_ext_file\n\nzz_ext_both\n", encoding="utf-8")
        candidates = ("zz_ext_list", "zz_ext_file", "zz_ext_both", "zz_ext_none")
        cases = [
            Case("扩展名单为空", SqlGuardConfig(), frozenset()),
            Case(
                "只给函数名列表",
                SqlGuardConfig(extra_functions="zz_ext_list, zz_ext_both"),
                frozenset({"ZZ_EXT_LIST", "ZZ_EXT_BOTH"}),
            ),
            Case(
                "只给名单文件",
                SqlGuardConfig(extra_allowlist_file=str(list_file)),
                frozenset({"ZZ_EXT_FILE", "ZZ_EXT_BOTH"}),
            ),
            Case(
                "两者同时给出",
                SqlGuardConfig(
                    extra_functions="zz_ext_list", extra_allowlist_file=str(list_file)
                ),
                frozenset({"ZZ_EXT_LIST", "ZZ_EXT_FILE", "ZZ_EXT_BOTH"}),
            ),
        ]
        for case in cases:
            guard = SqlGuard(gateway=self.gateway, allowlist=load_allowlist(case.config))
            for name in candidates:
                report = guard.analyze(f"SELECT {name}(1) FROM DUAL")
                expected = (
                    GuardReason.OK
                    if name.upper() in case.allowed
                    else GuardReason.DISALLOWED_CALL
                )
                assert report.reason_code is expected, f"{case.name}: {name}"
            # 内置名单不受扩展名单影响
            builtin = guard.analyze("SELECT ABS(-1) FROM DUAL")
            assert builtin.reason_code is GuardReason.OK, case.name

        # 扩展名单里的名字只对不带限定名的调用生效；序列取值照常在名单判定之前被拒
        guard = SqlGuard(
            gateway=self.gateway,
            allowlist=load_allowlist(SqlGuardConfig(extra_functions="zz_ext_list")),
        )
        qualified = guard.analyze("SELECT pkg.zz_ext_list(1) FROM DUAL")
        assert qualified.reason_code is GuardReason.DISALLOWED_CALL
        sequence = guard.analyze("SELECT seq.NEXTVAL FROM DUAL")
        assert sequence.reason_code is GuardReason.SEQUENCE_REFERENCE

    def test_builtin_allowlist_excludes_system_routines(self):
        """随包名单哨兵：系统过程、会改状态的系统函数与包方法被拒，内置的普通函数放行

        哨兵：生成脚本的排除规则被放开（收进 SP_、SF_ 前缀的名字，或把系统函数
        收进内置名单）应红。被拒的名字是必须被拒绝的调用（checklist §6 的输入）。
        """
        guard = SqlGuard(gateway=self.gateway)
        for name in (
            "SP_SET_PARA_VALUE",
            "SF_SET_SYSTEM_PARA_VALUE",
            "SF_SET_SESSION_PARA_VALUE",
            "SET_VAL",
            "SP_TRUNC_TS_FILE",
            "CHECKPOINT",
            "SF_XMLQUERY",
        ):
            report = guard.analyze(f"SELECT {name}(1) FROM DUAL")
            assert report.reason_code is GuardReason.DISALLOWED_CALL, name
            assert report.disallowed_calls == [name], name

        # 包方法带限定名，与名单无关地被拒
        package_call = guard.analyze("SELECT DBMS_OUTPUT.PUT_LINE('x') FROM DUAL")
        assert package_call.reason_code is GuardReason.DISALLOWED_CALL

        # 对照：内置的普通函数放行
        assert guard.analyze("SELECT ABS(-1) FROM DUAL").reason_code is GuardReason.OK

    def test_invalid_allowlist_resources_rejected(self, tmp_path):
        """名单资源非法时加载失败：不静默忽略非法条目，报错指出位置（spec 错误处理表）

        表驱动覆盖守卫配置两个来源的非法取值。SQL_GUARD__EXTRA_FUNCTIONS 是逗号
        分隔的函数名列表，不是名单文件的行格式：没有注释，换行与空项都不是
        合法写法，报错按条目序号定位；名单文件按行号定位，读不了时带路径。
        """
        missing_file = tmp_path / "missing.txt"
        bad_line_file = tmp_path / "bad_line.txt"
        bad_line_file.write_text("zz_a\nnot a name\n", encoding="utf-8")
        duplicated_file = tmp_path / "duplicated.txt"
        duplicated_file.write_text("zz_a\nZZ_A\n", encoding="utf-8")
        bad_encoding_file = tmp_path / "bad_encoding.txt"
        bad_encoding_file.write_bytes(b"zz_a\xffzz_b")

        @dataclass(frozen=True)
        class Case:
            """非法取值表的一行，以及报错里必须出现的定位信息。"""

            name: str
            config: SqlGuardConfig
            located: tuple[str, ...]

        cases = [
            Case(
                "列表里 # 开头的条目",
                SqlGuardConfig(extra_functions="zz_a, #zz_b"),
                ("第 2 项", "#zz_b"),
            ),
            Case(
                "列表用换行分隔",
                SqlGuardConfig(extra_functions="zz_a\nzz_b"),
                ("第 1 项",),
            ),
            Case(
                "列表里的空项",
                SqlGuardConfig(extra_functions="zz_a,,zz_b"),
                ("第 2 项",),
            ),
            Case(
                "列表结尾多余的逗号",
                SqlGuardConfig(extra_functions="zz_a,"),
                ("第 2 项",),
            ),
            Case(
                "列表里带点号的名字",
                SqlGuardConfig(extra_functions="pkg.zz_f"),
                ("第 1 项", "pkg.zz_f"),
            ),
            Case(
                "列表内重复",
                SqlGuardConfig(extra_functions="zz_a, ZZ_A"),
                ("第 2 项", "ZZ_A"),
            ),
            Case(
                "名单文件不存在",
                SqlGuardConfig(extra_allowlist_file=str(missing_file)),
                (str(missing_file),),
            ),
            Case(
                "名单文件路径是目录",
                SqlGuardConfig(extra_allowlist_file=str(tmp_path)),
                (str(tmp_path),),
            ),
            Case(
                "名单文件里不是单个函数名的行",
                SqlGuardConfig(extra_allowlist_file=str(bad_line_file)),
                ("第 2 行", "not a name"),
            ),
            Case(
                "名单文件内重复",
                SqlGuardConfig(extra_allowlist_file=str(duplicated_file)),
                ("第 2 行", "ZZ_A"),
            ),
            Case(
                "名单文件不是 UTF-8 文本",
                SqlGuardConfig(extra_allowlist_file=str(bad_encoding_file)),
                (str(bad_encoding_file),),
            ),
        ]
        for case in cases:
            with pytest.raises(InvalidAllowlistResource) as exc_info:
                load_allowlist(case.config)
            message = str(exc_info.value)
            for fragment in case.located:
                assert fragment in message, (
                    f"{case.name}: 报错没有指出 {fragment!r}：{message}"
                )
