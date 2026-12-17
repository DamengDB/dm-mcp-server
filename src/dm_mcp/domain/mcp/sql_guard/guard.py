"""判定策略：只读判定表与风险报告（spec 4.3.2、4.3.7）。

守卫回答一个问题：这条 SQL 能不能作为只读查询放行。判定顺序固定（spec 4.3.2
的判定表），第一个不满足的条件决定原因码；失败即拒绝是唯一策略，判定路径上
没有降级开关。判定依据全部来自解析网关的事实与允许名单，关键词匹配与正则
复核已被整体删除（spec 删除清单）。
"""

from __future__ import annotations

import enum
from collections.abc import Collection
from dataclasses import dataclass

from dm_mcp.domain.mcp.sql_guard import kinds, text_audit
from dm_mcp.domain.mcp.sql_guard.builtin_functions import load_allowlist
from dm_mcp.domain.mcp.sql_guard.parser_gateway import (
    ParserGateway,
    ParserUnavailable,
    SqlAnalysis,
    SqlDiagnostic,
    SqlInvalidText,
    SqlTooLong,
    resolve_kind_values,
)
from dm_mcp.domain.mcp.sql_guard.text_audit import TextFacts


class RiskLevel(str, enum.Enum):
    """风险等级：判定只有放行与拒绝两种结果（spec 删除清单：MEDIUM/HIGH 取消）"""

    LOW = "LOW"
    BLOCK = "BLOCK"


class GuardReason(str, enum.Enum):
    """判定原因码（spec 4.3.2 判定表与数据模型）"""

    OK = "OK"
    EMPTY = "EMPTY"
    TOO_LONG = "TOO_LONG"
    PARSER_FAILURE = "PARSER_FAILURE"
    SYNTAX_ERROR = "SYNTAX_ERROR"
    MULTI_STATEMENT = "MULTI_STATEMENT"
    NOT_QUERY = "NOT_QUERY"
    LOCKING_CLAUSE = "LOCKING_CLAUSE"
    SELECT_INTO = "SELECT_INTO"
    SEQUENCE_REFERENCE = "SEQUENCE_REFERENCE"
    DISALLOWED_CALL = "DISALLOWED_CALL"
    # 文本层复核的拒绝原因码（spec 4.3.5 判定表第 13 步），随复核接入生效
    TRAVERSAL_GAP = "TRAVERSAL_GAP"


# 顶层语句 kind 到报告 statement_type 取值的映射（spec 4.3.7：SELECT、
# SET_OPERATION、SET_OP_PAREN_WRAP，未能确定时为空字符串）
_STATEMENT_TYPE_BY_KIND_NAME = {
    "DM_STMT_SELECT": "SELECT",
    "DM_STMT_SET_OPERATION": "SET_OPERATION",
    "DM_CLAUSE_SET_OP_PAREN_WRAP": "SET_OP_PAREN_WRAP",
}

# 哨兵：statement_type 的取值集合与查询类 kind 集合必须同源（spec 4.3.2「查询类
# 语句」、4.3.7），漂移应红
assert set(_STATEMENT_TYPE_BY_KIND_NAME) == set(kinds.QUERY_KIND_NAMES)


@dataclass
class _JudgeKindTable:
    """判定用的整数 kind 表。名字到整数的解析经 parser_gateway 的单一入口。"""

    query: frozenset[int]  # 查询类顶层语句（判定表第 8 步）
    statement_type: dict[int, str]  # 查询类 kind 到报告 statement_type 的映射
    locking: frozenset[int]  # 行锁子句（判定表第 9 步）
    into: frozenset[int]  # SELECT INTO（判定表第 10 步）
    with_function_def: frozenset[int]  # WITH FUNCTION 定义节点（判定表第 12 步）

    @classmethod
    def resolve(cls) -> _JudgeKindTable:
        """按名字取判定用的整数 kind（spec 4.2.2）：全部名字经一次解析得到。

        代码里不出现 kind 的整数字面量；解析失败（装载失败或依赖升级的名字
        漂移）按 ParserUnavailable 抛出，由 analyze 映射成 PARSER_FAILURE。
        """
        values = resolve_kind_values(kinds.JUDGE_KIND_NAMES)
        return cls(
            query=frozenset(values[name] for name in kinds.QUERY_KIND_NAMES),
            statement_type={
                values[name]: label
                for name, label in _STATEMENT_TYPE_BY_KIND_NAME.items()
            },
            locking=frozenset(values[name] for name in kinds.LOCKING_KIND_NAMES),
            into=frozenset(values[name] for name in kinds.INTO_KIND_NAMES),
            with_function_def=frozenset(
                values[name] for name in (kinds.WITH_FUNCTION_DEF_KIND_NAME,)
            ),
        )


def _traversal_gap_names(text_facts: TextFacts, analysis: SqlAnalysis) -> list[str]:
    """文本层比语法树多出来的限定调用与序列取值名字（判定表第 13 步）。

    逐名字比较出现次数：文本层看到的次数多于语法树报告的次数，多出来的那批
    出现没有进入语法树，名字进入结果（按文本层记账的先后顺序）。次数不多于
    语法树的名字不算盲区——语法树看到更多只说明引号等形态文本层不记账。
    """
    extra: list[str] = []
    for name, count in text_facts.qualified_calls.items():
        if count > analysis.qualified_calls.get(name, 0):
            extra.append(name)
    for name, count in text_facts.sequence_refs.items():
        if count > analysis.sequence_refs.get(name, 0):
            extra.append(name)
    return extra


@dataclass
class SqlRiskReport:
    """只读判定报告（spec 数据模型的 10 个字段）"""

    risk_level: RiskLevel
    reason_code: GuardReason
    reason: str  # 给人读的中文说明
    statement_type: str  # SELECT | SET_OPERATION | SET_OP_PAREN_WRAP | ""
    is_select: bool
    has_for_update: bool
    function_calls: list[str]
    disallowed_calls: list[str]
    sequence_refs: list[str]
    diagnostics: list[SqlDiagnostic]


class SqlGuard:
    """只读 SQL 守卫（spec 4.3.2、4.3.7）。

    解析网关与允许名单通过构造函数注入，默认值是真实实现（spec 4.3.7「调用
    形态」）；判定策略由此可以在不载入共享库的情况下被测试。analyze 不向
    调用方抛出异常（spec API 契约），共享库的异常在网关收敛。
    """

    def __init__(
        self,
        gateway: ParserGateway | None = None,
        allowlist: Collection[str] | None = None,
    ) -> None:
        self._gateway = gateway if gateway is not None else ParserGateway()
        # 名单统一按大写名字匹配（spec 4.3.6「机制」）；缺省读随包资源
        self._allowlist = (
            frozenset(name.upper() for name in allowlist)
            if allowlist is not None
            else load_allowlist()
        )
        self._kind_table: _JudgeKindTable | None = None

    def analyze(self, sql_text: str) -> SqlRiskReport:
        """按判定表给出一分报告。判定顺序见各步注释（spec 4.3.2）。"""
        # 第 1 步：输入为空或全是空白，在调用解析器之前就能判定
        if not sql_text.strip():
            return self._report(None, None, GuardReason.EMPTY, "输入为空或全是空白")

        # 第 2-4 步：网关的输入检查与解析器可用性，异常映射成原因码
        try:
            analysis = self._gateway.inspect(sql_text)
        except SqlInvalidText:
            return self._report(
                None,
                None,
                GuardReason.SYNTAX_ERROR,
                "输入含字节顺序标记（U+FEFF）、NUL 字节或无法编码成 UTF-8 的字符",
            )
        except SqlTooLong as exc:
            # 网关的消息已含输入字节数与上限数值（spec 错误处理表）
            return self._report(None, None, GuardReason.TOO_LONG, str(exc))
        except ParserUnavailable as exc:
            return self._report(None, None, GuardReason.PARSER_FAILURE, self._parser_failure_reason(exc))

        # 判定用的 kind 表首判时解析并缓存；解析失败同样按第 4 步的
        # PARSER_FAILURE 处理（解析器不可用时无法完成任何判定）
        try:
            kind_table = self._resolve_kind_table()
        except ParserUnavailable as exc:
            return self._report(None, None, GuardReason.PARSER_FAILURE, self._parser_failure_reason(exc))

        # 第 5 步：任何诊断（语法错误、非法字符、未闭合注释、不支持的语法与语句）
        if analysis.diagnostics:
            first = analysis.diagnostics[0]
            return self._report(
                kind_table,
                analysis,
                GuardReason.SYNTAX_ERROR,
                f"SQL 解析失败（字节偏移 {first.offset}）：{first.message}",
            )
        # 第 6 步：顶层语句数为 0。现有解析器对零条语句的输入总是给出诊断，
        # 这一分支是防御，只能经替身网关到达
        if not analysis.top_level_kinds:
            return self._report(
                kind_table, analysis, GuardReason.EMPTY, "输入没有产生任何可执行的语句"
            )
        # 第 7 步：顶层语句数大于 1。一条语句带尾分号不产生第二条顶层语句
        # （spec 4.3.2「多语句与分号」）
        if len(analysis.top_level_kinds) > 1:
            return self._report(
                kind_table,
                analysis,
                GuardReason.MULTI_STATEMENT,
                f"包含 {len(analysis.top_level_kinds)} 条语句，只允许单条查询",
            )
        # 第 8 步：顶层语句的 kind 不属于查询类（EXPLAIN SELECT 同样在此拒绝）
        if analysis.top_level_kinds[0] not in kind_table.query:
            return self._report(
                kind_table, analysis, GuardReason.NOT_QUERY, "顶层语句不是查询类语句"
            )
        # 第 9 步：语法树含行锁子句节点（FOR UPDATE 全部组合；spec 4.3.2「行锁子句」）
        if analysis.present_kinds & kind_table.locking:
            return self._report(
                kind_table,
                analysis,
                GuardReason.LOCKING_CLAUSE,
                "包含行锁子句（FOR UPDATE / NOWAIT / WAIT / SKIP LOCKED 等）",
            )
        # 第 10 步：语法树含 SELECT INTO 节点
        if analysis.present_kinds & kind_table.into:
            return self._report(
                kind_table, analysis, GuardReason.SELECT_INTO, "包含 SELECT INTO 子句"
            )
        # 第 11 步：语法树含序列取值（NEXTVAL / CURRVAL；spec 4.3.2「序列取值」）
        if analysis.sequence_refs:
            return self._report(
                kind_table,
                analysis,
                GuardReason.SEQUENCE_REFERENCE,
                "包含序列取值：" + "、".join(analysis.sequence_refs),
            )
        # 第 12 步：名单之外的函数调用，或语法树含 WITH FUNCTION 定义节点。
        # 定义正文不进入语法树（spec 4.3.2「函数调用」），所以不靠调用名识别它
        disallowed_calls = self._disallowed_calls(analysis)
        if kind_table.with_function_def & analysis.present_kinds:
            return self._report(
                kind_table,
                analysis,
                GuardReason.DISALLOWED_CALL,
                "包含 WITH FUNCTION 定义的函数，定义正文不可见，一律拒绝",
                disallowed_calls=disallowed_calls,
            )
        if disallowed_calls:
            return self._report(
                kind_table,
                analysis,
                GuardReason.DISALLOWED_CALL,
                "调用不在允许名单内的函数：" + "、".join(disallowed_calls),
                disallowed_calls=disallowed_calls,
            )
        # 第 13 步：文本层复核（spec 4.3.5）。文本层看到的某个限定调用或序列
        # 取值的次数多于语法树报告的次数，说明有出现没有进入语法树（遍历盲区）
        gap_names = _traversal_gap_names(text_audit.collect_text_facts(sql_text), analysis)
        if gap_names:
            return self._report(
                kind_table,
                analysis,
                GuardReason.TRAVERSAL_GAP,
                "文本层复核发现语法树未报告的限定调用或序列取值：" + "、".join(gap_names),
            )
        # 第 14 步：以上都不成立，放行
        return self._report(kind_table, analysis, GuardReason.OK, "只读查询")

    def _resolve_kind_table(self) -> _JudgeKindTable:
        """首次判定时解析判定用 kind 表并缓存到实例上。"""
        if self._kind_table is None:
            self._kind_table = _JudgeKindTable.resolve()
        return self._kind_table

    def _disallowed_calls(self, analysis: SqlAnalysis) -> list[str]:
        """允许名单之外的调用名，按出现顺序（spec 4.3.2「函数调用」）。

        匹配规则：没有限定名段并且名字大写后在名单里才算名单内；带限定名的
        调用（包方法、其它模式下的函数）、引号内文本不是全大写的调用，以及
        CONVERT 首位上带实参且来源不是内建 SQL 类型的名字，一律算名单外
        （spec 4.3.2「已知边界」）。
        """
        type_name_shaped = set(analysis.type_name_shaped_calls)
        return [
            name
            for name in analysis.function_calls
            if name in analysis.qualified_calls
            or name in analysis.mixed_case_calls
            or name in type_name_shaped
            or name.upper() not in self._allowlist
        ]

    @staticmethod
    def _parser_failure_reason(exc: ParserUnavailable) -> str:
        """PARSER_FAILURE 的给人读说明（spec 错误处理表：原因说明指出解析器不可用）"""
        return f"解析器不可用，无法判定输入是否只读（{exc}）"

    def _report(
        self,
        kind_table: _JudgeKindTable | None,
        analysis: SqlAnalysis | None,
        reason_code: GuardReason,
        reason: str,
        disallowed_calls: list[str] | None = None,
    ) -> SqlRiskReport:
        """构造报告。analysis 未及（早于解析的拒绝）时事实字段为空。

        statement_type/is_select 只在顶层恰好一条语句且其 kind 属查询类时
        确定；多语句、非查询类与解析失败的输入「未能确定」，按契约给空
        字符串与假（spec 4.3.7 输出字段表）。
        """
        statement_type = ""
        is_select = False
        has_for_update = False
        function_calls: list[str] = []
        sequence_refs: list[str] = []
        diagnostics: list[SqlDiagnostic] = []
        if analysis is not None:
            diagnostics = analysis.diagnostics
            # 有诊断的输入按判定表第 5 步在语句数判定之前截断，解析器留下的
            # 部分树不可作为顶层语句、调用与序列事实的报告依据
            if kind_table is not None and not analysis.diagnostics:
                has_for_update = bool(analysis.present_kinds & kind_table.locking)
                function_calls = analysis.function_calls
                sequence_refs = list(analysis.sequence_refs)
                if (
                    len(analysis.top_level_kinds) == 1
                    and analysis.top_level_kinds[0] in kind_table.statement_type
                ):
                    statement_type = kind_table.statement_type[
                        analysis.top_level_kinds[0]
                    ]
                    is_select = True
        return SqlRiskReport(
            risk_level=RiskLevel.LOW if reason_code is GuardReason.OK else RiskLevel.BLOCK,
            reason_code=reason_code,
            reason=reason,
            statement_type=statement_type,
            is_select=is_select,
            has_for_update=has_for_update,
            function_calls=function_calls,
            disallowed_calls=disallowed_calls if disallowed_calls is not None else [],
            sequence_refs=sequence_refs,
            diagnostics=diagnostics,
        )


__all__ = [
    "GuardReason",
    "RiskLevel",
    "SqlGuard",
    "SqlRiskReport",
]
