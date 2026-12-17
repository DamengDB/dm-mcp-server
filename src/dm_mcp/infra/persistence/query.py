"""统一查询构建器模块

提供自动注入 owner_id 可见性过滤的查询构建工具，
消除 Service 层分散的权限检查逻辑。
"""

from sqlalchemy import select
from sqlalchemy.sql import Select

from dm_mcp.core.auth.auth_context import AuthContext
from dm_mcp.core.exceptions.auth_errors import AuthorizationError


class OwnedQuery:
    """自动注入 owner_id 可见性过滤的查询构建器

    适用于所有带有 ``owner_id`` 字段的模型（DataSourceModel、SSHHostModel 等）。

    权限规则（统一适用于所有用户，包括 admin）：
    1. ``owner_id is None`` → 公共记录，所有人可见
    2. ``owner_id == user_id`` → 所有者可见
    3. Token 显式授权的数据源 ID → 可见
    4. 其他情况 → 拒绝访问
    """

    @staticmethod
    def _current_auth() -> AuthContext | None:
        try:
            return AuthContext.get()
        except ValueError:
            return None

    @classmethod
    def _current_user(cls) -> str | None:
        ctx = cls._current_auth()
        return ctx.user_id if ctx else None

    @classmethod
    def _granted_ids(cls) -> list[str]:
        """Token 显式授予的资源 ID（主要用于数据源）。"""
        ctx = cls._current_auth()
        if ctx is None or ctx.auth_type != "token":
            return []
        return list(ctx.datasource_ids or [])

    @classmethod
    def filter(cls, stmt: Select, model_cls) -> Select:
        """为查询注入 owner_id 过滤条件

        对于 list / 批量查询场景，直接在 SQL 层面过滤，
        避免查出无权记录后再手动丢弃。

        Args:
            stmt: 原始 SQLAlchemy Select 语句
            model_cls: 带有 ``owner_id`` 属性的模型类

        Returns:
            Select: 注入过滤条件后的查询语句
        """
        user_id = cls._current_user()
        visibility = (model_cls.owner_id == user_id) | (model_cls.owner_id.is_(None))
        granted = cls._granted_ids()
        if granted and hasattr(model_cls, "id"):
            visibility = visibility | model_cls.id.in_(granted)
        return stmt.where(visibility)

    @classmethod
    def check_access(cls, model) -> None:
        """检查当前用户是否有权访问单条记录

        用于 get_by_id / get_by_name 等单条查询场景，
        在查出记录后做二次校验，可区分"不存在"和"无权限"。

        Args:
            model: 带有 ``owner_id`` 属性的模型实例

        Raises:
            AuthorizationError: 无权访问时抛出
        """
        user_id = cls._current_user()
        if model.owner_id is None:
            return
        if model.owner_id == user_id:
            return

        # stdio / HTTP Token 可访问显式授予的数据源。
        model_id = getattr(model, "id", None)
        if model_id is not None and str(model_id) in cls._granted_ids():
            return

        name = getattr(model, "name", None) or getattr(model, "id", "unknown")
        raise AuthorizationError(
            f"无权访问: {name}",
            error_code="ACCESS_DENIED",
        )
