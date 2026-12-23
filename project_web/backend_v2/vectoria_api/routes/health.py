import logging
from flask import Blueprint, jsonify
from vectoria_api.database import get_db_connection, release_db_connection
from vectoria_api.middleware.rate_limit import limiter

from test_neo4j import driver

logger = logging.getLogger("vectoria_api")
bp = Blueprint("health", __name__)

@bp.get("/")
@limiter.exempt
def home():
    return jsonify({"status": "ok"})

@bp.get("/api/health")
@bp.get("/healthz")
@limiter.exempt
def health():
    conn = None
    cur = None
    try:
        # 1. Đánh thức Neo4j nếu đã cấu hình
        if driver is not None:
            with driver.session() as session:
                session.run("RETURN 1")
            neo4j_status = "awake"
        else:
            neo4j_status = "unconfigured"

        # 2. Đánh thức PostgreSQL (Supabase)
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT 1")

        return jsonify({"ok": True, "neo4j": neo4j_status, "postgres": "awake"})

    except Exception as e:
        logger.warning("Health check waking_up/error: %s", e)
        # Tra ve 200 de Render khong kill deployment khi DB dang khoi dong
        return jsonify({
            "ok": False,
            "error": "Database waking up or temporarily unavailable",
            "status": "waking_up",
        }), 200
    finally:
        if cur is not None:
            cur.close()
        if conn is not None:
            release_db_connection(conn)