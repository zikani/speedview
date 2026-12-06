import datetime
import logging
import os
import platform
import sqlite3
import threading
import psutil

from speedview.config.config import DATA_USAGE_DB_FILE


def format_bytes(num_bytes):
    """Format byte count into human-readable string."""
    val = max(0.0, float(num_bytes or 0))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(val)} B"
            return f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{int(num_bytes)} B"


class DataUsageTracker:
    """Tracks estimated per-app, daily, and monthly network data usage in SQLite.

    Attribution Note:
        OS-wide interface byte deltas are allocated proportionally across processes
        holding non-loopback active inet sockets by socket count. This is an
        estimate rather than true kernel/ETW/eBPF per-process byte accounting.
    """

    SCHEMA_VERSION = 2
    ATTRIBUTION_METHOD = "estimated_socket_count"
    ATTRIBUTION_LABEL = "Estimated (active socket count share)"

    def __init__(self, db_path=None):
        if db_path is None:
            db_path = DATA_USAGE_DB_FILE
        parent_dir = os.path.dirname(os.path.abspath(db_path))
        os.makedirs(parent_dir, mode=0o700, exist_ok=True)
        self.db_path = db_path
        self._lock = threading.Lock()
        self._conn = None
        self._init_db()

    @classmethod
    def get_attribution_method(cls):
        """Return machine identifier and human-readable explanation of estimation method."""
        return cls.ATTRIBUTION_LABEL

    def _apply_restrictive_permissions(self):
        """Ensure SQLite database and WAL/SHM sidecar files use 0o600 permissions on POSIX."""
        if platform.system() == "Windows":
            return
        for path in (self.db_path, f"{self.db_path}-wal", f"{self.db_path}-shm"):
            try:
                if os.path.exists(path):
                    os.chmod(path, 0o600)
            except OSError:
                pass

    def _get_conn(self):
        if self._conn is None:
            self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=5.0)
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._apply_restrictive_permissions()
        return self._conn

    def close(self):
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    def get_schema_version(self):
        """Return persisted SQLite schema version."""
        with self._lock:
            conn = self._get_conn()
            cur = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'")
            row = cur.fetchone()
            return int(row[0]) if row else 1

    def _init_db(self):
        with self._lock:
            conn = self._get_conn()
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS app_usage (
                    date TEXT NOT NULL,
                    month TEXT NOT NULL,
                    app_name TEXT NOT NULL,
                    bytes_recv INTEGER NOT NULL DEFAULT 0,
                    bytes_sent INTEGER NOT NULL DEFAULT 0,
                    attribution_method TEXT NOT NULL DEFAULT 'estimated_socket_count',
                    PRIMARY KEY (date, app_name)
                )
                """
            )
            # Migrate v1 tables missing attribution_method cleanly
            cols = {row[1] for row in conn.execute("PRAGMA table_info(app_usage)").fetchall()}
            if "attribution_method" not in cols:
                conn.execute(
                    "ALTER TABLE app_usage ADD COLUMN attribution_method TEXT NOT NULL DEFAULT 'estimated_socket_count'"
                )

            conn.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', ?)",
                (str(self.SCHEMA_VERSION),),
            )
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('attribution_method', ?)",
                (self.ATTRIBUTION_METHOD,),
            )
            conn.commit()
            self._apply_restrictive_permissions()

    def _get_active_network_apps(self):
        """Return {app_name: socket_weight} for processes currently holding non-loopback inet sockets."""
        weights = {}
        try:
            conns = psutil.net_connections(kind="inet")
        except Exception as e:
            logging.debug("Could not inspect net_connections: %s", e)
            return weights

        pid_names = {}
        for conn in conns:
            if not conn.pid:
                continue
            status = getattr(conn, "status", "")
            if status == "LISTEN":
                continue
            laddr_ip = getattr(conn.laddr, "ip", "") if conn.laddr else ""
            raddr_ip = getattr(conn.raddr, "ip", "") if conn.raddr else ""
            if raddr_ip.startswith("127.") or raddr_ip == "::1":
                continue
            if not conn.raddr and (laddr_ip.startswith("127.") or laddr_ip == "::1"):
                continue

            if conn.pid not in pid_names:
                try:
                    pid_names[conn.pid] = psutil.Process(conn.pid).name()
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                    pid_names[conn.pid] = None

            name = pid_names[conn.pid]
            if name:
                weights[name] = weights.get(name, 0) + 1

        return weights

    def record_traffic(self, delta_recv, delta_sent, now=None):
        """Estimate per-app share of interface byte deltas by active socket weight and persist to SQLite."""
        delta_recv = max(0, int(delta_recv or 0))
        delta_sent = max(0, int(delta_sent or 0))
        if delta_recv == 0 and delta_sent == 0:
            return

        dt = now or datetime.datetime.now()
        date_str = dt.strftime("%Y-%m-%d")
        month_str = dt.strftime("%Y-%m")

        app_weights = self._get_active_network_apps()
        if not app_weights:
            app_weights = {"System / Network": 1}

        total_weight = sum(app_weights.values())
        allocations = []
        rem_recv = delta_recv
        rem_sent = delta_sent
        items = list(app_weights.items())
        for idx, (app_name, weight) in enumerate(items):
            if idx == len(items) - 1:
                r = rem_recv
                s = rem_sent
            else:
                r = (delta_recv * weight) // total_weight
                s = (delta_sent * weight) // total_weight
                rem_recv -= r
                rem_sent -= s
            if r > 0 or s > 0:
                allocations.append((date_str, month_str, app_name, r, s, self.ATTRIBUTION_METHOD))

        if not allocations:
            return

        with self._lock:
            conn = self._get_conn()
            conn.executemany(
                """
                INSERT INTO app_usage (date, month, app_name, bytes_recv, bytes_sent, attribution_method)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(date, app_name) DO UPDATE SET
                    bytes_recv = bytes_recv + excluded.bytes_recv,
                    bytes_sent = bytes_sent + excluded.bytes_sent,
                    attribution_method = excluded.attribution_method
                """,
                allocations,
            )
            conn.commit()
            self._apply_restrictive_permissions()

    def get_daily_usage(self, date_str=None):
        """Return (total_bytes, rows) for a given day (defaults to today)."""
        if date_str is None:
            date_str = datetime.datetime.now().strftime("%Y-%m-%d")

        with self._lock:
            conn = self._get_conn()
            cur = conn.execute(
                """
                SELECT app_name, bytes_recv, bytes_sent, (bytes_recv + bytes_sent) AS total_bytes, date, attribution_method
                FROM app_usage
                WHERE date = ?
                ORDER BY total_bytes DESC
                """,
                (date_str,),
            )
            rows = [
                {
                    "app": row[0],
                    "bytes_recv": row[1],
                    "bytes_sent": row[2],
                    "bytes": row[3],
                    "date": row[4],
                    "attribution_method": row[5],
                    "estimated": True,
                }
                for row in cur.fetchall()
            ]

        total_bytes = sum(r["bytes"] for r in rows)
        return total_bytes, rows

    def get_monthly_usage(self, month_str=None):
        """Return (total_bytes, rows) for a given month YYYY-MM (defaults to current month)."""
        if month_str is None:
            month_str = datetime.datetime.now().strftime("%Y-%m")

        with self._lock:
            conn = self._get_conn()
            cur = conn.execute(
                """
                SELECT app_name,
                       SUM(bytes_recv) AS recv_sum,
                       SUM(bytes_sent) AS sent_sum,
                       SUM(bytes_recv + bytes_sent) AS total_bytes,
                       MAX(date) AS latest_date,
                       MAX(attribution_method) AS attribution_method
                FROM app_usage
                WHERE month = ?
                GROUP BY app_name
                ORDER BY total_bytes DESC
                """,
                (month_str,),
            )
            rows = [
                {
                    "app": row[0],
                    "bytes_recv": row[1],
                    "bytes_sent": row[2],
                    "bytes": row[3],
                    "date": row[4],
                    "attribution_method": row[5],
                    "estimated": True,
                }
                for row in cur.fetchall()
            ]

        total_bytes = sum(r["bytes"] for r in rows)
        return total_bytes, rows

    def clear_usage(self):
        """Clear stored usage history."""
        with self._lock:
            conn = self._get_conn()
            conn.execute("DELETE FROM app_usage")
            conn.commit()

    def __del__(self):
        self.close()

