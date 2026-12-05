import os
import sys
from unittest.mock import MagicMock, patch

import mysql.connector
import pytest

# Ensure imports resolve to this repository even when pytest runs from a parent folder.
REPO_DIR = os.path.dirname(os.path.abspath(__file__))
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

import app as app_module  # noqa: E402

TEST_DB_NAME = "news_blog_test_db"


# --- STATEFUL IN-MEMORY SQL BACKEND ---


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


@pytest.fixture
def stateful_client():
    """Provide a Flask test client wired to a fresh in-memory database."""
    db = InMemoryDatabase()
    app_module.app.config["TESTING"] = True
    mock_thread = MagicMock()

    with (
        patch.object(
            app_module, "get_db_connection", side_effect=lambda: InMemoryConnection(db)
        ),
        patch.object(app_module.threading, "Thread", return_value=mock_thread),
        app_module.app.test_client() as test_client,
    ):
        yield test_client, db


def test_stateful_full_user_and_news_lifecycle(stateful_client):
    client, _ = stateful_client

    reg_resp = client.post(
        "/api/auth/register",
        json={
            "username": "alice",
            "email": "alice@example.com",
            "password": "secret",
            "age": 24,
            "contact_number": "555-0101",
        },
    )
    assert reg_resp.status_code == 201
    alice_id = reg_resp.get_json()["user"]["id"]

    me_resp = client.get("/api/auth/me")
    assert me_resp.get_json() == {
        "authenticated": True,
        "user": {"id": alice_id, "username": "alice"},
    }

    create_resp = client.post(
        "/api/news", json={"title": "First Story", "body": "Initial body content"}
    )
    assert create_resp.status_code == 201

    news_resp = client.get("/api/news")
    assert news_resp.status_code == 200
    articles = news_resp.get_json()
    assert len(articles) == 1
    assert articles[0]["title"] == "First Story"
    assert articles[0]["username"] == "alice"
    news_id = articles[0]["news_id"]

    user_news_resp = client.get(f"/api/users/{alice_id}/news")
    assert user_news_resp.status_code == 200
    assert len(user_news_resp.get_json()) == 1

    update_resp = client.put(
        f"/api/news/{news_id}",
        json={"title": "Updated Story", "body": "Edited body content"},
    )
    assert update_resp.status_code == 200
    assert client.get("/api/news").get_json()[0]["title"] == "Updated Story"

    del_resp = client.delete(f"/api/news/{news_id}")
    assert del_resp.status_code == 200
    assert client.get("/api/news").get_json() == []


def test_stateful_multi_user_isolation(stateful_client):
    client, _ = stateful_client

    alice_id = client.post(
        "/api/auth/register",
        json={"username": "alice", "email": "alice@example.com", "password": "pw1"},
    ).get_json()["user"]["id"]
    assert client.post("/api/news", json={"title": "Alice Post", "body": "Body"}).status_code == 201
    alice_news_id = client.get("/api/news").get_json()[0]["news_id"]
    client.post("/api/auth/logout")

    bob_reg = client.post(
        "/api/auth/register",
        json={"username": "bob", "email": "bob@example.com", "password": "pw2"},
    )
    assert bob_reg.status_code == 201

    assert (
        client.put(
            f"/api/users/{alice_id}",
            json={"username": "hijack", "email": "x@y.com", "age": 30, "contact_number": "0"},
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

    # Verify Alice's article was left untouched.
    news_list = client.get("/api/news").get_json()
    assert len(news_list) == 1
    assert news_list[0]["title"] == "Alice Post"


def test_stateful_user_self_deletion_cascades_news_and_logs_out(stateful_client):
    client, _ = stateful_client

    alice_id = client.post(
        "/api/auth/register",
        json={"username": "alice", "email": "alice@example.com", "password": "pw1"},
    ).get_json()["user"]["id"]
    client.post("/api/news", json={"title": "Post 1", "body": "Body 1"})
    client.post("/api/news", json={"title": "Post 2", "body": "Body 2"})

    upd_user = client.put(
        f"/api/users/{alice_id}",
        json={
            "username": "alice_renamed",
            "email": "alice_new@example.com",
            "age": 27,
            "contact_number": "555-9999",
        },
    )
    assert upd_user.status_code == 200
    assert client.get("/api/users").get_json()[0]["username"] == "alice_renamed"

    del_user = client.delete(f"/api/users/{alice_id}")
    assert del_user.status_code == 200
    assert client.get("/api/auth/me").get_json() == {"authenticated": False}

    # Register another user to query protected endpoints and verify ON DELETE CASCADE.
    client.post(
        "/api/auth/register",
        json={"username": "bob", "email": "bob@example.com", "password": "pw2"},
    )
    assert client.get("/api/news").get_json() == []
    users = client.get("/api/users").get_json()
    assert [u["username"] for u in users] == ["bob"]


def test_stateful_auth_session_lifecycle(stateful_client):
    client, _ = stateful_client

    assert (
        client.post(
            "/api/auth/register",
            json={"username": "carol", "email": "carol@example.com", "password": "my-password"},
        ).status_code
        == 201
    )
    assert client.get("/api/auth/me").get_json()["authenticated"] is True

    assert client.post("/api/auth/logout").status_code == 200
    assert client.get("/api/auth/me").get_json() == {"authenticated": False}

    bad_login = client.post(
        "/api/auth/login", json={"username": "carol", "password": "wrong-password"}
    )
    assert bad_login.status_code == 401

    good_login = client.post(
        "/api/auth/login", json={"username": "carol", "password": "my-password"}
    )
    assert good_login.status_code == 200
    assert client.get("/api/auth/me").get_json()["authenticated"] is True


# --- DEDICATED MYSQL TEST DATABASE INTEGRATION (news_blog_test_db) ---


def _mysql_server_available() -> bool:
    """Return True only if MySQL is reachable with the configured credentials."""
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


@pytest.fixture
def mysql_test_db(monkeypatch):
    """Create a dedicated news_blog_test_db schema and drop it on teardown."""
    if not _mysql_server_available():
        pytest.skip("MySQL server on localhost:3307 is not running")

    server_cfg = {
        k: app_module.DB_CONFIG[k] for k in ("host", "user", "password", "port")
    }
    conn = mysql.connector.connect(**server_cfg)
    cursor = conn.cursor()
    cursor.execute(f"DROP DATABASE IF EXISTS {TEST_DB_NAME}")
    cursor.execute(f"CREATE DATABASE {TEST_DB_NAME}")
    cursor.execute(f"USE {TEST_DB_NAME}")
    cursor.execute(
        """
        CREATE TABLE users (
            user_id INT AUTO_INCREMENT PRIMARY KEY,
            username VARCHAR(255) NOT NULL,
            email VARCHAR(255) NOT NULL,
            password_hash VARCHAR(255),
            age INT,
            contact_number VARCHAR(20)
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE news (
            news_id INT AUTO_INCREMENT PRIMARY KEY,
            title VARCHAR(255) NOT NULL,
            body TEXT NOT NULL,
            image_url VARCHAR(500),
            user_id INT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
        )
        """
    )
    conn.commit()
    cursor.close()
    conn.close()

    monkeypatch.setitem(app_module.DB_CONFIG, "database", TEST_DB_NAME)
    app_module.app.config["TESTING"] = True

    try:
        with (
            patch.object(app_module.threading, "Thread", return_value=MagicMock()),
            app_module.app.test_client() as test_client,
        ):
            yield test_client
    finally:
        cleanup_conn = mysql.connector.connect(**server_cfg)
        cleanup_cursor = cleanup_conn.cursor()
        cleanup_cursor.execute(f"DROP DATABASE IF EXISTS {TEST_DB_NAME}")
        cleanup_conn.commit()
        cleanup_cursor.close()
        cleanup_conn.close()


def test_mysql_register_login_and_crud_lifecycle(mysql_test_db):
    client = mysql_test_db

    reg = client.post(
        "/api/auth/register",
        json={
            "username": "real_user",
            "email": "real@example.com",
            "password": "real-password",
            "age": 22,
            "contact_number": "555-7777",
        },
    )
    assert reg.status_code == 201
    uid = reg.get_json()["user"]["id"]

    assert client.post("/api/auth/logout").status_code == 200
    assert (
        client.post(
            "/api/auth/login",
            json={"username": "real_user", "password": "real-password"},
        ).status_code
        == 200
    )

    assert client.post("/api/news", json={"title": "Real SQL", "body": "Stored in MySQL"}).status_code == 201
    items = client.get("/api/news").get_json()
    assert len(items) == 1
    nid = items[0]["news_id"]

    assert client.put(f"/api/news/{nid}", json={"title": "Edited SQL", "body": "Updated"}).status_code == 200
    assert client.get(f"/api/users/{uid}/news").get_json()[0]["title"] == "Edited SQL"
    assert client.delete(f"/api/news/{nid}").status_code == 200
    assert client.get("/api/news").get_json() == []


def test_mysql_cascade_delete_removes_user_news(mysql_test_db):
    client = mysql_test_db

    uid = client.post(
        "/api/auth/register",
        json={"username": "cascade_user", "email": "cascade@example.com", "password": "pw"},
    ).get_json()["user"]["id"]
    client.post("/api/news", json={"title": "Cascade 1", "body": "B1"})
    client.post("/api/news", json={"title": "Cascade 2", "body": "B2"})

    assert client.delete(f"/api/users/{uid}").status_code == 200
    assert client.get("/api/auth/me").get_json() == {"authenticated": False}

    client.post(
        "/api/auth/register",
        json={"username": "observer", "email": "obs@example.com", "password": "pw2"},
    )
    assert client.get("/api/news").get_json() == []
