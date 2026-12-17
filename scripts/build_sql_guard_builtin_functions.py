"""从达梦手册的函数章节生成守卫的内置函数名单（spec 4.3.6）。

来源是达梦官方手册里给出函数定义的小节（MANUAL_SOURCES）。名字按小节机械
提取，产物是随包分发的名单文件：文件头写明来源、导出日期、达梦版本、条数与
证明范围，其后按小节分组，每行一个全大写的函数名，# 开头的行是注释。名单
不手工编辑；手册更新后重新生成，与现有名单比较差异，评审后替换文件。

提取规则遇到不符合预期的条目时脚本失败，由人对照手册处理后调整规则，不
静默丢名字。两处例外会在输出里列出：小节标题不是单个函数名的条目（它们不是
函数，例如 FOR XML PATH），以及被系统函数前缀规则排除的名字。

用法：
    uv run python scripts/build_sql_guard_builtin_functions.py --manual <手册 .md 文件> \\
        [--output src/dm_mcp/domain/mcp/sql_guard/builtin_functions.txt]
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import NoReturn

# 产物缺省位置：随包分发的内置函数名单（spec 4.3.6「机制」）
DEFAULT_OUTPUT = Path("src/dm_mcp/domain/mcp/sql_guard/builtin_functions.txt")

# 提取方式（spec 4.3.6「内置层的数据来源」的右列）
DETAIL_ENTRIES = "detail_entries"  # 函数详解条目的「函数名」标题
CLASSIFICATION_LIST = "classification_list"  # 函数分类清单里的函数名
SYNTAX_BLOCK = "syntax_block"  # 语法格式代码块里的函数名
SUBSECTION_HEADINGS = "subsection_headings"  # 各函数小节的标题


@dataclass(frozen=True)
class ManualSource:
    """手册里一个取名字的小节。

    heading 是标题文字（不含前导井号），脚本按它精确定位；label 写进名单文件的
    小节注释；kind 是提取方式。
    """

    heading: str
    label: str
    kind: str


# 取名字的小节，按手册里的先后顺序（spec 4.3.6「内置层的数据来源」的左列）
MANUAL_SOURCES = (
    ManualSource("8.1 数值函数", "8.1 数值函数", DETAIL_ENTRIES),
    ManualSource("8.2 字符串函数", "8.2 字符串函数", DETAIL_ENTRIES),
    ManualSource("8.3 日期时间函数", "8.3 日期时间函数", DETAIL_ENTRIES),
    ManualSource("8.4 空值判断函数", "8.4 空值判断函数", DETAIL_ENTRIES),
    ManualSource("8.5 类型转换函数", "8.5 类型转换函数", DETAIL_ENTRIES),
    ManualSource("8.6 杂类函数", "8.6 杂类函数", DETAIL_ENTRIES),
    ManualSource("4.1.3.1 函数分类", "4.1.3.1 集函数的函数分类", CLASSIFICATION_LIST),
    ManualSource("4.1.4.1 函数分类", "4.1.4.1 分析函数的函数分类", CLASSIFICATION_LIST),
    ManualSource("4.6.4 GROUPING 的使用", "4.6.4 GROUPING", SYNTAX_BLOCK),
    ManualSource("4.6.6 GROUPING_ID 的使用", "4.6.6 GROUPING_ID", SYNTAX_BLOCK),
    ManualSource("4.6.7 GROUP_ID 的使用", "4.6.7 GROUP_ID", SYNTAX_BLOCK),
    ManualSource("4.13.4 层次查询相关函数", "4.13.4 层次查询相关函数", SYNTAX_BLOCK),
    ManualSource("18.2.1 JSON 函数", "18.2.1 JSON 函数", SUBSECTION_HEADINGS),
    ManualSource("18.2.2 JSONB 函数", "18.2.2 JSONB 函数", SUBSECTION_HEADINGS),
    ManualSource("22.1 数据构造", "22.1 XML 数据构造", SUBSECTION_HEADINGS),
    ManualSource("22.2 数据查询", "22.2 XML 数据查询", SUBSECTION_HEADINGS),
    ManualSource("22.3 数据修改", "22.3 XML 数据修改", SUBSECTION_HEADINGS),
    ManualSource("22.4 数据转换", "22.4 XML 数据转换", SUBSECTION_HEADINGS),
)

# 系统函数前缀：这些前缀下既有只读函数也有会改状态的对象，手册没有把它们分开，
# 所以不进内置层（spec 4.3.6「内置层的数据来源」）
EXCLUDED_NAME_PREFIXES = ("SP_", "SF_")

# 函数分类清单里不是函数名的大写记号：集函数的限定词 DISTINCT、ALL（如
# COUNT(DISTINCT<列名>)、([ALL]<值表达式>)），KEEP 子句的关键字 FIRST、LAST，
# 以及分类标签 REGR、FIRST_LAST。脚本核对这些记号确实出现在清单里：手册改写后
# 其中某个不再出现时脚本失败，提示同步清理这张表。
CLASSIFICATION_NON_FUNCTION_TOKENS = frozenset(
    {"DISTINCT", "ALL", "FIRST", "LAST", "REGR", "FIRST_LAST"}
)

_HEADING = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
_SECTION_NUMBER = re.compile(r"^\d+(?:\.\d+)*\s+")
# 函数详解条目的标题：`**1.** **函数ABS**`；个别条目把序号与名字写在同一对星号里，
# 如 `**71.函数 AGE**`
_DETAIL_ENTRY = re.compile(r"^\*\*(\d+)\.(?:\*\*\s*\*\*|\s*)函数\s*(.+?)\s*\*\*$")
_NUMBERED_ITEM = re.compile(r"^\d+\.\s")
_UPPER_TOKEN = re.compile(r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9_]*(?![A-Za-z0-9_])")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_FENCE = "```"


@dataclass(frozen=True)
class Heading:
    """手册里的一个标题行（代码块内的行不算标题）。"""

    line_no: int  # 行下标，从 0 起
    level: int  # 井号个数
    text: str  # 标题文字，不含井号


@dataclass(frozen=True)
class SourceResult:
    """一个小节的提取结果。"""

    source: ManualSource
    names: list[str]  # 按出现顺序、已转大写的名字
    skipped: list[str]  # 小节标题不是单个函数名的条目


@dataclass(frozen=True)
class BuildResult:
    """一次生成的结果。"""

    text: str  # 名单文件全文
    count: int  # 名字数
    notes: list[str]  # 给操作者的说明（跳过的非函数标题、被前缀规则排除的名字）


def fail(message: str) -> NoReturn:
    """提取规则与手册对不上时中止：不静默丢名字，由人对照手册处理。"""
    print(f"错误: {message}", file=sys.stderr)
    raise SystemExit(1)


def identifier_name(raw: str, where: str) -> str:
    """校验一个名字是标识符并转成大写；不是标识符就中止。"""
    if not _IDENTIFIER.fullmatch(raw):
        fail(f"{where}的名字不是标识符：{raw!r}")
    return raw.upper()


def scan_headings(lines: list[str]) -> list[Heading]:
    """按行扫描出全部标题，跳过代码块内部。"""
    headings: list[Heading] = []
    in_fence = False
    for index, line in enumerate(lines):
        if line.lstrip().startswith(_FENCE):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _HEADING.match(line)
        if match:
            headings.append(Heading(index, len(match.group(1)), match.group(2)))
    return headings


def section_span(
    headings: list[Heading], heading_text: str, total_lines: int
) -> tuple[int, int, int]:
    """定位一个标题，返回它管辖的行范围 [start, end) 与标题层级。

    小节到下一个层级不高于它的标题为止，所以只含它自己的内容与更细的小节。
    """
    for position, heading in enumerate(headings):
        if heading.text != heading_text:
            continue
        end = total_lines
        for later in headings[position + 1 :]:
            if later.level <= heading.level:
                end = later.line_no
                break
        return heading.line_no, end, heading.level
    fail(f"手册里找不到小节「{heading_text}」")


def extract_detail_entries(
    lines: list[str], start: int, end: int, source: ManualSource
) -> SourceResult:
    """函数详解条目：取每条「函数名」标题里的名字；用 `/` 并列的多个名字各算一个。

    条目序号必须从 1 起连续：中间出现跳号，说明有标题的写法没有被识别。
    """
    names: list[str] = []
    expected_number = 1
    for line_no, line in enumerate(lines[start + 1 : end], start + 2):
        match = _DETAIL_ENTRY.match(line)
        if not match:
            continue
        number = int(match.group(1))
        if number != expected_number:
            fail(
                f"{source.label} 第 {line_no} 行的详解条目序号是 {number}，"
                f"预期 {expected_number}：中间有未被识别的条目"
            )
        expected_number = number + 1
        for raw in match.group(2).split("/"):
            where = f"{source.label} 第 {line_no} 行"
            names.append(identifier_name(raw.strip().removesuffix("()"), where))
    if not names:
        fail(f"{source.label} 没有提取到任何函数详解条目")
    return SourceResult(source, names, [])


def extract_classification_list(
    lines: list[str], start: int, end: int, source: ManualSource
) -> SourceResult:
    """函数分类清单：取编号条目里的全部大写标识符，非函数记号留给调用方核对与剔除。"""
    tokens: list[str] = []
    for line in lines[start + 1 : end]:
        if _NUMBERED_ITEM.match(line):
            tokens.extend(match.group(0) for match in _UPPER_TOKEN.finditer(line))
    if not tokens:
        fail(f"{source.label} 没有提取到任何编号条目")
    return SourceResult(source, tokens, [])


def extract_syntax_block(
    lines: list[str], start: int, end: int, source: ManualSource
) -> SourceResult:
    """语法格式：取小节第一个代码块里的全部大写标识符。"""
    block: list[str] = []
    in_fence = False
    for line in lines[start + 1 : end]:
        if line.lstrip().startswith(_FENCE):
            if in_fence:
                break  # 第一个代码块到此结束
            in_fence = True
            continue
        if in_fence:
            block.append(line)
    names = list(
        dict.fromkeys(match.group(0) for line in block for match in _UPPER_TOKEN.finditer(line))
    )
    if not names:
        fail(f"{source.label} 的第一个代码块里没有函数名")
    return SourceResult(source, names, [])


def extract_subsection_headings(
    headings: list[Heading], start: int, end: int, level: int, source: ManualSource
) -> SourceResult:
    """各函数小节：直接下级小节的标题是函数名；标题不是单个标识符的条目不是函数。"""
    names: list[str] = []
    skipped: list[str] = []
    for heading in headings:
        if start < heading.line_no < end and heading.level == level + 1:
            text = _SECTION_NUMBER.sub("", heading.text, count=1)
            if _IDENTIFIER.fullmatch(text):
                names.append(text.upper())
            else:
                skipped.append(heading.text)
    if not names:
        fail(f"{source.label} 下没有以函数名为标题的小节")
    return SourceResult(source, names, skipped)


def extract_source(
    lines: list[str], headings: list[Heading], source: ManualSource
) -> SourceResult:
    """按小节声明的提取方式取出名字。"""
    start, end, level = section_span(headings, source.heading, len(lines))
    if source.kind == DETAIL_ENTRIES:
        return extract_detail_entries(lines, start, end, source)
    if source.kind == CLASSIFICATION_LIST:
        return extract_classification_list(lines, start, end, source)
    if source.kind == SYNTAX_BLOCK:
        return extract_syntax_block(lines, start, end, source)
    return extract_subsection_headings(headings, start, end, level, source)


def build_allowlist(manual_path: Path, exported_on: date) -> BuildResult:
    """读取手册，按 MANUAL_SOURCES 提取名字，生成名单文件的内容。"""
    raw = manual_path.read_bytes()
    # 手册是 CRLF 行尾；统一成 \n，免得 \r 留在行尾挡住按行尾锚定的规则
    lines = raw.decode("utf-8").replace("\r\n", "\n").split("\n")
    headings = scan_headings(lines)
    title = next((heading.text for heading in headings if heading.level == 1), manual_path.name)
    version = re.match(r"DM\d+", title)

    results = [extract_source(lines, headings, source) for source in MANUAL_SOURCES]

    # 函数分类清单：先核对非函数记号都还在，再把它们从名字里剔除
    classification_tokens = {
        token for result in results if result.source.kind == CLASSIFICATION_LIST for token in result.names
    }
    stale = sorted(CLASSIFICATION_NON_FUNCTION_TOKENS - classification_tokens)
    if stale:
        fail(
            "函数分类清单里不再出现这些非函数记号，请核对 CLASSIFICATION_NON_FUNCTION_TOKENS："
            f"{stale}"
        )

    groups: list[tuple[str, list[str]]] = []
    seen: set[str] = set()
    notes: list[str] = []
    for result in results:
        added: list[str] = []
        for name in result.names:
            if result.source.kind == CLASSIFICATION_LIST and name in CLASSIFICATION_NON_FUNCTION_TOKENS:
                continue
            if name.startswith(EXCLUDED_NAME_PREFIXES):
                notes.append(f"{result.source.label}：按系统函数前缀排除 {name}")
                continue
            if name not in seen:
                seen.add(name)
                added.append(name)
        for text in result.skipped:
            notes.append(f"{result.source.label}：小节标题不是函数名，跳过「{text}」")
        if added:
            groups.append((result.source.label, added))

    count = len(seen)
    header = [
        "# 内置函数名单——守卫函数允许名单的内置层，随包分发（spec 4.3.6）。",
        "# 本文件由 scripts/build_sql_guard_builtin_functions.py 生成，不手工编辑；手册更新后",
        "# 重新生成，与现有名单比较差异，评审后替换。",
        f"# 来源：达梦官方手册《{title}》里给出函数定义的小节（各小节见下方注释）；",
        f"#   手册文件 {manual_path.name}，SHA-256 {hashlib.sha256(raw).hexdigest()}",
        f"# 导出日期：{exported_on.isoformat()}",
        f"# 达梦版本：{version.group(0) if version else title}（手册标题《{title}》）",
        f"# 条数：{count}",
        "# 证明范围：手册的函数章节是官方文档，不是实例实测。本名单说明这些名字在手册里有",
        "#   函数定义、被手册归为 SQL 内置函数，不在实例上证明调用它们没有副作用。",
        "# 格式：每行一个全大写的函数名，# 开头的行是注释，空行忽略。",
    ]
    body: list[str] = []
    for label, names in groups:
        body.append(f"# {label}")
        body.extend(names)
        body.append("")
    return BuildResult("\n".join(header + body) + "\n", count, notes)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="从达梦手册的函数章节生成守卫的内置函数名单 builtin_functions.txt"
    )
    parser.add_argument(
        "--manual",
        type=Path,
        required=True,
        help="达梦 SQL 语言手册的 .md 文件（只读）",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"名单输出路径（默认 {DEFAULT_OUTPUT.as_posix()}）",
    )
    args = parser.parse_args(argv)

    result = build_allowlist(args.manual.resolve(), date.today())
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with open(args.output, "w", encoding="utf-8", newline="\n") as f:
        f.write(result.text)
    print(f"内置函数名单已生成: {args.output}（{result.count} 个名字）")
    for note in result.notes:
        print(f"说明: {note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
