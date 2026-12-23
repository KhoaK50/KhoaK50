import io
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import jwt
import pytest

from app import app
from vectoria_api.middleware import auth as auth_mod
from vectoria_api.routes import learning_path as lp_route
from vectoria_api.routes import user as user_route

TEST_JWT_SECRET = "unit-test-idor-jwt-secret-key-32bytes"


@pytest.fixture
def client():
    app.config["TESTING"] = True
    with app.test_client() as test_client:
        yield test_client


def _make_token(user_id=1, token_version=1):
    return jwt.encode(
        {"user_id": user_id, "token_version": token_version},
        TEST_JWT_SECRET,
        algorithm="HS256",
    )


def _mock_auth_conn(token_version=1):
    conn = MagicMock()
    cur = MagicMock()
    cur.fetchone.return_value = (token_version,)
    conn.cursor.return_value = cur
    return conn


def test_idor_bookmarks(client):
    res = client.get("/api/user/bookmarks")
    assert res.status_code == 401

    res2 = client.post("/api/admin/db/query", json={"query": "SELECT * FROM users"})
    assert res2.status_code in (401, 403)


@pytest.mark.parametrize(
    "method,url,payload",
    [
        ("GET", "/api/path/tasks?user_id=999", None),
        ("GET", "/api/path/current?user_id=999&node_id=l1&task_type=theory", None),
        ("POST", "/api/path/save", {"user_id": 999, "node_id": "l1", "task_type": "theory"}),
        ("POST", "/api/path/evaluate", {"user_id": 999, "node_id": "l1", "score": 90}),
        (
            "POST",
            "/api/path/create",
            {"user_id": 999, "start_node_id": "l1", "target_node_id": "l2", "path_nodes": ["l1", "l2"]},
        ),
        ("GET", "/api/path/list?user_id=999", None),
        ("DELETE", "/api/path/delete/path_123?user_id=999", None),
        ("POST", "/api/path/status", {"user_id": 999, "path_id": "path_123", "status": "active"}),
    ],
)
def test_learning_path_rejects_unauthenticated_spoofed_user_id(client, method, url, payload):
    fn = getattr(client, method.lower())
    kwargs = {"json": payload} if payload is not None else {}
    res = fn(url, **kwargs)
    assert res.status_code == 401, f"{method} {url} returned {res.status_code}"


def test_learning_path_ignores_spoofed_user_id_when_authenticated(client):
    token = _make_token(user_id=1, token_version=1)
    auth_conn = _mock_auth_conn(token_version=1)

    executed_params = []
    lp_cur = MagicMock()
    lp_cur.rowcount = 1
    lp_cur.fetchall.return_value = []
    lp_cur.execute.side_effect = lambda _q, params=(): executed_params.append(params)
    lp_conn = MagicMock()

    @contextmanager
    def fake_db_cursor(cursor_factory=None, commit=False, max_retries=3):
        yield lp_cur, lp_conn

    with patch.object(auth_mod, "SECRET_KEY", TEST_JWT_SECRET), patch.object(
        auth_mod, "get_db_connection", return_value=auth_conn
    ), patch.object(auth_mod, "release_db_connection"), patch.object(
        lp_route, "db_cursor", side_effect=fake_db_cursor
    ):
        r_list = client.get(
            "/api/path/list?user_id=2",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r_list.status_code == 200
        assert executed_params == [(1,)]

        executed_params.clear()
        r_del = client.delete(
            "/api/path/delete/path_abc?user_id=2",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r_del.status_code == 200
        assert all(p[0] == 1 for p in executed_params)
        assert all(2 not in p for p in executed_params)


def test_upload_avatar_enforces_token_version_and_uses_pool(client):
    r_no_auth = client.post("/api/user/avatar")
    assert r_no_auth.status_code == 401

    revoked_token = _make_token(user_id=7, token_version=1)
    stale_auth_conn = _mock_auth_conn(token_version=2)
    with patch.object(auth_mod, "SECRET_KEY", TEST_JWT_SECRET), patch.object(
        auth_mod, "get_db_connection", return_value=stale_auth_conn
    ), patch.object(auth_mod, "release_db_connection") as mock_auth_release:
        r_revoked = client.post(
            "/api/user/avatar",
            headers={"Authorization": f"Bearer {revoked_token}"},
        )
    assert r_revoked.status_code == 401
    mock_auth_release.assert_called_once_with(stale_auth_conn)

    valid_token = _make_token(user_id=7, token_version=2)
    valid_auth_conn = _mock_auth_conn(token_version=2)
    db_conn = MagicMock()
    db_cur = MagicMock()
    db_conn.cursor.return_value = db_cur

    with patch.object(auth_mod, "SECRET_KEY", TEST_JWT_SECRET), patch.object(
        auth_mod, "get_db_connection", return_value=valid_auth_conn
    ), patch.object(auth_mod, "release_db_connection"), patch.object(
        user_route, "upload_avatar_to_cloudinary", return_value="https://cdn.example.com/a.png"
    ), patch.object(user_route, "get_db_connection", return_value=db_conn), patch.object(
        user_route, "release_db_connection"
    ) as mock_user_release:
        r_ok = client.post(
            "/api/user/avatar",
            headers={"Authorization": f"Bearer {valid_token}"},
            data={"file": (io.BytesIO(b"fakeimg"), "avatar.png")},
            content_type="multipart/form-data",
        )
    assert r_ok.status_code == 200
    assert r_ok.get_json()["success"] is True
    db_cur.close.assert_called_once()
    mock_user_release.assert_called_once_with(db_conn)
