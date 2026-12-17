"""函数允许名单的加载与合并（spec 4.3.6）。

守卫生效的名单是两层的并集：
- 内置函数名单：随包分发的文本资源（本包目录下的 builtin_functions.txt），由脚本
  从达梦手册的函数章节生成，是默认值
- 扩展名单：守卫配置 SqlGuardConfig 给出的函数名列表与名单文件，默认为空

两层共用同一条名字规则（首字符是字母或下划线，其余是字母、数字、下划线，不含
点号），同一个来源内不重复。名单文件是行格式（每行一个名字，# 开头的行与空行
忽略）；配置里的函数名列表是逗号分隔的，没有注释，两种格式各有一套解析。任一
来源缺失或格式非法时抛出 InvalidAllowlistResource，在服务启动时暴露，不在运行期
静默使用空名单，也不静默忽略非法条目（spec 错误处理表）。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from importlib import resources
from pathlib import Path

from dm_mcp.infra.config.sql_guard_config import SqlGuardConfig

# 随包资源文件名（与本模块同目录，spec 4.3.6「机制」）
ALLOWLIST_RESOURCE_NAME = "builtin_functions.txt"

# 名字的写法（spec 4.3.6「名字的写法与文件格式」）。限定 ASCII：isalpha 对非拉丁
# 字母同样为真
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# 守卫配置里逗号分隔的函数名在报错时的称呼（环境变量名见 SqlGuardConfig）
_EXTRA_FUNCTIONS_ORIGIN = "守卫配置 SQL_GUARD__EXTRA_FUNCTIONS"


class InvalidAllowlistResource(Exception):
    """允许名单的任一来源缺失或格式非法（spec 错误处理表：守卫构造失败并抛出异常）"""


class _NameCollector:
    """一个来源收集到的名字：名字不合法或来源内重复都让加载失败（spec 4.3.6）。

    `where` 是条目在来源里的位置（名单文件的行号，或函数名列表的条目序号），
    报错时原样带出。
    """

    def __init__(self, origin: str) -> None:
        self._origin = origin
        self._names: set[str] = set()

    def add(self, text: str, where: str) -> None:
        if not _NAME.fullmatch(text):
            raise InvalidAllowlistResource(
                f"{self._origin}，{where}不是单个函数名（字母或下划线开头，其余为"
                f"字母、数字、下划线，不含点号）：{text!r}"
            )
        name = text.upper()
        if name in self._names:
            raise InvalidAllowlistResource(f"{self._origin}，{where}重复：{name}")
        self._names.add(name)

    def names(self) -> frozenset[str]:
        return frozenset(self._names)


def load_allowlist(config: SqlGuardConfig | None = None) -> frozenset[str]:
    """返回守卫生效的名单：内置函数名单与扩展名单的并集（大写名字）。

    config 为空表示没有扩展名单，即只有内置函数名单。
    """
    resource_origin = f"允许名单资源 {ALLOWLIST_RESOURCE_NAME}"
    names = _parse_file_names(
        _read_text(_builtin_resource_text, resource_origin), resource_origin
    )
    if config is not None:
        names |= _extra_names(config)
    return names


def _builtin_resource_text() -> str:
    return resources.files(__package__).joinpath(ALLOWLIST_RESOURCE_NAME).read_text(
        encoding="utf-8"
    )


def _extra_names(config: SqlGuardConfig) -> frozenset[str]:
    """扩展名单：逗号分隔的函数名，加上名单文件（给了路径才读）。"""
    names = _parse_comma_separated_names(config.extra_functions, _EXTRA_FUNCTIONS_ORIGIN)
    if config.extra_allowlist_file:
        path = Path(config.extra_allowlist_file)
        origin = f"扩展名单文件 {path}"
        text = _read_text(lambda: path.read_text(encoding="utf-8"), origin)
        names |= _parse_file_names(text, origin)
    return names


def _read_text(read: Callable[[], str], origin: str) -> str:
    """执行一次读取；读不到或不是 UTF-8 文本按名单资源非法处理。"""
    try:
        return read()
    except (OSError, UnicodeDecodeError) as exc:
        raise InvalidAllowlistResource(f"{origin}，读取失败：{exc}") from exc


def _parse_file_names(text: str, origin: str) -> frozenset[str]:
    """按名单文件格式解析一段文本：每行一个名字，# 开头的行与空行忽略。"""
    collector = _NameCollector(origin)
    for line_no, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if line and not line.startswith("#"):
            collector.add(line, f"第 {line_no} 行")
    return collector.names()


def _parse_comma_separated_names(value: str, origin: str) -> frozenset[str]:
    """按守卫配置解析逗号分隔的函数名（spec「守卫配置」）。

    只以逗号切分，每一项两端的空白忽略。空串表示没有扩展的函数名；此外出现
    空项、换行或不合法的名字都不忽略，按条目序号报错。不沿用名单文件的行
    格式，所以 `#` 开头的条目不是注释，换行也不是分隔符。
    """
    if not value:
        return frozenset()
    collector = _NameCollector(origin)
    for index, raw_entry in enumerate(value.split(","), 1):
        where = f"第 {index} 项"
        if "\n" in raw_entry or "\r" in raw_entry:
            raise InvalidAllowlistResource(
                f"{origin}，{where}含换行：函数名列表只能用逗号分隔"
            )
        entry = raw_entry.strip()
        if not entry:
            raise InvalidAllowlistResource(
                f"{origin}，{where}为空：函数名列表里不能有空项"
            )
        collector.add(entry, where)
    return collector.names()
