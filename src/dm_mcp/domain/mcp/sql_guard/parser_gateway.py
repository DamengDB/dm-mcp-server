"""解析网关：守卫与 dmparser 共享库之间的唯一接触面（spec 4.3.1）。

职责与顺序：
- 输入检查（可编码性、不可见字符、长度上限）在调用解析器之前完成，不合格的
  输入不触达共享库
- 调用解析器，解析单元只在一次 inspect 的 with 块内持有，离开块即释放
- 有诊断时只带回诊断，不遍历残缺的语法树；没有诊断时用显式栈迭代遍历提取
  判定所需的事实，遍历进入列表容器
- 对 IN/NOT IN 节点按字段补取右侧操作数（共享库的子节点枚举遗漏该字段）
- CONVERT 首位上以类型名形状出现的名字：末段是序列取值的计入序列取值；带
  实参且来源不是内建 SQL 类型时，无法确认是类型名还是调用，记为名单外的调用
- 共享库装载失败与调用异常一律收敛为 ParserUnavailable

进程内调用的取舍与升级条件见 spec 4.3.3。解析库使用进程级的全局上下文，解析
调用经一把进程级的锁串行化（spec 4.3.1「串行化」）：锁不属于任何一个网关实例，
所以进程里有多少个网关实例、守卫实例，都不会有两个解析调用同时进入共享库。
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any

from dm_mcp.domain.mcp.sql_guard import kinds

logger = logging.getLogger(__name__)

# 输入长度上限：16000 字节 UTF-8（spec 4.3.4「输入长度上限」）。它把交给共享库的
# 输入规模封顶，是纵深防御的界，不依赖某个崩溃阈值，数值不随依赖版本变化。
MAX_SQL_BYTES = 16000

# 解析调用的进程级锁（spec 4.3.1「串行化」）。解析库维护进程级的全局上下文，
# 并发进入会访问冲突、损坏原生堆；实例级的锁挡不住多个网关实例
_PARSE_LOCK = threading.Lock()

# 解析入口的契约：返回一个可释放的解析单元。网关在 with 块里持有它，离开块时
# 释放——解析单元用完即显式释放，不依赖对象回收的时机；dmparser 自 0608adc0
# 构建起 ParseUnit 带 __del__，重复释放是空操作，这里的显式释放保留为纵深防御
type _ParseFn = Callable[[str], AbstractContextManager[Any]]


class SqlInvalidText(Exception):
    """输入含 U+FEFF、NUL 字节或无法编码成 UTF-8，未交给解析器（spec 4.3.1 输入检查）"""


class SqlTooLong(Exception):
    """输入的 UTF-8 字节数超过 MAX_SQL_BYTES，未交给解析器（spec 4.3.4）"""


class ParserUnavailable(Exception):
    """共享库装载失败或解析调用抛出异常（spec 4.3.1「异常收敛」）"""


@dataclass
class SqlDiagnostic:
    """一条解析诊断：输入中的字节偏移与解析器给出的消息（spec 数据模型）"""

    offset: int
    message: str


@dataclass
class SqlAnalysis:
    """解析网关的事实提取结果，供判定策略消费（spec 数据模型）"""

    top_level_kinds: list[int]  # 顶层语句的整数 kind
    present_kinds: set[int]  # 遍历中出现过的全部整数 kind
    function_calls: list[str]  # 全部函数调用名，按出现顺序去重
    qualified_calls: dict[str, int]  # 带限定名的调用名及其出现次数
    sequence_refs: dict[str, int]  # 序列取值名及其出现次数
    mixed_case_calls: list[str]  # 带引号且引号内文本不是全大写的调用名，按出现顺序去重
    type_name_shaped_calls: list[str]  # CONVERT 首位上带实参、来源不是内建 SQL 类型的名字，按名单外的调用处理
    diagnostics: list[SqlDiagnostic]

    @classmethod
    def with_diagnostics(cls, diagnostics: list[SqlDiagnostic]) -> SqlAnalysis:
        """只带诊断、其余事实为空的结果；没有诊断的输入在此基础上补齐事实。"""
        return cls(
            top_level_kinds=[],
            present_kinds=set(),
            function_calls=[],
            qualified_calls={},
            sequence_refs={},
            mixed_case_calls=[],
            type_name_shaped_calls=[],
            diagnostics=diagnostics,
        )


@dataclass(frozen=True)
class _KindTable:
    """遍历用的整数 kind 表。名字到整数的解析经 resolve_kind_values 这一个入口。"""

    in_kinds: frozenset[int]
    in_rhs_field: int
    func_path: int
    pivot_agg_item: int
    func_name_slot: int
    func_prefix_list_slot: int
    delimited_marker: int
    column_path: int
    convert_expr: int
    convert_head_type_name: int
    type_name_segments_slot: int
    type_name_modifiers_slot: int
    type_name_origin_slot: int
    builtin_sql_type_origin: int

    @classmethod
    def resolve(cls) -> _KindTable:
        """按名字取遍历用的整数 kind（spec 4.2.2）。

        代码里不出现 kind 的整数字面量；读取节点的整数 kind 一律经 Cursor.raw.kind。
        """
        values = resolve_kind_values(kinds.TRAVERSAL_KIND_NAMES)

        def value(name: str) -> int:
            return values[name]

        return cls(
            in_kinds=frozenset(value(name) for name in kinds.IN_KIND_NAMES),
            in_rhs_field=value(kinds.IN_RHS_FIELD_KIND_NAME),
            func_path=value(kinds.FUNC_PATH_KIND_NAME),
            pivot_agg_item=value(kinds.PIVOT_AGG_ITEM_KIND_NAME),
            func_name_slot=value(kinds.FUNC_NAME_SLOT_KIND_NAME),
            func_prefix_list_slot=value(kinds.FUNC_PREFIX_LIST_SLOT_KIND_NAME),
            delimited_marker=value(kinds.DELIMITED_MARKER_KIND_NAME),
            column_path=value(kinds.COLUMN_PATH_KIND_NAME),
            convert_expr=value(kinds.CONVERT_EXPR_KIND_NAME),
            convert_head_type_name=value(kinds.CONVERT_HEAD_TYPE_NAME_KIND_NAME),
            type_name_segments_slot=value(kinds.TYPE_NAME_SEGMENTS_SLOT_KIND_NAME),
            type_name_modifiers_slot=value(kinds.TYPE_NAME_MODIFIERS_SLOT_KIND_NAME),
            type_name_origin_slot=value(kinds.TYPE_NAME_ORIGIN_SLOT_KIND_NAME),
            builtin_sql_type_origin=value(kinds.BUILTIN_SQL_TYPE_ORIGIN_KIND_NAME),
        )


def resolve_kind_values(kind_names: Iterable[str]) -> dict[str, int]:
    """把 kind 名字解析成整数 kind，返回名字到整数的映射（spec 4.2.2）。

    守卫里名字到整数的唯一解析入口：kinds 模块只保存名字，遍历用的名字表与
    判定用的名字表都经这里解析——本模块是守卫与共享库之间的唯一接触面。装载
    失败或依赖升级导致的名字漂移按解析器不可用收敛，不抛出共享库自身的异常。
    """
    try:
        import dmparser  # 延迟导入：装载失败按 ParserUnavailable 收敛，而非导入期失败

        cursor_kind = dmparser.CursorKind
        return {name: int(getattr(cursor_kind, name).value) for name in kind_names}
    except Exception as exc:
        # 与 inspect 的收敛口径一致：这里是外部共享库的边界（spec 4.3.1）
        logger.error("kind 名字解析失败：%s: %s", type(exc).__name__, exc)
        raise ParserUnavailable(f"解析器不可用：{type(exc).__name__}: {exc}") from exc


def _default_parse(sql_text: str) -> Any:
    """真实解析入口。延迟导入绑定，让「依赖未安装」同样表现为首次调用时的
    ParserUnavailable，而不是模块导入期失败（spec 错误处理表）。"""
    import dmparser

    return dmparser.parse(sql_text)


class ParserGateway:
    """解析网关（spec 4.3.1）。

    `parse` 参数供测试注入替身，默认使用真实绑定；解析调用经进程级锁串行化。
    """

    def __init__(self, parse: _ParseFn | None = None) -> None:
        self._parse = parse if parse is not None else _default_parse
        self._kind_table: _KindTable | None = None

    def inspect(self, sql_text: str) -> SqlAnalysis:
        """解析一段 SQL 并返回事实提取结果。

        输入含 U+FEFF、NUL 字节或无法编码成 UTF-8 时抛 `SqlInvalidText`；
        UTF-8 字节数超过上限时抛 `SqlTooLong`；两类输入检查都不触达解析器。
        共享库装载失败或调用抛出异常时抛 `ParserUnavailable`。
        """
        try:
            encoded = sql_text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise SqlInvalidText("输入含无法编码成 UTF-8 的字符") from exc
        if "\ufeff" in sql_text or "\x00" in sql_text:
            raise SqlInvalidText("输入含字节顺序标记（U+FEFF）或 NUL 字节")
        if len(encoded) > MAX_SQL_BYTES:
            raise SqlTooLong(f"输入共 {len(encoded)} 字节，超过上限 {MAX_SQL_BYTES}")

        # 遍历用的 kind 表只读枚举值，不触达解析器的全局上下文；它的失败由
        # 名字解析入口自己收敛并记录，不进入下面针对解析调用的收敛
        kind_table = self._resolve_kinds()
        try:
            with _PARSE_LOCK:
                # 解析单元随 with 块释放，正常返回与遍历中途出错两条路径都一样；
                # 用完即显式释放，不依赖对象回收的时机；dmparser 自 0608adc0 构建
                # 起 ParseUnit 带 __del__，重复释放是空操作，显式释放保留为纵深防御
                with self._parse(sql_text) as unit:
                    return _collect_facts(unit, kind_table)
        except Exception as exc:
            # 守卫里唯一捕获宽泛异常的位置：这里是外部共享库的边界（spec 4.3.1），
            # 共享库的缺陷不可知，任何异常都按解析器不可用收敛并记录错误日志。
            logger.error("解析器调用失败：%s: %s", type(exc).__name__, exc)
            raise ParserUnavailable(f"解析器不可用：{type(exc).__name__}: {exc}") from exc

    def _resolve_kinds(self) -> _KindTable:
        """首次解析时解析 kind 名字表并缓存到实例上。"""
        if self._kind_table is None:
            self._kind_table = _KindTable.resolve()
        return self._kind_table


def _collect_facts(unit: Any, kind_table: _KindTable) -> SqlAnalysis:
    """遍历解析单元提取事实（spec 4.3.1「遍历」「事实」）。

    有诊断时不遍历：解析器出错时留下的树是残缺的，其中的语句、调用与序列
    取值不代表这段输入，遍历它还可能遇到缺字段的节点。

    显式栈的迭代遍历，子节点倒序入栈使访问顺序与文档顺序一致；深树不会消耗
    Python 递归栈。共享库的子节点枚举已含列表容器的全部元素，遍历不区分容器
    与普通节点。
    """
    diagnostics = [
        SqlDiagnostic(offset=int(diagnostic.location.offset), message=diagnostic.message)
        for diagnostic in unit.diagnostics
    ]
    analysis = SqlAnalysis.with_diagnostics(diagnostics)
    if analysis.diagnostics:
        return analysis
    analysis.top_level_kinds.extend(
        statement.raw.kind for statement in unit.root.children
    )
    stack: list[Any] = list(reversed(unit.root.children))
    while stack:
        cursor = stack.pop()
        kind = cursor.raw.kind  # 读取整数 kind 的唯一写法（spec 4.2.2）
        analysis.present_kinds.add(kind)
        if kind in kind_table.in_kinds:
            _push_in_rhs(cursor, kind_table, stack)
        if kind == kind_table.func_path:
            _record_func_path_call(cursor, kind_table, analysis)
        elif kind == kind_table.pivot_agg_item:
            _record_pivot_call(cursor, kind_table, analysis)
        elif kind == kind_table.convert_expr:
            _record_convert_head(cursor, kind_table, analysis)
        elif kind == kind_table.column_path:
            _record_sequence_ref(cursor.spelling, analysis)
        stack.extend(reversed(cursor.children))
    return analysis


def _push_in_rhs(cursor: Any, kind_table: _KindTable, stack: list[Any]) -> None:
    """按字段补取 IN/NOT IN 的右侧操作数（spec 4.3.1；字段枚举的遗漏见 spec 4.2.3 H1）。

    取到空游标就跳过。将来共享库把该字段纳入子节点枚举时，同一子树会被访问
    两次，事实按名字去重，结论不变。
    """
    rhs = cursor.child_by_kind(kind_table.in_rhs_field)
    if not rhs.is_null:
        stack.append(rhs)


def _read_segment(segment: Any, kind_table: _KindTable) -> tuple[str, bool]:
    """读一个名字段，返回（段文本, 是否带引号）。

    带引号的段有 DM_OPT_DELIMITED 子节点，节点自身的文本是引号内的原文
    （spec 4.3.2「带引号的调用名」）。
    """
    quoted = any(
        child.raw.kind == kind_table.delimited_marker for child in segment.children
    )
    return segment.spelling, quoted


def _record_call_name(segments: list[tuple[str, bool]], analysis: SqlAnalysis) -> str:
    """把（段文本, 是否带引号）序列记入调用事实，三种调用形状共用，返回调用名。

    调用名用点号连接并按出现顺序去重；带限定名（段数大于 1）的调用按名字计数；
    任一段带引号且引号内文本不是全大写时，调用名同时记入 mixed_case_calls
    （spec 4.3.1「事实」、4.3.2「带引号的调用名」）。
    """
    name = ".".join(text for text, _quoted in segments)
    if name not in analysis.function_calls:
        analysis.function_calls.append(name)
    if len(segments) > 1:
        analysis.qualified_calls[name] = analysis.qualified_calls.get(name, 0) + 1
    if any(quoted and text != text.upper() for text, quoted in segments):
        if name not in analysis.mixed_case_calls:
            analysis.mixed_case_calls.append(name)
    return name


def _record_func_path_call(
    cursor: Any, kind_table: _KindTable, analysis: SqlAnalysis
) -> None:
    """提取普通调用的名字：限定名段加名字段，由外到内，点号连接（spec 4.3.1）。"""
    segments: list[tuple[str, bool]] = []
    prefix_list = cursor.child_by_kind(kind_table.func_prefix_list_slot)
    if not prefix_list.is_null:
        segments.extend(
            _read_segment(segment, kind_table) for segment in prefix_list.children
        )
    name_node = cursor.child_by_kind(kind_table.func_name_slot)
    if name_node.is_null:
        # 读不到被调用的名字，就无法确认它在名单内。抛出后按解析器不可用收敛、
        # 判定拒绝（失败即拒绝），不把它当成没有调用
        raise ValueError("调用节点没有名字段")
    segments.append(_read_segment(name_node, kind_table))
    _record_call_name(segments, analysis)


def _record_pivot_call(
    cursor: Any, kind_table: _KindTable, analysis: SqlAnalysis
) -> None:
    """提取 PIVOT 聚合位置上的调用名（spec 4.3.1「调用的形状」）。

    该位置不产生 FUNC_PATH 节点：第一个子节点是名字列表（段由外到内，带引号的
    段同样有 DM_OPT_DELIMITED 子节点），其余子节点是聚合实参、别名与修饰符，
    实参里的普通调用由遍历照常提取。
    """
    children = cursor.children
    segments = (
        [_read_segment(segment, kind_table) for segment in children[0].children]
        if children
        else []
    )
    if not segments:
        # 聚合项没有名字列表，或列表为空：同普通调用缺名字段一样处理
        raise ValueError("PIVOT 聚合项没有名字列表")
    _record_call_name(segments, analysis)


def _record_convert_head(
    cursor: Any, kind_table: _KindTable, analysis: SqlAnalysis
) -> None:
    """提取 CONVERT 首位上以类型名形状出现的序列取值与调用（spec 4.3.1「CONVERT 首位的名字」）。

    这一位被解析成类型名节点，既不产生列引用节点，也不产生调用节点；实例参数
    ENABLE_CS_CVT=1 时这一位是表达式。按顺序判定：

    - 名字末段大写后是 NEXTVAL 或 CURRVAL：计入序列取值。这一位不产生列引用
      节点，带引号的写法文本层也看不到，所以不论有无实参、有无引号都计入。
    - 没有实参（类型名或列引用），或来源是内建 SQL 类型（VARCHAR(10) 这类带
      长度的内建类型）：不是调用，到此为止。
    - 其余（名字带实参、来源不是内建 SQL 类型）：无法确认它是类型名还是调用，
      记入调用名（带限定名的按名字计数），并标为名单外；这类名字在判定表第
      12 步就被拒绝，不会走到与文本层对账的第 13 步。
    """
    type_name = cursor.child_by_kind(kind_table.convert_head_type_name)
    if type_name.is_null:
        # 读不到首位的名字，就无法确认这一位是什么：同缺名字段的调用节点一样处理
        raise ValueError("CONVERT 表达式没有类型名节点")
    segments_node = type_name.child_by_kind(kind_table.type_name_segments_slot)
    segments = (
        []
        if segments_node.is_null
        else [_read_segment(segment, kind_table) for segment in segments_node.children]
    )
    if not segments:
        raise ValueError("CONVERT 首位的类型名没有名字段")
    _record_sequence_ref(segments[-1][0], analysis)
    modifiers = type_name.child_by_kind(kind_table.type_name_modifiers_slot)
    if modifiers.is_null:
        return
    origin = type_name.child_by_kind(kind_table.type_name_origin_slot)
    if not origin.is_null and origin.raw.kind == kind_table.builtin_sql_type_origin:
        return
    name = _record_call_name(segments, analysis)
    if name not in analysis.type_name_shaped_calls:
        analysis.type_name_shaped_calls.append(name)


def _record_sequence_ref(name: str, analysis: SqlAnalysis) -> None:
    """记录序列取值：名字末段大写后是 NEXTVAL/CURRVAL（spec 4.3.2「序列取值」）。

    列引用节点（节点自身文本是路径末段）与 CONVERT 首位的类型名（名字段的末段）
    共用。
    """
    upper = name.upper()
    if upper in kinds.SEQUENCE_PSEUDO_COLUMNS:
        analysis.sequence_refs[upper] = analysis.sequence_refs.get(upper, 0) + 1


__all__ = [
    "MAX_SQL_BYTES",
    "ParserGateway",
    "ParserUnavailable",
    "SqlAnalysis",
    "SqlDiagnostic",
    "SqlInvalidText",
    "SqlTooLong",
    "resolve_kind_values",
]
