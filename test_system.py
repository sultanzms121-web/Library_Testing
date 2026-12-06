from concurrent.futures import ThreadPoolExecutor
import http.client
import io
import os
import re
import shutil
import socket
import sqlite3
import sys
import threading
import time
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

REPO_DIR = os.path.dirname(os.path.abspath(__file__))
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

import app as app_module  # noqa: E402
import database_setup  # noqa: E402

TEST_DB_NAME = "news_blog_test_db"


# --- THREAD-SAFE SQLITE RELATIONAL ADAPTER FOR LIVE SYSTEM TESTING ---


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
    sql = sql.replace("%s", "?")
    return sql


class _SystemSQLiteCursor:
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


class _SystemSQLiteConnection:
    """Thread-safe MySQL-compatible connection backed by WAL-mode SQLite."""

    def __init__(self, db_path: str):
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30.0)
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 30000")

    def cursor(self, dictionary: bool = False):
        return _SystemSQLiteCursor(self._conn, dictionary=dictionary)

    def commit(self):
        self._conn.commit()

    def close(self):
        self._conn.close()


def _make_fake_http_response(payload: bytes):
    """Build a context-manager response object compatible with urllib.request.urlopen."""
    resp = MagicMock()
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    resp.read.return_value = payload
    return resp


def _poll_for_news_item(session: requests.Session, base_url: str, title: str, timeout: float = 5.0):
    """Poll GET /api/news until the target story has its generated image_url populated."""
    deadline = time.monotonic() + timeout
    last_item = None
    while time.monotonic() < deadline:
        resp = session.get(f"{base_url}/api/news")
        assert resp.status_code == 200
        items = resp.json()
        for item in items:
            if item["title"] == title:
                last_item = item
                if item["image_url"]:
                    return item
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for image_url on {title!r}; last={last_item!r}")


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


# --- LIVE MULTI-THREADED HTTP SYSTEM FIXTURE ---


@pytest.fixture
def live_system(tmp_path, monkeypatch):
    """Boot the complete Flask system over TCP (or WSGI fallback) in an isolated directory."""
    db_path = str(tmp_path / "system_news.db")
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
        return _make_fake_http_response(b"\xff\xd8\xff\xe0SYSTEM_JPEG")

    state = {
        "db_path": db_path,
        "tmp_path": tmp_path,
        "urlopen": _default_urlopen,
        "spawned_threads": spawned_threads,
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

    def _connect(**kwargs):
        return _SystemSQLiteConnection(db_path)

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
            with thread_lock:
                pending = list(spawned_threads)
            for t in pending:
                t.join(timeout=5)
            for s in sessions:
                s.close()
            if server is not None:
                server.shutdown()
                server.server_close()
            if server_thread is not None:
                server_thread.join(timeout=5)


# --- 1. SMOKE & SYSTEM READINESS ---


def test_sys_smoke_live_http_boot_redirect_and_auth_portal_delivery(live_system):
    base_url, make_session, _ = live_system
    client = make_session()

    anon_home = client.get(f"{base_url}/", allow_redirects=False)
    assert anon_home.status_code == 302
    assert "/login" in anon_home.headers["Location"]

    followed = client.get(f"{base_url}/")
    assert followed.status_code == 200
    assert urllib.parse.urlsplit(followed.url).path == "/login"
    assert "text/html" in followed.headers["Content-Type"]
    assert 'id="loginForm"' in followed.text
    assert 'id="registerForm"' in followed.text
    assert 'id="bearBox"' in followed.text

    me_resp = client.get(f"{base_url}/api/auth/me")
    assert me_resp.status_code == 200
    assert me_resp.json() == {"authenticated": False}


def test_sys_smoke_seeded_community_and_stories_ready_after_onboarding(live_system):
    base_url, make_session, _ = live_system
    client = make_session()

    reg = client.post(
        f"{base_url}/api/auth/register",
        json={
            "username": "onboard_user",
            "email": "onboard@example.com",
            "password": "StrongPassword!1",
            "gender": "Male",
            "age": "26",
            "contact_number": "555-0188",
        },
    )
    assert reg.status_code == 201

    users = client.get(f"{base_url}/api/users").json()
    news = client.get(f"{base_url}/api/news").json()
    assert len(users) == 11
    assert any(u["username"] == "onboard_user" and u["age"] == 26 for u in users)
    assert len(news) == 30
    assert all(item["username"].startswith("User_") for item in news)


# --- 2. END-TO-END USER JOURNEYS ---


def test_sys_e2e_journalist_journey_register_publish_poll_image_edit_delete_logout(live_system):
    base_url, make_session, _ = live_system
    client = make_session()

    assert client.get(f"{base_url}/login").status_code == 200

    reg = client.post(
        f"{base_url}/api/auth/register",
        json={
            "username": "journalist_jane",
            "email": "jane@example.com",
            "password": "JournalistPass!1",
            "gender": "Female",
            "age": "",
            "contact_number": "555-0109",
        },
    )
    assert reg.status_code == 201
    assert "httponly" in reg.headers.get("Set-Cookie", "").lower()
    jane_id = reg.json()["user"]["id"]

    portal = client.get(f"{base_url}/")
    assert portal.status_code == 200
    assert "journalist_jane" in portal.text
    assert f"openUserModal({jane_id})" in portal.text

    publish = client.post(
        f"{base_url}/api/news",
        json={"title": "Live System Launch", "body": "Full stack over TCP HTTP."},
    )
    assert publish.status_code == 201
    assert publish.json() == {"message": "News added"}

    created = _poll_for_news_item(client, base_url, "Live System Launch")
    news_id = created["news_id"]
    image_url = created["image_url"]
    assert image_url == f"/static/news_images/news_{news_id}.jpg"
    assert created["username"] == "journalist_jane"

    img_resp = client.get(f"{base_url}{image_url}")
    assert img_resp.status_code == 200
    assert "image/" in img_resp.headers["Content-Type"]
    assert img_resp.content == b"\xff\xd8\xff\xe0SYSTEM_JPEG"

    my_news = client.get(f"{base_url}/api/users/{jane_id}/news").json()
    assert len(my_news) == 1
    assert my_news[0]["news_id"] == news_id

    edit = client.put(
        f"{base_url}/api/news/{news_id}",
        json={"title": "Live System Launch (Updated)", "body": "Edited over live HTTP."},
    )
    assert edit.status_code == 200
    updated_mine = client.get(f"{base_url}/api/users/{jane_id}/news").json()
    assert updated_mine[0]["title"] == "Live System Launch (Updated)"

    delete = client.delete(f"{base_url}/api/news/{news_id}")
    assert delete.status_code == 200
    assert client.get(f"{base_url}/api/users/{jane_id}/news").json() == []

    logout = client.post(f"{base_url}/api/auth/logout")
    assert logout.status_code == 200
    post_logout = client.get(f"{base_url}/", allow_redirects=False)
    assert post_logout.status_code == 302
    assert "/login" in post_logout.headers["Location"]


def test_sys_e2e_community_browse_account_switch_and_profile_rename_journey(live_system):
    base_url, make_session, _ = live_system

    alice_client = make_session()
    alice_id = alice_client.post(
        f"{base_url}/api/auth/register",
        json={"username": "alice_tech", "email": "alice@example.com", "password": "AlicePass!1"},
    ).json()["user"]["id"]
    assert (
        alice_client.post(
            f"{base_url}/api/news", json={"title": "Alice Python Guide", "body": "Flask tips"}
        ).status_code
        == 201
    )

    bob_client = make_session()
    bob_id = bob_client.post(
        f"{base_url}/api/auth/register",
        json={"username": "bob_design", "email": "bob@example.com", "password": "BobPass!2"},
    ).json()["user"]["id"]
    assert (
        bob_client.post(
            f"{base_url}/api/news", json={"title": "Bob UI System", "body": "Tailwind CSS"}
        ).status_code
        == 201
    )
    bob_news_id = bob_client.get(f"{base_url}/api/users/{bob_id}/news").json()[0]["news_id"]

    # Alice browses community, then uses Switch Account directly while logged in
    community = alice_client.get(f"{base_url}/api/users").json()
    assert {"alice_tech", "bob_design"}.issubset({u["username"] for u in community})

    switch = alice_client.post(
        f"{base_url}/api/auth/login",
        json={"username": "bob_design", "password": "BobPass!2"},
    )
    assert switch.status_code == 200
    assert alice_client.get(f"{base_url}/api/auth/me").json() == {
        "authenticated": True,
        "user": {"id": bob_id, "username": "bob_design"},
    }
    assert (
        alice_client.put(
            f"{base_url}/api/users/{alice_id}",
            json={"username": "hack", "email": "h@x.com", "age": 20, "contact_number": "0"},
        ).status_code
        == 403
    )

    # Bob renames profile; verify rendered HTML navbar and joined feed reflect new username
    rename = alice_client.put(
        f"{base_url}/api/users/{bob_id}",
        json={
            "username": "bob_chief_designer",
            "email": "bob_new@example.com",
            "age": "31",
            "contact_number": "555-7777",
        },
    )
    assert rename.status_code == 200
    assert "bob_chief_designer" in alice_client.get(f"{base_url}/").text

    feed = alice_client.get(f"{base_url}/api/news").json()
    bob_story = next(n for n in feed if n["news_id"] == bob_news_id)
    assert bob_story["username"] == "bob_chief_designer"

    assert alice_client.post(f"{base_url}/api/auth/logout").status_code == 200
    assert (
        alice_client.post(
            f"{base_url}/api/auth/login",
            json={"username": "bob_design", "password": "BobPass!2"},
        ).status_code
        == 401
    )
    assert (
        alice_client.post(
            f"{base_url}/api/auth/login",
            json={"username": "bob_chief_designer", "password": "BobPass!2"},
        ).status_code
        == 200
    )


def test_sys_e2e_account_deletion_offboarding_purges_stories_and_revokes_session(live_system):
    base_url, make_session, _ = live_system
    alice_client = make_session()
    alice_id = alice_client.post(
        f"{base_url}/api/auth/register",
        json={"username": "leaving_user", "email": "leave@example.com", "password": "LeavePass!1"},
    ).json()["user"]["id"]
    assert (
        alice_client.post(
            f"{base_url}/api/news", json={"title": "Transient 1", "body": "Body 1"}
        ).status_code
        == 201
    )
    assert (
        alice_client.post(
            f"{base_url}/api/news", json={"title": "Transient 2", "body": "Body 2"}
        ).status_code
        == 201
    )

    bob_client = make_session()
    bob_client.post(
        f"{base_url}/api/auth/register",
        json={"username": "staying_user", "email": "stay@example.com", "password": "StayPass!2"},
    )
    assert (
        bob_client.post(
            f"{base_url}/api/news", json={"title": "Keeper Story", "body": "Should remain"}
        ).status_code
        == 201
    )

    assert alice_client.delete(f"{base_url}/api/users/{alice_id}").status_code == 200
    assert alice_client.get(f"{base_url}/", allow_redirects=False).status_code == 302
    assert (
        alice_client.post(
            f"{base_url}/api/auth/login",
            json={"username": "leaving_user", "password": "LeavePass!1"},
        ).status_code
        == 401
    )

    global_news = bob_client.get(f"{base_url}/api/news").json()
    global_titles = {n["title"] for n in global_news}
    assert "Transient 1" not in global_titles
    assert "Transient 2" not in global_titles
    assert "Keeper Story" in global_titles
    assert len(global_news) == 31


def test_sys_e2e_search_and_category_filter_data_contracts(live_system):
    base_url, make_session, _ = live_system
    client = make_session()
    assert (
        client.post(
            f"{base_url}/api/auth/register",
            json={"username": "filter_user", "email": "filter@example.com", "password": "Pass!1"},
        ).status_code
        == 201
    )

    samples = [
        ("UniqueAlpha Python Flask", "Deep dive into AI data pipelines"),
        ("UniqueBeta CSS Grid UI", "Responsive UX web design patterns"),
        ("UniqueGamma Town Parade", "Weekend community festival schedule"),
    ]
    for title, body in samples:
        assert client.post(f"{base_url}/api/news", json={"title": title, "body": body}).status_code == 201

    feed = client.get(f"{base_url}/api/news").json()
    unique_items = [n for n in feed if n["title"].startswith("Unique")]

    tech_items = [
        n for n in unique_items if re.search(r"python|sql|flask|ai|data|tech", f"{n['title']} {n['body']}", re.I)
    ]
    design_items = [
        n for n in unique_items if re.search(r"design|css|web|ui|ux", f"{n['title']} {n['body']}", re.I)
    ]
    search_gamma = [
        n for n in feed if "parade" in n["title"].lower() or "parade" in n["body"].lower()
    ]

    assert [n["title"] for n in tech_items] == ["UniqueAlpha Python Flask"]
    assert [n["title"] for n in design_items] == ["UniqueBeta CSS Grid UI"]
    assert [n["title"] for n in search_gamma] == ["UniqueGamma Town Parade"]


# --- 3. MULTI-USER CONCURRENCY & STRESS TESTING ---


def test_sys_concurrent_multi_user_registration_publishing_and_session_isolation(live_system):
    base_url, make_session, _ = live_system
    worker_count = 6

    def _worker(idx: int):
        s = make_session()
        uname = f"concurrent_user_{idx}"
        reg = s.post(
            f"{base_url}/api/auth/register",
            json={
                "username": uname,
                "email": f"{uname}@example.com",
                "password": f"Secret!{idx}",
                "age": str(20 + idx),
            },
        )
        assert reg.status_code == 201
        me = s.get(f"{base_url}/api/auth/me").json()
        assert me["authenticated"] is True
        assert me["user"]["username"] == uname

        for j in range(2):
            post = s.post(
                f"{base_url}/api/news",
                json={"title": f"Story {idx}-{j}", "body": f"Concurrent body {idx}-{j}"},
            )
            assert post.status_code == 201

        _poll_for_news_item(s, base_url, f"Story {idx}-1", timeout=8.0)
        return me["user"]["id"]

    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        user_ids = list(pool.map(_worker, range(worker_count)))

    assert len(set(user_ids)) == worker_count

    inspector = make_session()
    assert (
        inspector.post(
            f"{base_url}/api/auth/login",
            json={"username": "concurrent_user_0", "password": "Secret!0"},
        ).status_code
        == 200
    )
    users = inspector.get(f"{base_url}/api/users").json()
    news = inspector.get(f"{base_url}/api/news").json()
    assert len(users) == 10 + worker_count
    assert len(news) == 30 + (worker_count * 2)


def test_sys_concurrent_readers_and_writers_feed_consistency(live_system):
    base_url, make_session, _ = live_system

    writer_session = make_session()
    assert (
        writer_session.post(
            f"{base_url}/api/auth/register",
            json={"username": "rw_writer", "email": "writer@example.com", "password": "Pass!1"},
        ).status_code
        == 201
    )

    reader_sessions = []
    for i in range(3):
        rs = make_session()
        assert (
            rs.post(
                f"{base_url}/api/auth/register",
                json={"username": f"rw_reader_{i}", "email": f"r{i}@example.com", "password": "Pass!1"},
            ).status_code
            == 201
        )
        reader_sessions.append(rs)

    def _writer_task():
        for k in range(5):
            assert (
                writer_session.post(
                    f"{base_url}/api/news", json={"title": f"Live Write {k}", "body": "Body"}
                ).status_code
                == 201
            )
            time.sleep(0.02)

    def _reader_task(session: requests.Session):
        for _ in range(10):
            r_news = session.get(f"{base_url}/api/news")
            r_users = session.get(f"{base_url}/api/users")
            assert r_news.status_code == 200
            assert r_users.status_code == 200
            assert isinstance(r_news.json(), list)
            assert isinstance(r_users.json(), list)
            time.sleep(0.01)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(_writer_task)] + [
            pool.submit(_reader_task, rs) for rs in reader_sessions
        ]
        for fut in futures:
            fut.result()

    final_news = writer_session.get(f"{base_url}/api/news").json()
    assert len(final_news) == 35


# --- 4. NON-FUNCTIONAL PERFORMANCE & ASYNC RESPONSIVENESS ---


def test_sys_performance_non_blocking_publish_and_endpoint_latency_sla(live_system):
    base_url, make_session, state = live_system

    def _slow_urlopen(req, timeout=30):
        time.sleep(0.30)
        return _make_fake_http_response(b"SLOW_IMAGE_OK")

    state["urlopen"] = _slow_urlopen
    client = make_session()

    t0 = time.perf_counter()
    login_page = client.get(f"{base_url}/login")
    login_page_elapsed = time.perf_counter() - t0
    assert login_page.status_code == 200
    assert login_page_elapsed < 1.0

    reg = client.post(
        f"{base_url}/api/auth/register",
        json={"username": "perf_user", "email": "perf@example.com", "password": "Pass!1"},
    )
    assert reg.status_code == 201
    assert client.post(f"{base_url}/api/auth/logout").status_code == 200

    for label, fn in (
        ("login", lambda: client.post(f"{base_url}/api/auth/login", json={"username": "perf_user", "password": "Pass!1"})),
        ("home", lambda: client.get(f"{base_url}/")),
        ("users", lambda: client.get(f"{base_url}/api/users")),
        ("news", lambda: client.get(f"{base_url}/api/news")),
    ):
        start = time.perf_counter()
        resp = fn()
        elapsed = time.perf_counter() - start
        assert resp.status_code == 200, f"{label} returned {resp.status_code}"
        assert elapsed < 1.0, f"{label} exceeded 1.0s SLA: {elapsed:.3f}s"

    # Publish must return asynchronously well before the 0.30s external image fetch completes
    pub_start = time.perf_counter()
    pub_resp = client.post(
        f"{base_url}/api/news", json={"title": "Async Latency Test", "body": "Non-blocking check"}
    )
    pub_elapsed = time.perf_counter() - pub_start
    assert pub_resp.status_code == 201
    assert pub_elapsed < 0.25, f"POST /api/news blocked on image fetch: {pub_elapsed:.3f}s"

    populated = _poll_for_news_item(client, base_url, "Async Latency Test", timeout=5.0)
    assert client.get(f"{base_url}{populated['image_url']}").content == b"SLOW_IMAGE_OK"


# --- 5. RELIABILITY, FAULT TOLERANCE & RECOVERY ---


def test_sys_reliability_ai_image_provider_fallback_and_total_outage_resilience(live_system):
    base_url, make_session, state = live_system
    client = make_session()
    assert (
        client.post(
            f"{base_url}/api/auth/register",
            json={"username": "resilient_user", "email": "res@example.com", "password": "Pass!1"},
        ).status_code
        == 201
    )

    # 1. Primary model (flux) fails -> fallback model (turbo) succeeds
    def _flux_fails_turbo_ok(req, timeout=30):
        if "model=flux" in req.full_url:
            raise RuntimeError("flux 503")
        return _make_fake_http_response(b"TURBO_RECOVERED")

    state["urlopen"] = _flux_fails_turbo_ok
    assert client.post(f"{base_url}/api/news", json={"title": "Fallback Story", "body": "Body"}).status_code == 201
    fallback_item = _poll_for_news_item(client, base_url, "Fallback Story")
    assert client.get(f"{base_url}{fallback_item['image_url']}").content == b"TURBO_RECOVERED"

    # 2. Both models fail -> story remains readable with image_url=None
    def _both_fail(req, timeout=30):
        raise RuntimeError("upstream down")

    state["urlopen"] = _both_fail
    assert client.post(f"{base_url}/api/news", json={"title": "Outage Story", "body": "Body"}).status_code == 201
    for t in list(state["spawned_threads"]):
        t.join(timeout=5)
    outage_item = next(
        n for n in client.get(f"{base_url}/api/news").json() if n["title"] == "Outage Story"
    )
    assert outage_item["image_url"] is None

    # 3. Provider recovers -> next story receives image normally
    state["urlopen"] = lambda req, timeout=30: _make_fake_http_response(b"RECOVERED_OK")
    assert client.post(f"{base_url}/api/news", json={"title": "Recovered Story", "body": "Body"}).status_code == 201
    recovered_item = _poll_for_news_item(client, base_url, "Recovered Story")
    assert client.get(f"{base_url}{recovered_item['image_url']}").content == b"RECOVERED_OK"


def test_sys_reliability_database_outage_and_server_recovery(live_system):
    base_url, make_session, _ = live_system
    client = make_session()
    assert (
        client.post(
            f"{base_url}/api/auth/register",
            json={"username": "db_survivor", "email": "surv@example.com", "password": "Pass!1"},
        ).status_code
        == 201
    )
    assert (
        client.post(
            f"{base_url}/api/news", json={"title": "Pre-Outage Story", "body": "Committed"}
        ).status_code
        == 201
    )

    with patch.object(app_module, "get_db_connection", return_value=None):
        login_outage = client.post(
            f"{base_url}/api/auth/login",
            json={"username": "db_survivor", "password": "Pass!1"},
        )
        assert login_outage.status_code == 500
        assert login_outage.json() == {"error": "Database connection failed"}

        protected_outage = client.get(f"{base_url}/api/news", allow_redirects=False)
        assert protected_outage.status_code == 302
        assert "/login" in protected_outage.headers["Location"]

    # After DB recovers, server resumes handling requests and preserves prior state
    assert (
        client.post(
            f"{base_url}/api/auth/login",
            json={"username": "db_survivor", "password": "Pass!1"},
        ).status_code
        == 200
    )
    titles = {n["title"] for n in client.get(f"{base_url}/api/news").json()}
    assert "Pre-Outage Story" in titles


# --- 6. HTTP PROTOCOL COMPLIANCE & OPTIONAL LIVE MYSQL SYSTEM TEST ---


def test_sys_http_protocol_headers_cookies_methods_and_404_handling(live_system):
    base_url, make_session, _ = live_system
    client = make_session()

    login_html = client.get(f"{base_url}/login")
    assert login_html.status_code == 200
    assert "text/html" in login_html.headers["Content-Type"]

    me = client.get(f"{base_url}/api/auth/me")
    assert me.status_code == 200
    assert "application/json" in me.headers["Content-Type"]

    reg = client.post(
        f"{base_url}/api/auth/register",
        json={"username": "proto_user", "email": "proto@example.com", "password": "Pass!1"},
    )
    assert reg.status_code == 201
    assert "httponly" in reg.headers.get("Set-Cookie", "").lower()

    method_err = client.get(f"{base_url}/api/auth/login")
    assert method_err.status_code == 405
    assert "POST" in method_err.headers.get("Allow", "")

    assert client.get(f"{base_url}/non-existent-page").status_code == 404
    assert client.get(f"{base_url}/static/news_images/does_not_exist.jpg").status_code == 404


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


def test_sys_live_mysql_end_to_end_server_journey(tmp_path, monkeypatch):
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

    spawned_threads: list[threading.Thread] = []
    real_thread_cls = threading.Thread

    def _tracked_thread(*args, **kwargs):
        t = real_thread_cls(*args, **kwargs)
        spawned_threads.append(t)
        return t

    session = requests.Session()
    session.trust_env = False

    try:
        database_setup.init_db(db_name=TEST_DB_NAME, seed=True)
        with (
            patch.object(app_module.threading, "Thread", side_effect=_tracked_thread),
            patch.object(
                app_module.urllib.request,
                "urlopen",
                side_effect=lambda *a, **kw: _make_fake_http_response(b"MYSQL_JPEG"),
            ),
        ):
            base_url, use_wsgi, server, server_thread = _start_http_or_wsgi_server(app_module.app)
            if use_wsgi:
                session.mount(base_url, _WSGIHTTPAdapter(app_module.app.wsgi_app))
            try:
                reg = session.post(
                    f"{base_url}/api/auth/register",
                    json={
                        "username": "mysql_sys_user",
                        "email": "mysql_sys@example.com",
                        "password": "MySQLPass!1",
                        "gender": "Male",
                        "age": "",
                    },
                )
                assert reg.status_code == 201
                uid = reg.json()["user"]["id"]

                assert (
                    session.post(
                        f"{base_url}/api/news",
                        json={"title": "MySQL System Story", "body": "End to end"},
                    ).status_code
                    == 201
                )
                item = _poll_for_news_item(session, base_url, "MySQL System Story")
                assert session.get(f"{base_url}{item['image_url']}").content == b"MYSQL_JPEG"

                nid = item["news_id"]
                assert (
                    session.put(
                        f"{base_url}/api/news/{nid}",
                        json={"title": "MySQL System Edited", "body": "Updated"},
                    ).status_code
                    == 200
                )
                assert session.delete(f"{base_url}/api/users/{uid}").status_code == 200
                assert session.get(f"{base_url}/", allow_redirects=False).status_code == 302
            finally:
                for t in spawned_threads:
                    t.join(timeout=5)
                if server is not None:
                    server.shutdown()
                    server.server_close()
                if server_thread is not None:
                    server_thread.join(timeout=5)
    finally:
        session.close()
        _drop_mysql_test_db()
