from concurrent.futures import ThreadPoolExecutor
import gc
import http.client
import io
import math
import os
import queue
import re
import shutil
import socket
import sqlite3
import statistics
import sys
import threading
import time
import tracemalloc
import types
from unittest.mock import MagicMock, patch
import urllib.parse

import mysql.connector
import pytest
import requests
from requests.adapters import HTTPAdapter
import urllib3
from werkzeug.serving import make_server
from werkzeug.test import EnvironBuilder, run_wsgi_app

try:
    import psutil
except ImportError:
    psutil = None

REPO_DIR = os.path.dirname(os.path.abspath(__file__))
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

import app as app_module  # noqa: E402
import database_setup  # noqa: E402

TEST_DB_NAME = "news_blog_test_db"


# --- METRICS & PERCENTILE HELPERS ---


def _percentile(samples: list[float], pct: float) -> float:
    """Compute interpolated percentile (0..100) from latency samples in seconds."""
    assert samples, "Cannot compute percentile of empty sample list"
    ordered = sorted(samples)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def _format_latency_stats(samples: list[float]) -> str:
    """Format min/mean/p50/p95/p99/max latency summary in milliseconds."""
    return (
        f"min={min(samples) * 1000:.1f}ms "
        f"mean={statistics.mean(samples) * 1000:.1f}ms "
        f"p50={_percentile(samples, 50) * 1000:.1f}ms "
        f"p95={_percentile(samples, 95) * 1000:.1f}ms "
        f"p99={_percentile(samples, 99) * 1000:.1f}ms "
        f"max={max(samples) * 1000:.1f}ms"
    )


# --- THREAD-SAFE SQLITE RELATIONAL ADAPTER & DUAL-MODE HTTP TRANSPORT ---


def _translate_mysql_to_sqlite(query: str) -> str | None:
    """Translate MySQL DDL/DML syntax used by app.py and database_setup.py to SQLite SQL."""
    sql = " ".join(query.strip().split())
    upper = sql.upper()
    if upper.startswith("CREATE DATABASE") or upper.startswith("USE "):
        return None

    sql = re.sub(
        r"\bINT\s+AUTO_INCREMENT\s+PRIMARY\s+KEY\b",
        "INTEGER PRIMARY KEY AUTOINCREMENT",
        sql,
        flags=re.IGNORECASE,
    )
    sql = re.sub(
        r"\bDEFAULT\s+CURRENT_TIMESTAMP\b",
        "DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'NOW'))",
        sql,
        flags=re.IGNORECASE,
    )
    return sql.replace("%s", "?")


class _PerfSQLiteCursor:
    """DB-API cursor mimicking mysql-connector dictionary/tuple cursors over SQLite."""

    def __init__(self, conn: sqlite3.Connection, dictionary: bool = False):
        self._conn = conn
        self._cursor = conn.cursor()
        self.dictionary = dictionary
        self.lastrowid = None

    def _convert_row(self, row):
        if row is None:
            return None
        if self.dictionary and self._cursor.description:
            cols = [col[0] for col in self._cursor.description]
            return dict(zip(cols, row))
        return tuple(row)

    def execute(self, query: str, params=()):
        sql = _translate_mysql_to_sqlite(query)
        if sql is None:
            return
        try:
            self._cursor.execute(sql, params)
            self.lastrowid = self._cursor.lastrowid
        except sqlite3.Error as exc:
            raise mysql.connector.Error(str(exc)) from exc

    def executemany(self, query: str, seq_of_params):
        sql = _translate_mysql_to_sqlite(query)
        if sql is None:
            return
        try:
            self._cursor.executemany(sql, seq_of_params)
            self.lastrowid = self._cursor.lastrowid
        except sqlite3.Error as exc:
            raise mysql.connector.Error(str(exc)) from exc

    def fetchone(self):
        return self._convert_row(self._cursor.fetchone())

    def fetchall(self):
        return [self._convert_row(row) for row in self._cursor.fetchall()]

    def close(self):
        self._cursor.close()


class _PerfSQLiteConnection:
    """Thread-safe MySQL-compatible connection backed by WAL-mode SQLite."""

    def __init__(self, db_path: str):
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30.0)
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 30000")

    def cursor(self, dictionary: bool = False):
        return _PerfSQLiteCursor(self._conn, dictionary=dictionary)

    def commit(self):
        self._conn.commit()

    def close(self):
        self._conn.close()


class _WSGIHTTPAdapter(HTTPAdapter):
    """Requests HTTPAdapter dispatching directly through WSGI when sandbox blocks TCP sockets."""

    def __init__(self, wsgi_app):
        super().__init__()
        self.wsgi_app = wsgi_app

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        parsed = urllib.parse.urlsplit(request.url)
        body = request.body.encode("utf-8") if isinstance(request.body, str) else request.body
        env = EnvironBuilder(
            path=parsed.path or "/",
            query_string=parsed.query,
            method=request.method,
            headers=list(request.headers.items()),
            data=body,
            base_url=f"{parsed.scheme}://{parsed.netloc}",
        ).get_environ()
        app_iter, status_str, wsgi_headers = run_wsgi_app(self.wsgi_app, env)
        payload = b"".join(app_iter)
        if hasattr(app_iter, "close"):
            app_iter.close()

        header_dict = urllib3.HTTPHeaderDict()
        msg = http.client.HTTPMessage()
        for k, v in wsgi_headers:
            header_dict.add(k, v)
            msg.add_header(k, v)

        raw = urllib3.HTTPResponse(
            body=io.BytesIO(payload),
            headers=header_dict,
            status=int(status_str.split()[0]),
            preload_content=False,
        )
        raw._original_response = types.SimpleNamespace(msg=msg, isclosed=lambda: True)
        return self.build_response(request, raw)


def _start_http_or_wsgi_server(wsgi_app):
    """Start a threaded Werkzeug HTTP server if loopback TCP is allowed, else use WSGI adapter."""
    server = None
    server_thread = None
    try:
        server = make_server("127.0.0.1", 0, wsgi_app, threaded=True)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        with socket.create_connection(("127.0.0.1", server.server_port), timeout=0.5):
            pass
        return f"http://127.0.0.1:{server.server_port}", False, server, server_thread
    except OSError:
        if server is not None:
            server.shutdown()
            server.server_close()
        if server_thread is not None:
            server_thread.join(timeout=5)
        return "http://127.0.0.1:5000", True, None, None


def _make_fake_http_response(payload: bytes):
    """Build a context-manager response object compatible with urllib.request.urlopen."""
    resp = MagicMock()
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    resp.read.return_value = payload
    return resp


def _register_and_get_session(make_session, base_url: str, username: str, password: str = "PerfPass!1"):
    """Register a user and return (authenticated_session, user_id)."""
    session = make_session()
    resp = session.post(
        f"{base_url}/api/auth/register",
        json={
            "username": username,
            "email": f"{username}@example.com",
            "password": password,
            "age": 25,
            "contact_number": "555-0100",
        },
    )
    assert resp.status_code == 201
    return session, resp.json()["user"]["id"]


# --- PERFORMANCE TEST FIXTURE ---


@pytest.fixture
def perf_system(tmp_path, monkeypatch):
    """Boot an isolated full-stack server with WAL SQLite and thread tracking."""
    db_path = str(tmp_path / "perf_news.db")
    init_conn = sqlite3.connect(db_path, timeout=30.0)
    init_conn.execute("PRAGMA journal_mode = WAL")
    init_conn.close()

    for html_name in ("login.html", "index.html"):
        shutil.copy2(os.path.join(REPO_DIR, html_name), tmp_path / html_name)

    monkeypatch.setattr(app_module.app, "root_path", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(app_module.app.config, "TESTING", False)
    monkeypatch.setitem(app_module.app.config, "PROPAGATE_EXCEPTIONS", False)

    thread_lock = threading.Lock()
    spawned_threads: list[threading.Thread] = []
    real_thread_cls = threading.Thread

    def _tracked_thread(*args, **kwargs):
        t = real_thread_cls(*args, **kwargs)
        with thread_lock:
            spawned_threads.append(t)
        return t

    def _default_urlopen(req, timeout=30):
        return _make_fake_http_response(b"\xff\xd8\xff\xe0PERF_JPEG")

    state = {
        "db_path": db_path,
        "tmp_path": tmp_path,
        "urlopen": _default_urlopen,
        "spawned_threads": spawned_threads,
        "thread_lock": thread_lock,
    }
    sessions: list[requests.Session] = []
    base_url = None
    use_wsgi_adapter = False

    def _make_http_session() -> requests.Session:
        s = requests.Session()
        s.trust_env = False
        if use_wsgi_adapter:
            s.mount(base_url, _WSGIHTTPAdapter(app_module.app.wsgi_app))
        sessions.append(s)
        return s

    def _join_spawned_threads():
        with thread_lock:
            pending = list(spawned_threads)
        for t in pending:
            t.join(timeout=5)

    state["join_threads"] = _join_spawned_threads

    def _connect(**kwargs):
        return _PerfSQLiteConnection(db_path)

    with (
        patch.object(app_module.mysql.connector, "connect", side_effect=_connect),
        patch.object(database_setup.mysql.connector, "connect", side_effect=_connect),
        patch.object(app_module.threading, "Thread", side_effect=_tracked_thread),
        patch.object(
            app_module.urllib.request,
            "urlopen",
            side_effect=lambda *a, **kw: state["urlopen"](*a, **kw),
        ),
    ):
        database_setup.init_db(seed=True)
        base_url, use_wsgi_adapter, server, server_thread = _start_http_or_wsgi_server(
            app_module.app
        )
        try:
            yield base_url, _make_http_session, state
        finally:
            _join_spawned_threads()
            for s in sessions:
                s.close()
            if server is not None:
                server.shutdown()
                server.server_close()
            if server_thread is not None:
                server_thread.join(timeout=5)


# --- 1. BASELINE ENDPOINT LATENCY & PERCENTILE SLAS ---


def test_perf_baseline_read_and_template_endpoint_latencies(perf_system):
    base_url, make_session, _ = perf_system
    anon_client = make_session()
    auth_client, uid = _register_and_get_session(make_session, base_url, "baseline_reader")
    assert (
        auth_client.post(
            f"{base_url}/api/news", json={"title": "Seed Author Post", "body": "Body"}
        ).status_code
        == 201
    )

    endpoints = [
        ("GET /login", anon_client, f"{base_url}/login"),
        ("GET /", auth_client, f"{base_url}/"),
        ("GET /api/auth/me", auth_client, f"{base_url}/api/auth/me"),
        ("GET /api/users", auth_client, f"{base_url}/api/users"),
        ("GET /api/news", auth_client, f"{base_url}/api/news"),
        (f"GET /api/users/{uid}/news", auth_client, f"{base_url}/api/users/{uid}/news"),
    ]

    for label, client, url in endpoints:
        for _ in range(3):
            assert client.get(url).status_code == 200

        samples = []
        for _ in range(30):
            start = time.perf_counter()
            resp = client.get(url)
            elapsed = time.perf_counter() - start
            assert resp.status_code == 200
            samples.append(elapsed)

        mean_s = statistics.mean(samples)
        p95_s = _percentile(samples, 95)
        summary = _format_latency_stats(samples)
        assert mean_s < 0.10, f"{label} mean exceeded 100ms ({summary})"
        assert p95_s < 0.25, f"{label} p95 exceeded 250ms ({summary})"


def test_perf_baseline_write_crud_and_auth_scrypt_latencies(perf_system):
    base_url, make_session, state = perf_system
    client, uid = _register_and_get_session(make_session, base_url, "baseline_writer")

    create_samples, update_samples, delete_samples, user_update_samples = [], [], [], []
    for i in range(20):
        t0 = time.perf_counter()
        c_resp = client.post(
            f"{base_url}/api/news",
            json={"title": f"Perf Story {i}", "body": f"Content {i}"},
        )
        create_samples.append(time.perf_counter() - t0)
        assert c_resp.status_code == 201

        nid = client.get(f"{base_url}/api/users/{uid}/news").json()[0]["news_id"]

        t1 = time.perf_counter()
        u_resp = client.put(
            f"{base_url}/api/news/{nid}",
            json={"title": f"Perf Edited {i}", "body": f"Updated {i}"},
        )
        update_samples.append(time.perf_counter() - t1)
        assert u_resp.status_code == 200

        t2 = time.perf_counter()
        pu_resp = client.put(
            f"{base_url}/api/users/{uid}",
            json={
                "username": "baseline_writer",
                "email": "baseline_writer@example.com",
                "age": 25 + (i % 5),
                "contact_number": f"555-01{i:02d}",
            },
        )
        user_update_samples.append(time.perf_counter() - t2)
        assert pu_resp.status_code == 200

        t3 = time.perf_counter()
        d_resp = client.delete(f"{base_url}/api/news/{nid}")
        delete_samples.append(time.perf_counter() - t3)
        assert d_resp.status_code == 200

    state["join_threads"]()

    for label, samples in (
        ("POST /api/news", create_samples),
        ("PUT /api/news/<id>", update_samples),
        ("PUT /api/users/<id>", user_update_samples),
        ("DELETE /api/news/<id>", delete_samples),
    ):
        p95_s = _percentile(samples, 95)
        assert p95_s < 0.25, f"{label} p95 exceeded 250ms ({_format_latency_stats(samples)})"

    reg_samples, login_samples = [], []
    for j in range(8):
        auth_s = make_session()
        uname = f"scrypt_user_{j}"
        t_reg = time.perf_counter()
        r_reg = auth_s.post(
            f"{base_url}/api/auth/register",
            json={"username": uname, "email": f"{uname}@example.com", "password": "StrongPassword!1"},
        )
        reg_samples.append(time.perf_counter() - t_reg)
        assert r_reg.status_code == 201
        assert auth_s.post(f"{base_url}/api/auth/logout").status_code == 200

        t_log = time.perf_counter()
        r_log = auth_s.post(
            f"{base_url}/api/auth/login",
            json={"username": uname, "password": "StrongPassword!1"},
        )
        login_samples.append(time.perf_counter() - t_log)
        assert r_log.status_code == 200

    assert _percentile(reg_samples, 95) < 1.0, (
        f"POST /api/auth/register p95 exceeded 1000ms ({_format_latency_stats(reg_samples)})"
    )
    assert _percentile(login_samples, 95) < 1.0, (
        f"POST /api/auth/login p95 exceeded 1000ms ({_format_latency_stats(login_samples)})"
    )


# --- 2. LOAD TESTING (CONCURRENT VIRTUAL USERS & THROUGHPUT / RPS) ---


def test_perf_load_sustained_mixed_80_20_read_write_throughput(perf_system):
    base_url, make_session, state = perf_system
    workers = 8
    ops_per_user = 20  # 8 * 20 = 160 mixed ops (80% reads, 20% writes)

    virtual_users = []
    for u_idx in range(workers):
        sess, uid = _register_and_get_session(make_session, base_url, f"load_vu_{u_idx}")
        assert (
            sess.post(
                f"{base_url}/api/news",
                json={"title": f"Seed VU {u_idx}", "body": "Initial"},
            ).status_code
            == 201
        )
        nid = sess.get(f"{base_url}/api/users/{uid}/news").json()[0]["news_id"]
        virtual_users.append((sess, uid, nid, u_idx))

    def _run_virtual_user(vu):
        sess, uid, nid, u_idx = vu
        latencies = []
        errors = 0
        for step in range(ops_per_user):
            mod = step % 5
            t0 = time.perf_counter()
            if mod == 0:
                resp = sess.get(f"{base_url}/api/news")
                ok = resp.status_code == 200
            elif mod == 1:
                resp = sess.get(f"{base_url}/api/users")
                ok = resp.status_code == 200
            elif mod == 2:
                resp = sess.get(f"{base_url}/")
                ok = resp.status_code == 200
            elif mod == 3:
                resp = sess.get(f"{base_url}/api/users/{uid}/news")
                ok = resp.status_code == 200
            else:
                if (step // 5) % 2 == 0:
                    resp = sess.post(
                        f"{base_url}/api/news",
                        json={"title": f"Load {u_idx}-{step}", "body": "Load body"},
                    )
                    ok = resp.status_code == 201
                else:
                    resp = sess.put(
                        f"{base_url}/api/news/{nid}",
                        json={"title": f"Load Edit {u_idx}-{step}", "body": "Updated"},
                    )
                    ok = resp.status_code == 200
            latencies.append(time.perf_counter() - t0)
            if not ok:
                errors += 1
        return latencies, errors

    wall_start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(_run_virtual_user, virtual_users))
    wall_elapsed = time.perf_counter() - wall_start
    state["join_threads"]()

    all_latencies = [lat for lats, _ in results for lat in lats]
    total_errors = sum(errs for _, errs in results)
    total_ops = len(all_latencies)
    rps = total_ops / wall_elapsed

    assert total_ops == workers * ops_per_user
    assert total_errors == 0
    assert rps >= 20.0, f"Throughput too low: {rps:.1f} req/s over {wall_elapsed:.2f}s"
    assert _percentile(all_latencies, 95) < 0.50, (
        f"Load p95 exceeded 500ms ({_format_latency_stats(all_latencies)})"
    )


# --- 3. STRESS TESTING (HIGH-CONCURRENCY BURST & COOLDOWN) ---


def test_perf_stress_high_concurrency_burst_and_post_stress_cooldown(perf_system):
    base_url, make_session, state = perf_system
    pool_size = 20
    total_requests = 240

    session_pool: queue.Queue = queue.Queue()
    for i in range(pool_size):
        sess, uid = _register_and_get_session(make_session, base_url, f"stress_user_{i}")
        assert (
            sess.post(
                f"{base_url}/api/news",
                json={"title": f"Stress Seed {i}", "body": "Initial"},
            ).status_code
            == 201
        )
        nid = sess.get(f"{base_url}/api/users/{uid}/news").json()[0]["news_id"]
        session_pool.put((sess, uid, nid))

    expected_writes = 0
    write_lock = threading.Lock()

    def _stress_op(op_idx: int):
        nonlocal expected_writes
        sess, uid, nid = session_pool.get()
        try:
            kind = op_idx % 4
            t0 = time.perf_counter()
            if kind == 0:
                resp = sess.post(
                    f"{base_url}/api/news",
                    json={"title": f"Stress Burst {op_idx}", "body": "High contention"},
                )
                ok = resp.status_code == 201
                if ok:
                    with write_lock:
                        expected_writes += 1
            elif kind == 1:
                resp = sess.put(
                    f"{base_url}/api/news/{nid}",
                    json={"title": f"Stress Update {op_idx}", "body": "Edited"},
                )
                ok = resp.status_code == 200
            elif kind == 2:
                resp = sess.get(f"{base_url}/api/news")
                ok = resp.status_code == 200
            else:
                resp = sess.get(f"{base_url}/api/users")
                ok = resp.status_code == 200
            return resp.status_code, ok, time.perf_counter() - t0
        finally:
            session_pool.put((sess, uid, nid))

    with ThreadPoolExecutor(max_workers=pool_size) as pool:
        outcomes = list(pool.map(_stress_op, range(total_requests)))

    state["join_threads"]()

    statuses = [st for st, _, _ in outcomes]
    server_errors = [st for st in statuses if st >= 500]
    assert not server_errors, f"5xx responses under stress: {server_errors}"
    assert all(ok for _, ok, _ in outcomes)
    assert expected_writes == total_requests // 4

    inspector_sess, _, _ = session_pool.get()
    total_articles = len(inspector_sess.get(f"{base_url}/api/news").json())
    assert total_articles == 30 + pool_size + expected_writes

    cooldown_latencies = []
    for _ in range(10):
        t0 = time.perf_counter()
        r = inspector_sess.get(f"{base_url}/api/news")
        cooldown_latencies.append(time.perf_counter() - t0)
        assert r.status_code == 200

    assert _percentile(cooldown_latencies, 95) < 0.20, (
        f"Post-stress cooldown p95 exceeded 200ms ({_format_latency_stats(cooldown_latencies)})"
    )


# --- 4. SPIKE TESTING (SUDDEN TRAFFIC SURGE & RECOVERY) ---


def test_perf_spike_sudden_traffic_surge_and_recovery(perf_system):
    base_url, make_session, state = perf_system
    spike_workers = 24
    spike_requests = 120

    session_pool: queue.Queue = queue.Queue()
    for i in range(spike_workers):
        sess, uid = _register_and_get_session(make_session, base_url, f"spike_user_{i}")
        session_pool.put((sess, uid))

    probe_client, _, = session_pool.get()
    for _ in range(3):
        assert probe_client.get(f"{base_url}/api/news").status_code == 200

    pre_spike = []
    for _ in range(15):
        t0 = time.perf_counter()
        assert probe_client.get(f"{base_url}/api/news").status_code == 200
        pre_spike.append(time.perf_counter() - t0)
    session_pool.put((probe_client, 0))

    def _spike_op(idx: int):
        sess, uid = session_pool.get()
        try:
            mod = idx % 4
            if mod == 0:
                r = sess.get(f"{base_url}/")
                return r.status_code == 200
            if mod == 1:
                r = sess.get(f"{base_url}/api/news")
                return r.status_code == 200
            if mod == 2:
                r = sess.get(f"{base_url}/api/users")
                return r.status_code == 200
            r = sess.post(
                f"{base_url}/api/news",
                json={"title": f"Spike {idx}", "body": "Zero-ramp surge"},
            )
            return r.status_code == 201
        finally:
            session_pool.put((sess, uid))

    with ThreadPoolExecutor(max_workers=spike_workers) as pool:
        spike_results = list(pool.map(_spike_op, range(spike_requests)))
    state["join_threads"]()

    assert len(spike_results) == spike_requests
    assert all(spike_results), "Some requests failed during sudden traffic spike"

    post_probe, _ = session_pool.get()
    post_spike = []
    for _ in range(15):
        t0 = time.perf_counter()
        assert post_probe.get(f"{base_url}/api/news").status_code == 200
        post_spike.append(time.perf_counter() - t0)

    assert _percentile(post_spike, 95) < 0.25, (
        f"System did not recover after spike: pre=({_format_latency_stats(pre_spike)}), "
        f"post=({_format_latency_stats(post_spike)})"
    )


# --- 5. VOLUME & SCALABILITY TESTING ---


def test_perf_volume_scalability_100_users_and_1000_news_articles(perf_system):
    base_url, make_session, state = perf_system
    client, uid = _register_and_get_session(make_session, base_url, "volume_owner")

    conn = _PerfSQLiteConnection(state["db_path"])
    cursor = conn.cursor()
    bulk_users = [
        (f"BulkUser_{i}", f"bulk{i}@example.com", 20 + (i % 40), f"555-1{i:03d}")
        for i in range(90)
    ]
    cursor.executemany(
        "INSERT INTO users (username, email, age, contact_number) VALUES (%s, %s, %s, %s)",
        bulk_users,
    )
    conn.commit()

    cursor.execute("SELECT user_id FROM users")
    all_uids = [row[0] for row in cursor.fetchall()]
    bulk_news = [
        (
            f"Scale Article #{idx}",
            f"Scalability payload body number {idx} covering Python, Flask, SQL, and Web Design.",
            all_uids[idx % len(all_uids)],
        )
        for idx in range(1000)
    ]
    cursor.executemany(
        "INSERT INTO news (title, body, user_id) VALUES (%s, %s, %s)",
        bulk_news,
    )
    conn.commit()
    cursor.close()
    conn.close()

    # Create an owned article at the 1,000+ row mark so PK update/delete is tested at scale
    assert (
        client.post(
            f"{base_url}/api/news", json={"title": "Owned At Scale", "body": "Scale target"}
        ).status_code
        == 201
    )
    state["join_threads"]()

    feed_samples, users_samples, author_samples = [], [], []
    for _ in range(10):
        t0 = time.perf_counter()
        r_news = client.get(f"{base_url}/api/news")
        feed_samples.append(time.perf_counter() - t0)
        assert r_news.status_code == 200
        assert len(r_news.json()) == 1031

        t1 = time.perf_counter()
        r_users = client.get(f"{base_url}/api/users")
        users_samples.append(time.perf_counter() - t1)
        assert r_users.status_code == 200
        assert len(r_users.json()) == 101

        t2 = time.perf_counter()
        r_author = client.get(f"{base_url}/api/users/{uid}/news")
        author_samples.append(time.perf_counter() - t2)
        assert r_author.status_code == 200

    assert _percentile(feed_samples, 95) < 1.0, (
        f"1,031-article feed p95 exceeded 1000ms ({_format_latency_stats(feed_samples)})"
    )
    assert _percentile(users_samples, 95) < 0.30, (
        f"101-user list p95 exceeded 300ms ({_format_latency_stats(users_samples)})"
    )
    assert _percentile(author_samples, 95) < 0.30, (
        f"Author feed p95 exceeded 300ms ({_format_latency_stats(author_samples)})"
    )

    owned_id = next(
        n["news_id"]
        for n in client.get(f"{base_url}/api/users/{uid}/news").json()
        if n["title"] == "Owned At Scale"
    )

    t_upd = time.perf_counter()
    assert (
        client.put(
            f"{base_url}/api/news/{owned_id}",
            json={"title": "Owned Scale Edited", "body": "Updated"},
        ).status_code
        == 200
    )
    assert (time.perf_counter() - t_upd) < 0.25

    t_del = time.perf_counter()
    assert client.delete(f"{base_url}/api/news/{owned_id}").status_code == 200
    assert (time.perf_counter() - t_del) < 0.25


def test_perf_payload_size_scaling_large_article_bodies(perf_system):
    base_url, make_session, state = perf_system
    client, uid = _register_and_get_session(make_session, base_url, "payload_user")

    large_title = "T" * 200
    large_body = "X" * 10240  # 10 KB body
    write_samples = []

    for i in range(10):
        title_i = f"{i:02d}_{large_title[:195]}"
        t0 = time.perf_counter()
        resp = client.post(
            f"{base_url}/api/news", json={"title": title_i, "body": large_body}
        )
        write_samples.append(time.perf_counter() - t0)
        assert resp.status_code == 201

    state["join_threads"]()

    t_read = time.perf_counter()
    author_items = client.get(f"{base_url}/api/users/{uid}/news")
    read_elapsed = time.perf_counter() - t_read
    assert author_items.status_code == 200
    items = author_items.json()
    assert len(items) == 10
    assert all(len(item["body"]) == 10240 for item in items)
    assert _percentile(write_samples, 95) < 0.40, (
        f"Large payload write p95 exceeded 400ms ({_format_latency_stats(write_samples)})"
    )
    assert read_elapsed < 0.40, f"Large payload read exceeded 400ms ({read_elapsed * 1000:.1f}ms)"


# --- 6. ENDURANCE / SOAK, RESOURCE LEAK & ASYNC DECOUPLING ---


def test_perf_soak_memory_stability_thread_cleanup_and_latency_drift(perf_system):
    base_url, make_session, state = perf_system
    client, uid = _register_and_get_session(make_session, base_url, "soak_user")
    proc = psutil.Process(os.getpid()) if psutil is not None else None

    def _run_cycle(idx: int) -> float:
        t0 = time.perf_counter()
        assert client.get(f"{base_url}/api/auth/me").status_code == 200
        assert client.get(f"{base_url}/api/news").status_code == 200
        assert client.get(f"{base_url}/api/users").status_code == 200
        if idx % 5 == 0:
            assert (
                client.post(
                    f"{base_url}/api/news",
                    json={"title": f"Soak {idx}", "body": "Soak body"},
                ).status_code
                == 201
            )
            nid = client.get(f"{base_url}/api/users/{uid}/news").json()[0]["news_id"]
            assert (
                client.put(
                    f"{base_url}/api/news/{nid}",
                    json={"title": f"Soak Upd {idx}", "body": "Edited"},
                ).status_code
                == 200
            )
            assert client.delete(f"{base_url}/api/news/{nid}").status_code == 200
        return time.perf_counter() - t0

    tracemalloc.start()
    try:
        for w in range(20):
            _run_cycle(w)
        state["join_threads"]()
        gc.collect()
        baseline_mem, _ = tracemalloc.get_traced_memory()
        baseline_rss = proc.memory_info().rss if proc is not None else None

        soak_latencies = [_run_cycle(i) for i in range(250)]
        state["join_threads"]()
        gc.collect()
        final_mem, _ = tracemalloc.get_traced_memory()
        final_rss = proc.memory_info().rss if proc is not None else None
    finally:
        tracemalloc.stop()

    heap_growth = final_mem - baseline_mem
    assert heap_growth < 10 * 1024 * 1024, (
        f"Heap grew by {heap_growth / (1024 * 1024):.2f} MB across 250 soak cycles"
    )
    if baseline_rss is not None and final_rss is not None:
        rss_growth = final_rss - baseline_rss
        assert rss_growth < 50 * 1024 * 1024, (
            f"Process RSS grew by {rss_growth / (1024 * 1024):.2f} MB across 250 soak cycles"
        )

    assert all(not t.is_alive() for t in state["spawned_threads"])

    first_50_p95 = _percentile(soak_latencies[:50], 95)
    last_50_p95 = _percentile(soak_latencies[-50:], 95)
    assert last_50_p95 < 0.25, (
        f"Soak tail p95 exceeded 250ms ({_format_latency_stats(soak_latencies[-50:])})"
    )
    assert last_50_p95 < max(first_50_p95 * 4.0, 0.15), (
        f"Latency drifted significantly: first50_p95={first_50_p95 * 1000:.1f}ms, "
        f"last50_p95={last_50_p95 * 1000:.1f}ms"
    )


def test_perf_async_image_generation_decouples_publish_latency_under_slow_upstream(perf_system):
    base_url, make_session, state = perf_system

    def _slow_upstream(req, timeout=30):
        time.sleep(0.30)
        return _make_fake_http_response(b"ASYNC_OK")

    state["urlopen"] = _slow_upstream
    client, uid = _register_and_get_session(make_session, base_url, "async_user")

    publish_latencies = []
    for i in range(8):
        t0 = time.perf_counter()
        resp = client.post(
            f"{base_url}/api/news",
            json={"title": f"Async Story {i}", "body": "Non-blocking upload"},
        )
        publish_latencies.append(time.perf_counter() - t0)
        assert resp.status_code == 201

    assert max(publish_latencies) < 0.25, (
        f"POST /api/news blocked on slow image upstream ({_format_latency_stats(publish_latencies)})"
    )

    state["join_threads"]()
    items = client.get(f"{base_url}/api/users/{uid}/news").json()
    assert len(items) == 8
    assert all(item["image_url"] == f"/static/news_images/news_{item['news_id']}.jpg" for item in items)


# --- 7. OPTIONAL LIVE MYSQL PERFORMANCE BENCHMARK ---


def _mysql_server_available() -> bool:
    try:
        conn = mysql.connector.connect(
            host=app_module.DB_CONFIG["host"],
            user=app_module.DB_CONFIG["user"],
            password=app_module.DB_CONFIG["password"],
            port=app_module.DB_CONFIG["port"],
            connection_timeout=2,
        )
        conn.close()
        return True
    except (mysql.connector.Error, OSError):
        return False


def _drop_mysql_test_db():
    server_cfg = {k: app_module.DB_CONFIG[k] for k in ("host", "user", "password", "port")}
    conn = mysql.connector.connect(**server_cfg)
    cursor = conn.cursor()
    cursor.execute(f"DROP DATABASE IF EXISTS {TEST_DB_NAME}")
    conn.commit()
    cursor.close()
    conn.close()


def test_perf_live_mysql_bulk_volume_and_concurrent_feed_benchmark(tmp_path, monkeypatch):
    if not _mysql_server_available():
        pytest.skip("MySQL server on localhost:3307 is not running")

    _drop_mysql_test_db()
    for html_name in ("login.html", "index.html"):
        shutil.copy2(os.path.join(REPO_DIR, html_name), tmp_path / html_name)

    monkeypatch.setattr(app_module.app, "root_path", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(app_module.DB_CONFIG, "database", TEST_DB_NAME)
    monkeypatch.setitem(app_module.app.config, "TESTING", False)
    monkeypatch.setitem(app_module.app.config, "PROPAGATE_EXCEPTIONS", False)

    thread_lock = threading.Lock()
    spawned_threads: list[threading.Thread] = []
    real_thread_cls = threading.Thread

    def _tracked_thread(*args, **kwargs):
        t = real_thread_cls(*args, **kwargs)
        with thread_lock:
            spawned_threads.append(t)
        return t

    sessions: list[requests.Session] = []

    try:
        database_setup.init_db(db_name=TEST_DB_NAME, seed=True)
        conn = mysql.connector.connect(**app_module.DB_CONFIG)
        cursor = conn.cursor()
        cursor.execute("SELECT user_id FROM users")
        seed_uids = [row[0] for row in cursor.fetchall()]
        bulk_news = [
            (f"MySQL Scale #{i}", f"MySQL volume article body #{i}", seed_uids[i % len(seed_uids)])
            for i in range(300)
        ]
        cursor.executemany(
            "INSERT INTO news (title, body, user_id) VALUES (%s, %s, %s)", bulk_news
        )
        conn.commit()
        cursor.close()
        conn.close()

        with (
            patch.object(app_module.threading, "Thread", side_effect=_tracked_thread),
            patch.object(
                app_module.urllib.request,
                "urlopen",
                side_effect=lambda *a, **kw: _make_fake_http_response(b"MYSQL_PERF"),
            ),
        ):
            base_url, use_wsgi, server, server_thread = _start_http_or_wsgi_server(app_module.app)

            def _make_mysql_session():
                s = requests.Session()
                s.trust_env = False
                if use_wsgi:
                    s.mount(base_url, _WSGIHTTPAdapter(app_module.app.wsgi_app))
                sessions.append(s)
                return s

            try:
                client_pool: queue.Queue = queue.Queue()
                for idx in range(6):
                    s, _ = _register_and_get_session(_make_mysql_session, base_url, f"mysql_perf_{idx}")
                    client_pool.put(s)

                def _mysql_op(op_idx: int):
                    s = client_pool.get()
                    try:
                        t0 = time.perf_counter()
                        if op_idx % 5 == 0:
                            r = s.post(
                                f"{base_url}/api/news",
                                json={"title": f"MySQL Live {op_idx}", "body": "Concurrent MySQL"},
                            )
                            ok = r.status_code == 201
                        else:
                            r = s.get(f"{base_url}/api/news")
                            ok = r.status_code == 200 and len(r.json()) >= 330
                        return ok, time.perf_counter() - t0
                    finally:
                        client_pool.put(s)

                t_start = time.perf_counter()
                with ThreadPoolExecutor(max_workers=6) as pool:
                    results = list(pool.map(_mysql_op, range(60)))
                elapsed = time.perf_counter() - t_start

                latencies = [lat for _, lat in results]
                assert all(ok for ok, _ in results)
                assert (len(results) / elapsed) >= 10.0
                assert _percentile(latencies, 95) < 1.0
            finally:
                with thread_lock:
                    pending = list(spawned_threads)
                for t in pending:
                    t.join(timeout=5)
                if server is not None:
                    server.shutdown()
                    server.server_close()
                if server_thread is not None:
                    server_thread.join(timeout=5)
    finally:
        for s in sessions:
            s.close()
        _drop_mysql_test_db()
