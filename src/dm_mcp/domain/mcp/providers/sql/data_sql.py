"""DataMCPProvider SQL 函数"""


def get_table_data_size() -> str:
    """查询表的数据与索引空间占用（页数、MB）。"""
    return """
SELECT
    S.NAME AS SCHEMA_NAME,
    T.NAME AS TABLE_NAME,
    B.PAGE_SIZE AS PAGE_SIZE_BYTES,
    TABLE_USED_SPACE(S.NAME, T.NAME) AS DATA_PAGES,
    (
        SELECT NVL(SUM(INDEX_USED_SPACE(I.ID)), 0)
        FROM SYS.SYSOBJECTS I
        WHERE I.PID = T.ID AND I.SUBTYPE$ = 'INDEX'
    ) AS INDEX_PAGES,
    TABLE_USED_SPACE(S.NAME, T.NAME) * B.PAGE_SIZE / 1024 / 1024 AS DATA_MB,
    (
        SELECT NVL(SUM(INDEX_USED_SPACE(I.ID)), 0) * B.PAGE_SIZE / 1024 / 1024
        FROM SYS.SYSOBJECTS I
        WHERE I.PID = T.ID AND I.SUBTYPE$ = 'INDEX'
    ) AS INDEX_MB
FROM SYS.SYSOBJECTS T
JOIN SYS.SYSOBJECTS S ON T.SCHID = S.ID
CROSS JOIN (SELECT PAGE_SIZE FROM V$BUFFERPOOL WHERE ROWNUM = 1) B
WHERE T.NAME = ?
    AND S.NAME = ?
    AND T.TYPE$ = 'SCHOBJ'
    AND T.SUBTYPE$ = 'UTAB'
"""


def get_table_basic_info() -> str:
    """从达梦数据字典查询表级统计信息。"""
    return """
SELECT
    S.NAME AS OWNER,
    T.NAME AS TABLE_NAME,
    (
        SELECT VT.NAME
        FROM SYS.SYSOBJECTS I
        JOIN SYS.SYSINDEXES SI ON SI.ID = I.ID
        JOIN V$TABLESPACE VT ON VT.ID = SI.GROUPID
        WHERE I.PID = T.ID
          AND I.SUBTYPE$ = 'INDEX'
          AND ROWNUM = 1
    ) AS TABLESPACE_NAME,
    ST.T_TOTAL AS NUM_ROWS,
    TABLE_USED_SPACE(S.NAME, T.NAME) AS BLOCKS,
    CAST(NULL AS BIGINT) AS EMPTY_BLOCKS,
    CAST(NULL AS BIGINT) AS AVG_SPACE,
    CAST(NULL AS BIGINT) AS CHAIN_CNT,
    ST.COL_AVG_LEN AS AVG_ROW_LEN,
    CASE
        WHEN ST.N_SAMPLE > 0 THEN ST.N_SAMPLE
        ELSE ST.T_TOTAL
    END AS SAMPLE_SIZE,
    CASE
        WHEN BITAND(T.INFO3, POWER(2, 22)) > 0 THEN 'ENABLED'
        ELSE 'DISABLED'
    END AS ROW_MOVEMENT,
    CASE
        WHEN EXISTS (
            SELECT 1
            FROM SYS.SYSHPARTTABLEINFO P
            WHERE P.BASE_TABLE_ID = T.ID
        ) THEN 'YES'
        ELSE 'NO'
    END AS PARTITIONED,
    CASE
        WHEN ST.LAST_GATHERED IS NOT NULL THEN 'YES'
        ELSE 'NO'
    END AS GLOBAL_STATS,
    'NO' AS USER_STATS,
    TO_CHAR(ST.LAST_GATHERED, 'YYYY-MM-DD') AS LAST_ANALYZED
FROM SYS.SYSOBJECTS T
JOIN SYS.SYSOBJECTS S ON T.SCHID = S.ID
LEFT JOIN SYS.SYSSTATS ST
    ON ST.ID = T.ID AND ST.COLID = -1 AND ST.T_FLAG = 'T'
WHERE S.NAME = ?
  AND T.NAME = ?
  AND T.TYPE$ = 'SCHOBJ'
  AND T.SUBTYPE$ = 'UTAB'
"""


def list_table_owners_by_name() -> str:
    """按表名查找其所属 schema（用于参数纠错提示）。"""
    return """
SELECT
    S.NAME AS OWNER,
    T.NAME AS TABLE_NAME
FROM SYS.SYSOBJECTS T
JOIN SYS.SYSOBJECTS S ON T.SCHID = S.ID
WHERE T.NAME = ?
  AND T.TYPE$ = 'SCHOBJ'
  AND T.SUBTYPE$ = 'UTAB'
ORDER BY S.NAME
"""


def get_columns() -> str:
    """获取表的所有列及数据类型。"""
    return """
SELECT
    COLUMN_NAME,
    DATA_TYPE
FROM ALL_TAB_COLUMNS
WHERE OWNER = ?
  AND TABLE_NAME = ?
ORDER BY COLUMN_ID
"""


def analyze_column_stats(col_name: str, qualified_table: str) -> str:
    """逐列基础统计：总行数、空值、不重复值、最大最小值。

    Args:
        col_name: 列名；须已由调用方按达梦标识符白名单校验（见 bug 132101）。
        qualified_table: 带 schema 的表名（两段标识符均已校验）。
    """
    # bug 132101 ：片段嵌入 SQL；schema/table/column 必须由 DataMCPProvider 校验后再传入。
    return f"""
SELECT
    COUNT(*) AS TOTAL_ROWS,
    COUNT(CASE WHEN {col_name} IS NULL THEN 1 END) AS NULL_COUNT,
    COUNT(DISTINCT {col_name}) AS DISTINCT_COUNT,
    MAX({col_name}) AS MAX_VALUE,
    MIN({col_name}) AS MIN_VALUE
FROM {qualified_table}
"""


def analyze_column_top(col_name: str, qualified_table: str) -> str:
    """逐列 Top N 值及其出现次数。

    Args:
        col_name: 列名；须已由调用方按达梦标识符白名单校验（见 bug 132101）。
        qualified_table: 带 schema 的表名（两段标识符均已校验）。
    """
    # bug 132101 ：片段嵌入 SQL；schema/table/column 必须由 DataMCPProvider 校验后再传入。
    return f"""
SELECT
    {col_name} AS VALUE,
    COUNT(*) AS OCCUR_COUNT
FROM {qualified_table}
WHERE {col_name} IS NOT NULL
GROUP BY {col_name}
ORDER BY OCCUR_COUNT DESC
FETCH FIRST ? ROWS ONLY
"""
