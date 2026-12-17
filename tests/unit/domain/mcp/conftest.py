"""tests/unit/domain/mcp 下共用的测试夹具。"""

import pytest

# dm_mcp 包未带 py.typed 标记，mypy 对本仓库自身包的 import 统一报
# import-untyped（项目现状，非本文件引入）
from dm_mcp.domain.mcp.sql_guard import SqlGuard  # type: ignore[import-untyped]


@pytest.fixture
def sql_guard() -> SqlGuard:
    """经守卫判定 SQL 的 Provider 测试用的守卫：真实解析网关与随包的内置函数名单。

    守卫由装配点构造并注入 Provider（spec 4.3.8），测试同样显式传入。
    """
    return SqlGuard()
