import ast
import os
import threading
import unittest
from unittest.mock import MagicMock, patch

import jwt
import psycopg2

import app as app_module
from vectoria_api import database as db_mod
from vectoria_api.middleware import auth as auth_mod
from vectoria_api.routes import admin_moderation as mod_route
from vectoria_api.routes import comment as comment_route
from vectoria_api.routes import health as health_route

BACKEND_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
API_ROOT = os.path.join(BACKEND_ROOT, "vectoria_api")


def _iter_direct_nodes(node):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield child
        yield from _iter_direct_nodes(child)


def _iter_backend_py_files():
    app_py = os.path.join(BACKEND_ROOT, "app.py")
    yield app_py
    for dp, _, fns in sorted(os.walk(API_ROOT)):
        if "__pycache__" in dp:
            continue
        for fn in sorted(fns):
            if fn.endswith(".py"):
                yield os.path.join(dp, fn)


class TestSEStaticInvariants(unittest.TestCase):
    def test_no_bare_except_handlers(self):
        violations = []
        for path in _iter_backend_py_files():
            rel = os.path.relpath(path, BACKEND_ROOT)
            src = open(path, encoding="utf-8").read()
            tree = ast.parse(src, filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.ExceptHandler) and node.type is None:
                    violations.append(f"{rel}:{node.lineno}")
        self.assertEqual(violations, [], f"Bare except handlers found: {violations}")

    def test_every_get_db_connection_released_in_finally(self):
        violations = []
        for path in _iter_backend_py_files():
            rel = os.path.relpath(path, BACKEND_ROOT)
            src = open(path, encoding="utf-8").read()
            tree = ast.parse(src, filename=rel)
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                nodes = list(_iter_direct_nodes(node))
                has_get = any(
                    isinstance(c, ast.Call)
                    and isinstance(c.func, ast.Name)
                    and c.func.id == "get_db_connection"
                    for c in nodes
                )
                if not has_get:
                    continue
                released_in_finally = any(
                    isinstance(sub, ast.Try)
                    and bool(sub.finalbody)
                    and any(
                        isinstance(fsub, ast.Call)
                        and isinstance(fsub.func, ast.Name)
                        and fsub.func.id == "release_db_connection"
                        for fsub in ast.walk(ast.Module(body=sub.finalbody, type_ignores=[]))
                    )
                    for sub in nodes
                )
                if not released_in_finally:
                    violations.append(f"{rel}:{node.lineno} def {node.name}()")
        self.assertEqual(
            violations,
            [],
            f"Functions calling get_db_connection() without release in finally: {violations}",
        )

    def test_no_http_500_jsonify_str_e_leak(self):
        violations = []
        for path in _iter_backend_py_files():
            rel = os.path.relpath(path, BACKEND_ROOT)
            src = open(path, encoding="utf-8").read()
            for lineno, line in enumerate(src.splitlines(), 1):
                if "jsonify" in line and "str(e)" in line and "400" not in line:
                    violations.append(f"{rel}:{lineno}: {line.strip()}")
        self.assertEqual(violations, [], f"HTTP 500 str(e) leaks found: {violations}")


class TestDatabasePoolHardening(unittest.TestCase):
    def test_db_connection_context_manager_releases_on_exception(self):
        fake_conn = MagicMock()
        with patch.object(db_mod, "get_db_connection", return_value=fake_conn), patch.object(
            db_mod, "release_db_connection"
        ) as mock_release:
            with self.assertRaises(RuntimeError):
                with db_mod.db_connection() as conn:
                    self.assertIs(conn, fake_conn)
                    raise RuntimeError("boom")
            mock_release.assert_called_once_with(fake_conn)

    def test_double_release_puts_connection_only_once(self):
        fake_conn = MagicMock()
        fake_conn.closed = 0
        fake_conn.status = 0
        fake_pool = MagicMock()

        with patch.object(db_mod, "db_pool", fake_pool), patch.object(
            db_mod, "_active_conn_ids", {id(fake_conn)}
        ):
            db_mod.release_db_connection(fake_conn)
            db_mod.release_db_connection(fake_conn)

        fake_pool.putconn.assert_called_once_with(fake_conn)
        fake_conn.close.assert_not_called()

    def test_auth_token_required_releases_conn_on_db_error(self):
        test_secret = "unit-test-jwt-secret-key-at-least-32b"
        token = jwt.encode({"user_id": 1, "token_version": 1}, test_secret, algorithm="HS256")
        fake_conn = MagicMock()
        fake_cur = MagicMock()
        fake_cur.execute.side_effect = psycopg2.OperationalError("secret host details")
        fake_conn.cursor.return_value = fake_cur

        @auth_mod.token_required
        def dummy_view(user_id):
            return {"user_id": user_id}, 200

        with app_module.app.test_request_context(
            "/protected", headers={"Authorization": f"Bearer {token}"}
        ), patch.object(auth_mod, "SECRET_KEY", test_secret), patch.object(
            auth_mod, "get_db_connection", return_value=fake_conn
        ), patch.object(auth_mod, "release_db_connection") as mock_release:
            resp, status = dummy_view()

        self.assertEqual(status, 503)
        self.assertNotIn("secret host details", resp.get_data(as_text=True))
        fake_cur.close.assert_called_once()
        mock_release.assert_called_once_with(fake_conn)

    def test_comment_background_thread_releases_local_conn(self):
        req_conn = MagicMock()
        req_cur = MagicMock()
        req_cur.fetchone.side_effect = [{"status": "active"}, {"id": 99, "created_at": MagicMock(isoformat=lambda: "2026-12-23T00:00:00")}]
        req_conn.cursor.return_value = req_cur

        bg_conn = MagicMock()
        bg_cur = MagicMock()
        bg_conn.cursor.return_value = bg_cur

        released = []
        done = threading.Event()

        def fake_release(c):
            released.append(c)
            if c is bg_conn:
                done.set()

        test_secret = "unit-test-jwt-secret-key-at-least-32b"
        token = jwt.encode({"user_id": 1, "token_version": 1}, test_secret, algorithm="HS256")
        auth_conn = MagicMock()
        auth_cur = MagicMock()
        auth_cur.fetchone.return_value = (1,)
        auth_conn.cursor.return_value = auth_cur

        def route_get_conn():
            if threading.current_thread() is not threading.main_thread():
                return bg_conn
            return req_conn

        with patch.object(auth_mod, "SECRET_KEY", test_secret), patch.object(
            auth_mod, "get_db_connection", return_value=auth_conn
        ), patch.object(auth_mod, "release_db_connection", side_effect=fake_release), patch.object(
            comment_route, "get_db_connection", side_effect=route_get_conn
        ), patch.object(comment_route, "release_db_connection", side_effect=fake_release), patch.object(
            comment_route, "check_profanity_and_mask", return_value=("hello", False, "", 0.0)
        ):
            client = app_module.app.test_client()
            resp = client.post(
                "/api/comment",
                json={"topic_id": "t1", "order_index": 1, "content": "hello"},
                headers={"Authorization": f"Bearer {token}"},
            )
            self.assertEqual(resp.status_code, 201)
            done.wait(timeout=3)

        self.assertTrue(done.is_set(), "Background profanity thread did not release bg_conn")
        self.assertIn(bg_conn, released)
        self.assertIn(req_conn, released)
        bg_cur.close.assert_called_once()


class TestSecurityAndEndpointHardening(unittest.TestCase):
    def setUp(self):
        self.client = app_module.app.test_client()

    def test_security_headers_and_request_id(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(resp.headers.get("X-Frame-Options"), "SAMEORIGIN")
        self.assertEqual(
            resp.headers.get("Referrer-Policy"), "strict-origin-when-cross-origin"
        )
        self.assertTrue(resp.headers.get("X-Request-Id"))

    def test_course_graph_returns_501_valid_json(self):
        resp = self.client.get("/api/course/graph")
        self.assertEqual(resp.status_code, 501)
        data = resp.get_json()
        self.assertEqual(data.get("status"), "error")

    def test_admin_moderation_rejects_old_fallback_and_missing_secret(self):
        with patch.object(mod_route, "ADMIN_SECRET_KEY", "strong-test-admin-secret"):
            r_no_auth = self.client.get("/api/admin/moderation/comments")
            self.assertEqual(r_no_auth.status_code, 401)

            r_old_default = self.client.get(
                "/api/admin/moderation/comments",
                headers={"Authorization": "Bearer vectoria-admin-123"},
            )
            self.assertEqual(r_old_default.status_code, 401)

            valid_jwt = jwt.encode(
                {"username": "tester"}, "strong-test-admin-secret", algorithm="HS256"
            )
            fake_conn = MagicMock()
            fake_cur = MagicMock()
            fake_cur.fetchall.return_value = []
            fake_conn.cursor.return_value = fake_cur
            with patch.object(mod_route, "get_db_connection", return_value=fake_conn), patch.object(
                mod_route, "release_db_connection"
            ) as mock_release:
                r_ok = self.client.get(
                    "/api/admin/moderation/comments",
                    headers={"Authorization": f"Bearer {valid_jwt}"},
                )
            self.assertEqual(r_ok.status_code, 200)
            mock_release.assert_called_once_with(fake_conn)

        with patch.object(mod_route, "ADMIN_SECRET_KEY", None):
            r_unconfigured = self.client.get(
                "/api/admin/moderation/comments",
                headers={"Authorization": "Bearer anything"},
            )
            self.assertEqual(r_unconfigured.status_code, 503)

    def test_neo4j_none_handled_gracefully(self):
        fake_conn = MagicMock()
        fake_cur = MagicMock()
        fake_conn.cursor.return_value = fake_cur
        with patch.object(app_module, "driver", None), patch.object(
            health_route, "driver", None
        ), patch.object(health_route, "get_db_connection", return_value=fake_conn), patch.object(
            health_route, "release_db_connection"
        ) as mock_release:
            r_health = self.client.get("/api/health")
            self.assertEqual(r_health.status_code, 200)
            self.assertEqual(r_health.get_json().get("neo4j"), "unconfigured")
            mock_release.assert_called_once_with(fake_conn)

            r_graph = self.client.get("/api/graph-data")
            self.assertEqual(r_graph.status_code, 503)

            r_awake = self.client.get("/api/keep-awake")
            self.assertEqual(r_awake.status_code, 503)

    def test_display_name_sanitizer_strips_html_tags(self):
        from vectoria_api.routes import user as user_route

        cleaned = user_route._sanitize_display_name("<script>alert(1)</script>Khoa")
        self.assertNotIn("<", cleaned)
        self.assertNotIn(">", cleaned)
        self.assertIn("Khoa", cleaned)


if __name__ == "__main__":
    unittest.main()
