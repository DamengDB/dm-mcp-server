"""依赖接入验证：dm-sql-parser 的语料基线复现与验收契约逐条核对（checklist §3）。

两条测试（ticket 指定）：基线复现 1 条表驱动；契约判据 1 条参数化（D1–D16，
其中 D7 与 D8 各拆「必须满足 / 应当满足」两个参数，每条判据一个检查函数）。

检查方式按 spec「测试接缝」：检查依赖本身的判据直接调用 dmparser 的 Python
接口；会使进程崩溃的判据（长输入、深链、全量语料）在子进程里单条运行；
D9、D10 在守卫的解析网关上执行（spec 4.2.1「判据在网关上核对」）。

结论如实分级：阻塞级判据不通过时测试为红并进入阻塞清单；上报级判据不通过
时经 pytest.xfail 记为非严格的预期失败；本机无法验证的部分记「未验证」并
写进结论文本。不为让判据通过而放宽判据。
"""

from __future__ import annotations

import inspect
import os
import re
import shutil
import subprocess
import sys
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest

# dm_mcp 包未带 py.typed 标记，mypy 对本仓库自身包的 import 统一报
# import-untyped（项目现状，非本文件引入）
from dm_mcp.domain.mcp.sql_guard.parser_gateway import ParserGateway  # type: ignore[import-untyped]
from tests.sql_guard_support import (
    D16_HASH_SQL,
    D16_JSON_VALUE_SQL,
    D16_REGEXP_SQL,
    D1_LINE_COMMENT_CASES,
    D2_EXPECTED_STRING_TEXT,
    D2_SQL,
    D3_CASES,
    D4_BARE_NAME_KINDS,
    D4_FUNCTION_CALL_CASES,
    D5_CASES,
    D6_CASES,
    D7_INPUT_KINDS,
    D7_NEAR_LIMIT_FILLER_BYTES,
    D8_DERIVED_TABLE_DEPTH,
    D8_DEEP_CHAIN_ITEMS,
    D8_PARENS_SHALLOW_DEPTH,
    D8_PARENS_STACK_LIMIT_DEPTH,
    D8_STACK_EXHAUSTED_MESSAGE,
    D8_UNION_LINKS,
    GUARD_MAX_SQL_BYTES,
    LOCKING_CLAUSE_CASES,
    LOCKING_KIND_NAMES,
    SENTINEL_POSITIONS,
    SPEC_UNSUPPORTED_POSITION_NAMES,
    WORKER_TIMEOUT_FULL,
    WORKER_TIMEOUT_INPUT,
    deep_derived_tables_sql,
    deep_parens_sql,
    deep_union_chain_sql,
    dense_chain_sql,
    kind_value,
    load_corpus,
    load_meta,
    near_limit_case,
    run_worker,
    verify_meta_matches_installed,
    verify_snapshot,
)

pytestmark = pytest.mark.integration

# 上报级判据：不通过时记非严格的预期失败，不阻塞本 feature（spec 4.2.1 级别列）。
# D16 标「待核，不阻塞」：核对的是 spec 记载的解析器实测事实，dm-sql-parser
# 补齐 REGEXP/HASH 语法后实测事实会反转，届时此参数变 xfail 并需重新核对。
REPORT_ONLY_CRITERIA = frozenset({"D6", "D7-should", "D8-should", "D11", "D16"})

# 契约判据参数表：每条判据一个参数；D7 与 D8 各拆「必须满足 / 应当满足」
CRITERIA = [
    "D1",
    "D2",
    "D3",
    "D4",
    "D5",
    "D6",
    "D7-must",
    "D7-should",
    "D8-must",
    "D8-should",
    "D9",
    "D10",
    "D11",
    "D12",
    "D13",
    "D14",
    "D15",
    "D16",
]


@dataclass
class CheckOutcome:
    """一条判据的核对结论：通过 / 不通过 / 未验证，与给人读的明细。"""

    status: str
    detail: str


# ---------------------------------------------------------------------------
# 会话级 fixture：子进程全量任务只跑一次，多个判据共用
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def baseline_run():
    """全量基线复现 worker（D15 逐条解析比对 + D11 三接口遍历）。"""
    return run_worker("parse-baseline", timeout=WORKER_TIMEOUT_FULL)


@pytest.fixture(scope="session")
def traverse_run():
    """接口面安全 worker（D10：网关跑完上限内全部 accept 语料与哨兵用例）。"""
    return run_worker("traverse-baseline", timeout=WORKER_TIMEOUT_FULL)


@pytest.fixture(scope="session")
def require_dmparser():
    """dmparser 导入失败时跳过契约判据：ticket 规定此时直接上报，不继续往下做
    （导入失败本身由 test_baseline_reproduction 的红记录为阻塞）。"""
    try:
        import dmparser  # noqa: F401
    except Exception as exc:  # noqa: BLE001 - 安装损坏的表现形式不可枚举
        pytest.skip(f"dmparser 导入失败，阻塞已在基线复现测试上报：{exc}")


# ---------------------------------------------------------------------------
# 测试 1：基线复现（D15 + 版本指纹核对，阻塞级）
# ---------------------------------------------------------------------------


def test_baseline_reproduction(baseline_run):
    """快照 14059 条经 dmparser 的 Python 接口逐条解析，接受/拒绝与基线一致，
    进程不崩溃；安装包的版本与 registry 指纹等于快照元数据记录的值。"""
    meta = verify_snapshot()
    identity = verify_meta_matches_installed()
    print(f"安装的依赖: {identity}")
    print(
        f"快照: {meta['total']} 条（accept {meta['accept']} / reject {meta['reject']}），"
        f"基线 SHA-256 {meta['baseline_sha256'][:12]}…，导出日期 {meta['exported_at']}"
    )

    # 子进程不崩溃：崩溃、挂起、异常退出都在 payload() 里抛 AssertionError
    payload = baseline_run.payload()
    assert payload["total"] == meta["total"], "worker 实跑条数与快照条数不一致"
    # 表驱动逐条核对：worker 逐条比对后只回传不一致样本，断言必须为空
    assert payload["matched"] == payload["total"], (
        f"基线复现有 {payload['total'] - payload['matched']} 条不一致: "
        f"{payload['mismatches']}"
    )


# ---------------------------------------------------------------------------
# 契约判据的检查函数（每条判据一个）
# ---------------------------------------------------------------------------


@contextmanager
def _parse(sql: str):
    """直接调用 dmparser 的公开入口，解析单元随 with 块释放（判据核对的是依赖本身）。

    解析单元没有 __del__，原生堆内存只能经 dispose 释放，判据里读它的地方
    都在 with 块内完成。
    """
    import dmparser

    with dmparser.parse(sql) as unit:
        yield unit


def _parse_once(sql: str) -> tuple[int, set[int]]:
    """解析并返回 (诊断条数, 遍历中出现过的整数 kind 集合)。"""
    with _parse(sql) as unit:
        kinds: set[int] = set()
        stack = list(unit.root.children)
        while stack:
            cursor = stack.pop()
            kinds.add(cursor.raw.kind)
            stack.extend(reversed(cursor.children))
        return unit.num_diagnostics, kinds


def _iter_all(roots: list):
    """显式栈遍历全部节点（检查函数内的只读遍历，不经共享库的遍历器）。"""
    stack = list(reversed(roots))
    while stack:
        cursor = stack.pop()
        yield cursor
        stack.extend(reversed(cursor.children))


def _check_d1() -> CheckOutcome:
    """行注释：四种写法无诊断解析通过，顶层只有一条语句。"""
    for name, sql in D1_LINE_COMMENT_CASES:
        with _parse(sql) as unit:
            if unit.num_diagnostics != 0:
                return CheckOutcome("不通过", f"{name} 出现 {unit.num_diagnostics} 条诊断")
            if len(unit.root.children) != 1:
                return CheckOutcome(
                    "不通过", f"{name} 顶层语句数 {len(unit.root.children)} != 1"
                )
    return CheckOutcome("通过", f"{len(D1_LINE_COMMENT_CASES)} 种写法均无诊断且顶层一条语句")


def _check_d2() -> CheckOutcome:
    """字符串内的撇号：解析通过，字符串节点的文本与输入原样一致。"""
    with _parse(D2_SQL) as unit:
        if unit.num_diagnostics != 0:
            return CheckOutcome("不通过", f"出现 {unit.num_diagnostics} 条诊断")
        string_kind = kind_value("DM_EXPR_STRING")
        texts = [
            cursor.spelling
            for cursor in _iter_all(unit.root.children)
            if cursor.raw.kind == string_kind
        ]
    if texts != [D2_EXPECTED_STRING_TEXT]:
        return CheckOutcome(
            "不通过", f"字符串节点文本 {texts!r} 与输入原样 {D2_EXPECTED_STRING_TEXT!r} 不一致"
        )
    return CheckOutcome("通过", f"字符串节点文本与输入原样一致: {texts[0]!r}")


def _check_d3() -> CheckOutcome:
    """国家字符集前缀：N'...' 与 n'...' 都解析通过。"""
    for name, sql in D3_CASES:
        with _parse(sql) as unit:
            if unit.num_diagnostics != 0:
                return CheckOutcome("不通过", f"{name} 出现诊断")
    return CheckOutcome("通过", f"{len(D3_CASES)} 种写法均解析通过")


def _check_d4() -> CheckOutcome:
    """内建函数名可作调用：十六个名字的调用全部解析通过；八个名字单独作
    表名或列名时不产生函数节点（两种调用形状都不出现）。

    「写成调用」以产生函数调用节点为证，CONVERT 除外：它的括号内首位在
    语法树里是类型名节点，不产生调用节点（spec 4.3.1「调用的形状」）；
    守卫对这一位的处理见 spec 4.3.2「CONVERT 括号内首位」。
    """
    func_path = kind_value("DM_IDENT_FUNC_PATH")
    pivot_agg = kind_value("DM_CLAUSE_PIVOT_AGG_ITEM")
    no_call_node_names = {"CONVERT"}  # 括号内首位是类型名节点，不产生调用节点（spec 4.3.1）
    for name, sql in D4_FUNCTION_CALL_CASES:
        diagnostics, kinds = _parse_once(sql)
        if diagnostics != 0:
            return CheckOutcome("不通过", f"{name} 的调用写法出现 {diagnostics} 条诊断: {sql}")
        if func_path not in kinds and name not in no_call_node_names:
            return CheckOutcome("不通过", f"{name} 的调用写法未产生函数调用节点: {sql}")
    for name in D4_BARE_NAME_KINDS:
        for shape, sql in (
            ("列名", f"SELECT {name} FROM t"),
            ("表名", f"SELECT * FROM {name}"),
        ):
            diagnostics, kinds = _parse_once(sql)
            if diagnostics != 0:
                return CheckOutcome("不通过", f"{name} 作{shape}被拒绝: {sql}")
            if func_path in kinds or pivot_agg in kinds:
                return CheckOutcome("不通过", f"{name} 作{shape}产生了函数节点: {sql}")
    return CheckOutcome(
        "通过",
        f"{len(D4_FUNCTION_CALL_CASES)} 个名字的调用均解析通过"
        f"（{sorted(no_call_node_names)} 不产生函数节点，spec 4.3.2 已知边界，其余均产生）；"
        f"{len(D4_BARE_NAME_KINDS)} 个名字作表名/列名均被接受且不产生函数节点",
    )


def _check_d5() -> CheckOutcome:
    """Hint 位置：三种写法解析通过、Hint 节点在遍历中可见；结尾注释位置的
    第二个 Hint 按普通注释处理（不构成第二个 Hint 子句）。"""
    hints_clause = kind_value("DM_CLAUSE_HINTS")
    hint_string = kind_value("DM_CLAUSE_HINT_STRING")
    for index, (name, sql) in enumerate(D5_CASES):
        diagnostics, kinds = _parse_once(sql)
        if diagnostics != 0:
            return CheckOutcome("不通过", f"{name} 出现 {diagnostics} 条诊断")
        if hint_string not in kinds:
            return CheckOutcome("不通过", f"{name} 的 Hint 节点在遍历中不可见")
        if index == 2 and sql.count("/*+") == 2:
            # 第二个 Hint 在注释位置：Hint 子句节点只允许出现一次
            with _parse(sql) as unit:
                clause_count = sum(
                    1
                    for cursor in _iter_all(unit.root.children)
                    if cursor.raw.kind == hints_clause
                )
            if clause_count != 1:
                return CheckOutcome(
                    "不通过", f"{name}: 注释位置的第二个 Hint 产生了 Hint 子句节点 x{clause_count}"
                )
    return CheckOutcome(
        "通过", "三种写法均解析通过，Hint 节点可见，注释位置的第二个 Hint 未构成 Hint 子句"
    )


def _check_d6() -> CheckOutcome:
    """LISTAGG 溢出子句：三种手册形式解析通过（上报级）。"""
    rejected: list[str] = []
    for name, sql in D6_CASES:
        with _parse(sql) as unit:
            if unit.num_diagnostics != 0:
                rejected.append(name)
    if rejected:
        return CheckOutcome(
            "不通过",
            f"{len(rejected)}/{len(D6_CASES)} 种手册形式是语法错误（spec 4.2.3 H2 交接给 "
            f"dm-sql-parser 侧处理）: {rejected}",
        )
    return CheckOutcome("通过", f"{len(D6_CASES)} 种手册形式均解析通过")


def _check_d7_must() -> CheckOutcome:
    """长 token 必须满足：守卫上限以内接近上限的四类输入都不使进程崩溃。"""
    details = []
    for kind in D7_INPUT_KINDS:
        sql = near_limit_case(kind)
        length = len(sql.encode("utf-8"))
        assert length <= GUARD_MAX_SQL_BYTES, "构造的输入必须不超过守卫上限"
        payload = run_worker("parse-stdin", timeout=WORKER_TIMEOUT_INPUT, input_text=sql).payload()
        details.append(f"{kind} {length} 字节")
        if payload["diagnostics"]:
            details.append(f"（出现诊断 {payload['diagnostics'][0]['message']!r}，不属崩溃）")
    return CheckOutcome(
        "通过",
        f"四类接近上限的输入（{D7_NEAR_LIMIT_FILLER_BYTES} 字节级）子进程单条解析均不崩溃: "
        + "、".join(details),
    )


def _check_d7_should() -> CheckOutcome:
    """长 token 应当满足：语料里超过守卫上限的全部用例都不使进程崩溃（上报级）。

    快照里每个超限用例单独一个子进程：堆损坏可能延迟爆发，逐条隔离才能定位。
    """
    over_limit = [
        record for record in load_corpus() if len(record.sql.encode("utf-8")) > GUARD_MAX_SQL_BYTES
    ]
    if not over_limit:
        return CheckOutcome("未验证", "快照中没有超过守卫上限的用例，无从核对")
    longest = max(len(record.sql.encode("utf-8")) for record in over_limit)
    crashed: list[str] = []
    for index, record in enumerate(over_limit, 1):
        result = run_worker("parse-stdin", timeout=WORKER_TIMEOUT_INPUT, input_text=record.sql)
        if result.returncode != 0:
            crashed.append(f"{record.file}:{record.line}")
        if index % 20 == 0:
            print(f"D7-should 进度 {index}/{len(over_limit)}")
    if crashed:
        return CheckOutcome(
            "不通过", f"{len(crashed)}/{len(over_limit)} 条超限用例使子进程崩溃: {crashed[:5]}"
        )
    return CheckOutcome(
        "通过",
        f"{len(over_limit)} 条超上限用例逐条子进程解析均不崩溃（最长 {longest} 字节）",
    )


def _check_d8_must() -> CheckOutcome:
    """深链必须满足：上限以内最密链与 6000 层括号在守卫遍历策略下不崩溃。"""
    cases = [
        ("最密加法链", dense_chain_sql()),
        ("6000 层括号", deep_parens_sql(6000)),
    ]
    for name, sql in cases:
        length = len(sql.encode("utf-8"))
        assert length <= GUARD_MAX_SQL_BYTES, f"{name} 的构造超过守卫上限: {length}"
        payload = run_worker("parse-stdin", timeout=WORKER_TIMEOUT_INPUT, input_text=sql).payload()
        if payload["diagnostics"]:
            return CheckOutcome(
                "不通过", f"{name}（{length} 字节）解析出现诊断: {payload['diagnostics'][0]['message']!r}"
            )
        if payload["traversed_nodes"] <= 0:
            return CheckOutcome("不通过", f"{name} 遍历未访问任何节点")
    lengths = "、".join(f"{len(sql.encode('utf-8'))} 字节" for _name, sql in cases)
    return CheckOutcome(
        "通过", f"上限内的最密链与 6000 层括号（{lengths}）子进程解析并按守卫遍历策略遍历均不崩溃"
    )


def _check_d8_should() -> CheckOutcome:
    """深链应当满足：test_deep_nesting 所列输入在守卫遍历策略下不崩溃，
    超过解析器栈深的输入得到 memory exhausted 诊断（上报级）。"""
    cases = [
        (f"{D8_DEEP_CHAIN_ITEMS} 项链式加法", "SELECT " + "+".join(["1"] * D8_DEEP_CHAIN_ITEMS), None),
        (f"{D8_PARENS_SHALLOW_DEPTH} 层括号", deep_parens_sql(D8_PARENS_SHALLOW_DEPTH), None),
        (f"{D8_DERIVED_TABLE_DEPTH} 层派生表", deep_derived_tables_sql(D8_DERIVED_TABLE_DEPTH), None),
        (f"{D8_UNION_LINKS} 项 UNION 链", deep_union_chain_sql(D8_UNION_LINKS), None),
        (
            f"{D8_PARENS_STACK_LIMIT_DEPTH} 层括号（超过解析器栈深）",
            deep_parens_sql(D8_PARENS_STACK_LIMIT_DEPTH),
            D8_STACK_EXHAUSTED_MESSAGE,
        ),
    ]
    crashed: list[str] = []
    notes: list[str] = []
    for name, sql, expected_message in cases:
        result = run_worker("parse-stdin", timeout=WORKER_TIMEOUT_INPUT, input_text=sql)
        if result.returncode != 0:
            crashed.append(name)
            continue
        diagnostics = result.payload()["diagnostics"]
        if expected_message is None and diagnostics:
            notes.append(f"{name} 出现诊断 {diagnostics[0]['message']!r}")
        if expected_message is not None:
            if not diagnostics or expected_message not in diagnostics[0]["message"]:
                actual = diagnostics[0]["message"] if diagnostics else "无诊断"
                notes.append(f"{name} 期望 {expected_message!r} 诊断，实际 {actual!r}")
    if crashed:
        return CheckOutcome("不通过", f"{len(crashed)} 条深链输入使子进程崩溃: {crashed}")
    if notes:
        return CheckOutcome("不通过", "深链行为与判据不符: " + "; ".join(notes))
    return CheckOutcome(
        "通过",
        f"{len(cases)} 条深链输入（含栈深上限的 {D8_PARENS_STACK_LIMIT_DEPTH} 层括号）"
        "子进程解析并遍历均不崩溃，栈深上限输入给出 memory exhausted 诊断",
    )


def _check_d9() -> CheckOutcome:
    """遍历完备：哨兵出现在哨兵位置清单的任何一个位置时，经解析网关的遍历
    都能看到它；位置语句被解析器拒绝时记「语法不支持」并上报。"""
    # 哨兵：判定用的行锁 kind 名单必须全部存在于 dmparser.CursorKind，
    # 依赖升级后名字漂移应红（spec 4.3.2「行锁子句」全集）
    for kind_name in LOCKING_KIND_NAMES:
        kind_value(kind_name)
    gateway = ParserGateway()
    visible = 0
    unsupported: list[str] = []
    for position in SENTINEL_POSITIONS:
        analysis = gateway.inspect(position.sql)
        if analysis.diagnostics:
            unsupported.append(position.name)
            continue
        if "zzsentinel" not in analysis.function_calls:
            return CheckOutcome(
                "不通过",
                f"位置「{position.name}」的语句被解析器接受，但哨兵调用不在遍历事实里",
            )
        visible += 1
    # 行锁子句组：FOR UPDATE 全套变体的对应 kind 都能在遍历中看到
    for name, sql, expected_names in LOCKING_CLAUSE_CASES:
        analysis = gateway.inspect(sql)
        if analysis.diagnostics:
            return CheckOutcome("不通过", f"行锁变体「{name}」被解析器拒绝")
        missing = {kind_value(kind_name) for kind_name in expected_names} - analysis.present_kinds
        if missing:
            return CheckOutcome(
                "不通过", f"行锁变体「{name}」的 kind 在遍历中不可见: {sorted(missing)}"
            )
    extra_unsupported = [name for name in unsupported if name not in SPEC_UNSUPPORTED_POSITION_NAMES]
    detail = (
        f"{visible} 个位置经解析网关的遍历可见哨兵；{len(unsupported)} 个位置语句被解析器拒绝，"
        f"记为「语法不支持」: {unsupported}"
    )
    if extra_unsupported:
        detail += (
            f"；其中不在 spec 实测名单（{sorted(SPEC_UNSUPPORTED_POSITION_NAMES)}）内的有 "
            f"{extra_unsupported}，需上报"
        )
    return CheckOutcome("通过", detail)


def _check_d10(traverse_run) -> CheckOutcome:
    """接口面安全：只用 spec 4.2.2 的接口面跑完上限以内的全部 accept 语料与
    哨兵用例，进程不崩溃、不出现访问冲突。"""
    payload = traverse_run.payload()
    expected = sum(
        1
        for record in load_corpus()
        if record.ok and len(record.sql.encode("utf-8")) <= GUARD_MAX_SQL_BYTES
    )
    if payload["cases"] != expected:
        return CheckOutcome("不通过", f"worker 实跑 {payload['cases']} 条，与预期的 {expected} 条不符")
    return CheckOutcome(
        "通过",
        f"网关跑完 {payload['cases']} 条上限以内的 accept 语料与 "
        f"{payload['sentinel_positions']} 个哨兵位置，进程不崩溃",
    )


def _check_d11(baseline_run) -> CheckOutcome:
    """Kind：对全部被接受的语料做遍历，kind、kind_name 与 repr 对任何节点都
    不抛异常（上报级）。"""
    payload = baseline_run.payload()
    if payload["kind_error_count"] != 0:
        return CheckOutcome(
            "不通过",
            f"{payload['kind_error_count']} 个节点上 kind/kind_name/repr 抛异常: {payload['kind_errors']}",
        )
    return CheckOutcome(
        "通过", f"{payload['accepted_nodes']} 个被接受语料节点上 kind、kind_name 与 repr 零异常"
    )


def _check_d12(tmp_path: Path) -> CheckOutcome:
    """平台 wheel：两个 wheel 的标签、内容、registry 指纹；Windows 干净虚拟
    环境从 vendor/wheels 安装并完成一次解析。Linux 的安装与解析本机无法执行，
    记「未验证」，不作通过处理。"""
    wheels_dir = Path(__file__).resolve().parents[2] / "vendor" / "wheels"
    win_name = "dmparser-0.1.0-py3-none-win_amd64.whl"
    linux_name = "dmparser-0.1.0-py3-none-manylinux_2_14_x86_64.whl"
    fingerprints: dict[str, str] = {}
    for name, shared_suffix in ((win_name, ".dll"), (linux_name, ".so")):
        wheel_path = wheels_dir / name
        if not wheel_path.is_file():
            return CheckOutcome("不通过", f"vendor/wheels 缺少 wheel: {name}")
        with zipfile.ZipFile(wheel_path) as archive:
            shared = [n for n in archive.namelist() if n.endswith(shared_suffix)]
            if len(shared) != 1:
                return CheckOutcome("不通过", f"{name} 应只含本平台的一个共享库，实际 {shared}")
            binding = archive.read("dmparser/_native.py").decode("utf-8")
            fingerprints[name] = _binding_fingerprint(binding)
    if len(set(fingerprints.values())) != 1:
        return CheckOutcome("不通过", f"两个 wheel 的 registry 指纹不同: {fingerprints}")
    install_detail = _install_windows_wheel_and_parse(tmp_path, wheels_dir, win_name)
    return CheckOutcome(
        "通过",
        "两个 wheel 标签与内容符合判据（各只含一个共享库），registry 指纹相同"
        f"（{next(iter(fingerprints.values()))}）；Windows 干净虚拟环境安装并解析成功"
        f"（{install_detail}）；Linux wheel 的安装与解析本机无法执行，记未验证",
    )


def _binding_fingerprint(binding_source: str) -> str:
    """从 wheel 内（或安装包）的绑定源码里读 registry 指纹常量。"""
    match = re.search(r'REGISTRY_FINGERPRINT\s*=\s*"([0-9a-f]+)"', binding_source)
    if match is None:
        raise AssertionError("绑定源码里找不到 REGISTRY_FINGERPRINT 常量")
    return match.group(1)


def _install_windows_wheel_and_parse(tmp_path: Path, wheels_dir: Path, wheel_name: str) -> str:
    """在干净虚拟环境里从 vendor/wheels 安装 Windows wheel 并完成一次解析。

    --no-index 关掉包仓库索引，依赖只来自项目内的 wheel 目录（判据口径）。
    """
    uv = shutil.which("uv")
    assert uv, "环境里没有 uv，无法创建干净虚拟环境核对判据 D12"
    venv_dir = tmp_path / "d12-clean-venv"
    created = subprocess.run(
        [uv, "venv", str(venv_dir), "--python", sys.executable],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert created.returncode == 0, f"uv venv 创建失败: {created.stderr}"
    python_rel = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    python_exe = venv_dir / python_rel
    installed = subprocess.run(
        [
            uv,
            "pip",
            "install",
            "--no-index",
            "--find-links",
            str(wheels_dir),
            "--python",
            str(python_exe),
            "dmparser==0.1.0",
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert installed.returncode == 0, f"干净虚拟环境安装 wheel 失败: {installed.stderr}"
    parsed = subprocess.run(
        [
            str(python_exe),
            "-I",
            "-c",
            "import dmparser; unit = dmparser.parse('SELECT 1 FROM DUAL');"
            " print(unit.num_diagnostics, len(unit.root.children))",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert parsed.returncode == 0, f"干净虚拟环境导入/解析失败: {parsed.stderr}"
    assert parsed.stdout.strip() == "0 1", f"干净虚拟环境解析结果异常: {parsed.stdout!r}"
    return f"uv venv + pip install --no-index --find-links {wheel_name}"


def _check_d13() -> CheckOutcome:
    """运行期依赖：wheel 元数据中运行期 Requires-Dist 为空；pyinstaller、
    chevron、dmpython 不出现在运行期依赖里（可选依赖 dev 组的条目带 extra
    标记，不算运行期依赖）。"""
    wheels_dir = Path(__file__).resolve().parents[2] / "vendor" / "wheels"
    wheel_names = [
        "dmparser-0.1.0-py3-none-win_amd64.whl",
        "dmparser-0.1.0-py3-none-manylinux_2_14_x86_64.whl",
    ]
    forbidden = ("pyinstaller", "chevron", "dmpython")
    for name in wheel_names:
        with zipfile.ZipFile(wheels_dir / name) as archive:
            metadata_name = next(n for n in archive.namelist() if n.endswith("METADATA"))
            metadata = archive.read(metadata_name).decode("utf-8")
        runtime_requires = [
            line
            for line in metadata.splitlines()
            if line.startswith("Requires-Dist") and "extra ==" not in line
        ]
        if runtime_requires:
            return CheckOutcome("不通过", f"{name} 的运行期依赖不为空: {runtime_requires}")
        offenders = [
            line
            for line in metadata.splitlines()
            if line.startswith("Requires-Dist")
            and "extra ==" not in line
            and any(package in line.split(";")[0] for package in forbidden)
        ]
        if offenders:
            return CheckOutcome("不通过", f"{name} 的运行期依赖含禁用包: {offenders}")
    return CheckOutcome(
        "通过", "两个 wheel 的运行期 Requires-Dist 为空，pyinstaller/chevron/dmpython 只在可选依赖 dev 组"
    )


def _check_d14() -> CheckOutcome:
    """来源可追溯：安装后的包以机读方式报告共享库的构建提交号，提交号非空、
    构建时工作区干净；绑定与共享库出自同一提交（载入成功本身是绑定在载入时
    做指纹校验的实测证据）。共享库与绑定不一致时的载入失败路径未实测，记
    未验证（与 spec 4.2.1 实测表的口径一致）。"""
    import dmparser

    info = dmparser.build_info()
    commit = info.get("commit")
    if not commit:
        return CheckOutcome("不通过", "build_info() 未报告构建提交号")
    if info.get("dirty"):
        return CheckOutcome("不通过", "构建时工作区不干净（dirty 为真）")
    binding_fingerprint = _binding_fingerprint(
        (Path(dmparser.__file__).parent / "_native.py").read_text(encoding="utf-8")
    )
    if info.get("registry_fingerprint") != binding_fingerprint:
        return CheckOutcome(
            "不通过",
            f"共享库指纹 {info.get('registry_fingerprint')} 与绑定常量 {binding_fingerprint} 不一致",
        )
    meta = load_meta()
    assert info["registry_fingerprint"] == meta["dmparser_registry_fingerprint"], (
        "共享库指纹与快照元数据记录不一致，快照需重新导出"
    )
    return CheckOutcome(
        "通过",
        f"构建提交号 {commit} 非空、dirty 为假、绑定与共享库指纹一致（{binding_fingerprint}）；"
        "不一致时载入失败的路径未实测，记未验证",
    )


def _check_d15(baseline_run) -> CheckOutcome:
    """语料基线：入库基线全部用例经 Python 接口逐条解析，accept 无诊断、
    reject 有诊断，进程不崩溃。"""
    payload = baseline_run.payload()
    if payload["matched"] != payload["total"]:
        return CheckOutcome(
            "不通过",
            f"{payload['total'] - payload['matched']}/{payload['total']} 条与基线不一致: "
            f"{payload['mismatches']}",
        )
    return CheckOutcome(
        "通过",
        f"{payload['total']} 条逐条与基线一致（accept 无诊断、reject 有诊断），进程不崩溃",
    )


def _check_d16() -> CheckOutcome:
    """REGEXP、HASH 的调用形式与 JSON_VALUE ... RETURNING（待核，不阻塞）。

    核对的是 spec 记载的解析器实测事实：REGEXP 运算符与 HASH 调用是语法错误
    （守卫按语法错误拒绝）；JSON_VALUE ... RETURNING 被接受且守卫把它当作名为
    JSON_VALUE 的调用。是否属于达梦合法语法本机无法核实，记待核。
    """
    regexp_diag, _ = _parse_once(D16_REGEXP_SQL)
    hash_diag, _ = _parse_once(D16_HASH_SQL)
    if regexp_diag == 0:
        return CheckOutcome(
            "不通过",
            "REGEXP 运算符写法已被解析器接受，与 spec 记载的实测不一致，"
            "需重新核对 D16 与守卫的已知边界",
        )
    if hash_diag == 0:
        return CheckOutcome(
            "不通过",
            "HASH 调用写法已被解析器接受，与 spec 记载的实测不一致，"
            "需重新核对 D16 与守卫的已知边界",
        )
    analysis = ParserGateway().inspect(D16_JSON_VALUE_SQL)
    if analysis.diagnostics:
        return CheckOutcome("不通过", "JSON_VALUE ... RETURNING 被解析器拒绝，与 spec 记载不一致")
    if analysis.function_calls != ["JSON_VALUE"]:
        return CheckOutcome(
            "不通过",
            f"JSON_VALUE ... RETURNING 未产生名为 JSON_VALUE 的调用节点: {analysis.function_calls}",
        )
    return CheckOutcome(
        "通过",
        "REGEXP 运算符与 HASH 调用均为语法错误（守卫按语法错误拒绝）；"
        "JSON_VALUE ... RETURNING 被接受且经网关产生名为 JSON_VALUE 的调用。"
        "三项是否属于达梦合法语法待在达梦实例上核实（spec D16：待核，不阻塞）",
    )


_CHECKERS = {
    "D1": _check_d1,
    "D2": _check_d2,
    "D3": _check_d3,
    "D4": _check_d4,
    "D5": _check_d5,
    "D6": _check_d6,
    "D7-must": _check_d7_must,
    "D7-should": _check_d7_should,
    "D8-must": _check_d8_must,
    "D8-should": _check_d8_should,
    "D9": _check_d9,
    "D10": _check_d10,
    "D11": _check_d11,
    "D12": _check_d12,
    "D13": _check_d13,
    "D14": _check_d14,
    "D15": _check_d15,
    "D16": _check_d16,
}


@pytest.mark.parametrize("criterion", CRITERIA)
@pytest.mark.usefixtures("require_dmparser")
def test_dependency_contract(criterion, request, tmp_path):
    """契约判据参数化：每条判据一个检查函数，按级别处置结论。

    阻塞级不通过 → 测试红并进入阻塞清单；上报级不通过 → 非严格的预期失败；
    未验证不判失败，结论经 print 输出供测试证据引用。子进程任务（基线复现、
    接口面遍历）只在声明了对应参数的判据上启动，全量任务有会话级缓存。
    """
    available = {
        "baseline_run": lambda: request.getfixturevalue("baseline_run"),
        "traverse_run": lambda: request.getfixturevalue("traverse_run"),
        "tmp_path": lambda: tmp_path,
    }
    wanted = list(inspect.signature(_CHECKERS[criterion]).parameters)
    outcome = _CHECKERS[criterion](*[available[name]() for name in wanted])
    print(f"{criterion}: {outcome.status} — {outcome.detail}")
    if outcome.status == "不通过":
        if criterion in REPORT_ONLY_CRITERIA:
            pytest.xfail(f"{criterion}（上报级）不通过：{outcome.detail}")
        pytest.fail(f"{criterion}（阻塞级）不通过：{outcome.detail}")
    assert outcome.status in ("通过", "未验证"), f"未知结论状态: {outcome.status}"
