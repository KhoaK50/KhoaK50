from contextlib import contextmanager
import psycopg2
from psycopg2 import pool
from psycopg2.extensions import STATUS_IN_TRANSACTION
from vectoria_api.config import DB_URL
import threading
import time

_pool_lock = threading.Lock()
_active_conn_ids = set()
db_pool = None

def _create_pool():
    global db_pool
    if not DB_URL:
        print(">> [Database Error] DB_URL is empty or not configured.")
        return None
    try:
        new_pool = psycopg2.pool.ThreadedConnectionPool(
            minconn=0,
            maxconn=20,
            dsn=DB_URL,
            connect_timeout=10,
            keepalives=1,
            keepalives_idle=30,
            keepalives_interval=10,
            keepalives_count=5
        )
        print(">> [Database] Connection pool created successfully with TCP keepalives (minconn=0).")
        return new_pool
    except Exception as e:
        print(f">> [Database Error] Could not create connection pool: {e}")
        return None

db_pool = _create_pool()

def _warmup_db_bg():
    """
    Kiem tra va lam am ket noi co so du lieu trong tien trinh nen,
    tranh lam nghen/treo tien trinh khoi dong Flask tren Windows.
    """
    time.sleep(0.3)
    conn = None
    try:
        conn = get_db_connection(max_retries=2)
        if conn:
            print(">> [Database] Ket noi PostgreSQL (Supabase) da san sang.")
    except Exception as e:
        print(f">> [Database Notice] Khoi dong ket noi nen: {e}")
    finally:
        if conn is not None:
            release_db_connection(conn)

_warmup_thread = threading.Thread(target=_warmup_db_bg, daemon=True)
_warmup_thread.start()

def _is_connection_alive(conn):
    """
    Check if the connection socket is alive.
    Prevents 'server closed the connection unexpectedly' errors when Supabase drops idle connections.
    """
    if conn is None or conn.closed != 0:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1;")
            cur.fetchone()
        return True
    except (psycopg2.OperationalError, psycopg2.InterfaceError, psycopg2.DatabaseError):
        return False
    except Exception:
        return False

def get_db_connection(max_retries=3):
    """
    Acquire a database connection with pre-ping validation and automatic dead socket recovery.
    """
    global db_pool
    
    for attempt in range(max_retries):
        conn = None
        is_from_pool = False
        
        if db_pool:
            try:
                conn = db_pool.getconn()
                is_from_pool = True
            except Exception as e:
                print(f">> [Database Warning] Failed to get conn from pool (attempt {attempt + 1}): {e}")
                conn = None
        
        if conn is None:
            # Fallback to direct connection if pool fails or is unavailable
            try:
                direct_conn = psycopg2.connect(
                    DB_URL,
                    connect_timeout=10,
                    keepalives=1,
                    keepalives_idle=30,
                    keepalives_interval=10,
                    keepalives_count=5
                )
                with _pool_lock:
                    _active_conn_ids.add(id(direct_conn))
                return direct_conn
            except Exception as direct_err:
                if attempt == max_retries - 1:
                    raise direct_err
                time.sleep(0.2)
                continue

        # Validate connection via pre-ping
        if _is_connection_alive(conn):
            with _pool_lock:
                _active_conn_ids.add(id(conn))
            return conn
        else:
            # Dead connection detected: safely evict from pool and retry
            print(f">> [Database Notice] Stale connection detected. Discarding and reconnecting (attempt {attempt + 1})...")
            if is_from_pool and db_pool:
                try:
                    db_pool.putconn(conn, close=True)
                except Exception:
                    try:
                        conn.close()
                    except Exception:
                        pass
            else:
                try:
                    conn.close()
                except Exception:
                    pass
            time.sleep(0.1)

    # Final fallback if pool checkout retries exhausted
    direct_conn = psycopg2.connect(
        DB_URL,
        connect_timeout=10,
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=5
    )
    with _pool_lock:
        _active_conn_ids.add(id(direct_conn))
    return direct_conn

def release_db_connection(conn):
    """
    Safely release connection back to pool exactly once per checkout.
    Rolls back any active transaction and evicts dead connections.
    """
    global db_pool
    if not conn:
        return

    conn_id = id(conn)
    with _pool_lock:
        if conn_id not in _active_conn_ids:
            # Already released during this checkout (or not tracked); do not close a live pooled socket.
            return
        _active_conn_ids.discard(conn_id)

    try:
        if conn.closed != 0:
            if db_pool:
                try:
                    db_pool.putconn(conn, close=True)
                except psycopg2.pool.PoolError:
                    pass
                except Exception:
                    pass
            return

        # Rollback active transactions to prevent state leakage
        try:
            if conn.status == STATUS_IN_TRANSACTION:
                conn.rollback()
        except Exception:
            pass

        if db_pool:
            db_pool.putconn(conn)
        else:
            conn.close()
    except psycopg2.pool.PoolError as e:
        print(f">> [Database Warning] Pool rejected connection release: {e}")
    except Exception as e:
        print(f">> [Database Warning] Error releasing connection: {e}")
        try:
            conn.close()
        except Exception:
            pass


@contextmanager
def db_connection(max_retries=3):
    """Context manager guaranteeing release_db_connection(conn) in finally."""
    conn = get_db_connection(max_retries=max_retries)
    try:
        yield conn
    finally:
        if conn is not None:
            release_db_connection(conn)


@contextmanager
def db_cursor(cursor_factory=None, commit=False, max_retries=3):
    """Context manager managing connection, cursor, optional commit/rollback, and release."""
    with db_connection(max_retries=max_retries) as conn:
        cur = conn.cursor(cursor_factory=cursor_factory) if cursor_factory else conn.cursor()
        try:
            yield cur, conn
            if commit:
                conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cur.close()
