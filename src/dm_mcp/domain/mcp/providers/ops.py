"""运维真缺口 MCP Provider

承载 P0 真缺口工具：参数 / 通用会话 / 死锁历史 / 终止会话 / 实例信息 /
数据库信息 / 表空间使用 / 数据文件 / 表 DDL。

分组沿用新版既有 group：诊断类用 inspect，表 DDL 用 meta；不新增 group。
写操作仅 kill_session 一个，强制「先查后杀 + confirm 二次确认」。
"""

from typing import Annotated, Any

from pydantic import Field

from dm_mcp.core.exceptions import MCPExecutionError
from dm_mcp.domain.datasource.services.datasource import DataSourceService
from dm_mcp.domain.mcp.mappers import inspection_mapper as _mapper
from dm_mcp.domain.mcp.providers.base import BaseDataSourceMCPProvider
from dm_mcp.domain.mcp.providers.sql import ops_sql as _sql


class OpsMCPProvider(BaseDataSourceMCPProvider):
    """运维诊断与处置工具 Provider（P0 真缺口补齐）。"""

    def __init__(self, datasource_service: DataSourceService) -> None:
        super().__init__(datasource_service)
        self._register_routes()

    def _register_routes(self) -> None:
        """注册 MCP Tool 路由"""

        # 1 初始化参数
        @self.mcp.tool(group="inspect", requires_token_auth=True)
        async def get_dm_ini(
            para_name: Annotated[
                str | None,
                Field(description="可选。参数名关键字，模糊匹配 PARA_NAME（大小写不敏感）；与 para_module 可叠加"),
            ] = None,
            para_module: Annotated[
                str | None,
                Field(description="可选。所属模块关键字，模糊匹配 PARA_MODULE（大小写不敏感）；与 para_name 可叠加"),
            ] = None,
            limit: Annotated[
                int, Field(description="返回条数上限，默认 200（全量约 910 项会 len 过大落盘）；需全量时显式传更大值，上限 5000", ge=1, le=5000)
            ] = 200,
        ):
            """
            查询达梦初始化参数（V$DM_INI），返回系统值、会话值、默认值、取值范围与所属模块。

            达梦排障第一步通常是看参数（如 ENABLE_AUDIT、UNDO_RETENTION、MAX_SESSIONS、
            TEMP_SIZE、COMPATIBLE_MODE、PWD_POLICY）。支持两种过滤（均下推到 SQL、大小写不敏感、
            可叠加）：
            - para_name：按参数名模糊匹配，如 MAX_SESSIONS / TEMP / BUFFER；
            - para_module：按所属模块模糊匹配，如 REDO / BUFFER / SQL。
            不传过滤条件时按参数名排序返回，默认只取前 200 条，避免全量 910 项（约 10MB）
            被框架强制落盘；被截断时会给出 notice 提示实际总数与调大方法。
            """
            return await self._tool_get_dm_ini(
                para_name=para_name, para_module=para_module, limit=limit
            )

        # 2 通用会话列表
        @self.mcp.tool(group="inspect", requires_token_auth=True)
        async def get_sessions_detail(
            user_name: Annotated[
                str | None,
                Field(description="可选。按登录用户名精确过滤（大小写敏感，自动去除首尾空格）"),
            ] = None,
            client_ip: Annotated[
                str | None,
                Field(description="可选。按客户端 IP 前缀过滤（DM 存 IP:PORT，传 ::1 / 127.0.0.1 即可，无需带端口；大小写不敏感，自动去空格）"),
            ] = None,
            state: Annotated[
                str | None,
                Field(description="可选。按会话状态过滤：ACTIVE / IDLE / PENDING 等（大小写敏感，自动去空格）"),
            ] = None,
            limit: Annotated[
                int, Field(description="返回条数上限，默认 200", ge=1, le=2000)
            ] = 200,
        ):
            """
            通用会话列表（V$SESSIONS），支持按用户 / 客户端 IP 前缀 / 状态过滤。

            返回会话 ID、用户、状态、当前模式、客户端信息、SQL ID、SQL 文本、事务 ID
            与创建时间，按创建时间倒序。与既有 get_session_context（单会话下钻）互补：
            本工具用于「先看全景、筛选目标会话」，再按需用 get_session_context 深挖。

            过滤说明：
            - client_ip：DM 的 CLNT_IP 列存的是「IP:PORT」（如 ::1:49240），端口随连接变化，
              故按前缀匹配，只传 IP 部分即可命中该 IP 的全部会话；
            - user_name / state：精确匹配、大小写敏感，工具层自动 strip 首尾空格，
              行为可预期（不依赖 DM 的 BLANK_PAD_MODE 空格填充设置，实例参数变更后结果不变）。
            """
            return await self._tool_get_sessions_detail(
                user_name=user_name, client_ip=client_ip, state=state, limit=limit
            )

        # 3 实例信息
        @self.mcp.tool(group="inspect", requires_token_auth=True)
        async def get_instance_info():
            """
            查询实例基本信息（V$INSTANCE）：名称、主机、版本、编译版本、启动时间、状态与模式，
            同时返回 OGUID / DSC_SEQNO / DSC_ROLE / INSTANCE_NUMBER。

            一切排障的前置：先确认连的是哪个实例、什么版本、当前处于什么模式/状态。
            单机环境后 4 个集群字段为空或固定值无碍；DSC/DPC 集群下 DSC_ROLE / DSC_SEQNO /
            OGUID 是定位当前节点身份（主控/普通、节点序号、集群标识）的关键字段。
            """
            return await self._tool_get_instance_info()

        # 4 数据库信息
        @self.mcp.tool(group="inspect", requires_token_auth=True)
        async def get_database_info():
            """
            查询数据库基本信息（V$DATABASE）：库名、创建时间、归档模式、主备角色与总大小。

            ARCH_MODE 判断是否归档，ROLE$ 判断主库(1)/备库(2)/普通(0)；
            TOTAL_MB 按 V$DATAFILE 的实际页大小动态换算，不硬编码。
            注意两个口径字段：
            - MAX_SIZE=0 表示未设置库总容量上限（不限），MAX_SIZE_DESC 会标注 UNLIMITED，
              不要误读为「库最大只有 0」；
            - TOTAL_SIZE/TOTAL_MB 沿用 V$DATABASE 原始口径（不含 ROLL 与日志文件、含 TEMP），
              TOTAL_MB_NOTE 有说明；若要看全部数据文件物理占用请查 V$DATAFILE 求和。
            """
            return await self._tool_get_database_info()

        # 5 死锁历史
        @self.mcp.tool(group="inspect", requires_token_auth=True)
        async def get_deadlock_history(
            limit: Annotated[
                int, Field(description="返回条数上限，默认 50", ge=1, le=2000)
            ] = 50,
        ):
            """
            查询死锁历史（V$DEADLOCK_HISTORY），按发生时间倒序。

            返回事务 ID、会话 ID、发生时间、死锁环（DEADLOCK_CYCLE）与触发 SQL。
            与 get_blocking_chain（当前阻塞链）互补：本工具看「已经发生过的死锁」。
            注意 DMDSC 环境只有控制节点记录死锁历史。
            当前实例无死锁时 records 为空，但 columns 仍返回完整列定义，并附 notice
            说明是「无死锁记录」而非工具异常。
            """
            return await self._tool_get_deadlock_history(limit=limit)

        # 6 终止会话（唯一写操作）
        @self.mcp.tool(group="inspect", requires_token_auth=True)
        async def kill_session(
            sess_id: Annotated[int, Field(description="目标会话 ID（V$SESSIONS.SESS_ID）")],
            confirm: Annotated[
                bool,
                Field(description="二次确认。false（默认）只返回待终止会话预览，不执行"),
            ] = False,
        ):
            """
            终止指定会话（CALL SP_CLOSE_SESSION），P0 中唯一写操作。

            强制流程：先按 sess_id 查询会话并回显确认 → confirm=false 只预览 →
            confirm=true 才真正执行，执行后复核会话是否消失。
            建议先用 get_blocking_chain / get_sessions_detail 定位目标会话再调用。

            安全提示：MCP 后端以共享短连接访问 DM。若目标会话恰是本工具自身的连接
            （APPNAME=python.exe、CLNT_IP 为本机回环端口），终止后当前连接会断开，
            工具会在自动重连前短暂不可用。执行前请先 get_sessions_detail 核对目标
            APPNAME / CLNT_IP，确认不是本工具自身连接，否则不要 confirm=true。
            """
            return await self._tool_kill_session(sess_id=sess_id, confirm=confirm)

        # 7 表空间使用
        @self.mcp.tool(group="inspect", requires_token_auth=True)
        async def get_tablespace_usage(
            min_used_pct: Annotated[
                float | None,
                Field(description="可选。仅返回使用率不低于该百分比的表空间"),
            ] = None,
        ):
            """
            查询表空间使用率（V$TABLESPACE），官方每日巡检核心项。

            返回各表空间的 TOTAL_MB / USED_MB / FREE_MB / USED_PCT，
            页数按各表空间自己的数据文件页大小换算为 MB（兼容 8K/16K/32K 混合页大小库），
            使用率 USED_PCT 是页数之比与页大小无关。使用率超 80% 会给出告警提示。
            """
            return await self._tool_get_tablespace_usage(min_used_pct=min_used_pct)

        # 8 数据文件
        @self.mcp.tool(group="inspect", requires_token_auth=True)
        async def get_tablespace_files(
            limit: Annotated[
                int, Field(description="返回条数上限，默认 200", ge=1, le=2000)
            ] = 200,
        ):
            """
            查询数据文件明细（V$DATAFILE）：GROUP_ID（所属表空间 ID）、路径、状态、
            总/空闲/已用 MB、页大小与自动扩展配置。

            与 get_tablespace_usage 配套：后者看表空间整体水位，本工具下钻到具体数据文件。
            注：DM8 的 V$DATAFILE.ID 恒为 0 无意义，故用 GROUP_ID 标识所属表空间。
            """
            return await self._tool_get_tablespace_files(limit=limit)

        # 9 表 DDL
        @self.mcp.tool(group="meta", requires_token_auth=True)
        async def get_table_ddl(
            schema_name: Annotated[
                str, Field(description="表所属模式名。自动 strip；先按原值查，查不到再按大小写兜底")
            ],
            table_name: Annotated[
                str, Field(description="表名。自动 strip；先按原值查，查不到再按大小写兜底")
            ],
        ):
            """
            生成表的 DDL 建表语句（DBMS_METADATA.GET_DDL）。

            补齐既有 get_view_definition 只覆盖视图、表无 DDL 的缺口。
            建表语句是 LLM 做迁移 / 复制表结构 / 写 INSERT 的刚需。

            入参处理：先 strip() 首尾空格，再按原值查询；若查不到，再依次尝试
            （模式/表名的）大小写组合兜底。这样既能命中未加引号建的大写对象
            （sys.sysobjects → SYS.SYSOBJECTS），也不会破坏用双引号创建的小写
            模式名/表名（原样命中）。
            传库里的真实大小写是最快路径（少一次失败重试）。
            """
            return await self._tool_get_table_ddl(
                schema_name=schema_name, table_name=table_name
            )

    # ============================================================
    # 工具实现
    # ============================================================

    @staticmethod
    def _clamp_limit(value: int, default: int = 200, maximum: int = 2000) -> int:
        """将 limit 收敛到 1..maximum。"""
        try:
            v = int(value)
        except (TypeError, ValueError):
            return default
        if v < 1:
            return default
        return min(v, maximum)

    async def _tool_get_dm_ini(
        self,
        para_name: str | None = None,
        para_module: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        # 同样 strip 后再拼 %：strip 使匹配不依赖 DM 的 BLANK_PAD_MODE（见
        # _tool_get_sessions_detail 注释）；LIKE '%xxx%' 若不 strip，多余空格会被 % 包进去致漏查。
        kw = para_name.strip() if para_name and para_name.strip() else None
        mod = para_module.strip() if para_module and para_module.strip() else None
        cap = self._clamp_limit(limit, 200, 5000)
        # 过滤下推到 SQL 的 WHERE ... LIKE，先筛后截，避免靠后参数（MAX_SESSIONS/TEMP 等）被截断丢失
        # 两种过滤按 SQL 拼接顺序绑定：para_name 在前、para_module 在后
        params: list[str] = []
        if kw:
            params.append(f"%{kw}%")
        if mod:
            params.append(f"%{mod}%")
        rows = await self._exec(
            sql=_sql.get_dm_ini(kw, mod),
            params=params or None,
            max_rows=cap,
        )
        # 仅在无过滤拉全量时提示是否截断，便于用户判断是否调大 limit 或加过滤条件
        result = _mapper.compact_table(rows)
        if not kw and not mod and len(rows) >= cap:
            total_rows = await self._exec(sql=_sql.get_dm_ini_count(), max_rows=1)
            total = 0
            if total_rows:
                first = next(iter(total_rows[0].values()), 0)
                try:
                    total = int(first)
                except (TypeError, ValueError):
                    total = 0
            if total > len(rows):
                result["notice"] = (
                    f"结果已按 limit={cap} 截断，实际共 {total} 项参数；"
                    f"可用 para_name / para_module 过滤缩小范围，"
                    f"或显式传更大的 limit（上限 5000）"
                )
        return result

    async def _tool_get_sessions_detail(
        self,
        user_name: str | None = None,
        client_ip: str | None = None,
        state: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        # 入参统一 strip，使匹配行为不依赖 DM 的 BLANK_PAD_MODE：
        # DM 字符比较默认忽略尾随空格（blank-padded 语义），传带空格入参也能命中看似正常，
        # 但 BLANK_PAD_MODE 一旦改为严格比较（=1），同样入参就会查不到。
        # 工具层先 strip 再比较/拼接，行为与实例参数无关，稳定可预期（大小写敏感性保持不变）。
        u = user_name.strip() if user_name and user_name.strip() else None
        st = state.strip() if state and state.strip() else None
        # DM 的 CLNT_IP 存「IP:PORT」且端口每次连接都变，改前缀匹配：
        # 工具层拼 '%'，SQL 侧用 LIKE，传 ::1 即可命中 ::1:49240 等所有该 IP 会话。
        ip_pat = f"{client_ip.strip()}%" if client_ip and client_ip.strip() else None
        # SQL 用 (? IS NULL OR COL =/LIKE ?)，每个过滤条件绑两个参数
        params = [u, u, ip_pat, ip_pat, st, st]
        rows = await self._exec(
            sql=_sql.get_sessions_detail(),
            params=params,
            max_rows=self._clamp_limit(limit),
        )
        return _mapper.compact_table(rows)

    async def _tool_get_instance_info(self) -> dict[str, Any]:
        rows = await self._exec(sql=_sql.get_instance_info(), max_rows=1)
        return _mapper.compact_table(rows)

    async def _tool_get_database_info(self) -> dict[str, Any]:
        rows = await self._exec(sql=_sql.get_database_info(), max_rows=1)
        return _mapper.compact_table(rows)

    async def _tool_get_deadlock_history(self, limit: int = 50) -> dict[str, Any]:
        rows = await self._exec(
            sql=_sql.get_deadlock_history(), max_rows=self._clamp_limit(limit, 50)
        )
        result = _mapper.compact_table(rows)
        if not rows:
            # 空结果时 mapper 的 columns=[]，调用方无法确认工具是否正常/该输出什么。
            # 回填预期列定义 + notice，明确「无死锁记录」不是工具异常。
            result["columns"] = list(_sql.DEADLOCK_HISTORY_COLUMNS)
            result["notice"] = (
                "当前实例无死锁记录（V$DEADLOCK_HISTORY 为空），返回空 records；"
                "DMDSC 环境仅控制节点记录死锁历史，请确认连接的是控制节点"
            )
        return result

    async def _tool_kill_session(self, sess_id: int, confirm: bool = False) -> dict[str, Any]:
        # 第一步：先查会话是否存在（防止误杀 / 回显确认信息）
        rows = await self._exec(
            sql=_sql.get_session_by_id(), params=[sess_id], max_rows=1
        )
        if not rows:
            raise MCPExecutionError(
                "SESSION_NOT_FOUND", f"会话 {sess_id} 不存在，未执行终止"
            )

        # 第二步：未确认只返回预览
        if not confirm:
            result = _mapper.compact_table(rows)
            result["notice"] = (
                "预览模式：以上为待终止会话信息，确认无误后传 confirm=true "
                "才会真正执行 SP_CLOSE_SESSION"
            )
            result["confirmed"] = False
            return result

        # 第三步：执行终止（写操作，read_only=False），随后复核。
        # 若目标恰是本工具自身的连接，CALL 执行后当前连接即断开，复核查询会抛
        # InValid handle —— 这不是操作失败，而是「杀成功了但把自己连接也杀了」。
        # 仅对该特征转为友好提示；其它异常（权限/超时/网络）照常抛出，避免掩盖真实故障。
        try:
            await self._exec(
                sql="CALL SP_CLOSE_SESSION(?)", params=[sess_id], max_rows=1, read_only=False
            )
            remain = await self._exec(
                sql=_sql.get_session_by_id(), params=[sess_id], max_rows=1
            )
        except Exception as exc:
            if self._is_connection_lost(exc):
                result = _mapper.compact_table(rows)
                result["confirmed"] = True
                result["killed"] = None  # 无法复核，不谎报 True/False
                result["verify_status"] = "connection_lost"
                result["notice"] = (
                    f"已对会话 {sess_id} 执行 SP_CLOSE_SESSION，但随后连接失效"
                    "（InValid handle）。这通常表示终止的是本工具自身的连接；"
                    "连接将自动重建，请稍后用 get_sessions_detail 复查该会话是否已消失。"
                )
                return result
            raise

        result = _mapper.compact_table(rows)
        result["confirmed"] = True
        result["killed"] = not remain
        result["notice"] = (
            "会话已终止" if not remain else "终止命令已发送，但会话仍存在，请稍后复查"
        )
        return result

    @staticmethod
    def _is_connection_lost(exc: Exception) -> bool:
        """识别「自我终止导致连接失效」特征（DM 报 InValid handle）。

        仅匹配连接失效类错误；权限不足、超时、网络异常等不放过，照常抛给上层。
        """
        msg = str(exc).lower()
        return "invalid handle" in msg or "无效句柄" in msg

    async def _tool_get_tablespace_usage(
        self, min_used_pct: float | None = None
    ) -> dict[str, Any]:
        rows = await self._exec(sql=_sql.get_tablespace_usage(), max_rows=1000)
        warning = None
        if min_used_pct is not None:
            try:
                threshold = float(min_used_pct)
                rows = [
                    r for r in rows
                    if float(r.get("USED_PCT") or 0) >= threshold
                ]
            except (TypeError, ValueError):
                pass
        over = [
            r.get("NAME") for r in rows if float(r.get("USED_PCT") or 0) > 80
        ]
        result = _mapper.compact_table(rows)
        if over:
            warning = f"以下表空间使用率已超过 80%: {', '.join(map(str, over))}"
            result["warning"] = warning
        return result

    async def _tool_get_tablespace_files(self, limit: int = 200) -> dict[str, Any]:
        rows = await self._exec(
            sql=_sql.get_tablespace_files(), max_rows=self._clamp_limit(limit)
        )
        return _mapper.compact_table(rows)

    async def _tool_get_table_ddl(
        self, schema_name: str, table_name: str
    ) -> dict[str, Any]:
        # 入参只 strip，不强制 upper：DM 标识符大小写取决于建表时是否加双引号——
        # 未加引号自动转大写（WRITES），加引号则原样保留（这类小写模式名、
        # 小写表名）。无脑 upper 会把 小写模式名 改成 大写模式名 而查不到（实测 -20008 回归）。
        # 策略：先按原值查（最贴合库里真实名称），失败再按大小写组合兜底。
        s0 = schema_name.strip()
        t0 = table_name.strip()


        seen: set[tuple[str, str]] = set()
        candidates: list[tuple[str, str]] = []
        for sch, tbl in (
            (s0, t0),
            (s0, t0.upper()),
            (s0.upper(), t0.upper()),
            (s0.upper(), t0),
        ):
            if (sch, tbl) not in seen:
                seen.add((sch, tbl))
                candidates.append((sch, tbl))

        last_exc: Exception | None = None
        for sch, tbl in candidates:
            try:
                rows = await self._exec(
                    sql=_sql.get_table_ddl(), params=[tbl, sch], max_rows=1
                )
            except Exception as exc:  # DM 查不到对象抛 -20008，非返回空列表
                last_exc = exc
                continue
            if rows:
                ddl = rows[0].get("DDL") or rows[0].get("ddl") or ""
                # 回显实际命中的名称，便于用户核对库里真实大小写
                return {"schema_name": sch, "table_name": tbl, "ddl": ddl}

        # 全部候选都失败：带上底层错误，便于区分"对象不存在"与"权限不足"等
        detail = f"；底层错误：{last_exc}" if last_exc is not None else ""
        raise MCPExecutionError(
            "TABLE_DDL_NOT_FOUND",
            f"未找到表 {s0}.{t0} 的 DDL（已尝试 {len(candidates)} 种大小写组合）"
            f"，请确认对象存在、名称大小写正确且当前账号有权限{detail}",
        )
