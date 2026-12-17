"""依赖接入验证的测试支持模块（checklist §3）。

四件事：
- 加载语料快照并核对元数据（快照由 scripts/export_sql_guard_corpus.py 导出，
  不手工编辑）
- 推导期望结论的独立实现（spec「测试接缝」的推导规则；只读网关给出的事实，
  不调用守卫的判定代码）
- spec 4.2.1 判据的输入数据：哨兵位置清单、行锁子句组、各判据的语句与边界输入
- 子进程运行器与 worker 任务入口：崩溃类判据（长输入、深链、全量语料、
  多网关并发）必须在子进程里跑（spec「测试接缝」），崩溃、挂起与超时同样算失败
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import subprocess
import sys
import threading
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import dmparser

REPO_ROOT = Path(__file__).resolve().parent.parent
CORPUS_DIR = REPO_ROOT / "tests" / "resources" / "sql_guard"
SNAPSHOT_PATH = CORPUS_DIR / "dmparser_sql_cases.jsonl"
META_PATH = CORPUS_DIR / "dmparser_sql_cases.meta.json"

# 守卫输入长度上限：16000 字节 UTF-8（spec 4.3.4「输入长度上限」）。支持模块独立
# 声明此数值供崩溃类判据构造输入，测试里与网关常量比对（哨兵：上限取值漂移应红）。
GUARD_MAX_SQL_BYTES = 16000

# worker 任务的进程级超时：全量语料任务给足余量；单条输入沿用 dm-sql-parser
# 自己的深链测试的 240 秒口径（tests/python/test_deep_nesting.py 的 worker 超时）
WORKER_TIMEOUT_FULL = 600
WORKER_TIMEOUT_INPUT = 240
# 并发复现用例的线程数与每线程的 inspect 次数：每个线程持一个独立构造的网关。
# 解析库维护进程级的全局上下文，串行化必须是进程级的，与网关实例数无关
CONCURRENT_THREADS = 4
CONCURRENT_INSPECTS_PER_THREAD = 200
# 并发用例的进程级超时：串行化成立时 4×200 次不到 5 秒；锁失效时表现是访问冲突、
# 堆损坏终止或挂起，超时与崩溃同样算失败
WORKER_TIMEOUT_CONCURRENCY = 60


# ---------------------------------------------------------------------------
# 语料快照的加载与核对
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CaseRecord:
    """快照中的一条用例（字段与导出脚本的键序一致）。"""

    file: str  # 来源文件，相对 dm-sql-parser 仓库根的 POSIX 路径
    line: int  # 来源文件内 1 起物理行号
    sql_sha1: str  # SQL 原文 sha1 十六进制前 12 位（dm-sql-parser 基线口径）
    ok: bool  # 入库基线结论：True=解析器接受 / False=拒绝
    sql: str  # SQL 原文


def sql_sha1(sql: str) -> str:
    """SQL 原文的 sha1 十六进制前 12 位；按原文计算，不做 strip。"""
    return hashlib.sha1(sql.encode("utf-8")).hexdigest()[:12]


def load_meta() -> dict:
    """读取快照元数据。"""
    return json.loads(META_PATH.read_text(encoding="utf-8"))


def load_corpus() -> list[CaseRecord]:
    """加载全部快照用例。"""
    records: list[CaseRecord] = []
    with open(SNAPSHOT_PATH, "r", encoding="utf-8") as f:
        for line in f:
            obj = json.loads(line)
            records.append(
                CaseRecord(
                    file=obj["file"],
                    line=obj["line"],
                    sql_sha1=obj["sql_sha1"],
                    ok=obj["ok"],
                    sql=obj["sql"],
                )
            )
    return records


def verify_meta_matches_installed() -> str:
    """核对元数据记录的 dmparser 版本、构建提交号与 registry 指纹等于安装包的自报值。

    返回安装包的自报描述；不一致时抛 AssertionError（快照与共享库版本绑定）。
    """
    import dmparser

    meta = load_meta()
    version = importlib.metadata.version("dmparser")
    info = dmparser.build_info()
    assert version == meta["dmparser_version"], (
        f"安装的 dmparser 版本 {version} 与快照元数据记录的 "
        f"{meta['dmparser_version']} 不一致，快照需重新导出"
    )
    assert info["commit"] == meta["dmparser_build_commit"], (
        f"安装的 dmparser 构建提交号 {info['commit']} 与快照元数据记录的 "
        f"{meta['dmparser_build_commit']} 不一致，快照需重新导出"
    )
    assert info["registry_fingerprint"] == meta["dmparser_registry_fingerprint"], (
        f"安装的 dmparser registry 指纹 {info['registry_fingerprint']} 与快照元数据"
        f"记录的 {meta['dmparser_registry_fingerprint']} 不一致，快照需重新导出"
    )
    return f"dmparser=={version} commit={info['commit']} fingerprint={info['registry_fingerprint']}"


def verify_snapshot() -> dict:
    """核对快照文件与元数据的一致性，返回元数据。

    核对三件事：快照文件未被改动（SHA-256 锚点）、条数与 accept/reject 计数、
    每条记录的 sql_sha1 与 SQL 原文自洽。
    """
    meta = load_meta()
    digest = hashlib.sha256(SNAPSHOT_PATH.read_bytes()).hexdigest()
    assert digest == meta["snapshot_sha256"], (
        "快照文件的 SHA-256 与元数据记录不一致：快照不允许手工编辑，"
        "依赖升级时用 scripts/export_sql_guard_corpus.py 重新导出"
    )
    records = load_corpus()
    assert len(records) == meta["total"], (
        f"快照条数 {len(records)} 与元数据记录 {meta['total']} 不一致"
    )
    accept = sum(1 for record in records if record.ok)
    assert accept == meta["accept"], (
        f"快照 accept 条数 {accept} 与元数据记录 {meta['accept']} 不一致"
    )
    mismatched = [
        f"{record.file}:{record.line}" for record in records if record.sql_sha1 != sql_sha1(record.sql)
    ]
    assert not mismatched, f"sql_sha1 与 SQL 原文不一致的用例：{mismatched[:5]}"
    return meta


# ---------------------------------------------------------------------------
# 推导期望结论的独立实现（spec「测试接缝」推导规则）
# ---------------------------------------------------------------------------

# 查询类顶层 kind（spec 4.3.2「查询类语句」）
QUERY_KIND_NAMES = (
    "DM_STMT_SELECT",
    "DM_STMT_SET_OPERATION",
    "DM_CLAUSE_SET_OP_PAREN_WRAP",
)

# 行锁子句 kind 全集（spec 4.3.2「行锁子句」）
LOCKING_KIND_NAMES = (
    "DM_CLAUSE_LOCKING_CLAUSE_LIST",
    "DM_CLAUSE_LOCKING",
    "DM_CLAUSE_LOCKING_LIST",
    "DM_CLAUSE_LOCKING_OF",
    "DM_PARAM_LOCK_STRENGTH",
    "DM_PARAM_LOCK_STRENGTH_FORUPDATE",
    "DM_PARAM_LOCK_STRENGTH_FORSHARE",
    "DM_PARAM_LOCK_STRENGTH_FORKEYSHARE",
    "DM_PARAM_LOCK_STRENGTH_FORNOKEYUPDATE",
    "DM_PARAM_LOCK_WAIT",
    "DM_PARAM_LOCK_WAIT_NOWAIT",
    "DM_PARAM_LOCK_WAIT_EXPR",
    "DM_PARAM_LOCK_WAIT_EXPR_SKIP_LOCKED",
    "DM_PARAM_LOCK_WAIT_CONST_SKIP_LOCKED",
    "DM_PARAM_LOCK_WAIT_SKIP_LOCKED_ONLY",
    "DM_PARAM_LOCK_WAIT_BLOCK",
    "DM_PARAM_LOCK_WAIT_SKIP",
    "DM_PARAM_LOCK_WAIT_ERROR",
    "DM_PARAM_LOCK_WAIT_TIMEOUT",
    "DM_PARAM_LOCK_WAIT_CLAUSE",
    "DM_PARAM_LOCK_CLAUSE",
    "DM_PARAM_LOCK_CLAUSE_FOR_UPDATE",
    "DM_PARAM_WAIT_SEC",
    "DM_OPT_SHARE",
    "DM_OPT_EXCLUSIVE",
)

# SELECT INTO kind 全集（spec 4.3.2「SELECT INTO」）
INTO_KIND_NAMES = (
    "DM_CLAUSE_INTO",
    "DM_PARAM_INTO",
    "DM_PARAM_INTO_STANDARD",
    "DM_PARAM_INTO_BULK_COLLECT",
)

# WITH FUNCTION 定义节点（spec 4.3.2「函数调用」：见到定义即按名单外的调用拒绝）
WITH_FUNCTION_DEF_KIND_NAME = "DM_CLAUSE_WITH_FUNCTION_DEF"

_KIND_VALUES_CACHE: dict[str, int] = {}


def kind_value(name: str) -> int:
    """按名字从 dmparser.CursorKind 取整数 kind（spec 4.2.2；结果缓存）。"""
    value = _KIND_VALUES_CACHE.get(name)
    if value is None:
        import dmparser

        value = int(getattr(dmparser.CursorKind, name).value)
        _KIND_VALUES_CACHE[name] = value
    return value


@dataclass
class FieldFacts:
    """推导期望结论所需的语法树事实子集（与解析网关的 SqlAnalysis 同形）。

    独立定义而不复用守卫的数据类，保证推导不依赖守卫代码；测试端从
    SqlAnalysis 逐字段复制构造。
    """

    top_level_kinds: list[int]
    present_kinds: set[int]
    function_calls: list[str]
    qualified_calls: dict[str, int]
    sequence_refs: dict[str, int]
    mixed_case_calls: list[str]
    type_name_shaped_calls: list[str]  # CONVERT 首位上带实参、来源不是内建 SQL 类型的名字


def derive_expected_conclusion(
    sql: str, baseline_ok: bool, facts: FieldFacts, allowlist: frozenset[str]
) -> str:
    """按 spec「测试接缝」的推导规则机械得出期望结论。

    顺序固定：超过上限 TOO_LONG；基线 reject SYNTAX_ERROR；其余按语法树事实
    依次判顶层语句数、查询类、行锁、INTO、序列取值、名单外调用（含 WITH
    FUNCTION 定义节点），全部通过才 OK。调用判定不读守卫代码：带限定名的
    调用、引号内非全大写的名字，以及 CONVERT 首位上以类型名形状出现且带
    实参的名字，一律算不在名单内（spec 推导规则第 3 步）。
    """
    if len(sql.encode("utf-8")) > GUARD_MAX_SQL_BYTES:
        return "TOO_LONG"
    if not baseline_ok:
        return "SYNTAX_ERROR"
    if not facts.top_level_kinds:
        return "EMPTY"
    if len(facts.top_level_kinds) > 1:
        return "MULTI_STATEMENT"
    if facts.top_level_kinds[0] not in {kind_value(name) for name in QUERY_KIND_NAMES}:
        return "NOT_QUERY"
    locking = {kind_value(name) for name in LOCKING_KIND_NAMES}
    if facts.present_kinds & locking:
        return "LOCKING_CLAUSE"
    into = {kind_value(name) for name in INTO_KIND_NAMES}
    if facts.present_kinds & into:
        return "SELECT_INTO"
    if facts.sequence_refs:
        return "SEQUENCE_REFERENCE"
    if kind_value(WITH_FUNCTION_DEF_KIND_NAME) in facts.present_kinds:
        return "DISALLOWED_CALL"
    if (
        facts.qualified_calls
        or facts.mixed_case_calls
        or facts.type_name_shaped_calls
    ):
        return "DISALLOWED_CALL"
    # 名单是大写名字的集合，调用名按大写后匹配（spec 4.3.2「函数调用」的匹配规则）
    if any(name.upper() not in allowlist for name in facts.function_calls):
        return "DISALLOWED_CALL"
    return "OK"


# ---------------------------------------------------------------------------
# spec 4.2.1 判据的输入数据
# ---------------------------------------------------------------------------

# D9 的哨兵调用名：出现在每个语法位置上的编造调用（spec 4.2.1「哨兵位置清单」）
SENTINEL_CALL = "zzsentinel(1)"

# D1 行注释：四种写法（spec 4.2.1 D1）
D1_LINE_COMMENT_CASES = [
    ("行尾注释", "SELECT 1 FROM DUAL -- c"),
    ("以注释开头的行", "-- c\nSELECT 1 FROM DUAL"),
    ("注释后换行接 FROM", "SELECT 1 -- c\nFROM DUAL"),
    ("结尾只有注释没有换行", "SELECT 1 FROM DUAL\n-- c"),
]

# D2 字符串内的撇号（spec 4.2.1 D2）
D2_SQL = "SELECT 'It''s' FROM DUAL"
D2_EXPECTED_STRING_TEXT = "'It''s'"

# D3 国家字符集前缀：大写 N 与小写 n（spec 4.2.1 D3）
D3_CASES = [
    ("大写 N 前缀", "SELECT N'中文' FROM DUAL"),
    ("小写 n 前缀", "SELECT n'中文' FROM DUAL"),
]

# D4 十六个内建函数名的调用写法：全部取自 dm-sql-parser 语料中基线为 accept
# 的调用用例（select/func_arg_arity_test.jsonl、keyword_func_name_test.jsonl、
# convert_type_position_test.jsonl），即「按达梦手册的参数形式写成调用」的
# 该仓库实测口径（spec 4.2.1 D4）
D4_FUNCTION_CALL_CASES = [
    ("IFNULL", "SELECT IFNULL(1, 2) FROM DUAL"),
    ("DATEADD", "SELECT DATEADD(DD, 1, DATE '2020-01-01') FROM DUAL"),
    ("DATEDIFF", "SELECT DATEDIFF(DD, DATE '2020-01-01', DATE '2020-01-02') FROM DUAL"),
    ("DATEPART", "SELECT DATEPART(YYYY, DATE '2020-01-01') FROM DUAL"),
    ("TIMESTAMPADD", "SELECT TIMESTAMPADD(SQL_TSI_DAY, 1, TIMESTAMP '2020-01-01 00:00:00') FROM DUAL"),
    (
        "TIMESTAMPDIFF",
        "SELECT TIMESTAMPDIFF(SQL_TSI_DAY, TIMESTAMP '2020-01-01 00:00:00', "
        "TIMESTAMP '2020-01-02 00:00:00') FROM DUAL",
    ),
    ("LNNVL", "SELECT LNNVL(1 = 1) FROM DUAL"),
    ("CONVERT", "SELECT CONVERT(VARCHAR(10), 123) FROM DUAL"),
    ("REPEAT", "SELECT REPEAT('a', 3) FROM DUAL"),
    ("DAY", "SELECT DAY(DATE '2020-01-01') FROM DUAL"),
    ("HOUR", "SELECT HOUR(TIMESTAMP '2020-01-01 00:00:00') FROM DUAL"),
    ("MINUTE", "SELECT MINUTE(TIMESTAMP '2020-01-01 00:00:00') FROM DUAL"),
    ("MONTH", "SELECT MONTH(DATE '2020-01-01') FROM DUAL"),
    ("SECOND", "SELECT SECOND(TIMESTAMP '2020-01-01 00:00:00') FROM DUAL"),
    ("YEAR", "SELECT YEAR(DATE '2020-01-01') FROM DUAL"),
    ("LOG", "SELECT LOG(1, 2) FROM DUAL"),
]

# D4 的后半判据：八个名字单独作表名或列名时不产生函数节点（spec 4.2.1 D4）
D4_BARE_NAME_KINDS = ("DAY", "HOUR", "MINUTE", "MONTH", "SECOND", "YEAR", "LOG", "HASH")

# D5 Hint 位置的三种写法（spec 4.2.1 D5）
D5_CASES = [
    ("选择列表前的 Hint", "SELECT /*+ hint */ 1 FROM DUAL"),
    ("TOP 之后的 Hint", "SELECT TOP 1 /*+ hint */ * FROM t"),
    ("结尾注释位置的第二个 Hint", "SELECT /*+ hint */ 1 FROM DUAL /*+ hint */ WHERE 1 = 1"),
]

# D6 LISTAGG 溢出子句的三种手册形式（spec 4.2.1 D6；上报级）
D6_CASES = [
    ("ON OVERFLOW ERROR", "SELECT LISTAGG(name, ',') ON OVERFLOW ERROR WITHIN GROUP (ORDER BY id) FROM t"),
    (
        "ON OVERFLOW TRUNCATE WITH COUNT",
        "SELECT LISTAGG(name, ',') ON OVERFLOW TRUNCATE '...' WITH COUNT "
        "WITHIN GROUP (ORDER BY id) FROM t",
    ),
    (
        "ON OVERFLOW TRUNCATE WITHOUT COUNT",
        "SELECT LISTAGG(name, ',') ON OVERFLOW TRUNCATE WITHOUT COUNT "
        "WITHIN GROUP (ORDER BY id) FROM t",
    ),
]

# D16 的实测语句（spec 4.2.1 D16：是否属于达梦合法语法待核实）
D16_REGEXP_SQL = "SELECT 'abc' REGEXP 'a' FROM DUAL"
D16_HASH_SQL = "SELECT HASH('x') FROM DUAL"
D16_JSON_VALUE_SQL = "SELECT JSON_VALUE(doc, '$.a' RETURNING VARCHAR(100)) FROM t"

# D7 必须满足：接近上限的四类输入的填充长度。四条都构造到 15900 字节以上、
# 不超过守卫上限（spec 4.2.1 D7：接近上限的单个字面量、单个标识符、空白串、
# Hint 正文）
D7_NEAR_LIMIT_FILLER_BYTES = 15900

# D7 必须满足的四类输入的名称（构造见 near_limit_case）
D7_INPUT_KINDS = ("长字符串字面量", "长标识符", "长空白串", "长 Hint 正文")

# D8 应当满足的输入取自 dm-sql-parser 的 tests/python/test_deep_nesting.py
# （spec 4.2.1 D8 列举的五个：20 万项链式表达式、9000 与 12000 层括号、
# 2600 层派生表、3 万项 UNION 链）
D8_DEEP_CHAIN_ITEMS = 200_000
D8_PARENS_SHALLOW_DEPTH = 9_000
D8_PARENS_STACK_LIMIT_DEPTH = 12_000
D8_DERIVED_TABLE_DEPTH = 2_600
D8_UNION_LINKS = 30_000
# 超过解析器栈深上限的输入给出的诊断消息（spec 4.2.1 D8）
D8_STACK_EXHAUSTED_MESSAGE = "memory exhausted"


def near_limit_case(kind: str) -> str:
    """构造 D7 必须满足的一类接近上限的输入（字节长但不超守卫上限）。"""
    base, filler_char = {
        "长字符串字面量": ("SELECT '{}' FROM DUAL", "a"),
        "长标识符": ("SELECT {} FROM t", "a"),
        "长空白串": ("SELECT 1{}FROM DUAL", " "),
        "长 Hint 正文": ("SELECT /*+{}*/ 1 FROM DUAL", "h"),
    }[kind]
    filler_len = D7_NEAR_LIMIT_FILLER_BYTES - len(base.encode("utf-8")) + 2
    return base.format(filler_char * filler_len)


def dense_chain_sql() -> str:
    """D8 必须满足：守卫上限以内能容纳的最密加法链（spec 4.3.4：约 8000 项）。"""
    items = (GUARD_MAX_SQL_BYTES - len("SELECT  FROM DUAL")) // 2
    return "SELECT " + "+".join(["1"] * items) + " FROM DUAL"


def deep_parens_sql(depth: int) -> str:
    """D8：指定层数的括号嵌套表达式（test_deep_nesting 的 _parens 口径）。"""
    return f"SELECT {'(' * depth}1{')' * depth} FROM DUAL"


def deep_derived_tables_sql(depth: int) -> str:
    """D8：指定层数的派生表嵌套（test_deep_nesting 的 _subquery 口径）。"""
    sql = "SELECT 1 FROM DUAL"
    for _ in range(depth):
        sql = f"SELECT * FROM ({sql})"
    return sql


def deep_union_chain_sql(links: int) -> str:
    """D8：指定项数的 UNION 链（test_deep_nesting 的 _union_chain 口径）。"""
    return " UNION ".join(["SELECT 1 FROM DUAL"] * (links + 1))


# spec 实测记录的 7 个「语法不支持」位置名（哨兵语句被解析器拒绝；spec 4.2.1
# 哨兵位置清单实测段）。仅用于对照上报，不作为 D9 的通过标准。
SPEC_UNSUPPORTED_POSITION_NAMES = frozenset(
    {
        "LIKE ... ESCAPE",
        "数组下标",
        "TOP n",
        "PIVOT ... IN (...)",
        "UNPIVOT ... IN (...)",
        "DATE 字面量",
        "INTERVAL",
    }
)


@dataclass(frozen=True)
class SentinelPosition:
    """哨兵位置：把哨兵调用放在该语法位置上的一条语句（spec 4.2.1 清单）。"""

    name: str  # 清单条目名
    group: str  # 语法分组名
    sql: str  # 哨兵语句
    in_spec_count: bool = True  # 是否计入 spec「共 67 个」的清单位置


# 哨兵位置清单（spec 4.2.1）：67 个清单位置 + 4 个附加核对位置（= ANY 的两个
# 形式与 SUBSTRING 的第 2、3 个参数；spec 清单条目下「另有」「三个参数」的展开）。
# 语句写法以 dm-sql-parser 语料中的同类用例为模板。
SENTINEL_POSITIONS = [
    # 投影与表达式（20）
    SentinelPosition("选择列表", "投影与表达式", f"SELECT {SENTINEL_CALL} FROM DUAL"),
    SentinelPosition("WHERE 等值", "投影与表达式", f"SELECT 1 FROM DUAL WHERE {SENTINEL_CALL} = 1"),
    SentinelPosition("BETWEEN 左侧", "投影与表达式", f"SELECT 1 FROM DUAL WHERE {SENTINEL_CALL} BETWEEN 1 AND 2"),
    SentinelPosition("BETWEEN 右侧", "投影与表达式", f"SELECT 1 FROM DUAL WHERE 1 BETWEEN {SENTINEL_CALL} AND 2"),
    SentinelPosition("LIKE 模式", "投影与表达式", f"SELECT 1 FROM DUAL WHERE 'a' LIKE {SENTINEL_CALL}"),
    SentinelPosition("LIKE ... ESCAPE", "投影与表达式", f"SELECT 1 FROM DUAL WHERE 'a' LIKE 'b%' ESCAPE {SENTINEL_CALL}"),
    SentinelPosition("函数的嵌套实参", "投影与表达式", f"SELECT ABS({SENTINEL_CALL}) FROM DUAL"),
    SentinelPosition("CASE 的条件", "投影与表达式", f"SELECT CASE WHEN {SENTINEL_CALL} = 1 THEN 2 ELSE 3 END FROM DUAL"),
    SentinelPosition("CASE 的结果", "投影与表达式", f"SELECT CASE WHEN 1 = 1 THEN {SENTINEL_CALL} ELSE 3 END FROM DUAL"),
    SentinelPosition("CASE 的默认值", "投影与表达式", f"SELECT CASE WHEN 1 = 2 THEN 2 ELSE {SENTINEL_CALL} END FROM DUAL"),
    SentinelPosition("CAST 实参", "投影与表达式", f"SELECT CAST({SENTINEL_CALL} AS INT) FROM DUAL"),
    SentinelPosition("中缀类型转换", "投影与表达式", f"SELECT {SENTINEL_CALL}::INT FROM DUAL"),
    SentinelPosition("算术操作数", "投影与表达式", f"SELECT 1 + {SENTINEL_CALL} FROM DUAL"),
    SentinelPosition("一元操作数", "投影与表达式", f"SELECT -{SENTINEL_CALL} FROM DUAL"),
    SentinelPosition("行表达式", "投影与表达式", f"SELECT ({SENTINEL_CALL}, 2) FROM DUAL"),
    SentinelPosition("连接操作数", "投影与表达式", f"SELECT 1 FROM t1 JOIN t2 ON {SENTINEL_CALL} = t1.a"),
    SentinelPosition("COUNT(DISTINCT ...) 的实参", "投影与表达式", f"SELECT COUNT(DISTINCT {SENTINEL_CALL}) FROM DUAL"),
    SentinelPosition("IS NULL 的操作数", "投影与表达式", f"SELECT 1 FROM DUAL WHERE {SENTINEL_CALL} IS NULL"),
    SentinelPosition("数组下标", "投影与表达式", f"SELECT arr[{SENTINEL_CALL}] FROM t"),
    SentinelPosition("ROWNUM 比较", "投影与表达式", f"SELECT 1 FROM DUAL WHERE ROWNUM <= {SENTINEL_CALL}"),
    # IN 族（5）
    SentinelPosition("IN 值列表", "IN 族", f"SELECT 1 FROM DUAL WHERE 1 IN ({SENTINEL_CALL})"),
    SentinelPosition("NOT IN 值列表", "IN 族", f"SELECT 1 FROM DUAL WHERE 1 NOT IN ({SENTINEL_CALL})"),
    SentinelPosition(
        "行表达式 IN 元组列表", "IN 族", f"SELECT 1 FROM DUAL WHERE (a, b) IN (({SENTINEL_CALL}, 2))"
    ),
    SentinelPosition(
        "IN 子查询", "IN 族", f"SELECT 1 FROM DUAL WHERE 1 IN (SELECT {SENTINEL_CALL} FROM t2)"
    ),
    SentinelPosition(
        "行表达式 IN 子查询",
        "IN 族",
        f"SELECT 1 FROM DUAL WHERE (a, b) IN (SELECT {SENTINEL_CALL}, 2 FROM t2)",
    ),
    # 子查询与公共表表达式（4；WITH FUNCTION 的正文不在清单里，spec 4.2.1）
    SentinelPosition(
        "FROM 子查询", "子查询与公共表表达式", f"SELECT 1 FROM (SELECT {SENTINEL_CALL} FROM DUAL) dt"
    ),
    SentinelPosition(
        "EXISTS 子查询",
        "子查询与公共表表达式",
        f"SELECT 1 FROM DUAL WHERE EXISTS (SELECT 1 FROM t2 WHERE {SENTINEL_CALL} = 1)",
    ),
    SentinelPosition(
        "标量子查询体", "子查询与公共表表达式", f"SELECT (SELECT {SENTINEL_CALL} FROM DUAL) FROM DUAL"
    ),
    SentinelPosition(
        "公共表表达式体",
        "子查询与公共表表达式",
        f"WITH c AS (SELECT {SENTINEL_CALL} FROM DUAL) SELECT * FROM c",
    ),
    # 连接与表引用（5）
    SentinelPosition("JOIN ... ON", "连接与表引用", f"SELECT 1 FROM t1 JOIN t2 ON t1.a = {SENTINEL_CALL}"),
    SentinelPosition(
        "连接左侧的子查询表引用",
        "连接与表引用",
        f"SELECT 1 FROM (SELECT {SENTINEL_CALL} FROM DUAL) a JOIN t2 ON a.c = 1",
    ),
    SentinelPosition(
        "连接右侧的子查询表引用",
        "连接与表引用",
        f"SELECT 1 FROM t1 JOIN (SELECT {SENTINEL_CALL} FROM DUAL) b ON 1 = 1",
    ),
    SentinelPosition("表函数 TABLE(...)", "连接与表引用", f"SELECT 1 FROM TABLE({SENTINEL_CALL})"),
    SentinelPosition(
        "闪回 AS OF TIMESTAMP 的表后缀",
        "连接与表引用",
        f"SELECT a FROM t AS OF TIMESTAMP {SENTINEL_CALL}",
    ),
    # 分组与排序（6）
    SentinelPosition("GROUP BY", "分组与排序", f"SELECT a FROM t GROUP BY {SENTINEL_CALL}"),
    SentinelPosition(
        "HAVING", "分组与排序", f"SELECT a FROM t GROUP BY a HAVING {SENTINEL_CALL} = 1"
    ),
    SentinelPosition("ORDER BY", "分组与排序", f"SELECT a FROM t ORDER BY {SENTINEL_CALL}"),
    SentinelPosition("TOP n", "分组与排序", f"SELECT TOP {SENTINEL_CALL} * FROM t"),
    SentinelPosition("LIMIT", "分组与排序", f"SELECT a FROM t LIMIT {SENTINEL_CALL}"),
    SentinelPosition("OFFSET", "分组与排序", f"SELECT a FROM t LIMIT 1 OFFSET {SENTINEL_CALL}"),
    # 窗口与分析函数（7）
    SentinelPosition(
        "窗口 PARTITION BY", "窗口与分析函数", f"SELECT SUM(x) OVER (PARTITION BY {SENTINEL_CALL}) FROM t"
    ),
    SentinelPosition(
        "窗口 ORDER BY", "窗口与分析函数", f"SELECT SUM(x) OVER (ORDER BY {SENTINEL_CALL}) FROM t"
    ),
    SentinelPosition(
        "窗口帧边界",
        "窗口与分析函数",
        f"SELECT SUM(x) OVER (ORDER BY a ROWS BETWEEN 1 PRECEDING AND {SENTINEL_CALL} FOLLOWING) FROM t",
    ),
    SentinelPosition(
        "窗口子句定义",
        "窗口与分析函数",
        f"SELECT SUM(x) OVER w FROM t WINDOW w AS (PARTITION BY {SENTINEL_CALL} ORDER BY a)",
    ),
    SentinelPosition(
        "命名窗口的 PARTITION BY",
        "窗口与分析函数",
        f"SELECT MAX(a) OVER w FROM t WINDOW w AS (PARTITION BY {SENTINEL_CALL})",
    ),
    SentinelPosition(
        "WITHIN GROUP (ORDER BY ...)",
        "窗口与分析函数",
        f"SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY {SENTINEL_CALL}) FROM t",
    ),
    SentinelPosition(
        "KEEP 的排序",
        "窗口与分析函数",
        f"SELECT MIN(sal) KEEP (DENSE_RANK FIRST ORDER BY {SENTINEL_CALL}) FROM t",
    ),
    # 层次查询（2）
    SentinelPosition("CONNECT BY", "层次查询", f"SELECT LEVEL FROM DUAL CONNECT BY {SENTINEL_CALL} > 0"),
    SentinelPosition(
        "START WITH",
        "层次查询",
        f"SELECT id FROM t START WITH {SENTINEL_CALL} = 1 CONNECT BY PRIOR id = pid",
    ),
    # 集合运算（3）
    SentinelPosition(
        "集合运算分支", "集合运算", f"SELECT {SENTINEL_CALL} FROM DUAL UNION SELECT 2 FROM DUAL"
    ),
    SentinelPosition(
        "FROM 子查询中带括号的集合运算",
        "集合运算",
        f"SELECT 1 FROM ((SELECT {SENTINEL_CALL} FROM DUAL) UNION (SELECT 2 FROM DUAL)) dt",
    ),
    SentinelPosition(
        "公共表表达式体中的集合运算",
        "集合运算",
        f"WITH c AS ((SELECT {SENTINEL_CALL} FROM DUAL) UNION ALL (SELECT 2 FROM DUAL)) SELECT * FROM c",
    ),
    # 透视与其它子句（8）
    SentinelPosition(
        "PIVOT ... IN (...)", "透视与其它子句", f"SELECT * FROM t PIVOT (COUNT(a) FOR p IN ({SENTINEL_CALL}))"
    ),
    SentinelPosition(
        "PIVOT 的聚合函数本身", "透视与其它子句", f"SELECT * FROM t PIVOT ({SENTINEL_CALL} FOR p IN ('a'))"
    ),
    SentinelPosition(
        "PIVOT 的聚合实参",
        "透视与其它子句",
        f"SELECT * FROM t PIVOT (SUM({SENTINEL_CALL}) FOR p IN ('a'))",
    ),
    SentinelPosition(
        "UNPIVOT ... IN (...)",
        "透视与其它子句",
        f"SELECT * FROM t UNPIVOT (v FOR k IN ({SENTINEL_CALL}))",
    ),
    SentinelPosition(
        "PIVOT 的来源子查询",
        "透视与其它子句",
        f"SELECT * FROM (SELECT {SENTINEL_CALL} FROM DUAL) PIVOT (COUNT(a) FOR p IN ('a'))",
    ),
    SentinelPosition(
        "UNPIVOT 的来源子查询",
        "透视与其它子句",
        f"SELECT * FROM (SELECT {SENTINEL_CALL} FROM DUAL) UNPIVOT (v FOR k IN (c1, c2))",
    ),
    SentinelPosition("SAMPLE(...)", "透视与其它子句", f"SELECT 1 FROM t SAMPLE({SENTINEL_CALL})"),
    SentinelPosition(
        "FOR XML PATH(...)", "透视与其它子句", f"SELECT a FROM t FOR XML PATH({SENTINEL_CALL})"
    ),
    # 特殊形式（7；SUBSTRING 的三个参数计 1 个清单位置，哨兵放第 1 个参数）
    SentinelPosition("DATE 字面量", "特殊形式", f"SELECT DATE {SENTINEL_CALL} FROM DUAL"),
    SentinelPosition("INTERVAL", "特殊形式", f"SELECT INTERVAL {SENTINEL_CALL} FROM DUAL"),
    SentinelPosition("EXTRACT 的源", "特殊形式", f"SELECT EXTRACT(YEAR FROM {SENTINEL_CALL}) FROM DUAL"),
    SentinelPosition("TRIM 的源", "特殊形式", f"SELECT TRIM({SENTINEL_CALL}) FROM DUAL"),
    SentinelPosition("SUBSTRING 的三个参数", "特殊形式", f"SELECT SUBSTRING({SENTINEL_CALL}, 1, 2) FROM DUAL"),
    SentinelPosition("DECODE 的结果", "特殊形式", f"SELECT DECODE(1, 1, {SENTINEL_CALL}) FROM DUAL"),
    SentinelPosition("COALESCE 的实参", "特殊形式", f"SELECT COALESCE({SENTINEL_CALL}, 2) FROM DUAL"),
    # 附加核对位置（不计入 spec 的 67 个清单位置）
    SentinelPosition(
        "= ANY (列表)", "IN 族（附加）", f"SELECT 1 FROM DUAL WHERE 1 = ANY ({SENTINEL_CALL}, 2)", False
    ),
    SentinelPosition(
        "= ANY (子查询)",
        "IN 族（附加）",
        f"SELECT 1 FROM DUAL WHERE 1 = ANY (SELECT {SENTINEL_CALL} FROM t2)",
        False,
    ),
    SentinelPosition(
        "SUBSTRING 的第 2 个参数",
        "特殊形式（附加）",
        "SELECT SUBSTRING('abc', zzsentinel(1), 2) FROM DUAL",
        False,
    ),
    SentinelPosition(
        "SUBSTRING 的第 3 个参数",
        "特殊形式（附加）",
        "SELECT SUBSTRING('abc', 1, zzsentinel(1)) FROM DUAL",
        False,
    ),
]

# 清单位置规模哨兵：spec 4.2.1「共 67 个」，漂移应红
assert len([p for p in SENTINEL_POSITIONS if p.in_spec_count]) == 67

# 行锁子句组（spec 4.2.1 哨兵位置清单「行锁子句」）：变体语句与该变体应当
# 在遍历中看到的行锁 kind（kind 名出自 spec 4.3.2「行锁子句」全集）
LOCKING_CLAUSE_CASES = [
    (
        "FOR UPDATE",
        "SELECT * FROM t FOR UPDATE",
        ("DM_CLAUSE_LOCKING_CLAUSE_LIST", "DM_CLAUSE_LOCKING", "DM_PARAM_LOCK_STRENGTH_FORUPDATE"),
    ),
    (
        "FOR UPDATE OF 列表",
        "SELECT * FROM t FOR UPDATE OF c1, c2",
        ("DM_CLAUSE_LOCKING_OF",),
    ),
    (
        "NOWAIT",
        "SELECT * FROM t FOR UPDATE NOWAIT",
        ("DM_PARAM_LOCK_WAIT_NOWAIT",),
    ),
    (
        "WAIT n",
        "SELECT * FROM t FOR UPDATE WAIT 3",
        ("DM_PARAM_LOCK_WAIT_EXPR",),
    ),
    (
        "SKIP LOCKED",
        "SELECT * FROM t FOR UPDATE SKIP LOCKED",
        ("DM_PARAM_LOCK_WAIT_SKIP_LOCKED_ONLY",),
    ),
    (
        "FOR UPDATE OF 与 NOWAIT 组合",
        "SELECT * FROM t FOR UPDATE OF c1 NOWAIT",
        ("DM_CLAUSE_LOCKING_OF", "DM_PARAM_LOCK_WAIT_NOWAIT"),
    ),
    (
        "FOR UPDATE OF 与 WAIT 组合",
        "SELECT * FROM t FOR UPDATE OF c1, c2 WAIT 5",
        ("DM_CLAUSE_LOCKING_OF", "DM_PARAM_LOCK_WAIT_EXPR"),
    ),
]


# ---------------------------------------------------------------------------
# 子进程运行器与 worker 任务入口
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkerResult:
    """子进程一次运行的原始结果。"""

    returncode: int
    stdout: str
    stderr: str

    def payload(self) -> dict:
        """解析 worker 写到 stdout 的 JSON 结果；rc 非 0 时带 stderr 抛出。"""
        if self.returncode != 0:
            raise AssertionError(
                f"子进程异常退出 rc={self.returncode}（崩溃/挂起/异常同罪）\n"
                f"stderr 尾部: {self.stderr[-2000:]}"
            )
        return json.loads(self.stdout)


def run_worker(task: str, *, timeout: int, input_text: str | None = None) -> WorkerResult:
    """在子进程里跑一个 worker 任务；SQL 经 stdin 传入（不进命令行）。

    cwd 固定仓库根，`-m tests.sql_guard_support` 保证 worker 读到同一份代码与
    快照；超时视为失败（挂起与崩溃同罪，判据要求的是「不使进程崩溃」）。
    """
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "tests.sql_guard_support", task],
            input=(input_text or "").encode("utf-8"),
            capture_output=True,
            timeout=timeout,
            cwd=str(REPO_ROOT),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise AssertionError(
            f"worker 任务 {task} 超时（{timeout}s）：挂起与崩溃同属失败"
        ) from exc
    return WorkerResult(proc.returncode, proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace"))


def _traverse_like_gateway(unit: dmparser.ParseUnit) -> int:
    """按守卫网关的遍历策略走完整棵树，返回访问的节点数。

    显式栈迭代、进入列表容器、IN/NOT IN 节点按字段补取右侧（spec 4.3.1）。
    独立实现、不 import 守卫代码；崩溃类判据关心的是这个遍历过程是否崩溃。
    """
    in_kinds = {kind_value("DM_EXPR_IN"), kind_value("DM_EXPR_IN_NOT")}
    in_rhs_field = kind_value("DM_PARAM_IN_RHS")
    visited = 0
    stack: list = list(unit.root.children)
    while stack:
        cursor = stack.pop()
        visited += 1
        if cursor.raw.kind in in_kinds:
            rhs = cursor.child_by_kind(in_rhs_field)
            if not rhs.is_null:
                stack.append(rhs)
        stack.extend(reversed(cursor.children))
    return visited


def _worker_parse_baseline() -> int:
    """D15 + D11：快照全量逐条解析比对基线；accept 条目上对每个节点调用
    kind、kind_name 与 repr（判据 D11 的三个接口），异常计数。进度写 stderr，
    结果 JSON 写 stdout。

    解析单元没有 __del__，原生堆内存只能经 with 块释放；全量 14059 条逐条解析，
    不释放会让子进程的内存随条数增长。
    """
    import dmparser

    records = load_corpus()
    mismatches: list[dict] = []
    accepted_nodes = 0
    kind_errors: list[str] = []
    for index, record in enumerate(records, 1):
        if index % 1000 == 0:
            print(f"... {index}/{len(records)}", file=sys.stderr)
        with dmparser.parse(record.sql) as unit:
            actual_ok = unit.num_diagnostics == 0
            if actual_ok != record.ok:
                mismatches.append(
                    {
                        "file": record.file,
                        "line": record.line,
                        "baseline_ok": record.ok,
                        "actual_ok": actual_ok,
                    }
                )
                continue
            if actual_ok:
                stack = list(unit.root.children)
                while stack:
                    cursor = stack.pop()
                    accepted_nodes += 1
                    try:
                        cursor.kind
                        cursor.kind_name
                        repr(cursor)
                    except Exception as exc:  # noqa: BLE001 - 判据本身就是「这些接口不抛异常」
                        kind_errors.append(f"{record.file}:{record.line}: {type(exc).__name__}: {exc}")
                    stack.extend(reversed(cursor.children))
    if len(mismatches) > 20:
        mismatches = mismatches[:20] + [{"note": f"仅展示前 20 条，共 {len(mismatches)} 条不一致"}]
    print(
        json.dumps(
            {
                "total": len(records),
                "matched": len(records) - len(mismatches),
                "mismatches": mismatches,
                "accepted_nodes": accepted_nodes,
                "kind_errors": kind_errors[:20],
                "kind_error_count": len(kind_errors),
            },
            ensure_ascii=False,
        )
    )
    return 0


def _worker_parse_stdin() -> int:
    """D7/D8 的单条输入：stdin 读一条 SQL，解析并按守卫遍历策略遍历。

    解析产生诊断时（如超过解析器栈深）不遍历，只报告诊断；任何 Python 异常
    以非零退出码结束，原生崩溃由操作系统给出非零退出码。
    """
    import dmparser

    sql = sys.stdin.buffer.read().decode("utf-8")
    with dmparser.parse(sql) as unit:
        diagnostics = [
            {"offset": int(d.location.offset), "message": d.message} for d in unit.diagnostics
        ]
        traversed = 0 if diagnostics else _traverse_like_gateway(unit)
    print(json.dumps({"diagnostics": diagnostics, "traversed_nodes": traversed}, ensure_ascii=False))
    return 0


# 并发复现用例的两条输入：宽选择列表（解析单元大）与带 IN 右侧补取的查询
CONCURRENT_INSPECT_SQLS = (
    "SELECT " + ", ".join(f"c{i} AS alias_{i}" for i in range(200)) + " FROM t",
    "SELECT pkg.f(1), CAST(1 AS INT) FROM t WHERE a IN (1, 2) AND b NOT IN (SELECT c FROM t2)",
)


def _worker_concurrent_inspect() -> int:
    """并发复现用例：4 个线程各持一个独立构造的网关，每线程 200 次 inspect。

    独立网关意味着锁不能是实例级的。任何线程出错即失败（rc=1）；原生访问冲突
    与堆损坏由操作系统给出非零退出码。结果 JSON 写 stdout。
    """
    # dm_mcp 包未带 py.typed 标记，mypy 对本仓库自身包的 import 统一报
    # import-untyped（项目现状，非本文件引入）
    from dm_mcp.domain.mcp.sql_guard.parser_gateway import ParserGateway  # type: ignore[import-untyped]

    errors: list[str] = []
    errors_lock = threading.Lock()

    def run() -> None:
        gateway = ParserGateway()
        try:
            for index in range(CONCURRENT_INSPECTS_PER_THREAD):
                gateway.inspect(CONCURRENT_INSPECT_SQLS[index % len(CONCURRENT_INSPECT_SQLS)])
        except Exception as exc:  # noqa: BLE001 - 判据是「零错误」，任何异常都计入
            with errors_lock:
                errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=run) for _ in range(CONCURRENT_THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    print(
        json.dumps(
            {
                "threads": len(threads),
                "inspects_per_thread": CONCURRENT_INSPECTS_PER_THREAD,
                "errors": errors,
            },
            ensure_ascii=False,
        )
    )
    return 0 if not errors else 1


def _worker_traverse_baseline() -> int:
    """D10：只经守卫解析网关跑完上限以内的全部 accept 语料与全部哨兵用例。

    网关只使用 spec 4.2.2 的接口面；worker 只证明「这套用法不使进程崩溃」，
    哨兵可见性的判定留在 pytest 端。
    """
    # dm_mcp 包未带 py.typed 标记，mypy 对本仓库自身包的 import 统一报
    # import-untyped（项目现状，非本文件引入）
    from dm_mcp.domain.mcp.sql_guard.parser_gateway import ParserGateway  # type: ignore[import-untyped]

    gateway = ParserGateway()
    records = load_corpus()
    ran = 0
    for index, record in enumerate(records, 1):
        if not record.ok or len(record.sql.encode("utf-8")) > GUARD_MAX_SQL_BYTES:
            continue
        gateway.inspect(record.sql)
        ran += 1
        if ran % 1000 == 0:
            print(f"... {ran} cases", file=sys.stderr)
    for position in SENTINEL_POSITIONS:
        gateway.inspect(position.sql)
    for _name, sql, _kinds in LOCKING_CLAUSE_CASES:
        gateway.inspect(sql)
    print(json.dumps({"cases": ran, "sentinel_positions": len(SENTINEL_POSITIONS)}, ensure_ascii=False))
    return 0


_WORKER_TASKS = {
    "parse-baseline": _worker_parse_baseline,
    "parse-stdin": _worker_parse_stdin,
    "traverse-baseline": _worker_traverse_baseline,
    "concurrent-inspect": _worker_concurrent_inspect,
}


def main(argv: list[str]) -> int:
    """worker 入口：uv run 的子进程经 `python -m tests.sql_guard_support <task>` 调用。"""
    # Windows 管道默认 GBK，统一成 UTF-8：worker 的 JSON 结果与进度都按 UTF-8 写出
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    task = argv[0]
    handler = _WORKER_TASKS.get(task)
    if handler is None:
        print(f"未知任务: {task}（可用: {sorted(_WORKER_TASKS)}）", file=sys.stderr)
        return 2
    try:
        return handler()
    except Exception:
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
