"""从达梦实例的数据字典导出守卫的扩展函数名单（spec 4.3.6）。

只读连接达梦实例，只查询系统视图 V$IFUN、V$IFUN_ARG、V$INSTANCE、V$VERSION，
不执行任何函数或过程，不做 DDL 或 DML。筛选条件对每个名字同时满足
（spec 4.3.6「扩展层的数据来源」）：
  1. 全部重载在 V$IFUN 的 CLASS$ 属于九个 SQL 函数类（FUNCTION_CLASSES）
  2. 不以系统函数前缀 SP_、SF_ 开头
  3. 全部重载 IS_READONLY = 'Y'
  4. 每个重载都有 IO_TYPE = 'RETURN' 的参数，且其 DATA_TYPE 不是 UNKNOWN DATATYPE
  5. 任何重载都没有 IO_TYPE 为 OUT 或 INOUT 的参数

产物是守卫配置 SQL_GUARD__EXTRA_ALLOWLIST_FILE 指向的名单文件：文件头写明
来源、筛选条件、导出日期、实例版本、条数与证明范围，其后按函数类分组，每行
一个全大写的函数名。名单属于部署配置，不进仓库；同一实例同一天重复导出，
产物逐字节相同。

连接信息只经环境变量传入，不写入任何文件，也不出现在输出里：
    SQL_FUNCTIONS_EXPORT_HOST、SQL_FUNCTIONS_EXPORT_PORT、
    SQL_FUNCTIONS_EXPORT_USER、SQL_FUNCTIONS_EXPORT_PASSWORD

用法：
    uv run python scripts/export_sql_guard_system_functions.py --output <名单文件路径>
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, NoReturn

# 连接信息的环境变量名（口令只在 SQL_FUNCTIONS_EXPORT_PASSWORD 里，经环境传入）
ENV_HOST = "SQL_FUNCTIONS_EXPORT_HOST"
ENV_PORT = "SQL_FUNCTIONS_EXPORT_PORT"
ENV_USER = "SQL_FUNCTIONS_EXPORT_USER"
ENV_PASSWORD = "SQL_FUNCTIONS_EXPORT_PASSWORD"

# 九个 SQL 函数类（条件 1）；名单文件按这个顺序分组
FUNCTION_CLASSES = (
    "数值函数",
    "字符串函数",
    "时间日期类型函数",
    "二进制数据处理函数",
    "加密函数",
    "正则表达式函数",
    "JSON函数",
    "XML函数",
    "向量函数",
)

# 系统函数前缀（条件 2）：这些前缀下既有只读函数也有会改状态的对象，字典没有列
# 能把两者分开，所以整体排除
EXCLUDED_NAME_PREFIXES = ("SP_", "SF_")

# 只读标记的取值（条件 3）
READONLY_FLAG = "Y"
# 返回值参数的 IO_TYPE，以及视为不返回值的 DATA_TYPE（条件 4）
RETURN_IO_TYPE = "RETURN"
UNKNOWN_RETURN_TYPE = "UNKNOWN DATATYPE"
# 会修改实参的参数的 IO_TYPE（条件 5）
MUTATING_IO_TYPES = ("OUT", "INOUT")

# 文件头里的筛选条件说明，由上面各项拼出，与代码保持同源
FILTER_CONDITIONS = (
    f"全部重载的 CLASS$ 属于九个 SQL 函数类：{'、'.join(FUNCTION_CLASSES)}",
    f"名字不以 {'、'.join(EXCLUDED_NAME_PREFIXES)} 开头",
    f"全部重载 IS_READONLY = '{READONLY_FLAG}'",
    f"每个重载都有 IO_TYPE = '{RETURN_IO_TYPE}' 的参数，"
    f"且其 DATA_TYPE 不是 {UNKNOWN_RETURN_TYPE}",
    f"任何重载都没有 IO_TYPE 为 {' 或 '.join(MUTATING_IO_TYPES)} 的参数",
)

# 各条件不满足时的说明，顺序同 FILTER_CONDITIONS
CONDITION_FAILURES = (
    "有重载不属于九个 SQL 函数类",
    "SP_、SF_ 前缀",
    "有重载的 IS_READONLY 不是 'Y'",
    "有重载不返回具体类型的值",
    "有重载带 OUT 或 INOUT 参数",
)

_NAME = re.compile(r"[A-Z_][A-Z0-9_]*")


@dataclass(frozen=True)
class Overload:
    """V$IFUN 的一行：一个函数名的一个重载。"""

    func_id: int
    is_readonly: str  # IS_READONLY：'Y' / 'N'
    function_class: str  # CLASS$


@dataclass(frozen=True)
class Argument:
    """V$IFUN_ARG 的一行：一个重载的一个参数。"""

    data_type: str | None  # DATA_TYPE
    io_type: str  # IO_TYPE：IN / OUT / INOUT / RETURN


@dataclass(frozen=True)
class ExportResult:
    """一次导出的结果。"""

    text: str  # 名单文件全文
    count: int  # 名字数
    rejected: dict[str, int]  # 各筛选条件排除的名字数（一个名字可被多个条件排除）


def fail(message: str) -> NoReturn:
    """导出结果与预期对不上时中止，不写出名单文件。"""
    print(f"错误: {message}", file=sys.stderr)
    raise SystemExit(1)


def connect_from_env() -> Any:
    """按环境变量建立导出用的连接；缺哪一项就报哪一项的名字。"""
    missing = [
        name
        for name in (ENV_HOST, ENV_PORT, ENV_USER, ENV_PASSWORD)
        if not os.environ.get(name)
    ]
    if missing:
        print(f"错误: 未设置环境变量 {', '.join(missing)}", file=sys.stderr)
        raise SystemExit(2)
    # dmPython 是不带类型标记的编译扩展，mypy 在不同平台上对它的报错码不同（项目现状）
    import dmPython  # type: ignore[import-not-found, import-untyped]

    return dmPython.connect(
        server=os.environ[ENV_HOST],
        port=int(os.environ[ENV_PORT]),
        user=os.environ[ENV_USER],
        password=os.environ[ENV_PASSWORD],
    )


def load_overloads(rows: Iterable[tuple[Any, ...]]) -> dict[str, list[Overload]]:
    """V$IFUN 的行（NAME, ID, IS_READONLY, CLASS$）按大写名字分组成重载。"""
    overloads: dict[str, list[Overload]] = defaultdict(list)
    for name, func_id, is_readonly, function_class in rows:
        overload = Overload(int(func_id), str(is_readonly), str(function_class))
        overloads[str(name).upper()].append(overload)
    return dict(overloads)


def load_arguments(rows: Iterable[tuple[Any, ...]]) -> dict[int, list[Argument]]:
    """V$IFUN_ARG 的行（ID, DATA_TYPE, IO_TYPE）按函数 ID 分组成参数。"""
    arguments: dict[int, list[Argument]] = defaultdict(list)
    for func_id, data_type, io_type in rows:
        argument = Argument(None if data_type is None else str(data_type), str(io_type))
        arguments[int(func_id)].append(argument)
    return dict(arguments)


def returns_value(arguments: list[Argument]) -> bool:
    """条件 4：有 RETURN 参数，且其 DATA_TYPE 不是 UNKNOWN DATATYPE。"""
    returns = [
        argument.data_type
        for argument in arguments
        if argument.io_type == RETURN_IO_TYPE
    ]
    return bool(returns) and UNKNOWN_RETURN_TYPE not in returns


def mutates_argument(arguments: list[Argument]) -> bool:
    """条件 5：有 OUT 或 INOUT 参数。"""
    return any(argument.io_type in MUTATING_IO_TYPES for argument in arguments)


def failing_conditions(
    name: str, overloads: list[Overload], arguments: dict[int, list[Argument]]
) -> list[str]:
    """一个名字不满足的筛选条件；空列表表示中选。"""
    args_of = [arguments.get(overload.func_id, []) for overload in overloads]
    checks = (
        any(overload.function_class not in FUNCTION_CLASSES for overload in overloads),
        name.startswith(EXCLUDED_NAME_PREFIXES),
        any(overload.is_readonly != READONLY_FLAG for overload in overloads),
        any(not returns_value(args) for args in args_of),
        any(mutates_argument(args) for args in args_of),
    )
    return [failure for failure, failed in zip(CONDITION_FAILURES, checks, strict=True) if failed]


def select_functions(
    overloads: dict[str, list[Overload]], arguments: dict[int, list[Argument]]
) -> tuple[dict[str, list[str]], dict[str, int]]:
    """按五个条件筛选名字。

    返回（按函数类分组的中选名字，各条件排除的名字数）。中选名字各重载的函数类
    都在九类之内，分组取 ID 最小的重载所在的类。
    """
    selected: dict[str, list[str]] = defaultdict(list)
    rejected: dict[str, int] = defaultdict(int)
    for name, rows in sorted(overloads.items()):
        failures = failing_conditions(name, rows, arguments)
        if failures:
            for failure in failures:
                rejected[failure] += 1
            continue
        first_class = min(rows, key=lambda overload: overload.func_id).function_class
        selected[first_class].append(name)
    grouped = {
        function_class: selected[function_class]
        for function_class in FUNCTION_CLASSES
        if function_class in selected
    }
    return grouped, dict(rejected)


def instance_version_lines(
    instance: tuple[Any, ...] | None, version_rows: list[tuple[Any, ...]]
) -> list[str]:
    """实例版本：V$INSTANCE 的三项，加上 V$VERSION 的全部行。"""
    if instance is None or len(instance) != 3:
        fail(f"V$INSTANCE 没有给出实例名、服务器版本与构建版本：{instance!r}")
    instance_name, server_version, build_version = instance
    details = " | ".join(
        str(column) for row in version_rows for column in row if column is not None
    )
    return [
        f"# 实例版本：{server_version}，实例 {instance_name}，构建版本 {build_version}",
        f"#   V$VERSION：{details}",
    ]


def export(connection: Any, exported_on: date) -> ExportResult:
    """只读查询数据字典，筛选后生成名单文件的内容。"""
    cursor = connection.cursor()
    try:
        cursor.execute("SELECT NAME, ID, IS_READONLY, CLASS$ FROM V$IFUN")
        overloads = load_overloads(cursor.fetchall())
        cursor.execute("SELECT ID, DATA_TYPE, IO_TYPE FROM V$IFUN_ARG")
        arguments = load_arguments(cursor.fetchall())
        cursor.execute("SELECT INSTANCE_NAME, SVR_VERSION, BUILD_VERSION FROM V$INSTANCE")
        instance = cursor.fetchone()
        cursor.execute("SELECT * FROM V$VERSION")
        version_rows = cursor.fetchall()
    finally:
        cursor.close()

    selected, rejected = select_functions(overloads, arguments)
    names = [name for group in selected.values() for name in group]
    invalid = [name for name in names if not _NAME.fullmatch(name)]
    if invalid:
        fail(f"中选的名字里有守卫无法加载的写法：{invalid[:10]}")

    header = [
        "# 达梦实例系统函数名单——守卫函数允许名单的扩展层（spec 4.3.6）。",
        "# 本文件由 scripts/export_sql_guard_system_functions.py 导出，不手工编辑；实例升级或参考实例",
        "# 变更后重新导出，与现有名单比较差异，评审后更新部署配置指向的文件。",
        "# 来源：达梦实例的数据字典 SYS.V$IFUN、SYS.V$IFUN_ARG",
        "# 筛选条件（对每个名字同时满足）：",
        *(f"#   {index}. {condition}" for index, condition in enumerate(FILTER_CONDITIONS, 1)),
        f"# 导出日期：{exported_on.isoformat()}",
        *instance_version_lines(instance, version_rows),
        f"# 条数：{len(names)}",
        "# 证明范围：筛选依据的是实例字典的登记信息，不是对无副作用的实例实测。IS_READONLY 对会改",
        "#   状态的过程同样标 'Y'，所以条件 1、2 整类、整前缀地排除了系统函数类与 SP_、SF_ 前缀。",
        "# 格式：每行一个全大写的函数名，# 开头的行是注释，空行忽略。",
    ]
    body: list[str] = []
    for function_class, group in selected.items():
        body.append(f"# {function_class}")
        body.extend(group)
        body.append("")
    return ExportResult("\n".join(header + body) + "\n", len(names), rejected)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="从达梦实例的数据字典导出守卫的扩展函数名单"
        "（SQL_GUARD__EXTRA_ALLOWLIST_FILE 指向的文件）"
    )
    parser.add_argument("--output", type=Path, required=True, help="名单输出路径")
    args = parser.parse_args(argv)

    connection = connect_from_env()
    try:
        result = export(connection, date.today())
    finally:
        connection.close()

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with open(args.output, "w", encoding="utf-8", newline="\n") as f:
        f.write(result.text)
    print(f"扩展函数名单已导出: {args.output}（{result.count} 个名字）")
    for failure, count in sorted(result.rejected.items(), key=lambda item: -item[1]):
        print(f"排除（{failure}）：{count} 个名字")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
