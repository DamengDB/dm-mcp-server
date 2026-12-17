"""stdio Token 的数据源授权回归测试。"""

import uuid

import pytest

from dm_mcp.core.auth.auth_context import AuthContext
from dm_mcp.core.exceptions.auth_errors import AuthorizationError
from dm_mcp.infra.persistence import DataSourceModel
from dm_mcp.infra.persistence.query import OwnedQuery


def test_granted_token_can_access_private_datasource():
    ds = DataSourceModel(
        id=uuid.uuid4(), name="private", owner_id="owner", password="unused"
    )
    auth = AuthContext(
        user_id="agent", auth_type="token", datasource_ids=[str(ds.id)]
    )

    with AuthContext.as_current(auth):
        OwnedQuery.check_access(ds)


def test_ungranted_token_cannot_access_private_datasource():
    ds = DataSourceModel(
        id=uuid.uuid4(), name="private", owner_id="owner", password="unused"
    )
    auth = AuthContext(user_id="agent", auth_type="token", datasource_ids=[])

    with AuthContext.as_current(auth), pytest.raises(AuthorizationError):
        OwnedQuery.check_access(ds)
