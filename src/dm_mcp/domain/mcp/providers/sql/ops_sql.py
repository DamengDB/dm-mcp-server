"""OpsMCPProvider SQL 函数

承载 P0 真缺口工具的只读诊断 SQL + 唯一写操作（终止会话）。
所有 SQL 优先使用 V$ 动态视图，普通业务账号可读；
页大小从 V$DATAFILE.PAGE_SIZE 动态取，不硬编码。
"""

# ------------------------------------------------------------
# 参数（get_dm_ini）—— 昨天实测 SQL，V$DM_INI
# ------------------------------------------------------------


def get_dm_ini(
    para_name: str | None = None, para_module: str | None = None
) -> str:
    """查询初始化参数（V$DM_INI），返回系统值/会话值/默认值/取值范围与模块。

    para_name / para_module 若给定，下推到 SQL 的 WHERE 用 LIKE 模糊匹配（大小写不敏感），
    避免先截断再在内存里过滤导致 MAX_SESSIONS/TEMP 等靠后参数取不到。
    两种过滤可叠加：para_name 匹配参数名，para_module 匹配所属模块。
    """
    sql = """
SELECT PARA_NAME,
       PARA_VALUE,
       SESS_VALUE,
       DEFAULT_VALUE,
       MIN_VALUE,
       MAX_VALUE,
       PARA_TYPE,
       PARA_MODULE,
       DESCRIPTION
FROM V$DM_INI
"""
    conditions: list[str] = []
    if para_name and para_name.strip():
        conditions.append("UPPER(PARA_NAME) LIKE UPPER(?)")
    if para_module and para_module.strip():
        conditions.append("UPPER(PARA_MODULE) LIKE UPPER(?)")
    if conditions:
        sql += "WHERE " + " AND ".join(conditions) + "\n"
    sql += "ORDER BY PARA_NAME\n"
    return sql


def get_dm_ini_count() -> str:
    """参数总条数（V$DM_INI），用于结果提示是否发生截断。"""
    return "SELECT COUNT(*) AS CNT FROM V$DM_INI\n"


# ------------------------------------------------------------
# 通用会话列表（get_sessions_detail）—— V$SESSIONS
# ------------------------------------------------------------

_SESSIONS_SELECT = """
SELECT SESS_ID,
       SESS_SEQ,
       USER_NAME,
       STATE,
       CURR_SCH,
       CLNT_TYPE,
       CLNT_HOST,
       CLNT_IP,
       APPNAME,
       OSNAME,
       SQL_ID,
       SQL_TEXT,
       TRX_ID,
       TO_CHAR(CREATE_TIME, 'YYYY-MM-DD HH24:MI:SS') AS CREATE_TIME
FROM V$SESSIONS
"""


def get_sessions_detail() -> str:
    """通用会话列表，支持按用户 / IP 前缀 / 状态过滤，按会话创建时间倒序。

    DM 的 V$SESSIONS.CLNT_IP 存的是「IP:PORT」（如 ::1:49240），端口随每次连接变化；
    故客户端 IP 用 LIKE 前缀匹配（调用方传入已拼好 '%' 的 pattern），而非精确等值。
    USER_NAME / STATE 保持等值匹配（DM CHAR 比较忽略尾随空格；大小写敏感）。
    """
    return (
        _SESSIONS_SELECT
        + """
WHERE (? IS NULL OR USER_NAME = ?)
  AND (? IS NULL OR CLNT_IP LIKE ?)
  AND (? IS NULL OR STATE = ?)
ORDER BY CREATE_TIME DESC
"""
    )


def get_session_by_id() -> str:
    """按会话 ID 查询（kill_session 的「先查」步骤与复核步骤）。"""
    return """
SELECT SESS_ID,
       SESS_SEQ,
       USER_NAME,
       STATE,
       CLNT_HOST,
       CLNT_IP,
       TO_CHAR(CREATE_TIME, 'YYYY-MM-DD HH24:MI:SS') AS CREATE_TIME,
       SQL_TEXT
FROM V$SESSIONS
WHERE SESS_ID = ?
"""


# ------------------------------------------------------------
# 实例 / 数据库信息 —— 昨天实测 SQL
# ------------------------------------------------------------


def get_instance_info() -> str:
    """实例基本信息（V$INSTANCE）。BUILD_TIME 在 DM8 中是字符串，不能 TO_CHAR。

    单机环境 OGUID/DSC_SEQNO/DSC_ROLE/INSTANCE_NUMBER 恒为空或固定值，
    但 DSC/DPC 集群下它们是判断当前节点身份的关键字段，故一并返回。
    """
    return """
SELECT NAME,
       INSTANCE_NAME,
       HOST_NAME,
       SVR_VERSION,
       DB_VERSION,
       BUILD_VERSION,
       TO_CHAR(START_TIME, 'YYYY-MM-DD HH24:MI:SS') AS START_TIME,
       BUILD_TIME,
       STATUS$,
       MODE$,
       OGUID,
       DSC_SEQNO,
       DSC_ROLE,
       INSTANCE_NUMBER
FROM V$INSTANCE
"""


def get_database_info() -> str:
    """数据库基本信息（V$DATABASE），TOTAL_SIZE 按实际 PAGE_SIZE 换算 MB。

    MAX_SIZE=0 在 DM 中表示「未设置库总容量上限（不限）」，原样返回 0 易被误读，
    故加 MAX_SIZE_DESC 给出可读说明；TOTAL_SIZE/TOTAL_MB 沿用 V$DATABASE 原始口径，
    加 TOTAL_MB_NOTE 注明该口径不含 ROLL/日志、含 TEMP，避免与 V$DATAFILE 求和混淆。
    """
    return """
SELECT NAME,
       TO_CHAR(CREATE_TIME, 'YYYY-MM-DD HH24:MI:SS') AS CREATE_TIME,
       ARCH_MODE,
       STATUS$,
       ROLE$,
       MAX_SIZE,
       CASE WHEN MAX_SIZE = 0
            THEN 'UNLIMITED (no total size cap set)'
            ELSE CAST(MAX_SIZE AS VARCHAR(40)) END AS MAX_SIZE_DESC,
       TOTAL_SIZE,
       ROUND(TOTAL_SIZE * (SELECT MAX(PAGE_SIZE) FROM V$DATAFILE)
             / 1024.0 / 1024.0, 2) AS TOTAL_MB,
       'V$DATABASE.TOTAL_SIZE basis: excludes ROLL and log files, includes TEMP' AS TOTAL_MB_NOTE,
       TO_CHAR(LAST_STARTUP_TIME, 'YYYY-MM-DD HH24:MI:SS') AS LAST_STARTUP_TIME
FROM V$DATABASE
"""


# ------------------------------------------------------------
# 死锁历史 —— 昨天实测 SQL，V$DEADLOCK_HISTORY
# ------------------------------------------------------------


# 死锁历史预期列（与 get_deadlock_history() 的 SELECT 列一致）。
# 无死锁时结果集为空，mapper 层 to_table([]) 会给出空 columns；
# 工具层用此常量回填列定义，让调用方知道该工具的输出结构。
DEADLOCK_HISTORY_COLUMNS: tuple[str, ...] = (
    "SEQNO", "TRX_ID", "SESS_ID", "SESS_SEQ", "HAPPEN_TIME",
    "TOO_MANY_CHECKS", "DEADLOCK_CYCLE", "SQL_TEXT",
)


def get_deadlock_history() -> str:
    """死锁历史，按发生时间倒序。"""
    return """
SELECT SEQNO,
       TRX_ID,
       SESS_ID,
       SESS_SEQ,
       TO_CHAR(HAPPEN_TIME, 'YYYY-MM-DD HH24:MI:SS') AS HAPPEN_TIME,
       TOO_MANY_CHECKS,
       DEADLOCK_CYCLE,
       SQL_TEXT
FROM V$DEADLOCK_HISTORY
ORDER BY HAPPEN_TIME DESC
"""


# ------------------------------------------------------------
# 表空间使用 / 数据文件 —— 昨天实测 SQL
# ------------------------------------------------------------


def get_tablespace_usage() -> str:
    """表空间使用率（V$TABLESPACE），页数按各表空间自己的数据文件 PAGE_SIZE 换算 MB。

    V$TABLESPACE.ID 与 V$DATAFILE.GROUP_ID 关联，取该表空间数据文件的页大小，
    避免用全库 MAX(PAGE_SIZE) 乘所有表空间在 8K/16K/32K 混合页大小库上算错。
    同一表空间多文件时页大小一致，取 MAX 即可；无数据文件的表空间 COALESCE 兜底到全库页大小。
    USED_PCT 是页数之比，与页大小无关，保持原算法。
    """
    return """
SELECT t.NAME,
       CASE t.TYPE$ WHEN 1 THEN 'DATA' WHEN 2 THEN 'TEMP' ELSE 'OTHER' END AS TABLESPACE_TYPE,
       t.STATUS$,
       ROUND(t.TOTAL_SIZE * COALESCE(
             (SELECT MAX(d.PAGE_SIZE) FROM V$DATAFILE d WHERE d.GROUP_ID = t.ID),
             (SELECT MAX(PAGE_SIZE) FROM V$DATAFILE))
             / 1024.0 / 1024.0, 2) AS TOTAL_MB,
       ROUND(t.USED_SIZE * COALESCE(
             (SELECT MAX(d.PAGE_SIZE) FROM V$DATAFILE d WHERE d.GROUP_ID = t.ID),
             (SELECT MAX(PAGE_SIZE) FROM V$DATAFILE))
             / 1024.0 / 1024.0, 2) AS USED_MB,
       ROUND((t.TOTAL_SIZE - t.USED_SIZE) * COALESCE(
             (SELECT MAX(d.PAGE_SIZE) FROM V$DATAFILE d WHERE d.GROUP_ID = t.ID),
             (SELECT MAX(PAGE_SIZE) FROM V$DATAFILE))
             / 1024.0 / 1024.0, 2) AS FREE_MB,
       CASE WHEN t.TOTAL_SIZE > 0
            THEN ROUND(t.USED_SIZE * 100.0 / t.TOTAL_SIZE, 2) ELSE 0 END AS USED_PCT
FROM V$TABLESPACE t
ORDER BY USED_PCT DESC
"""


def get_tablespace_files() -> str:
    """数据文件明细（V$DATAFILE），含自动扩展与剩余空间。

    DM8 的 V$DATAFILE.ID 恒为 0（无区分意义），改用 GROUP_ID（所属表空间 ID）作为有效标识，
    与 get_tablespace_usage 的表空间维度对齐。
    """
    return """
SELECT GROUP_ID,
       PATH,
       STATUS$,
       AUTO_EXTEND,
       ROUND(TOTAL_SIZE * PAGE_SIZE / 1024.0 / 1024.0, 2) AS TOTAL_MB,
       ROUND(FREE_SIZE * PAGE_SIZE / 1024.0 / 1024.0, 2)  AS FREE_MB,
       ROUND((TOTAL_SIZE - FREE_SIZE) * PAGE_SIZE / 1024.0 / 1024.0, 2) AS USED_MB,
       PAGE_SIZE,
       NEXT_SIZE,
       MAX_SIZE
FROM V$DATAFILE
ORDER BY PATH
"""


# ------------------------------------------------------------
# 表 DDL —— DBMS_METADATA.GET_DDL
# ------------------------------------------------------------


def get_table_ddl() -> str:
    """表 DDL（DBMS_METADATA.GET_DDL），补齐 get_view_definition 只覆盖视图的缺口。"""
    return "SELECT DBMS_METADATA.GET_DDL('TABLE', ?, ?) AS DDL FROM DUAL"
