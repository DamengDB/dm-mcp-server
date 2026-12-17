"""文本层复核：SQL 原文的线性扫描（spec 4.3.5）。

语法树遍历可能看不见某些位置，本模块从 SQL 原文独立再记一本账，用来发现
遍历没有报告的事实。只识别四类记号——行注释、块注释、字符串常量、带引号的
标识符——其余内容只看名字、点号与左括号，产出两项事实：

- 带限定名的调用：点号连接的名字后面紧跟左括号，按名字计数；
- 序列取值：NEXTVAL 与 CURRVAL 两个词的出现次数。

带引号的调用名不在这两项事实里（引号信息读自语法树，spec 4.3.2）；识别带
引号的标识符只是为了不在引号内部误认调用与序列名。两项排除规则出自 spec
4.3.5：Oracle 外连接标记 列(+) 与 列(-) 不算调用；类型位上的限定名不算调用，
指紧跟在 AS 之后的。CAST( 与 CONVERT( 括号内首位是待转换的表达式，那里的
调用是真实调用，不在排除之列。

本模块只被判定策略调用，不调用解析器，不做任何 I/O；对「名字后接左括号」
做通用计数复核的做法已被 spec 否决，这里只做两项精确信号。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from dm_mcp.domain.mcp.sql_guard import kinds

# 类型位排除规则的 AS 关键字：紧跟其后的点号名字链是类型名，不算调用
# （spec 4.3.5 排除规则；是这一条规则需要的单个词，不是关键字表）
_AS_KEYWORD = "AS"


@dataclass
class TextFacts:
    """文本层复核的两项事实（spec 数据模型 TextFacts）"""

    qualified_calls: dict[str, int] = field(default_factory=dict)
    # 带限定名的调用名及其出现次数
    sequence_refs: dict[str, int] = field(default_factory=dict)
    # NEXTVAL 与 CURRVAL 的出现次数


def collect_text_facts(sql_text: str) -> TextFacts:
    """对 SQL 原文做一次线性扫描，返回两项事实（spec 4.3.5「做法」）。"""
    return _TextScanner().scan(sql_text)


class _TextScanner:
    """单趟扫描 SQL 原文的状态机。

    空白与注释只是词法分隔，不改变任何状态：点号名字链可以跨过它们延续，
    AS 与类型名之间也可以隔着它们。链在遇到其它有意义的记号时结束。
    """

    def __init__(self) -> None:
        self.facts = TextFacts()
        self._reset()

    def _reset(self) -> None:
        """当前名字链结束：链、点号状态与类型位的等待全部清空。"""
        self._chain: list[str] = []  # 正在积累的点号名字链；空表示当前没有链
        self._after_dot = False  # 链末段之后是否紧跟点号（下一个名字并入链）
        self._as_ahead = False  # 刚见过 AS，等待其后首条名字链（类型位）
        self._in_type_position = False  # 当前链是否处于类型位，链完成时不计为调用

    def scan(self, sql_text: str) -> TextFacts:
        """扫描整段原文。注释、字符串与带引号的标识符整段消耗；未闭合的引号
        消耗到末尾——解析器对未闭合记号给出诊断，判定在第 5 步已经拒绝，扫描
        结果不会被消费。
        """
        i, n = 0, len(sql_text)
        while i < n:
            ch = sql_text[i]
            if ch.isspace():
                i += 1
            elif ch == "-" and sql_text.startswith("--", i):
                end = sql_text.find("\n", i)
                i = n if end == -1 else end + 1
            elif ch == "/" and sql_text.startswith("/*", i):
                end = sql_text.find("*/", i + 2)
                i = n if end == -1 else end + 2
            elif ch == "'" or ch == '"':
                i = _skip_doubled_quote(sql_text, i, ch)
                self._reset()
            elif _is_name_char(ch):
                start = i
                while i < n and _is_name_char(sql_text[i]):
                    i += 1
                self._read_name(sql_text[start:i])
            else:
                if ch == ".":
                    self._read_dot()
                elif ch == "(":
                    self._read_open_paren(sql_text, i + 1)
                else:
                    self._reset()
                i += 1
        return self.facts

    def _read_name(self, word: str) -> None:
        """读入一个名字：并入当前链，或开始一条新链。"""
        upper = word.upper()
        if upper in kinds.SEQUENCE_PSEUDO_COLUMNS:
            self.facts.sequence_refs[upper] = self.facts.sequence_refs.get(upper, 0) + 1
        if self._chain and self._after_dot:
            self._chain.append(word)  # 点号之后的段并入当前链，成为新的链末段
            self._after_dot = False
            return
        # 新链的起点。AS 的类型位等待作用于这条链，并到此为止
        self._chain = [word]
        self._in_type_position = self._as_ahead
        self._after_dot, self._as_ahead = False, False
        if upper == _AS_KEYWORD:
            self._as_ahead = True  # 其后的首条名字链是类型位（spec 4.3.5 排除规则）

    def _read_dot(self) -> None:
        """读到点号：链末段之后紧跟点号时，下一个名字并入链。"""
        self._after_dot = bool(self._chain)

    def _read_open_paren(self, sql_text: str, after: int) -> None:
        """读到左括号：在这里判定它前面的名字链是不是一次限定调用。

        链多于一段、括号之前紧跟的不是点号、链不在类型位、括号里不是外连接
        标记，四项都成立才计数。
        """
        is_qualified_call = (
            len(self._chain) > 1
            and not self._after_dot
            and not self._in_type_position
            and not _is_outer_join_marker(sql_text, after)
        )
        if is_qualified_call:
            name = ".".join(self._chain)
            self.facts.qualified_calls[name] = self.facts.qualified_calls.get(name, 0) + 1
        self._reset()


def _is_name_char(ch: str) -> bool:
    """名字字符：字母与数字（含非 ASCII，达梦允许中文标识符）与标识符续字符
    下划线、$、#。名字边界的偏差只改变计数范围：识别不到的名字让文本层比
    语法树更少（宁可漏检），不会把语法树没有的出现多记出来。"""
    return ch.isalnum() or ch in "_$#"


def _skip_doubled_quote(sql_text: str, start: int, quote: str) -> int:
    """跳过引号包裹的记号（字符串常量或带引号的标识符），返回结束后的下标。

    引号内的同款引号写成两个连续引号转义（DM 的 '' 与 "" 口径）。
    """
    i = start + 1
    n = len(sql_text)
    while i < n:
        if sql_text[i] == quote:
            if i + 1 < n and sql_text[i + 1] == quote:
                i += 2
                continue
            return i + 1
        i += 1
    return n


def _is_outer_join_marker(sql_text: str, start: int) -> bool:
    """左括号之后是否是 Oracle 外连接标记 (+) / (-)（spec 4.3.5 排除规则）。

    跳过空白后依次出现 + 或 - 与 ) 才算；其余情况按普通左括号处理。
    """
    i, n = start, len(sql_text)
    while i < n and sql_text[i].isspace():
        i += 1
    if i >= n or sql_text[i] not in "+-":
        return False
    i += 1
    while i < n and sql_text[i].isspace():
        i += 1
    return i < n and sql_text[i] == ")"


__all__ = [
    "TextFacts",
    "collect_text_facts",
]
