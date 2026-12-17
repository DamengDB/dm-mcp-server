"""语法树 kind 名字集合：解析网关的遍历用集合与判定策略的判定用集合。

这里只保存 kind 的名字（字符串），不在这里解析成整数：按名字取 kind 必须经过
`dmparser.CursorKind`，属于共享库的接触面，统一由 parser_gateway 的
`resolve_kind_values` 完成名字到整数的解析（spec 4.2.2「守卫使用的接口面」）。
序列取值的两个词在语法树与文本层两侧都要用，也放在这里共用。

哨兵：kind 名字来自 dmparser 0.1.0 的 CursorKind，依赖升级后名字漂移应红。
"""

# ---------------------------------------------------------------------------
# 解析网关的遍历用集合（spec 4.3.1）
# ---------------------------------------------------------------------------

# IN 与 NOT IN 节点：遍历到时按字段补取右侧操作数（spec 4.3.1「IN 右侧按字段补取」）
IN_KIND_NAMES = ("DM_EXPR_IN", "DM_EXPR_IN_NOT")

# IN/NOT IN 右侧操作数所在的字段种类；共享库的子节点枚举遗漏该字段（spec 4.2.3 H1）
IN_RHS_FIELD_KIND_NAME = "DM_PARAM_IN_RHS"

# 普通调用的节点 kind（spec 4.3.1「调用的形状」）
FUNC_PATH_KIND_NAME = "DM_IDENT_FUNC_PATH"

# PIVOT 聚合位置上调用的节点 kind：该位置不产生普通调用节点（spec 4.2.3 H3）
PIVOT_AGG_ITEM_KIND_NAME = "DM_CLAUSE_PIVOT_AGG_ITEM"

# 普通调用的两个槽位：名字节点与限定名列表（spec 4.3.1）
FUNC_NAME_SLOT_KIND_NAME = "DM_PARAM_FUNC_NAME"
FUNC_PREFIX_LIST_SLOT_KIND_NAME = "DM_PARAM_FUNC_PREFIX_LIST"

# 名字段带引号的标记子节点：段下有该 kind 的子节点即为带引号（spec 4.3.2「带引号的调用名」）
DELIMITED_MARKER_KIND_NAME = "DM_OPT_DELIMITED"

# 列引用节点：节点自身文本是路径末段，末段为 NEXTVAL/CURRVAL 时是序列取值（spec 4.3.1）
COLUMN_PATH_KIND_NAME = "DM_IDENT_COLUMN_PATH"

# CONVERT 表达式，以及它首位上被解析成的类型名节点（spec 4.3.1「CONVERT 首位的名字」）。
# 这一位不产生调用节点，网关从类型名节点里取名字
CONVERT_EXPR_KIND_NAME = "DM_EXPR_CONVERT"
CONVERT_HEAD_TYPE_NAME_KIND_NAME = "DM_CLAUSE_TYPE_NAME"

# 类型名节点的三个槽位：名字段列表、类型修饰列表（即括号里的实参）、来源标记
TYPE_NAME_SEGMENTS_SLOT_KIND_NAME = "DM_PARAM_VAR_NAME_LIST"
TYPE_NAME_MODIFIERS_SLOT_KIND_NAME = "DM_PARAM_TYPE_MOD_NAME_LIST"
TYPE_NAME_ORIGIN_SLOT_KIND_NAME = "DM_PARAM_TYPE_NAME_ORIGIN"

# 来源标记的一种：内建 SQL 类型。来源是它的名字（如 VARCHAR(10)）是类型名，不是调用
BUILTIN_SQL_TYPE_ORIGIN_KIND_NAME = "DM_PARAM_TYPE_NAME_ORIGIN_BUILTIN_SQL"

# 解析网关遍历用到的全部 kind 名字：一次解析成整数表
TRAVERSAL_KIND_NAMES = (
    *IN_KIND_NAMES,
    IN_RHS_FIELD_KIND_NAME,
    FUNC_PATH_KIND_NAME,
    PIVOT_AGG_ITEM_KIND_NAME,
    FUNC_NAME_SLOT_KIND_NAME,
    FUNC_PREFIX_LIST_SLOT_KIND_NAME,
    DELIMITED_MARKER_KIND_NAME,
    COLUMN_PATH_KIND_NAME,
    CONVERT_EXPR_KIND_NAME,
    CONVERT_HEAD_TYPE_NAME_KIND_NAME,
    TYPE_NAME_SEGMENTS_SLOT_KIND_NAME,
    TYPE_NAME_MODIFIERS_SLOT_KIND_NAME,
    TYPE_NAME_ORIGIN_SLOT_KIND_NAME,
    BUILTIN_SQL_TYPE_ORIGIN_KIND_NAME,
)

# ---------------------------------------------------------------------------
# 语法树与文本层两侧共用的词（不是 kind 名字）
# ---------------------------------------------------------------------------

# 序列取值的两个词（spec 4.3.2「序列取值」）：语法树一侧看列引用的末段，文本层
# 复核一侧看原文里的词（spec 4.3.5「做法」），两处同源。名为 NEXTVAL 的真实列
# 同样计入，这是有意的取舍；CONVERT 首位是例外，按类型名的名字段末段识别
SEQUENCE_PSEUDO_COLUMNS = frozenset({"NEXTVAL", "CURRVAL"})

# ---------------------------------------------------------------------------
# 判定策略的判定用集合（spec 4.3.2 判定契约）
# ---------------------------------------------------------------------------

# 查询类顶层语句（spec 4.3.2「查询类语句」）：判定表第 8 步；EXPLAIN SELECT
# 的 DM_STMT_EXPLAIN 不在其中，按非查询拒绝
QUERY_KIND_NAMES = (
    "DM_STMT_SELECT",
    "DM_STMT_SET_OPERATION",
    "DM_CLAUSE_SET_OP_PAREN_WRAP",
)

# 行锁子句 kind 全集（spec 4.3.2「行锁子句」）：判定表第 9 步；覆盖 FOR UPDATE、
# FOR UPDATE OF、NOWAIT、WAIT n、SKIP LOCKED 的全部组合。LOCK TABLE、
# LOCK IN SHARE MODE、FOR SHARE 本身是语法错误，由诊断拒绝，不在此列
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

# SELECT INTO kind 全集（spec 4.3.2「SELECT INTO」）：判定表第 10 步
INTO_KIND_NAMES = (
    "DM_CLAUSE_INTO",
    "DM_PARAM_INTO",
    "DM_PARAM_INTO_STANDARD",
    "DM_PARAM_INTO_BULK_COLLECT",
)

# WITH FUNCTION 定义节点（spec 4.3.2「函数调用」）：判定表第 12 步；解析器把
# 整段定义存成不再解析的字符串节点，见到定义即按名单外的调用拒绝
WITH_FUNCTION_DEF_KIND_NAME = "DM_CLAUSE_WITH_FUNCTION_DEF"

# 判定策略用到的全部 kind 名字：一次解析成整数表
JUDGE_KIND_NAMES = (
    *QUERY_KIND_NAMES,
    *LOCKING_KIND_NAMES,
    *INTO_KIND_NAMES,
    WITH_FUNCTION_DEF_KIND_NAME,
)
