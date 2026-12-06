import os
import re
import sqlite3
import sys
import threading
import time
from unittest.mock import MagicMock, patch

import mysql.connector
import pytest
from werkzeug.security import check_password_hash

REPO_DIR = os.path.dirname(os.path.abspath(__file__))
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

import app as app_module  # noqa: E402
import database_setup  # noqa: E402

TEST_DB_NAME = "news_blog_test_db"


# --- IN-MEMORY SQL ADAPTER (SHARED WITH TEST_SECURITY.PY) ---


class InMemoryDatabase:
    """In-memory relational store mimicking users/news tables and ON DELETE CASCADE."""

    def __init__(self):
        self.users = []
        self.news = []
        self._next_user_id = 1
        self._next_news_id = 1
        self._next_ts = 1


class InMemoryCursor:
    """Subset of MySQL cursor supporting queries issued by app.py."""

    def __init__(self, db: InMemoryDatabase, dictionary: bool = False):
        self.db = db
        self.dictionary = dictionary
        self.lastrowid = None
        self._results = []

    def _row(self, record: dict, columns: list[str] | None = None):
        if columns is not None:
            record = {col: record[col] for col in columns}
        return dict(record) if self.dictionary else tuple(record.values())

    def execute(self, query: str, params=()):
        sql = " ".join(query.strip().split())
        self._results = []

        if sql.startswith("SELECT * FROM users WHERE user_id = %s"):
            uid = int(params[0])
            self._results = [self._row(u) for u in self.db.users if u["user_id"] == uid]
        elif sql.startswith("SELECT user_id FROM users WHERE username = %s OR email = %s"):
            uname, email = params
            self._results = [
                self._row(u, ["user_id"])
                for u in self.db.users
                if u["username"] == uname or u["email"] == email
            ]
        elif sql.startswith("SELECT * FROM users WHERE username = %s"):
            uname = params[0]
            self._results = [self._row(u) for u in self.db.users if u["username"] == uname]
        elif sql.startswith("SELECT user_id, username, email, age, contact_number FROM users"):
            cols = ["user_id", "username", "email", "age", "contact_number"]
            ordered = sorted(self.db.users, key=lambda u: u["user_id"], reverse=True)
            self._results = [self._row(u, cols) for u in ordered]
        elif sql.startswith("INSERT INTO users (username, email, password_hash, age, contact_number)"):
            uid = self.db._next_user_id
            self.db._next_user_id += 1
            self.db.users.append(
                {
                    "user_id": uid,
                    "username": params[0],
                    "email": params[1],
                    "password_hash": params[2],
                    "age": params[3],
                    "contact_number": params[4],
                }
            )
            self.lastrowid = uid
        elif sql.startswith("INSERT INTO users (username, email, age, contact_number)"):
            uid = self.db._next_user_id
            self.db._next_user_id += 1
            self.db.users.append(
                {
                    "user_id": uid,
                    "username": params[0],
                    "email": params[1],
                    "password_hash": None,
                    "age": params[2],
                    "contact_number": params[3],
                }
            )
            self.lastrowid = uid
        elif sql.startswith("UPDATE users SET username=%s, email=%s, age=%s, contact_number=%s WHERE user_id=%s"):
            uid = int(params[4])
            for u in self.db.users:
                if u["user_id"] == uid:
                    u["username"], u["email"], u["age"], u["contact_number"] = params[:4]
        elif sql.startswith("DELETE FROM users WHERE user_id = %s"):
            uid = int(params[0])
            self.db.users = [u for u in self.db.users if u["user_id"] != uid]
            # Simulate ON DELETE CASCADE on news.user_id
            self.db.news = [n for n in self.db.news if n["user_id"] != uid]
        elif sql.startswith("SELECT news.*, users.username FROM news JOIN users"):
            users_by_id = {u["user_id"]: u["username"] for u in self.db.users}
            joined = [
                {**n, "username": users_by_id[n["user_id"]]}
                for n in self.db.news
                if n["user_id"] in users_by_id
            ]
            joined.sort(key=lambda n: n["created_at"], reverse=True)
            self._results = [self._row(r) for r in joined]
        elif sql.startswith("INSERT INTO news (title, body, user_id)"):
            nid = self.db._next_news_id
            self.db._next_news_id += 1
            ts = self.db._next_ts
            self.db._next_ts += 1
            self.db.news.append(
                {
                    "news_id": nid,
                    "title": params[0],
                    "body": params[1],
                    "image_url": None,
                    "user_id": int(params[2]),
                    "created_at": ts,
                }
            )
            self.lastrowid = nid
        elif sql.startswith("SELECT user_id FROM news WHERE news_id = %s"):
            nid = int(params[0])
            self._results = [
                self._row(n, ["user_id"]) for n in self.db.news if n["news_id"] == nid
            ]
        elif sql.startswith("UPDATE news SET title=%s, body=%s WHERE news_id=%s"):
            nid = int(params[2])
            for n in self.db.news:
                if n["news_id"] == nid:
                    n["title"], n["body"] = params[0], params[1]
        elif sql.startswith("DELETE FROM news WHERE news_id=%s"):
            nid = int(params[0])
            self.db.news = [n for n in self.db.news if n["news_id"] != nid]
        elif sql.startswith("SELECT * FROM news WHERE user_id = %s ORDER BY created_at DESC"):
            uid = int(params[0])
            items = [n for n in self.db.news if n["user_id"] == uid]
            items.sort(key=lambda n: n["created_at"], reverse=True)
            self._results = [self._row(n) for n in items]
        else:
            raise AssertionError(f"Unhandled SQL query in InMemoryCursor: {sql}")

    def fetchone(self):
        return self._results[0] if self._results else None

    def fetchall(self):
        return list(self._results)

    def close(self):
        pass


class InMemoryConnection:
    """Minimal MySQL connection wrapper backed by InMemoryDatabase."""

    def __init__(self, db: InMemoryDatabase):
        self.db = db

    def cursor(self, dictionary: bool = False):
        return InMemoryCursor(self.db, dictionary=dictionary)

    def commit(self):
        pass

    def close(self):
        pass


# --- REAL SQLITE RELATIONAL ADAPTER FOR MYSQL INTEGRATION ---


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


class _SQLiteMySQLCursor:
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


class _SQLiteMySQLConnection:
    """MySQL-compatible connection backed by a shared file-based SQLite database."""

    def __init__(self, db_path: str):
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=10.0)
        self._conn.execute("PRAGMA foreign_keys = ON")

    def cursor(self, dictionary: bool = False):
        return _SQLiteMySQLCursor(self._conn, dictionary=dictionary)

    def commit(self):
        self._conn.commit()

    def close(self):
        self._conn.close()


def _init_sqlite_schema(db_path: str):
    """Initialize schema using database_setup.init_db against the SQLite DB path."""
    with patch.object(
        database_setup.mysql.connector,
        "connect",
        side_effect=lambda **kwargs: _SQLiteMySQLConnection(db_path),
    ):
        database_setup.init_db(seed=False)


def _register_user(client, username, email, password, age=25, contact="555-0100", extra=None):
    payload = {
        "username": username,
        "email": email,
        "password": password,
        "age": age,
        "contact_number": contact,
    }
    if extra:
        payload.update(extra)
    return client.post("/api/auth/register", json=payload)


# --- FIXTURES ---


@pytest.fixture
def sqlite_env(tmp_path, monkeypatch):
    """Provide an isolated SQLite relational DB without initializing tables yet."""
    db_path = str(tmp_path / "integration_news.db")
    monkeypatch.setitem(app_module.app.config, "TESTING", True)
    monkeypatch.setitem(app_module.app.config, "PROPAGATE_EXCEPTIONS", False)

    def _connect(**kwargs):
        return _SQLiteMySQLConnection(db_path)

    with (
        patch.object(app_module.mysql.connector, "connect", side_effect=_connect),
        patch.object(database_setup.mysql.connector, "connect", side_effect=_connect),
    ):
        yield db_path


@pytest.fixture
def app_client(sqlite_env):
    """Provide a Flask test client backed by a freshly initialized relational SQLite schema."""
    _init_sqlite_schema(sqlite_env)
    with (
        patch.object(app_module.threading, "Thread", return_value=MagicMock()),
        app_module.app.test_client() as client,
    ):
        yield client, sqlite_env


@pytest.fixture
def live_thread_env(sqlite_env, tmp_path, monkeypatch):
    """Provide a Flask test client that runs real background threads in an isolated tmp_path."""
    _init_sqlite_schema(sqlite_env)
    monkeypatch.setattr(app_module.app, "root_path", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    spawned_threads: list[threading.Thread] = []
    real_thread_cls = threading.Thread

    def _tracked_thread(*args, **kwargs):
        t = real_thread_cls(*args, **kwargs)
        spawned_threads.append(t)
        return t

    with (
        patch.object(app_module.threading, "Thread", side_effect=_tracked_thread),
        app_module.app.test_client() as client,
    ):
        yield client, sqlite_env, tmp_path, spawned_threads
        for t in spawned_threads:
            t.join(timeout=5)


# --- A. DATABASE_SETUP.PY <-> APP.PY SCHEMA & SEED INTEGRATION ---


def test_init_db_schema_and_seed_integrates_with_app_api(sqlite_env):
    database_setup.init_db()

    with (
        patch.object(app_module.threading, "Thread", return_value=MagicMock()),
        app_module.app.test_client() as client,
    ):
        reg_resp = _register_user(client, "alice", "alice@example.com", "StrongPass!1")
        assert reg_resp.status_code == 201

        users = client.get("/api/users").get_json()
        assert len(users) == 11
        assert users[0]["username"] == "alice"

        all_news = client.get("/api/news").get_json()
        assert len(all_news) == 30
        assert all("username" in item and item["image_url"] is None for item in all_news)

        seeded_user = next(u for u in users if u["username"] == "User_1")
        seeded_user_news = client.get(f"/api/users/{seeded_user['user_id']}/news").get_json()
        assert len(seeded_user_news) == 3


def test_init_db_seeded_passwordless_users_blocked_from_login(sqlite_env):
    database_setup.init_db()

    with app_module.app.test_client() as client:
        for candidate in ("", "password", "1234", "User_1"):
            resp = client.post(
                "/api/auth/login", json={"username": "User_1", "password": candidate}
            )
            assert resp.status_code == 401
            assert resp.get_json() == {"error": "Invalid username or password"}
            assert client.get("/api/auth/me").get_json() == {"authenticated": False}


def test_init_db_reinitialization_is_idempotent_and_preserves_app_data(sqlite_env):
    database_setup.init_db()

    with (
        patch.object(app_module.threading, "Thread", return_value=MagicMock()),
        app_module.app.test_client() as client,
    ):
        assert _register_user(client, "alice", "alice@example.com", "Pass!1").status_code == 201
        assert client.post("/api/news", json={"title": "Keep Me", "body": "Body"}).status_code == 201

        database_setup.init_db()

        users = client.get("/api/users").get_json()
        news = client.get("/api/news").get_json()
        assert len(users) == 11
        assert len(news) == 31
        assert any(n["title"] == "Keep Me" and n["username"] == "alice" for n in news)


# --- B. VIEW ROUTES <-> REAL JINJA TEMPLATES <-> SESSION INTEGRATION ---


def test_view_routes_render_real_templates_across_auth_session_lifecycle(app_client):
    client, _ = app_client

    anon_home = client.get("/")
    assert anon_home.status_code == 302
    assert "/login" in anon_home.headers["Location"]

    login_page = client.get("/login")
    assert login_page.status_code == 200
    login_html = login_page.get_data(as_text=True)
    assert 'id="loginForm"' in login_html
    assert 'id="registerForm"' in login_html

    reg = _register_user(client, "template_user", "tmpl@example.com", "Pass!1")
    assert reg.status_code == 201
    uid = reg.get_json()["user"]["id"]

    auth_login_page = client.get("/login")
    assert auth_login_page.status_code == 302
    assert auth_login_page.headers["Location"].endswith("/")

    auth_home = client.get("/")
    assert auth_home.status_code == 200
    index_html = auth_home.get_data(as_text=True)
    assert "template_user" in index_html
    assert f"openUserModal({uid})" in index_html
    assert 'id="newsFeed"' in index_html

    assert client.post("/api/auth/logout").status_code == 200
    post_logout_home = client.get("/")
    assert post_logout_home.status_code == 302
    assert "/login" in post_logout_home.headers["Location"]


def test_index_template_renders_updated_username_from_db_after_profile_edit(app_client):
    client, _ = app_client
    uid = _register_user(client, "old_name", "name@example.com", "Pass!1").get_json()["user"]["id"]

    upd = client.put(
        f"/api/users/{uid}",
        json={
            "username": "new_name",
            "email": "name@example.com",
            "age": "28",
            "contact_number": "555-1212",
        },
    )
    assert upd.status_code == 200

    home_html = client.get("/").get_data(as_text=True)
    assert "new_name" in home_html
    assert "old_name" not in home_html


# --- C. FRONTEND FORM PAYLOAD CONTRACT <-> AUTH & PROFILE API <-> SQL ---


def test_frontend_register_payload_with_gender_and_blank_age_persists_sql(app_client):
    client, db_path = app_client

    reg_blank = _register_user(
        client,
        "alice_blank",
        "alice_blank@example.com",
        "Pass!123",
        age="",
        contact="555-0142",
        extra={"gender": "Female"},
    )
    assert reg_blank.status_code == 201
    alice_id = reg_blank.get_json()["user"]["id"]
    assert client.post("/api/auth/logout").status_code == 200

    reg_str = _register_user(
        client,
        "bob_str",
        "bob_str@example.com",
        "Pass!456",
        age="24",
        contact="555-0199",
        extra={"gender": "Male"},
    )
    assert reg_str.status_code == 201
    bob_id = reg_str.get_json()["user"]["id"]

    users = client.get("/api/users").get_json()
    alice_row = next(u for u in users if u["user_id"] == alice_id)
    bob_row = next(u for u in users if u["user_id"] == bob_id)
    assert alice_row["age"] is None
    assert bob_row["age"] == 24

    conn = _SQLiteMySQLConnection(db_path)
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT password_hash FROM users WHERE user_id = %s", (alice_id,))
    stored = cursor.fetchone()
    cursor.close()
    conn.close()
    assert stored["password_hash"] != "Pass!123"
    assert check_password_hash(stored["password_hash"], "Pass!123")


def test_frontend_profile_update_reflects_in_login_and_joined_news_feed(app_client):
    client, _ = app_client
    alice_id = _register_user(
        client, "alice", "alice@example.com", "Pass!1", age="20"
    ).get_json()["user"]["id"]
    assert client.post("/api/news", json={"title": "Headline", "body": "Story"}).status_code == 201

    upd = client.put(
        f"/api/users/{alice_id}",
        json={
            "username": "alice_v2",
            "email": "alice2@example.com",
            "age": "",
            "contact_number": "555-8888",
        },
    )
    assert upd.status_code == 200

    feed = client.get("/api/news").get_json()
    assert len(feed) == 1
    assert feed[0]["username"] == "alice_v2"
    users = client.get("/api/users").get_json()
    assert users[0]["age"] is None

    assert client.post("/api/auth/logout").status_code == 200
    assert (
        client.post("/api/auth/login", json={"username": "alice", "password": "Pass!1"}).status_code
        == 401
    )
    assert (
        client.post("/api/auth/login", json={"username": "alice_v2", "password": "Pass!1"}).status_code
        == 200
    )


def test_account_switch_flow_transitions_session_and_ownership(app_client):
    client, _ = app_client
    alice_id = _register_user(client, "alice", "alice@example.com", "Pass!1").get_json()["user"]["id"]
    assert client.post("/api/news", json={"title": "Alice News", "body": "Body"}).status_code == 201
    alice_news_id = client.get("/api/news").get_json()[0]["news_id"]
    assert client.post("/api/auth/logout").status_code == 200

    bob_id = _register_user(client, "bob", "bob@example.com", "Pass!2").get_json()["user"]["id"]
    assert client.post("/api/news", json={"title": "Bob News", "body": "Body"}).status_code == 201
    bob_news_id = client.get(f"/api/users/{bob_id}/news").get_json()[0]["news_id"]
    assert client.post("/api/auth/logout").status_code == 200

    assert (
        client.post("/api/auth/login", json={"username": "alice", "password": "Pass!1"}).status_code
        == 200
    )
    # Direct switch while logged in (matching #switchUserForm in index.html)
    assert (
        client.post("/api/auth/login", json={"username": "bob", "password": "Pass!2"}).status_code
        == 200
    )
    assert client.get("/api/auth/me").get_json() == {
        "authenticated": True,
        "user": {"id": bob_id, "username": "bob"},
    }

    assert (
        client.put(
            f"/api/news/{alice_news_id}", json={"title": "Tamper", "body": "Fail"}
        ).status_code
        == 403
    )
    assert (
        client.put(
            f"/api/users/{alice_id}",
            json={"username": "x", "email": "x@y.com", "age": 20, "contact_number": "0"},
        ).status_code
        == 403
    )
    assert (
        client.put(
            f"/api/news/{bob_news_id}", json={"title": "Bob Updated", "body": "Valid"}
        ).status_code
        == 200
    )


# --- D. POST /API/NEWS <-> BACKGROUND THREAD <-> FILESYSTEM + STATIC ROUTE + DB ---


def test_create_news_background_thread_generates_image_updates_db_and_serves_static(live_thread_env):
    client, _, tmp_path, spawned_threads = live_thread_env
    uid = _register_user(client, "alice", "alice@example.com", "Pass!1").get_json()["user"]["id"]

    fake_response = MagicMock()
    fake_response.__enter__.return_value = fake_response
    fake_response.__exit__.return_value = False
    fake_response.read.return_value = b"\xff\xd8\xff\xe0FAKE_JPEG_DATA"

    with patch.object(app_module.urllib.request, "urlopen", return_value=fake_response):
        create_resp = client.post(
            "/api/news", json={"title": "AI Launch", "body": "Async image generation test."}
        )
        assert create_resp.status_code == 201
        assert len(spawned_threads) == 1
        spawned_threads[0].join(timeout=5)
        assert not spawned_threads[0].is_alive()

    all_news = client.get("/api/news").get_json()
    assert len(all_news) == 1
    news_id = all_news[0]["news_id"]
    expected_url = f"/static/news_images/news_{news_id}.jpg"
    assert all_news[0]["image_url"] == expected_url

    user_news = client.get(f"/api/users/{uid}/news").get_json()
    assert user_news[0]["image_url"] == expected_url

    img_file = tmp_path / "static" / "news_images" / f"news_{news_id}.jpg"
    assert img_file.exists()
    assert img_file.read_bytes() == b"\xff\xd8\xff\xe0FAKE_JPEG_DATA"

    static_resp = client.get(expected_url)
    assert static_resp.status_code == 200
    assert static_resp.data == b"\xff\xd8\xff\xe0FAKE_JPEG_DATA"


def test_create_news_background_thread_falls_back_to_turbo_and_logs_flux_error(live_thread_env):
    client, _, tmp_path, spawned_threads = live_thread_env
    assert _register_user(client, "alice", "alice@example.com", "Pass!1").status_code == 201

    turbo_response = MagicMock()
    turbo_response.__enter__.return_value = turbo_response
    turbo_response.__exit__.return_value = False
    turbo_response.read.return_value = b"TURBO_JPEG_BYTES"

    with patch.object(
        app_module.urllib.request,
        "urlopen",
        side_effect=[RuntimeError("flux timeout"), turbo_response],
    ) as mock_open:
        assert client.post("/api/news", json={"title": "Fallback", "body": "Body"}).status_code == 201
        spawned_threads[0].join(timeout=5)
        assert mock_open.call_count == 2

    items = client.get("/api/news").get_json()
    news_id = items[0]["news_id"]
    expected_url = f"/static/news_images/news_{news_id}.jpg"
    assert items[0]["image_url"] == expected_url
    assert client.get(expected_url).data == b"TURBO_JPEG_BYTES"

    log_text = (tmp_path / "debug_log.txt").read_text()
    assert f"[{news_id}] ERROR with flux: flux timeout" in log_text


def test_create_news_background_thread_total_api_failure_preserves_article(live_thread_env):
    client, _, tmp_path, spawned_threads = live_thread_env
    assert _register_user(client, "alice", "alice@example.com", "Pass!1").status_code == 201

    with patch.object(
        app_module.urllib.request,
        "urlopen",
        side_effect=[RuntimeError("flux down"), RuntimeError("turbo down")],
    ):
        assert client.post("/api/news", json={"title": "No Image", "body": "Still saved"}).status_code == 201
        spawned_threads[0].join(timeout=5)

    items = client.get("/api/news").get_json()
    assert len(items) == 1
    assert items[0]["title"] == "No Image"
    assert items[0]["image_url"] is None

    news_id = items[0]["news_id"]
    log_text = (tmp_path / "debug_log.txt").read_text()
    assert f"[{news_id}] ERROR with flux: flux down" in log_text
    assert f"[{news_id}] ERROR with turbo: turbo down" in log_text
    assert not (tmp_path / "static" / "news_images" / f"news_{news_id}.jpg").exists()


# --- E. MULTI-USER ISOLATION, CRUD LIFECYCLE & SQL ON DELETE CASCADE ---


def test_news_crud_lifecycle_and_chronological_sql_ordering(app_client):
    client, _ = app_client
    uid = _register_user(client, "alice", "alice@example.com", "Pass!1").get_json()["user"]["id"]

    assert client.post("/api/news", json={"title": "First", "body": "Body 1"}).status_code == 201
    time.sleep(0.02)
    assert client.post("/api/news", json={"title": "Second", "body": "Body 2"}).status_code == 201

    feed = client.get("/api/news").get_json()
    user_feed = client.get(f"/api/users/{uid}/news").get_json()
    assert [n["title"] for n in feed] == ["Second", "First"]
    assert [n["title"] for n in user_feed] == ["Second", "First"]

    first_id = feed[1]["news_id"]
    assert (
        client.put(
            f"/api/news/{first_id}", json={"title": "First Edited", "body": "Updated 1"}
        ).status_code
        == 200
    )
    assert any(
        n["news_id"] == first_id and n["title"] == "First Edited" and n["body"] == "Updated 1"
        for n in client.get("/api/news").get_json()
    )

    assert client.delete(f"/api/news/{first_id}").status_code == 200
    remaining = client.get("/api/news").get_json()
    assert [n["title"] for n in remaining] == ["Second"]
    assert client.put(f"/api/news/{first_id}", json={"title": "X", "body": "Y"}).status_code == 404
    assert client.delete(f"/api/news/{first_id}").status_code == 404


def test_multi_user_idor_isolation_preserves_sql_rows(app_client):
    client, _ = app_client
    alice_id = _register_user(client, "alice", "alice@example.com", "Pass!1").get_json()["user"]["id"]
    assert client.post("/api/news", json={"title": "Alice Story", "body": "Safe"}).status_code == 201
    alice_news_id = client.get("/api/news").get_json()[0]["news_id"]
    assert client.post("/api/auth/logout").status_code == 200

    assert _register_user(client, "bob", "bob@example.com", "Pass!2").status_code == 201

    assert (
        client.put(
            f"/api/users/{alice_id}",
            json={"username": "hijack", "email": "h@x.com", "age": 30, "contact_number": "0"},
        ).status_code
        == 403
    )
    assert client.delete(f"/api/users/{alice_id}").status_code == 403
    assert (
        client.put(
            f"/api/news/{alice_news_id}", json={"title": "Hijacked", "body": "Nope"}
        ).status_code
        == 403
    )
    assert client.delete(f"/api/news/{alice_news_id}").status_code == 403
    assert client.put("/api/news/9999", json={"title": "X", "body": "Y"}).status_code == 404
    assert client.delete("/api/news/9999").status_code == 404

    users = client.get("/api/users").get_json()
    alice_row = next(u for u in users if u["user_id"] == alice_id)
    assert alice_row["username"] == "alice"
    feed = client.get("/api/news").get_json()
    assert len(feed) == 1
    assert feed[0]["title"] == "Alice Story"


def test_user_self_deletion_triggers_sql_cascade_and_invalidates_stale_cookie(app_client):
    client, _ = app_client
    alice_id = _register_user(client, "alice", "alice@example.com", "Pass!1").get_json()["user"]["id"]
    stale_cookie = client.get_cookie("session").value
    assert client.post("/api/news", json={"title": "Alice 1", "body": "B1"}).status_code == 201
    assert client.post("/api/news", json={"title": "Alice 2", "body": "B2"}).status_code == 201
    assert client.post("/api/auth/logout").status_code == 200

    assert _register_user(client, "bob", "bob@example.com", "Pass!2").status_code == 201
    assert client.post("/api/news", json={"title": "Bob 1", "body": "B3"}).status_code == 201
    assert client.post("/api/auth/logout").status_code == 200

    assert (
        client.post("/api/auth/login", json={"username": "alice", "password": "Pass!1"}).status_code
        == 200
    )
    assert client.delete(f"/api/users/{alice_id}").status_code == 200
    assert client.get("/api/auth/me").get_json() == {"authenticated": False}

    stale_client = app_module.app.test_client()
    stale_client.set_cookie("session", stale_cookie)
    assert stale_client.get("/api/auth/me").get_json() == {"authenticated": False}
    assert stale_client.get("/api/news").status_code == 302

    assert (
        client.post("/api/auth/login", json={"username": "bob", "password": "Pass!2"}).status_code
        == 200
    )
    assert [n["title"] for n in client.get("/api/news").get_json()] == ["Bob 1"]
    assert client.get(f"/api/users/{alice_id}/news").get_json() == []
    assert [u["username"] for u in client.get("/api/users").get_json()] == ["bob"]


# --- F. DATABASE FAULT PROPAGATION & RECOVERY ---


def test_db_connection_outage_mid_workflow_returns_500_and_recovers(app_client):
    client, _ = app_client
    assert _register_user(client, "alice", "alice@example.com", "Pass!1").status_code == 201
    assert client.post("/api/news", json={"title": "Committed", "body": "Safe"}).status_code == 201

    # Route-level DB outage (auth loader succeeds, route connection fails -> 500)
    real_get_db = app_module.get_db_connection
    for method, path, kwargs in (
        ("GET", "/api/news", {}),
        ("POST", "/api/news", {"json": {"title": "Fail", "body": "Outage"}}),
        ("GET", "/api/users", {}),
    ):
        with patch.object(app_module, "get_db_connection", side_effect=[real_get_db(), None]):
            resp = client.open(path, method=method, **kwargs)
            assert resp.status_code == 500
            assert resp.get_json() == {"error": "Database connection failed"}

    # Full DB outage: login returns 500 and @login_required fails closed when load_user cannot query DB
    with patch.object(app_module, "get_db_connection", return_value=None):
        assert (
            client.post("/api/auth/login", json={"username": "alice", "password": "Pass!1"}).status_code
            == 500
        )
        assert client.get("/api/news").status_code == 302

    assert client.post("/api/auth/login", json={"username": "alice", "password": "Pass!1"}).status_code == 200
    items = client.get("/api/news").get_json()
    assert [n["title"] for n in items] == ["Committed"]


def test_sql_execution_error_returns_500_without_partial_writes(app_client):
    client, _ = app_client
    uid = _register_user(client, "alice", "alice@example.com", "Pass!1").get_json()["user"]["id"]
    assert client.post("/api/news", json={"title": "Original", "body": "Body"}).status_code == 201

    failing_cursor = MagicMock()
    failing_cursor.execute.side_effect = mysql.connector.Error("simulated SQL failure")
    failing_conn = MagicMock()
    failing_conn.cursor.return_value = failing_cursor

    real_get_db = app_module.get_db_connection
    with patch.object(
        app_module, "get_db_connection", side_effect=[real_get_db(), failing_conn]
    ):
        err_news = client.post("/api/news", json={"title": "Broken", "body": "Body"})
        assert err_news.status_code == 500
        assert "simulated SQL failure" in err_news.get_json()["error"]
        failing_cursor.close.assert_called_once()
        failing_conn.close.assert_called_once()

    with patch.object(
        app_module, "get_db_connection", side_effect=[real_get_db(), failing_conn]
    ):
        failing_cursor.close.reset_mock()
        failing_conn.close.reset_mock()
        err_user = client.put(
            f"/api/users/{uid}",
            json={"username": "broken", "email": "b@x.com", "age": 22, "contact_number": "0"},
        )
        assert err_user.status_code == 500
        assert "simulated SQL failure" in err_user.get_json()["error"]
        failing_cursor.close.assert_called_once()
        failing_conn.close.assert_called_once()

    assert [n["title"] for n in client.get("/api/news").get_json()] == ["Original"]
    assert client.get("/api/users").get_json()[0]["username"] == "alice"


# --- G. LIVE MYSQL SERVER INTEGRATION (news_blog_test_db ON PORT 3307) ---


def _mysql_server_available() -> bool:
    """Return True only when the configured MySQL server on port 3307 accepts connections."""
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
    except mysql.connector.Error:
        return False


def _drop_mysql_test_db():
    server_cfg = {k: app_module.DB_CONFIG[k] for k in ("host", "user", "password", "port")}
    conn = mysql.connector.connect(**server_cfg)
    cursor = conn.cursor()
    cursor.execute(f"DROP DATABASE IF EXISTS {TEST_DB_NAME}")
    conn.commit()
    cursor.close()
    conn.close()


@pytest.fixture
def mysql_test_env(monkeypatch):
    """Initialize a fresh MySQL test database via database_setup.init_db and drop it on teardown."""
    if not _mysql_server_available():
        pytest.skip("MySQL server on localhost:3307 is not running")

    _drop_mysql_test_db()
    monkeypatch.setitem(app_module.DB_CONFIG, "database", TEST_DB_NAME)
    monkeypatch.setitem(app_module.app.config, "TESTING", True)

    try:
        yield
    finally:
        _drop_mysql_test_db()


def test_mysql_init_db_and_full_app_lifecycle(mysql_test_env):
    database_setup.init_db(db_name=TEST_DB_NAME, seed=True)

    with (
        patch.object(app_module.threading, "Thread", return_value=MagicMock()),
        app_module.app.test_client() as client,
    ):
        reg = _register_user(
            client,
            "mysql_user",
            "mysql@example.com",
            "MySQLPass!1",
            age="",
            extra={"gender": "Male"},
        )
        assert reg.status_code == 201
        uid = reg.get_json()["user"]["id"]

        assert client.post("/api/auth/logout").status_code == 200
        assert (
            client.post(
                "/api/auth/login",
                json={"username": "mysql_user", "password": "MySQLPass!1"},
            ).status_code
            == 200
        )

        assert (
            client.post(
                "/api/news", json={"title": "MySQL Story", "body": "Persisted in MySQL"}
            ).status_code
            == 201
        )
        news = client.get("/api/news").get_json()
        assert len(news) == 31
        created = next(n for n in news if n["user_id"] == uid)
        nid = created["news_id"]

        assert (
            client.put(
                f"/api/news/{nid}", json={"title": "MySQL Edited", "body": "Updated"}
            ).status_code
            == 200
        )
        assert client.get(f"/api/users/{uid}/news").get_json()[0]["title"] == "MySQL Edited"
        assert client.delete(f"/api/news/{nid}").status_code == 200
        assert client.get(f"/api/users/{uid}/news").get_json() == []


def test_mysql_cascade_delete_removes_user_news(mysql_test_env):
    database_setup.init_db(db_name=TEST_DB_NAME, seed=False)

    with (
        patch.object(app_module.threading, "Thread", return_value=MagicMock()),
        app_module.app.test_client() as client,
    ):
        uid = _register_user(
            client, "cascade_user", "cascade@example.com", "Pass!1"
        ).get_json()["user"]["id"]
        assert client.post("/api/news", json={"title": "Cascade 1", "body": "B1"}).status_code == 201
        assert client.post("/api/news", json={"title": "Cascade 2", "body": "B2"}).status_code == 201

        assert client.delete(f"/api/users/{uid}").status_code == 200
        assert client.get("/api/auth/me").get_json() == {"authenticated": False}

        assert (
            _register_user(client, "observer", "obs@example.com", "Pass!2").status_code == 201
        )
        assert client.get("/api/news").get_json() == []
