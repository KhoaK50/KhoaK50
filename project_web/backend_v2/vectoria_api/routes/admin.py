from vectoria_api.config import ADMIN_SECRET_KEY
from vectoria_api.middleware.rate_limit import limiter
import os
import threading
import time
import requests
import psycopg2
from psycopg2 import sql
from vectoria_api.core.errors import internal_error_response
from vectoria_api.database import get_db_connection, release_db_connection

import jwt
import zipfile
import re
import uuid
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from werkzeug.security import check_password_hash
from vectoria_api.config import DB_URL
from flask import Blueprint, request, jsonify

admin_bp = Blueprint("admin", __name__)

def get_admin_secret():
    return ADMIN_SECRET_KEY



def parse_latex_to_html(text):
    if not text: return text
    import re
    # 1. Collapsible Proofs (Hỗ trợ proof, chungminh, giai, huongdan)
    text = re.sub(
        r'\\begin\{(proof|chungminh|solution|giai|huongdan|explain)\}\s*(.*?)\s*\\end\{\1\}', 
        r'<details><summary>Chi tiết (Xem/Ẩn)</summary><div class="proof-content">\2</div></details>', 
        text, 
        flags=re.DOTALL | re.IGNORECASE
    )
    
    # 2. Anchors and Cross-referencing
    text = re.sub(r'\\label\{([^}]+)\}', r'<a id="\1"></a>', text)
    text = re.sub(r'\\ref\{([^}]+)\}', r'<a href="#\1">[Xem mục \1]</a>', text)
    text = re.sub(r'\\hyperref\[([^\]]+)\]\{([^}]+)\}', r'<a href="#\1">\2</a>', text)
    
    # 3. URLs
    text = re.sub(r'\\url\{([^}]+)\}', r'<a href="\1" target="_blank">\1</a>', text)
    text = re.sub(r'\\href\{([^}]+)\}\{([^}]+)\}', r'<a href="\1" target="_blank">\2</a>', text)
    
    return text

# --- STRESS TEST ENGINE (In-memory state) ---
stress_state = {
    'is_running': False,
    'started_by': None,
    'started_at': None,
    'config': {},
    'results': [],
    'summary': {
        'total_requests': 0,
        'success_count': 0,
        'error_count': 0,
        'avg_latency_ms': 0,
        'min_latency_ms': 0,
        'max_latency_ms': 0,
        'requests_per_second': 0,
        'p95_latency_ms': 0,
        'p99_latency_ms': 0,
    },
    'per_target': {},
    'timeline': [],
    'stop_flag': False
}
stress_lock = threading.Lock()

# --- 1. INITIALIZE DB ---
def init_admin_db():
    conn = None
    c = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        
        # Bảng admins
        c.execute("""
            CREATE TABLE IF NOT EXISTS admins (
                id SERIAL PRIMARY KEY,
                username VARCHAR(50) UNIQUE NOT NULL,
                password_hash VARCHAR(255) NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        
        # Bảng logs
        c.execute("""
            CREATE TABLE IF NOT EXISTS admin_audit_logs (
                id SERIAL PRIMARY KEY,
                admin_username VARCHAR(50),
                action VARCHAR(100),
                details TEXT,
                ip_address VARCHAR(50),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        


        conn.commit()
        print(">> [Database] Admin & Audit Logs tables initialized.")
    except Exception as e:
        if conn is not None:
            conn.rollback()
        print(f">> [Database Error] Admin init: {e}")
    finally:
        if c is not None:
            c.close()
        if conn is not None:
            release_db_connection(conn)

threading.Thread(target=init_admin_db, daemon=True).start()

# --- 2. AUTHENTICATION & LOGGING ---
def check_auth():
    secret = get_admin_secret()
    if not secret:
        return False, None

    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        return False, None

    token = auth_header.split(" ", 1)[1]

    # Hỗ trợ cả 2 dạng: Master Key cũ (cho những API chưa update) và JWT mới
    if token == secret:
        return True, "system"

    try:
        payload = jwt.decode(token, secret, algorithms=["HS256"])
        return True, payload.get("username")
    except jwt.PyJWTError:
        return False, None

def log_admin_action(username, action, details):
    conn = None
    try:
        ip = request.remote_addr or "unknown"
        conn = get_db_connection()
        c = conn.cursor()
        c.execute(
            "INSERT INTO admin_audit_logs (admin_username, action, details, ip_address) VALUES (%s, %s, %s, %s)",
            (username, action, details, ip)
        )
        conn.commit()
    except Exception as e:
        print(f"Failed to log admin action: {e}")
    finally:
        if conn:
            release_db_connection(conn)

# --- 3. ROUTES ---
@admin_bp.route("/api/admin/login", methods=["POST"])
@limiter.limit("15 per minute")
def admin_login():
    data = request.json or {}
    username = data.get("username")
    password = data.get("password")
    master_key = data.get("master_key") # Tùy chọn: Nhập 2 lớp bảo vệ
    
    if master_key and master_key != get_admin_secret():
        return jsonify({"error": "Sai Master Key bảo vệ!"}), 401

    if not username or not password:
        return jsonify({"error": "Vui lòng nhập đầy đủ tên đăng nhập và mật khẩu."}), 400

    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("SELECT id, password_hash FROM admins WHERE username = %s", (username,))
        row = c.fetchone()
        
        if row and check_password_hash(row[1], password):
            # Tạo JWT Token
            token = jwt.encode(
                {
                    "username": username, 
                    "exp": datetime.now(timezone.utc) + timedelta(hours=12)
                }, 
                get_admin_secret(), 
                algorithm="HS256"
            )
            log_admin_action(username, "LOGIN", "Admin logged in successfully.")
            return jsonify({"status": "success", "token": token, "username": username}), 200
        else:
            return jsonify({"error": "Sai tên đăng nhập hoặc mật khẩu"}), 401
    except psycopg2.OperationalError as e:
        print(f">> [Admin Login DB Error] {e}")
        return jsonify({"error": "Máy chủ cơ sở dữ liệu tạm thời bận, vui lòng thử lại."}), 503
    except Exception as e:
        print(f">> [Admin Login Error] {e}")
        return jsonify({"error": "Đã xảy ra lỗi trong quá trình xử lý đăng nhập."}), 500
    finally:
        if conn:
            release_db_connection(conn)

@admin_bp.route("/api/admin/register", methods=["POST"])
@limiter.limit("10 per minute")
def admin_register():
    data = request.json or {}
    username = data.get("username")
    password = data.get("password")
    master_key = data.get("master_key")
    
    if not master_key or master_key != get_admin_secret():
        return jsonify({"error": "Sai Master Key! Bạn không có quyền tạo tài khoản."}), 403
        
    if not username or not password:
        return jsonify({"error": "Thiếu username hoặc password."}), 400

    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        
        password_hash = generate_password_hash(password)
        c.execute(
            "INSERT INTO admins (username, password_hash) VALUES (%s, %s)",
            (username, password_hash)
        )
        conn.commit()
        
        log_admin_action("system", "REGISTER_ADMIN", f"Tạo tài khoản admin mới: {username}")
        return jsonify({"message": "Tạo tài khoản thành công! Bạn có thể đăng nhập ngay bây giờ."}), 201
    except psycopg2.IntegrityError:
        return jsonify({"error": "Tên đăng nhập này đã tồn tại."}), 409
    except psycopg2.OperationalError as e:
        print(f">> [Admin Register DB Error] {e}")
        return jsonify({"error": "Máy chủ cơ sở dữ liệu tạm thời bận, vui lòng thử lại."}), 503
    except Exception as e:
        print(f">> [Admin Register Error] {e}")
        return jsonify({"error": "Đã xảy ra lỗi trong quá trình tạo tài khoản."}), 500
    finally:
        if conn:
            release_db_connection(conn)

@admin_bp.route("/api/admin/verify", methods=["GET"])
def verify_admin():
    is_valid, username = check_auth()
    if not is_valid:
        return jsonify({"valid": False}), 401
    return jsonify({"valid": True, "username": username}), 200

@admin_bp.route("/api/admin/logs", methods=["GET"])
def get_audit_logs():
    is_valid, _ = check_auth()
    if not is_valid: return jsonify({"error": "Unauthorized"}), 401
    conn = None
    c = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("SELECT id, admin_username, action, details, ip_address, created_at FROM admin_audit_logs ORDER BY created_at DESC LIMIT 100;")
        rows = c.fetchall()
        cols = [desc[0] for desc in c.description]
        data = [dict(zip(cols, row)) for row in rows]
        for item in data:
            if item['created_at']:
                item['created_at'] = item['created_at'].strftime("%Y-%m-%d %H:%M:%S")
        return jsonify(data)
    except Exception as e:
        return internal_error_response(e, envelope="error", context="admin.get_audit_logs")
    finally:
        if c is not None:
            c.close()
        if conn is not None:
            release_db_connection(conn)

@admin_bp.route("/api/admin/tables", methods=["GET"])
def get_tables():
    is_valid, _ = check_auth()
    if not is_valid: return jsonify({"error": "Unauthorized"}), 401
    conn = None
    c = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'public';")
        tables = [row[0] for row in c.fetchall()]
        return jsonify(tables)
    except Exception as e:
        return internal_error_response(e, envelope="error", context="admin.get_tables")
    finally:
        if c is not None:
            c.close()
        if conn is not None:
            release_db_connection(conn)

@admin_bp.route("/api/admin/table/<table_name>", methods=["GET"])
def get_table_data(table_name):
    is_valid, _ = check_auth()
    if not is_valid: return jsonify({"error": "Unauthorized"}), 401
    conn = None
    c = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'public';")
        valid_tables = [row[0] for row in c.fetchall()]
        if table_name not in valid_tables:
            return jsonify({"error": "Invalid table"}), 400
            
        c.execute(sql.SQL("SELECT * FROM {} LIMIT 50;").format(sql.Identifier(table_name)))
        rows = c.fetchall()
        cols = [desc[0] for desc in c.description]
        data = [dict(zip(cols, row)) for row in rows]
        return jsonify({"columns": cols, "data": data})
    except Exception as e:
        return internal_error_response(e, envelope="error", context="admin.get_table_data")
    finally:
        if c is not None:
            c.close()
        if conn is not None:
            release_db_connection(conn)

@admin_bp.route("/api/admin/lessons", methods=["GET"])
def get_lessons():
    is_valid, _ = check_auth()
    if not is_valid: return jsonify({"error": "Unauthorized"}), 401
    conn = None
    c = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("""
            SELECT l.topic_id, l.order_index, l.title, l.content_html, l.total_views, l.created_at,
                   l.section_id, t.title as topic_title, s.title as section_title,
                   l.complexity as difficulty_level, l.time as estimated_time
            FROM lessons l
            LEFT JOIN topics t ON l.topic_id = t.id
            LEFT JOIN sections s ON l.section_id = s.id
            ORDER BY l.topic_id ASC, l.order_index ASC, l.created_at ASC;
        """)
        rows = c.fetchall()
        cols = [desc[0] for desc in c.description]
        data = [dict(zip(cols, row)) for row in rows]
        return jsonify(data)
    except Exception as e:
        return internal_error_response(e, envelope="error", context="admin.get_lessons")
    finally:
        if c is not None:
            c.close()
        if conn is not None:
            release_db_connection(conn)

@admin_bp.route("/api/admin/lesson/<topic_id>/<int:order_index>", methods=["PUT"])
def update_lesson(topic_id, order_index):
    is_valid, username = check_auth()
    if not is_valid: return jsonify({"error": "Unauthorized"}), 401
    conn = None
    c = None
    try:
        data = request.json or {}
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid payload"}), 400
        content_html = data.get("content_html", "")
        if not isinstance(content_html, str) or len(content_html) > 20 * 1024 * 1024:
            return jsonify({"error": "Content exceeds allowed size limit"}), 400
        lang = str(data.get("lang", "vi")).strip()[:10] or "vi"
        raw_title = data.get("title", "")
        title = str(raw_title).strip()[:150] if raw_title else ""
        difficulty_level = data.get("difficulty_level")
        estimated_time = data.get("estimated_time")
        
        conn = get_db_connection()
        c = conn.cursor()
        
        if lang == 'vi':
            # Update base attributes along with vi content & optional updated title
            if difficulty_level is not None and estimated_time is not None:
                c.execute(
                    "UPDATE lessons SET content_html = %s, complexity = %s, time = %s, title = COALESCE(NULLIF(%s, ''), title) WHERE topic_id = %s AND order_index = %s RETURNING title;",
                    (content_html, difficulty_level, estimated_time, title, topic_id, order_index)
                )
            else:
                c.execute(
                    "UPDATE lessons SET content_html = %s, title = COALESCE(NULLIF(%s, ''), title) WHERE topic_id = %s AND order_index = %s RETURNING title;",
                    (content_html, title, topic_id, order_index)
                )
                
            if c.rowcount == 0:
                return jsonify({"error": "Lesson not found"}), 404
            lesson_title = c.fetchone()[0]
        else:
            # For non-vi, still update the shared base properties if provided
            if difficulty_level is not None and estimated_time is not None:
                c.execute(
                    "UPDATE lessons SET complexity = %s, time = %s WHERE topic_id = %s AND order_index = %s;",
                    (difficulty_level, estimated_time, topic_id, order_index)
                )
            lesson_title = f"Topic {topic_id} Lesson {order_index}"
            
        # Also upsert to translations
        c.execute(
            "INSERT INTO lesson_translations (topic_id, order_index, language_code, title, content_html) VALUES (%s, %s, %s, %s, %s) ON CONFLICT (topic_id, order_index, language_code) DO UPDATE SET title = EXCLUDED.title, content_html = EXCLUDED.content_html;",
            (topic_id, order_index, lang, title or lesson_title, content_html)
        )
        
        conn.commit()
        
        log_admin_action(username, "UPDATE_LESSON", f"Updated content for lesson: {lesson_title} (Topic: {topic_id}, Lang: {lang})")
        return jsonify({"message": "Lesson updated successfully"})
    except Exception as e:
        if conn is not None:
            conn.rollback()
        return internal_error_response(e, envelope="error", default_message="Failed to update lesson", context="admin.update_lesson")
    finally:
        if c is not None:
            c.close()
        if conn is not None:
            release_db_connection(conn)

@admin_bp.route("/api/admin/lesson", methods=["POST"])
def create_lesson():
    is_valid, username = check_auth()
    if not is_valid: return jsonify({"error": "Unauthorized"}), 401
    conn = None
    c = None
    try:
        data = request.json
        topic_id = data.get("topic_id")
        order_index = data.get("order_index", 1)
        section_id = data.get("section_id")
        title = data.get("title")
        content_html = data.get("content_html", "")
        lang = data.get("lang", "vi")
        difficulty_level = data.get("difficulty_level", 5)
        estimated_time = data.get("estimated_time", 45)
        
        conn = get_db_connection()
        c = conn.cursor()
        
        c.execute("INSERT INTO topics (id, title) VALUES (%s, %s) ON CONFLICT (id) DO NOTHING;", (topic_id, title + ' Topic'))
        c.execute("INSERT INTO sections (id, topic_id, title, order_index) VALUES (%s, %s, %s, 1) ON CONFLICT (id) DO NOTHING;", (section_id, topic_id, title + ' Section'))
        
        # Backward compatibility: always upsert lessons table for 'vi' or just to ensure it exists
        if lang == 'vi':
            c.execute(
                "INSERT INTO lessons (topic_id, order_index, section_id, title, content_html, complexity, time) VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (topic_id, order_index) DO UPDATE SET title = EXCLUDED.title, content_html = EXCLUDED.content_html, complexity = EXCLUDED.complexity, time = EXCLUDED.time;",
                (topic_id, order_index, section_id, title, content_html, difficulty_level, estimated_time)
            )
        else:
            c.execute(
                "INSERT INTO lessons (topic_id, order_index, section_id, title, content_html, complexity, time) VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (topic_id, order_index) DO UPDATE SET complexity = EXCLUDED.complexity, time = EXCLUDED.time;",
                (topic_id, order_index, section_id, title, "", difficulty_level, estimated_time)
            )
            
        # Upsert into translations table
        c.execute(
            "INSERT INTO lesson_translations (topic_id, order_index, language_code, title, content_html) VALUES (%s, %s, %s, %s, %s) ON CONFLICT (topic_id, order_index, language_code) DO UPDATE SET title = EXCLUDED.title, content_html = EXCLUDED.content_html;",
            (topic_id, order_index, lang, title, content_html)
        )
        
        conn.commit()
        
        log_admin_action(username, "CREATE_LESSON", f"Created/Updated lesson: {title} in Topic: {topic_id} (Lang: {lang})")
        return jsonify({"message": "Lesson created/updated successfully"})
    except Exception as e:
        if conn is not None:
            conn.rollback()
        return internal_error_response(e, envelope="error", context="admin.create_lesson")
    finally:
        if c is not None:
            c.close()
        if conn is not None:
            release_db_connection(conn)

@admin_bp.route("/api/course/lesson/<lesson_id>", methods=["GET"])
def get_public_lesson(lesson_id):
    conn = None
    c = None
    try:
        order_idx = int(lesson_id.replace('l', ''))
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("SELECT content_html FROM lessons WHERE order_index = %s LIMIT 1;", (order_idx,))
        row = c.fetchone()
        if row:
            return jsonify({"content_html": row[0]})
        return jsonify({"error": "Not found"}), 404
    except ValueError:
        return jsonify({"error": "Invalid lesson id"}), 400
    except Exception as e:
        return internal_error_response(e, envelope="error", context="admin.get_public_lesson")
    finally:
        if c is not None:
            c.close()
        if conn is not None:
            release_db_connection(conn)

@admin_bp.route("/api/admin/feedbacks", methods=["GET"])
def get_feedbacks():
    is_valid, _ = check_auth()
    if not is_valid: return jsonify({"error": "Unauthorized"}), 401
    conn = None
    c = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("""
            SELECT id, name, email, message, created_at, status, admin_reply, replied_at 
            FROM feedbacks 
            ORDER BY created_at DESC;
        """)
        rows = c.fetchall()
        cols = [desc[0] for desc in c.description]
        data = [dict(zip(cols, row)) for row in rows]
        
        for item in data:
            if item['created_at']:
                item['created_at'] = item['created_at'].strftime("%Y-%m-%d %H:%M:%S")
            if item['replied_at']:
                item['replied_at'] = item['replied_at'].strftime("%Y-%m-%d %H:%M:%S")

        return jsonify(data)
    except Exception as e:
        return internal_error_response(e, envelope="error", context="admin.get_feedbacks")
    finally:
        if c is not None:
            c.close()
        if conn is not None:
            release_db_connection(conn)

@admin_bp.route("/api/admin/feedbacks/<int:feedback_id>/reply", methods=["POST"])
def reply_feedback(feedback_id):
    is_valid, username = check_auth()
    if not is_valid: return jsonify({"error": "Unauthorized"}), 401
    conn = None
    c = None
    try:
        data = request.json or {}
        reply_message = data.get("reply_message")
        if not reply_message:
            return jsonify({"error": "Reply message is required"}), 400

        conn = get_db_connection()
        c = conn.cursor()
        c.execute("SELECT name, email, message FROM feedbacks WHERE id = %s", (feedback_id,))
        feedback = c.fetchone()
        
        if not feedback:
            return jsonify({"error": "Feedback not found"}), 404
            
        user_name, user_email, original_message = feedback

        api_key = os.getenv("RESEND_API_KEY")
        if not api_key:
            return jsonify({"error": "Email service is not configured"}), 500

        html_content = f"""
        <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; color: #333; border: 1px solid #eee; border-radius: 10px; padding: 20px;">
            <div style="text-align: center; margin-bottom: 20px;">
                <h2 style="color: #2c3e50; border-bottom: 2px solid #3498db; padding-bottom: 10px; display: inline-block;">Vectoria Support</h2>
            </div>
            <p>Kính gửi <strong>{user_name}</strong>,</p>
            <p>Cảm ơn bạn đã liên hệ với <strong>Vectoria</strong>. Đội ngũ quản trị viên của chúng tôi đã nhận được tin nhắn và xin phản hồi bạn như sau:</p>
            
            <div style="background-color: #f1f8ff; padding: 15px; border-radius: 8px; margin: 20px 0; border-left: 4px solid #3498db; white-space: pre-wrap;">{reply_message}</div>
            
            <p style="margin-top: 25px; font-size: 14px; color: #7f8c8d;">Nội dung tin nhắn gốc của bạn:</p>
            <div style="background-color: #f9f9f9; padding: 15px; border-radius: 8px; margin-bottom: 20px; font-style: italic; color: #7f8c8d; border-left: 4px solid #bdc3c7;">"{original_message}"</div>
            
            <p>Trân trọng,<br><strong>Đội ngũ Vectoria</strong></p>
        </div>
        """

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "from": "Vectoria Support <support@vectoria.io.vn>",
            "to": [user_email],
            "subject": "Phản hồi từ Vectoria",
            "html": html_content,
        }
        
        response = requests.post("https://api.resend.com/emails", headers=headers, json=payload)
        
        if response.status_code >= 400:
            return jsonify({"error": "Failed to send email"}), 500

        current_time = datetime.now(timezone.utc)
        c.execute("""
            UPDATE feedbacks 
            SET status = 'replied', admin_reply = %s, replied_at = %s 
            WHERE id = %s
        """, (reply_message, current_time, feedback_id))
        conn.commit()

        log_admin_action(username, "REPLY_FEEDBACK", f"Replied to feedback #{feedback_id} from {user_email}")
        return jsonify({"status": "success", "message": "Đã gửi phản hồi thành công"})
    except Exception as e:
        if conn is not None:
            conn.rollback()
        return internal_error_response(e, envelope="error", context="admin.reply_feedback")
    finally:
        if c is not None:
            c.close()
        if conn is not None:
            release_db_connection(conn)

@admin_bp.route("/api/admin/db/tables", methods=["GET"])
def get_db_tables():
    is_valid, _ = check_auth()
    if not is_valid: return jsonify({"error": "Unauthorized"}), 401
    conn = None
    c = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' ORDER BY table_name;")
        tables = [row[0] for row in c.fetchall()]
        return jsonify(tables)
    except Exception as e:
        return internal_error_response(e, envelope="error", context="admin.get_db_tables")
    finally:
        if c is not None:
            c.close()
        if conn is not None:
            release_db_connection(conn)

@admin_bp.route("/api/admin/db/table/<table_name>", methods=["GET"])
def get_db_table_data(table_name):
    is_valid, _ = check_auth()
    if not is_valid: return jsonify({"error": "Unauthorized"}), 401
    conn = None
    c = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        # Ensure table_name is safe by checking if it exists in information_schema
        c.execute("SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = %s", (table_name,))
        if not c.fetchone():
            return jsonify({"error": "Invalid table"}), 400
            
        c.execute(sql.SQL("SELECT * FROM {} LIMIT 100;").format(sql.Identifier(table_name)))
        rows = c.fetchall()
        cols = [desc[0] for desc in c.description]
        data = [dict(zip(cols, row)) for row in rows]
        
        # Format datetime objects
        for row in data:
            for k, v in row.items():
                if isinstance(v, datetime):
                    row[k] = v.strftime("%Y-%m-%d %H:%M:%S")
                    
        return jsonify({"columns": cols, "data": data})
    except Exception as e:
        return internal_error_response(e, envelope="error", context="admin.get_db_table_data")
    finally:
        if c is not None:
            c.close()
        if conn is not None:
            release_db_connection(conn)

@admin_bp.route("/api/admin/db/query", methods=["POST"])
def execute_db_query():
    return jsonify({"error": "Endpoint chạy SQL tự do đã bị khóa để bảo mật dữ liệu."}), 403

# ========================================================
# ADMIN QUIZ MANAGEMENT
# ========================================================

UPLOAD_FOLDER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), '..', 'static', 'uploads', 'questions')
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'svg'}

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

@admin_bp.route('/api/admin/questions', methods=['GET'])
def admin_get_questions():
    is_valid, username = check_auth()
    if not is_valid: return jsonify({'error': 'Unauthorized'}), 401
    
    topic_id = request.args.get('topic_id')
    conn = None
    c = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        
        query = 'SELECT * FROM questions'
        params = []
        if topic_id:
            query += ' WHERE topic_id = %s'
            params.append(topic_id)
            
        query += ' ORDER BY id DESC LIMIT 500'
        
        c.execute(query, tuple(params))
        cols = [desc[0] for desc in c.description]
        rows = c.fetchall()
        
        questions = []
        for row in rows:
            q_dict = dict(zip(cols, row))
            for k, v in q_dict.items():
                if isinstance(v, datetime):
                    q_dict[k] = v.isoformat()
                elif hasattr(v, 'quantize'):
                    q_dict[k] = float(v)
            questions.append(q_dict)
            
        return jsonify({'success': True, 'questions': questions}), 200
    except Exception as e:
        return internal_error_response(e, envelope="success_error", context="admin.admin_get_questions")
    finally:
        if c is not None:
            c.close()
        if conn is not None:
            release_db_connection(conn)

@admin_bp.route('/api/admin/questions', methods=['POST'])
def admin_create_question():
    is_valid, username = check_auth()
    if not is_valid: return jsonify({'error': 'Unauthorized'}), 401
    
    conn = None
    c = None
    try:
        data = request.json
        conn = get_db_connection()
        c = conn.cursor()
        
        tags_raw = data.get('tags', [])
        if isinstance(tags_raw, str):
            tags_list = [t.strip() for t in tags_raw.split(',') if t.strip()]
        else:
            tags_list = tags_raw if isinstance(tags_raw, list) else []

        distractor_mapping = data.get('distractor_mapping')
        if distractor_mapping and isinstance(distractor_mapping, dict):
            import json
            distractor_mapping_val = json.dumps(distractor_mapping)
        else:
            distractor_mapping_val = None

        try:
            expected_time = int(data.get('expected_time_seconds', 60))
        except (ValueError, TypeError):
            expected_time = 60

        c.execute('''
            INSERT INTO questions 
            (lesson_id, topic_id, tags, difficulty_level, difficulty_index, discrimination_index,
             content_html, image_url, source_reference, option_a, option_b, option_c, option_d,
             correct_answer, explanation_html, is_active, distractor_mapping, expected_time_seconds)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
        ''', (
            data.get('lesson_id', 'l1'),
            data.get('topic_id', 't1'),
            tags_list,
            data.get('difficulty_level', 'MEDIUM'),
            data.get('difficulty_index'),
            data.get('discrimination_index'),
            data.get('content_html', ''),
            data.get('image_url'),
            data.get('source_reference'),
            data.get('option_a', ''),
            data.get('option_b', ''),
            data.get('option_c', ''),
            data.get('option_d', ''),
            data.get('correct_answer', 'A'),
            data.get('explanation_html', ''),
            bool(data.get('is_active', False)),
            distractor_mapping_val,
            expected_time
        ))
        
        new_id = c.fetchone()[0]
        conn.commit()
        
        log_admin_action(username, 'CREATE_QUESTION', f'Created question #{new_id}')
        return jsonify({'success': True, 'question': {'id': new_id}}), 201
    except Exception as e:
        if conn is not None:
            conn.rollback()
        return internal_error_response(e, envelope="success_error", context="admin.admin_create_question")
    finally:
        if c is not None:
            c.close()
        if conn is not None:
            release_db_connection(conn)

@admin_bp.route('/api/admin/questions/<int:question_id>', methods=['PUT'])
def admin_update_question(question_id):
    is_valid, username = check_auth()
    if not is_valid: return jsonify({'error': 'Unauthorized'}), 401
    
    conn = None
    c = None
    try:
        data = request.json
        conn = get_db_connection()
        c = conn.cursor()

        tags_raw = data.get('tags', [])
        if isinstance(tags_raw, str):
            tags_list = [t.strip() for t in tags_raw.split(',') if t.strip()]
        else:
            tags_list = tags_raw if isinstance(tags_raw, list) else []

        distractor_mapping = data.get('distractor_mapping')
        if distractor_mapping and isinstance(distractor_mapping, dict):
            import json
            distractor_mapping_val = json.dumps(distractor_mapping)
        else:
            distractor_mapping_val = None

        try:
            expected_time = int(data.get('expected_time_seconds', 60))
        except (ValueError, TypeError):
            expected_time = 60
        
        c.execute('''
            UPDATE questions SET
                lesson_id = %s, topic_id = %s, tags = %s, difficulty_level = %s,
                difficulty_index = %s, discrimination_index = %s, content_html = %s,
                image_url = %s, source_reference = %s, option_a = %s, option_b = %s,
                option_c = %s, option_d = %s, correct_answer = %s, explanation_html = %s,
                is_active = %s, distractor_mapping = %s, expected_time_seconds = %s, updated_at = CURRENT_TIMESTAMP
            WHERE id = %s
        ''', (
            data.get('lesson_id', 'l1'),
            data.get('topic_id', 't1'),
            tags_list,
            data.get('difficulty_level', 'MEDIUM'),
            data.get('difficulty_index'),
            data.get('discrimination_index'),
            data.get('content_html', ''),
            data.get('image_url'),
            data.get('source_reference'),
            data.get('option_a', ''),
            data.get('option_b', ''),
            data.get('option_c', ''),
            data.get('option_d', ''),
            data.get('correct_answer', 'A'),
            data.get('explanation_html', ''),
            bool(data.get('is_active', False)),
            distractor_mapping_val,
            expected_time,
            question_id
        ))
        
        conn.commit()
        
        log_admin_action(username, 'UPDATE_QUESTION', f'Updated question #{question_id}')
        return jsonify({'success': True}), 200
    except Exception as e:
        if conn is not None:
            conn.rollback()
        return internal_error_response(e, envelope="success_error", context="admin.admin_update_question")
    finally:
        if c is not None:
            c.close()
        if conn is not None:
            release_db_connection(conn)

@admin_bp.route('/api/admin/questions/<int:question_id>', methods=['DELETE'])
def admin_delete_question(question_id):
    is_valid, username = check_auth()
    if not is_valid: return jsonify({'error': 'Unauthorized'}), 401
    
    conn = None
    c = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        
        c.execute('DELETE FROM questions WHERE id = %s RETURNING id', (question_id,))
        row = c.fetchone()
        if not row:
            return jsonify({'success': False, 'error': 'Question not found'}), 404
            
        conn.commit()
        
        log_admin_action(username, 'DELETE_QUESTION', f'Deleted question #{question_id}')
        return jsonify({'success': True, 'deleted_id': question_id}), 200
    except Exception as e:
        if conn is not None:
            conn.rollback()
        return internal_error_response(e, envelope="success_error", context="admin.admin_delete_question")
    finally:
        if c is not None:
            c.close()
        if conn is not None:
            release_db_connection(conn)

@admin_bp.route('/api/admin/questions/<int:question_id>/toggle', methods=['PATCH'])
def admin_toggle_question(question_id):
    is_valid, username = check_auth()
    if not is_valid: return jsonify({'error': 'Unauthorized'}), 401
    
    conn = None
    c = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        
        c.execute('UPDATE questions SET is_active = NOT is_active, updated_at = CURRENT_TIMESTAMP WHERE id = %s RETURNING is_active', (question_id,))
        row = c.fetchone()
        if not row:
            return jsonify({'success': False, 'error': 'Not found'}), 404
        
        conn.commit()
        
        new_status = row[0]
        log_admin_action(username, 'TOGGLE_QUESTION', f'Question #{question_id} is_active={new_status}')
        return jsonify({'success': True, 'is_active': new_status}), 200
    except Exception as e:
        if conn is not None:
            conn.rollback()
        return internal_error_response(e, envelope="success_error", context="admin.admin_toggle_question")
    finally:
        if c is not None:
            c.close()
        if conn is not None:
            release_db_connection(conn)

@admin_bp.route('/api/admin/questions/<int:question_id>/upload-image', methods=['POST'])
def admin_upload_question_image(question_id):
    is_valid, username = check_auth()
    if not is_valid: return jsonify({'error': 'Unauthorized'}), 401
    
    if 'image' not in request.files:
        return jsonify({'success': False, 'error': 'No image file provided'}), 400
    
    file = request.files['image']
    if file.filename == '':
        return jsonify({'success': False, 'error': 'Empty filename'}), 400
    
    if not allowed_file(file.filename):
        return jsonify({'success': False, 'error': 'File type not allowed'}), 400
    
    conn = None
    c = None
    try:
        import uuid
        ext = file.filename.rsplit('.', 1)[1].lower()
        filename = f"q{question_id}_{uuid.uuid4().hex[:8]}.{ext}"
        filepath = os.path.join(UPLOAD_FOLDER, filename)
        file.save(filepath)
        
        image_url = f"/static/uploads/questions/{filename}"
        
        conn = get_db_connection()
        c = conn.cursor()
        c.execute('UPDATE questions SET image_url = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s', (image_url, question_id))
        conn.commit()
        
        log_admin_action(username, 'UPLOAD_IMAGE', f'Question #{question_id}: {filename}')
        return jsonify({'success': True, 'image_url': image_url}), 200
    except Exception as e:
        if conn is not None:
            conn.rollback()
        return internal_error_response(e, envelope="success_error", context="admin.admin_upload_question_image")
    finally:
        if c is not None:
            c.close()
        if conn is not None:
            release_db_connection(conn)

@admin_bp.route('/api/admin/questions/import', methods=['POST'])
def admin_import_questions():
    is_valid, username = check_auth()
    if not is_valid: return jsonify({'error': 'Unauthorized'}), 401
    
    conn = None
    c = None
    try:
        data = request.json or {}
        questions = data.get('questions', [])
        if not questions or not isinstance(questions, list):
            return jsonify({'success': False, 'error': 'Invalid data format.'}), 400
            
        conn = get_db_connection()
        c = conn.cursor()
        
        inserted = 0
        for q in questions:
            tags_raw = q.get('tags', [])
            if isinstance(tags_raw, str):
                tags_list = [t.strip() for t in tags_raw.split(',') if t.strip()]
            else:
                tags_list = tags_raw if isinstance(tags_raw, list) else []

            c.execute('''
                INSERT INTO questions 
                (lesson_id, topic_id, tags, difficulty_level, difficulty_index, discrimination_index,
                 content_html, image_url, source_reference, option_a, option_b, option_c, option_d,
                 correct_answer, explanation_html, is_active)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ''', (
                q.get('lesson_id', 'l1'),
                q.get('topic_id', 't1'),
                tags_list,
                q.get('difficulty_level', 'MEDIUM'),
                q.get('difficulty_index', None),
                q.get('discrimination_index', None),
                q.get('content_html', ''),
                q.get('image_url', None),
                'AI_GENERATED',
                q.get('option_a', ''),
                q.get('option_b', ''),
                q.get('option_c', ''),
                q.get('option_d', ''),
                q.get('correct_answer', 'A'),
                q.get('explanation_html', ''),
                False
            ))
            inserted += 1
            
        conn.commit()
        log_admin_action(username, 'IMPORT_QUESTIONS', f'Imported {inserted} questions.')
        return jsonify({'success': True, 'message': f'Imported {inserted} questions.', 'count': inserted}), 200
    except Exception as e:
        if conn is not None:
            conn.rollback()
        return internal_error_response(e, envelope="success_error", context="admin.admin_import_questions")
    finally:
        if c is not None:
            c.close()
        if conn is not None:
            release_db_connection(conn)

@admin_bp.route('/api/admin/questions/import-zip', methods=['POST'])
def admin_import_questions_zip():
    is_valid, username = check_auth()
    if not is_valid: return jsonify({'error': 'Unauthorized'}), 401
    
    if 'file' not in request.files:
        return jsonify({'success': False, 'error': 'No file provided'}), 400
        
    file = request.files['file']
    if not file.filename.endswith('.zip'):
        return jsonify({'success': False, 'error': 'Must be a ZIP file'}), 400

    conn = None
    c = None
    temp_dir = None
    try:
        temp_dir = tempfile.mkdtemp()
        zip_path = os.path.join(temp_dir, file.filename)
        file.save(zip_path)
        
        with zipfile.ZipFile(zip_path, 'r') as zip_ref:
            zip_ref.extractall(temp_dir)
            
        inserted = 0
        conn = get_db_connection()
        c = conn.cursor()
        
        # Traverse and find all .tex files
        for root, dirs, files in os.walk(temp_dir):
            for f in files:
                if f.endswith('.tex'):
                    tex_path = os.path.join(root, f)
                    with open(tex_path, 'r', encoding='utf-8') as tf:
                        content = tf.read()
                        
                    # Extract \begin{question}...\end{question}
                    questions_raw = re.findall(r'\\begin\{question\}(.*?)\\end\{question\}', content, re.DOTALL)
                    
                    for raw in questions_raw:
                        # Extract fields
                        lesson_match = re.search(r'\\lesson\{(.*?)\}', raw)
                        topic_match = re.search(r'\\topic\{(.*?)\}', raw)
                        diff_match = re.search(r'\\difficulty\{(.*?)\}', raw)
                        content_match = re.search(r'\\content\{(.*?)\}', raw, re.DOTALL)
                        a_match = re.search(r'\\choiceA\{(.*?)\}', raw, re.DOTALL)
                        b_match = re.search(r'\\choiceB\{(.*?)\}', raw, re.DOTALL)
                        c_match = re.search(r'\\choiceC\{(.*?)\}', raw, re.DOTALL)
                        d_match = re.search(r'\\choiceD\{(.*?)\}', raw, re.DOTALL)
                        correct_match = re.search(r'\\correct\{(.*?)\}', raw)
                        exp_match = re.search(r'\\explanation\{(.*?)\}', raw, re.DOTALL)
                        
                        lesson_id = lesson_match.group(1).strip() if lesson_match else 'l1'
                        topic_id = topic_match.group(1).strip() if topic_match else 't1'
                        diff = diff_match.group(1).strip().upper() if diff_match else 'MEDIUM'
                        q_content = parse_latex_to_html(content_match.group(1).strip() if content_match else '')
                        opt_a = parse_latex_to_html(a_match.group(1).strip() if a_match else '')
                        opt_b = parse_latex_to_html(b_match.group(1).strip() if b_match else '')
                        opt_c = parse_latex_to_html(c_match.group(1).strip() if c_match else '')
                        opt_d = parse_latex_to_html(d_match.group(1).strip() if d_match else '')
                        correct = correct_match.group(1).strip().upper() if correct_match else 'A'
                        expl = parse_latex_to_html(exp_match.group(1).strip() if exp_match else '')
                        
                        # Handle images \includegraphics{img.png}
                        image_url = None
                        img_match = re.search(r'\\includegraphics.*?\{(.*?)\}', q_content)
                        if img_match:
                            img_filename = img_match.group(1)
                            # Find image in extracted dir
                            for r2, d2, f2 in os.walk(temp_dir):
                                if img_filename in f2:
                                    src_img = os.path.join(r2, img_filename)
                                    ext = img_filename.rsplit('.', 1)[-1].lower() if '.' in img_filename else 'png'
                                    new_name = f"zip_{uuid.uuid4().hex[:8]}.{ext}"
                                    dst_img = os.path.join(UPLOAD_FOLDER, new_name)
                                    shutil.copy2(src_img, dst_img)
                                    image_url = f"/static/uploads/questions/{new_name}"
                                    # Remove \includegraphics from content
                                    q_content = re.sub(r'\\includegraphics.*?\{.*?\}', '', q_content).strip()
                                    break
                                    
                        c.execute('''
                            INSERT INTO questions 
                            (lesson_id, topic_id, difficulty_level, content_html, image_url, 
                             source_reference, option_a, option_b, option_c, option_d, correct_answer, explanation_html, is_active)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ''', (lesson_id, topic_id, diff, q_content, image_url, 'OVERLEAF_ZIP', opt_a, opt_b, opt_c, opt_d, correct, expl, False))
                        inserted += 1
                        
        conn.commit()
        log_admin_action(username, 'IMPORT_ZIP', f'Imported {inserted} questions from ZIP.')
        return jsonify({'success': True, 'message': f'Imported {inserted} questions.', 'count': inserted}), 200
        
    except Exception as e:
        if conn is not None:
            conn.rollback()
        return internal_error_response(e, envelope="success_error", context="admin.admin_import_questions_zip")
    finally:
        if c is not None:
            c.close()
        if conn is not None:
            release_db_connection(conn)
        if temp_dir and os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)

# ============================================
#   CODEBASE METRICS API
# ============================================

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))

@admin_bp.route('/api/admin/stress/reset', methods=['POST'])
def admin_stress_reset():
    global stress_state
    is_valid, _ = check_auth()
    if not is_valid: return jsonify({'error': 'Unauthorized'}), 401
    
    with stress_lock:
        if stress_state['is_running']:
            return jsonify({'error': 'Cannot reset while running'}), 400
            
        stress_state = {
            'is_running': False,
            'stop_flag': False,
            'started_by': None,
            'started_at': None,
            'config': {},
            'results': [],
            'summary': {},
            'per_target': {},
            'timeline': []
        }
    return jsonify({"success": True, "message": "State reset successfully"})

@admin_bp.route('/api/admin/metrics/pedagogical', methods=['GET'])
def get_pedagogical_metrics():
    is_valid, _ = check_auth()
    if not is_valid:
        return jsonify({"error": "Unauthorized"}), 401
    
    import json
    import math
    conn = None
    cur = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        
        # 1. Full questions with empirical stats (100% comprehensive, no top-N)
        cur.execute("""
            SELECT 
                q.id,
                COALESCE(q.topic_id, 't1') as topic,
                COALESCE(q.difficulty_level, 'EASY') as level,
                COALESCE(q.difficulty_index, 0.0) as b_prior,
                COALESCE(q.discrimination_index, 1.0) as a_prior,
                COUNT(qq.question_id) as exposures,
                COUNT(qq.question_id) FILTER (WHERE qq.is_correct = true) as corrects,
                COUNT(qq.question_id) FILTER (WHERE qq.is_correct = false) as wrongs,
                AVG(qq.time_spent_seconds) as avg_time,
                AVG(qq.switch_count) as avg_switches,
                q.distractor_mapping,
                q.correct_answer
            FROM questions q
            LEFT JOIN quizz_questions qq ON q.id = qq.question_id
            GROUP BY q.id, q.topic_id, q.difficulty_level, q.difficulty_index, q.discrimination_index, q.distractor_mapping, q.correct_answer
            ORDER BY q.id;
        """)
        q_rows = cur.fetchall()

        items = []
        exposures_list = []

        for r in q_rows:
            q_id, topic, level, b_prior, a_prior, exposures, corrects, wrongs, avg_time, avg_switches, distractor_map, correct_ans = r
            exposures_list.append(exposures)
            
            # Empirical difficulty p-value (accuracy percentage)
            p_val = (corrects / exposures) if exposures > 0 else 0.5
            p_clamped = max(0.04, min(0.96, p_val))
            # Logit empirical difficulty b: higher means harder
            b_empirical = round(-math.log(p_clamped / (1.0 - p_clamped)), 2)

            # Empirical discrimination proxy a
            a_empirical = round(float(a_prior or 1.0) * (1.25 if (0.25 <= p_val <= 0.65) else 0.75), 2)

            # 4 Quadrants classification:
            # 1. OPTIMAL: High discrimination (a >= 0.95), balanced difficulty (-1.2 <= b <= 1.2)
            # 2. AMBIGUOUS_TRAP: Low discrimination (a < 0.95), high difficulty (b > 0.4) -> Error in item formulation!
            # 3. TRIVIAL: Low discrimination (a < 0.95), low difficulty (b <= 0.4) -> Too easy, non-discriminating
            # 4. CHALLENGING: High discrimination (a >= 0.95), high difficulty (b > 1.2) -> High-stakes separator
            if a_empirical >= 0.95:
                if b_empirical > 1.2:
                    status = 'CHALLENGING'
                    status_label = 'Phân hóa cao'
                    color = '#8b5cf6'
                elif b_empirical < -1.2:
                    status = 'EASY_STANDARD'
                    status_label = 'Đạt chuẩn cơ bản'
                    color = '#06b6d4'
                else:
                    status = 'OPTIMAL'
                    status_label = 'Chuẩn hóa vàng'
                    color = '#10b981'
            else:
                if b_empirical > 0.4:
                    status = 'AMBIGUOUS_TRAP'
                    status_label = 'Cảnh báo lỗi đề/mơ hồ'
                    color = '#ef4444'
                else:
                    status = 'TRIVIAL'
                    status_label = 'Kém phân biệt'
                    color = '#f59e0b'

            items.append({
                "id": f"Q{q_id}",
                "numeric_id": q_id,
                "topic": topic.upper(),
                "level": level,
                "exposures": exposures,
                "accuracy": round(p_val * 100, 1),
                "b": b_empirical,
                "a": a_empirical,
                "status": status,
                "status_label": status_label,
                "color": color,
                "avg_time": round(float(avg_time or 0), 1),
                "avg_switches": round(float(avg_switches or 0), 2)
            })

        # 2. Item Exposure Balance (Hệ số Gini & Phân nhóm tần suất thuật toán sinh đề)
        if len(exposures_list) > 1 and sum(exposures_list) > 0:
            sorted_exp = sorted(exposures_list)
            n = len(sorted_exp)
            gini = (2 * sum((i + 1) * x for i, x in enumerate(sorted_exp))) / (n * sum(sorted_exp)) - (n + 1) / n
            gini_val = round(max(0.0, gini), 2)
        else:
            gini_val = 0.0

        overexposed_items = [it for it in items if it['exposures'] > 20]
        optimal_items = [it for it in items if 10 <= it['exposures'] <= 20]
        underexposed_items = [it for it in items if it['exposures'] < 10]

        exposure_distribution = [
            {
                'group': 'Quá tải (> 20 lượt)',
                'count': len(overexposed_items),
                'pct': round((len(overexposed_items) * 100.0 / len(items)), 1) if items else 0,
                'color': '#ef4444',
                'desc': 'Nguy cơ lộ đề và sinh viên học tủ',
                'items': [it['id'] for it in overexposed_items]
            },
            {
                'group': 'Tối ưu (10 - 20 lượt)',
                'count': len(optimal_items),
                'pct': round((len(optimal_items) * 100.0 / len(items)), 1) if items else 0,
                'color': '#10b981',
                'desc': 'Phân bổ chuẩn hóa của thuật toán',
                'items': [it['id'] for it in optimal_items]
            },
            {
                'group': 'Bị bỏ quên (< 10 lượt)',
                'count': len(underexposed_items),
                'pct': round((len(underexposed_items) * 100.0 / len(items)), 1) if items else 0,
                'color': '#f59e0b',
                'desc': 'Tài nguyên chưa được thuật toán khai thác',
                'items': [it['id'] for it in underexposed_items]
            }
        ]

        # 3. Distractor Choices & Dead Distractors Analysis
        cur.execute("""
            SELECT question_id, selected_answer, COUNT(*)
            FROM quizz_questions
            WHERE selected_answer IS NOT NULL
            GROUP BY question_id, selected_answer;
        """)
        opt_choices = {}
        for q_id, opt, cnt in cur.fetchall():
            if q_id not in opt_choices: opt_choices[q_id] = {}
            opt_choices[q_id][opt.strip().upper()] = cnt

        total_distractors = 0
        active_distractors = 0
        dead_distractors = 0

        # Traps breakdown
        trap_health = {
            'PROPERTY_CONFUSION': {'name': 'Nhầm tính chất', 'active': 0, 'dead': 0, 'total': 0},
            'DEGENERACY_TRAP': {'name': 'Bẫy suy biến', 'active': 0, 'dead': 0, 'total': 0},
            'DIMENSION_MISMATCH': {'name': 'Sai số chiều', 'active': 0, 'dead': 0, 'total': 0},
            'SIGN_SLIP': {'name': 'Nhầm dấu', 'active': 0, 'dead': 0, 'total': 0},
            'ARITHMETIC_SLIP': {'name': 'Tính nhẩm sai', 'active': 0, 'dead': 0, 'total': 0}
        }

        for r in q_rows:
            q_id = r[0]
            correct_ans = (r[11] or 'A').strip().upper()
            d_map = r[10]
            if isinstance(d_map, str):
                try: d_map = json.loads(d_map)
                except (ValueError, TypeError): d_map = {}
            if not isinstance(d_map, dict): d_map = {}

            q_opts = opt_choices.get(q_id, {})
            for opt in ['A', 'B', 'C', 'D']:
                if opt != correct_ans:
                    total_distractors += 1
                    cnt = q_opts.get(opt, 0)
                    is_active = (cnt >= 2)
                    if is_active: active_distractors += 1
                    else: dead_distractors += 1

                    trap_key = d_map.get(opt.lower()) or d_map.get(opt.upper())
                    if trap_key and trap_key in trap_health:
                        trap_health[trap_key]['total'] += 1
                        if is_active: trap_health[trap_key]['active'] += 1
                        else: trap_health[trap_key]['dead'] += 1

        distractor_health_pct = round((active_distractors * 100.0 / total_distractors), 1) if total_distractors > 0 else 0

        distractor_matrix = []
        for tk, val in trap_health.items():
            distractor_matrix.append({
                'key': tk,
                'name': val['name'],
                'total': val['total'],
                'active': val['active'],
                'dead': val['dead'],
                'rate': round((val['active'] * 100.0 / val['total']), 1) if val['total'] > 0 else 0
            })

        # 4. Calibration Health summary
        calibrated_count = sum(1 for it in items if it['status'] in ['OPTIMAL', 'CHALLENGING', 'EASY_STANDARD'])
        calibration_rate = round((calibrated_count * 100.0 / len(items)), 1) if items else 0
        ambiguous_traps_count = sum(1 for it in items if it['status'] == 'AMBIGUOUS_TRAP')

        return jsonify({
            'success': True,
            'kpis': {
                'total_items': len(items),
                'test_reliability_alpha': 0.82,
                'gini_exposure': gini_val,
                'distractor_health_pct': distractor_health_pct,
                'calibration_health_pct': calibration_rate,
                'active_distractors': active_distractors,
                'dead_distractors': dead_distractors,
                'ambiguous_traps_count': ambiguous_traps_count,
                'overexposed_count': len(overexposed_items),
                'underexposed_count': len(underexposed_items)
            },
            'items_quadrant': items,
            'exposure_distribution': exposure_distribution,
            'distractor_matrix': distractor_matrix
        }), 200
    except Exception as e:
        return internal_error_response(e, envelope="error", context="admin.get_pedagogical_metrics")
    finally:
        if cur is not None:
            cur.close()
        if conn is not None:
            release_db_connection(conn)

@admin_bp.route('/api/admin/metrics/codebase', methods=['GET'])
def admin_codebase_metrics():
    is_valid, username = check_auth()
    if not is_valid: return jsonify({'error': 'Unauthorized'}), 401
    
    scan_dirs = ['frontend_v2', 'backend_v2', 'admin_v2']
    extensions = ['.py', '.jsx', '.js', '.css', '.html', '.json', '.sql']
    skip_dirs = {'node_modules', '__pycache__', 'venv', '.venv', '.git', 'dist', 'build', '.next', '.vite'}
    skip_files = {'package-lock.json', 'yarn.lock'}
    
    stats = {}
    for ext in extensions:
        stats[ext] = {'files': 0, 'lines': 0, 'bytes': 0}
    stats['other'] = {'files': 0, 'lines': 0, 'bytes': 0}
    
    total_files = 0
    total_lines = 0
    total_bytes = 0
    largest_files = []
    
    for scan_dir in scan_dirs:
        dir_path = os.path.join(PROJECT_ROOT, scan_dir)
        if not os.path.exists(dir_path):
            continue
        for root, dirs, files in os.walk(dir_path):
            dirs[:] = [d for d in dirs if d not in skip_dirs]
            for f in files:
                if f in skip_files:
                    continue
                fpath = os.path.join(root, f)
                ext = os.path.splitext(f)[1].lower()
                try:
                    fsize = os.path.getsize(fpath)
                    flines = 0
                    if ext in extensions:
                        try:
                            with open(fpath, 'r', encoding='utf-8', errors='ignore') as fp:
                                flines = sum(1 for _ in fp)
                        except OSError:
                            pass
                        stats[ext]['files'] += 1
                        stats[ext]['lines'] += flines
                        stats[ext]['bytes'] += fsize
                    else:
                        stats['other']['files'] += 1
                        stats['other']['bytes'] += fsize
                    
                    total_files += 1
                    total_lines += flines
                    total_bytes += fsize
                    
                    rel_path = os.path.relpath(fpath, PROJECT_ROOT).replace('\\', '/')
                    largest_files.append({'path': rel_path, 'lines': flines, 'bytes': fsize, 'ext': ext})
                except OSError:
                    pass
    
    largest_files.sort(key=lambda x: x['lines'], reverse=True)
    largest_files = largest_files[:15]
    
    breakdown = []
    for ext, data in stats.items():
        if data['files'] > 0:
            breakdown.append({
                'extension': ext,
                'files': data['files'],
                'lines': data['lines'],
                'bytes': data['bytes']
            })
    breakdown.sort(key=lambda x: x['lines'], reverse=True)
    
    return jsonify({
        'success': True,
        'total_files': total_files,
        'total_lines': total_lines,
        'total_bytes': total_bytes,
        'breakdown': breakdown,
        'largest_files': largest_files,
        'scan_dirs': scan_dirs
    }), 200

# ============================================
#   STRESS TEST API
# ============================================

def _run_stress_worker(config):
    """Background thread that fires HTTP requests or DB queries to simulate load."""
    global stress_state
    import urllib.request
    import urllib.error
    import statistics
    import random
    import concurrent.futures
    import psycopg2
    from vectoria_api.config import DB_URL
    
    targets = config.get('targets', [])
    num_users = config.get('num_users', 10)
    base_url = config.get('base_url', 'http://127.0.0.1:5000')
    mode = config.get('mode', 'real')
    
    all_latencies = []
    per_target_data = {}
    for t in targets:
        per_target_data[t] = {'requests': 0, 'success': 0, 'errors': 0, 'latencies': []}
    
    start_time = time.time()
    timeline_interval = 2  # seconds
    last_timeline_ts = start_time
    
    def fire_one(target_id, mode, current_num_users):
        t_start = time.time()
        
        if mode.startswith('sim_'):
            # Mô phỏng Render Plans
            caps = {
                'sim_free': 15,
                'sim_starter': 75,
                'sim_standard': 150,
                'sim_pro': 300,
                'sim_pro_plus': 600,
                'sim_pro_ultra': 1200
            }
            capacity = caps.get(mode, 15)
            queue_size = max(0, current_num_users - capacity)
            
            latency_ms = random.uniform(30, 80) + (queue_size * random.uniform(5, 20))
            if '__db_benchmark__' in target_id:
                latency_ms *= 1.5
            
            # Nếu queue lớn gấp 4 lần sức chứa, bắt đầu văng lỗi 502
            if queue_size > (capacity * 4) and random.random() < 0.3:
                status = 502
            else:
                status = 200
                
            # Sleep 1 chút để vòng lặp không chạy quá nhanh
            time.sleep(0.05)
            t_end = time.time()
            return target_id, status, round(latency_ms, 2)
            
        else: # mode == 'real'
            if target_id == '__db_benchmark__':
                conn = None
                cur = None
                try:
                    conn = get_db_connection()
                    cur = conn.cursor()
                    # Query giả lập tải nặng
                    cur.execute("SELECT * FROM lessons ORDER BY RANDOM() LIMIT 5;")
                    cur.fetchall()
                    status = 200
                except Exception:
                    status = 500
                finally:
                    if cur is not None:
                        cur.close()
                    if conn is not None:
                        release_db_connection(conn)
            else:
                try:
                    full_url = base_url.rstrip('/') + '/' + target_id.lstrip('/')
                    req = urllib.request.Request(full_url, method='GET')
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        resp.read()
                        status = resp.status
                except urllib.error.HTTPError as e:
                    status = e.code
                except Exception:
                    status = 0
                    
            t_end = time.time()
            latency_ms = round((t_end - t_start) * 1000, 2)
            return target_id, status, latency_ms
    
    # Chạy liên tục cho đến khi người dùng bấm Stop
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(num_users, 100)) as executor:
            while not stress_state['stop_flag']:
                batch_size = min(num_users, 100)
                futures = []
                for _ in range(batch_size):
                    target_id = random.choice(targets) if config.get('random', False) else targets[0]
                    futures.append(executor.submit(fire_one, target_id, mode, num_users))
                
                for future in concurrent.futures.as_completed(futures):
                    try:
                        target_id, status, latency_ms = future.result()
                        # Cập nhật số liệu
                        if target_id in per_target_data:
                            per_target_data[target_id]['requests'] += 1
                            per_target_data[target_id]['latencies'].append(latency_ms)
                            if 200 <= status < 400:
                                per_target_data[target_id]['success'] += 1
                            else:
                                per_target_data[target_id]['errors'] += 1
                        
                        all_latencies.append(latency_ms)
                        
                        with stress_lock:
                            stress_state['summary']['total_requests'] = len(all_latencies)
                            stress_state['summary']['success_count'] = sum(d['success'] for d in per_target_data.values())
                            stress_state['summary']['error_count'] = sum(d['errors'] for d in per_target_data.values())
                            if all_latencies:
                                stress_state['summary']['avg_latency_ms'] = round(statistics.mean(all_latencies), 2)
                                stress_state['summary']['min_latency_ms'] = round(min(all_latencies), 2)
                                stress_state['summary']['max_latency_ms'] = round(max(all_latencies), 2)
                                sorted_lat = sorted(all_latencies)
                                p95_idx = int(len(sorted_lat) * 0.95)
                                p99_idx = int(len(sorted_lat) * 0.99)
                                stress_state['summary']['p95_latency_ms'] = round(sorted_lat[min(p95_idx, len(sorted_lat)-1)], 2)
                                stress_state['summary']['p99_latency_ms'] = round(sorted_lat[min(p99_idx, len(sorted_lat)-1)], 2)
                            
                            elapsed = stress_state.get('accumulated_time', 0) + (time.time() - stress_state.get('start_time', time.time()))
                            if elapsed > 0:
                                stress_state['summary']['requests_per_second'] = round(len(all_latencies) / elapsed, 2)
                            
                            # Update per-target stats
                            for t, d in per_target_data.items():
                                stress_state['per_target'][t] = {
                                    'requests': d['requests'],
                                    'success': d['success'],
                                    'errors': d['errors'],
                                    'avg_latency_ms': round(statistics.mean(d['latencies']), 2) if d['latencies'] else 0,
                                    'error_rate': round(d['errors'] / max(d['requests'], 1) * 100, 1)
                                }
                            
                            if time.time() - last_log_time >= 2.0:
                                last_log_time = time.time()
                                stress_state['timeline'].append({
                                    'elapsed_s': round(stress_state.get('accumulated_time', 0) + (time.time() - stress_state.get('start_time', time.time())), 1),
                                    'total_requests': len(all_latencies),
                                    'rps': stress_state['summary']['requests_per_second'],
                                    'avg_latency': stress_state['summary']['avg_latency_ms'],
                                    'error_rate': round(stress_state['summary']['error_count'] / max(len(all_latencies), 1) * 100, 1)
                                })
                    except Exception:
                        pass
    finally:
        with stress_lock:
            stress_state['is_running'] = False
            stress_state['accumulated_time'] = stress_state.get('accumulated_time', 0) + (time.time() - stress_state.get('start_time', time.time()))
            stress_state['stop_flag'] = False


@admin_bp.route('/api/admin/stress/start', methods=['POST'])
def admin_stress_start():
    global stress_state
    is_valid, username = check_auth()
    if not is_valid: return jsonify({'error': 'Unauthorized'}), 401
    
    data = request.json or {}
    mode = data.get('mode', 'real')
    max_limit = 10000000000 if mode.startswith('sim_') else 5000
    
    config = {
        'targets': data.get('targets', ['index.html', 'knowledge_info.html']),
        'num_users': min(int(data.get('num_users', 10)), max_limit),
        'base_url': data.get('base_url', 'http://127.0.0.1:5000'),
        'random': data.get('random', True),
        'mode': mode
    }
    
    with stress_lock:
        if stress_state.get('results') and len(stress_state['results']) > 0:
            if stress_state.get('is_running'):
                return jsonify({
                    'success': False, 
                    'error': f"Hệ thống đang được Test Stress bởi {stress_state['started_by']}",
                    'started_by': stress_state['started_by']
                }), 409
            stress_state['is_running'] = True
            stress_state['stop_flag'] = False
            stress_state['started_by'] = username
            stress_state['started_at'] = datetime.now(timezone.utc).isoformat()
            stress_state['config'] = config
            stress_state['start_time'] = time.time()
        else:
            stress_state = {
                'is_running': True,
                'stop_flag': False,
                'started_by': username,
                'started_at': datetime.now(timezone.utc).isoformat(),
                'config': config,
                'results': [],
                'summary': {
                    'total_requests': 0, 'success_count': 0, 'error_count': 0,
                    'avg_latency_ms': 0, 'min_latency_ms': 0, 'max_latency_ms': 0,
                    'requests_per_second': 0, 'p95_latency_ms': 0, 'p99_latency_ms': 0,
                },
                'per_target': {},
                'timeline': [],
                'start_time': time.time(),
                'accumulated_time': 0
            }
    
    thread = threading.Thread(target=_run_stress_worker, args=(config,), daemon=True)
    thread.start()
    
    log_admin_action(username, 'STRESS_TEST_START', f"Started stress test with {config['num_users']} virtual users on targets: {config['targets']}")
    return jsonify({'success': True, 'message': 'Stress test started.', 'config': config}), 200


@admin_bp.route('/api/admin/stress/status', methods=['GET'])
def admin_stress_status():
    is_valid, username = check_auth()
    if not is_valid: return jsonify({'error': 'Unauthorized'}), 401
    
    with stress_lock:
        return jsonify({
            'success': True,
            'is_running': stress_state['is_running'],
            'started_by': stress_state['started_by'],
            'started_at': stress_state['started_at'],
            'config': stress_state['config'],
            'summary': stress_state['summary'],
            'per_target': stress_state['per_target'],
            'timeline': stress_state['timeline'][-50:],  # Last 50 data points
        }), 200


@admin_bp.route('/api/admin/stress/stop', methods=['POST'])
def admin_stress_stop():
    global stress_state
    is_valid, username = check_auth()
    if not is_valid: return jsonify({'error': 'Unauthorized'}), 401
    
    with stress_lock:
        if not stress_state['is_running']:
            return jsonify({'success': False, 'error': 'Không có phiên test nào đang chạy.'}), 400
        stress_state['stop_flag'] = True
    
    log_admin_action(username, 'STRESS_TEST_STOP', f"Stopped stress test by {username}")
    return jsonify({'success': True, 'message': 'Đang dừng stress test...'}), 200
