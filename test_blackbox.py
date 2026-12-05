import os
import sys
from unittest.mock import MagicMock, patch

import jinja2
import pytest

# Ensure imports resolve to the repository directory containing this test file.
REPO_DIR = os.path.dirname(os.path.abspath(__file__))
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

import app as app_module  # noqa: E402


# --- SELF-CONTAINED IN-MEMORY BACKEND FOR STANDALONE BLACK-BOX TESTING ---


class _BlackBoxDatabase:
    """In-memory relational store mimicking MySQL users/news tables and cascade rules."""

    def __init__(self):
        self.users = []
        self.news = []
        self._next_user_id = 1
        self._next_news_id = 1
        self._next_ts = 1


class _BlackBoxCursor:
    """Minimal MySQL cursor supporting the SQL statements issued by app.py."""

    def __init__(self, db: _BlackBoxDatabase, dictionary: bool = False):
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
            raise AssertionError(f"Unhandled SQL query in _BlackBoxCursor: {sql}")

    def fetchone(self):
        return self._results[0] if self._results else None

    def fetchall(self):
        return list(self._results)

    def close(self):
        pass


class _BlackBoxConnection:
    """Minimal DB connection wrapper backed by _BlackBoxDatabase."""

    def __init__(self, db: _BlackBoxDatabase):
        self.db = db

    def cursor(self, dictionary: bool = False):
        return _BlackBoxCursor(self.db, dictionary=dictionary)

    def commit(self):
        pass

    def close(self):
        pass


def _register(client, username, email, password, age=25, contact="555-0100"):
    """Register a user via the public /api/auth/register endpoint."""
    return client.post(
        "/api/auth/register",
        json={
            "username": username,
            "email": email,
            "password": password,
            "age": age,
            "contact_number": contact,
        },
    )


def _create_blackbox_client(monkeypatch, testing: bool, propagate_exceptions: bool | None = None):
    """Build an isolated Flask test client wired to a fresh in-memory backend and local templates."""
    db = _BlackBoxDatabase()
    monkeypatch.setitem(app_module.app.config, "TESTING", testing)
    if propagate_exceptions is not None:
        monkeypatch.setitem(app_module.app.config, "PROPAGATE_EXCEPTIONS", propagate_exceptions)
    monkeypatch.setattr(app_module.app, "jinja_loader", jinja2.FileSystemLoader(REPO_DIR))

    return (
        patch.object(
            app_module, "get_db_connection", side_effect=lambda: _BlackBoxConnection(db)
        ),
        patch.object(app_module.threading, "Thread", return_value=MagicMock()),
    )


@pytest.fixture
def bb_client(monkeypatch):
    """Provide a black-box Flask test client with TESTING enabled."""
    db_patch, thread_patch = _create_blackbox_client(monkeypatch, testing=True)
    with db_patch, thread_patch:
        yield app_module.app.test_client()


@pytest.fixture
def bb_error_client(monkeypatch):
    """Provide a black-box Flask test client that returns HTTP error codes instead of raising."""
    db_patch, thread_patch = _create_blackbox_client(
        monkeypatch, testing=False, propagate_exceptions=False
    )
    with db_patch, thread_patch:
        yield app_module.app.test_client()


# --- 1. EQUIVALENCE PARTITIONING (EP) ---


@pytest.mark.parametrize(
    "payload",
    [
        {
            "username": "alice_full",
            "email": "alice_full@example.com",
            "password": "StrongPassword!1",
            "age": 24,
            "contact_number": "555-0101",
        },
        {
            "username": "bob_min",
            "email": "bob_min@example.com",
            "password": "StrongPassword!2",
        },
    ],
)
def test_ep_register_valid_full_and_minimal_partitions(bb_client, payload):
    resp = bb_client.post("/api/auth/register", json=payload)

    assert resp.status_code == 201
    body = resp.get_json()
    assert body["message"] == "Registered successfully"
    assert body["user"]["username"] == payload["username"]
    assert isinstance(body["user"]["id"], int)

    me_resp = bb_client.get("/api/auth/me").get_json()
    assert me_resp == {
        "authenticated": True,
        "user": {"id": body["user"]["id"], "username": payload["username"]},
    }


@pytest.mark.parametrize(
    "dup_username,dup_email",
    [
        ("alice", "different@example.com"),
        ("different_user", "alice@example.com"),
        ("alice", "alice@example.com"),
    ],
)
def test_ep_register_invalid_duplicate_partitions(bb_client, dup_username, dup_email):
    assert _register(bb_client, "alice", "alice@example.com", "Secret!1").status_code == 201
    assert bb_client.post("/api/auth/logout").status_code == 200

    dup_resp = _register(bb_client, dup_username, dup_email, "OtherSecret!2")
    assert dup_resp.status_code == 400
    assert dup_resp.get_json() == {"error": "Username or Email already exists"}


@pytest.mark.parametrize(
    "payload",
    [
        {"email": "no_user@example.com", "password": "pw"},
        {"username": "no_email", "password": "pw"},
        {"username": "no_pass", "email": "no_pass@example.com"},
        {},
    ],
)
def test_ep_register_invalid_missing_required_field_partitions(bb_error_client, payload):
    resp = bb_error_client.post("/api/auth/register", json=payload)

    assert resp.status_code == 500
    assert bb_error_client.get("/api/auth/me").get_json() == {"authenticated": False}


def test_ep_login_valid_and_invalid_partitions(bb_client):
    assert _register(bb_client, "alice", "alice@example.com", "Secret!1").status_code == 201
    assert bb_client.post("/api/auth/logout").status_code == 200

    valid_resp = bb_client.post(
        "/api/auth/login", json={"username": "alice", "password": "Secret!1"}
    )
    assert valid_resp.status_code == 200
    assert bb_client.get("/api/auth/me").get_json()["authenticated"] is True

    assert bb_client.post("/api/auth/logout").status_code == 200

    wrong_pw = bb_client.post(
        "/api/auth/login", json={"username": "alice", "password": "WrongPassword"}
    )
    assert wrong_pw.status_code == 401
    assert wrong_pw.get_json() == {"error": "Invalid username or password"}
    assert bb_client.get("/api/auth/me").get_json() == {"authenticated": False}

    unknown_user = bb_client.post(
        "/api/auth/login", json={"username": "unknown", "password": "Secret!1"}
    )
    assert unknown_user.status_code == 401
    assert unknown_user.get_json() == {"error": "Invalid username or password"}
    assert bb_client.get("/api/auth/me").get_json() == {"authenticated": False}


@pytest.mark.parametrize(
    "title,body",
    [
        ("Standard Headline", "Regular English news article body."),
        ("Café & AI 🚀 Release", "Unicode body: résumé, naïve, 東京, 💡."),
        ("Multiline Report", "Paragraph one.\n\nParagraph two.\n\tIndented detail."),
    ],
)
def test_ep_news_valid_standard_and_unicode_partitions(bb_client, title, body):
    assert _register(bb_client, "alice", "alice@example.com", "Secret!1").status_code == 201

    create_resp = bb_client.post("/api/news", json={"title": title, "body": body})
    assert create_resp.status_code == 201
    assert create_resp.get_json() == {"message": "News added"}

    items = bb_client.get("/api/news").get_json()
    assert len(items) == 1
    assert items[0]["title"] == title
    assert items[0]["body"] == body


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"title": "Missing body"},
        {"body": "Missing title"},
    ],
)
def test_ep_news_invalid_missing_fields_partitions(bb_error_client, payload):
    assert _register(bb_error_client, "alice", "alice@example.com", "Secret!1").status_code == 201

    resp = bb_error_client.post("/api/news", json=payload)
    assert resp.status_code == 500
    assert "error" in resp.get_json()
    assert bb_error_client.get("/api/news").get_json() == []


def test_ep_users_list_create_update_and_user_news_partitions(bb_client):
    alice_id = _register(bb_client, "alice", "alice@example.com", "Secret!1").get_json()["user"]["id"]

    assert bb_client.get(f"/api/users/{alice_id}/news").get_json() == []

    create_user_resp = bb_client.post(
        "/api/users",
        json={
            "username": "secondary",
            "email": "secondary@example.com",
            "age": 31,
            "contact_number": "555-0202",
        },
    )
    assert create_user_resp.status_code == 201
    assert isinstance(create_user_resp.get_json()["id"], int)

    update_resp = bb_client.put(
        f"/api/users/{alice_id}",
        json={
            "username": "alice_updated",
            "email": "alice_new@example.com",
            "age": 29,
            "contact_number": "555-9999",
        },
    )
    assert update_resp.status_code == 200
    assert update_resp.get_json() == {"message": "User updated"}

    users = bb_client.get("/api/users").get_json()
    alice_row = next(u for u in users if u["user_id"] == alice_id)
    assert alice_row["username"] == "alice_updated"
    assert alice_row["email"] == "alice_new@example.com"
    assert alice_row["age"] == 29
    assert alice_row["contact_number"] == "555-9999"

    assert bb_client.post("/api/news", json={"title": "My Story", "body": "Body"}).status_code == 201
    user_news = bb_client.get(f"/api/users/{alice_id}/news").get_json()
    assert len(user_news) == 1
    assert user_news[0]["title"] == "My Story"


# --- 2. BOUNDARY VALUE ANALYSIS (BVA) ---


@pytest.mark.parametrize("age", [0, 1, 18, 120, None])
def test_bva_registration_age_boundaries(bb_client, age):
    resp = _register(bb_client, "user_age", "age@example.com", "Pass!1", age=age)
    assert resp.status_code == 201

    users = bb_client.get("/api/users").get_json()
    assert users[0]["age"] == age


@pytest.mark.parametrize("contact", [None, "", "1", "+1-800-555-0199-1234"])
def test_bva_contact_number_boundaries(bb_client, contact):
    resp = _register(bb_client, "user_contact", "contact@example.com", "Pass!1", contact=contact)
    assert resp.status_code == 201

    users = bb_client.get("/api/users").get_json()
    assert users[0]["contact_number"] == contact


@pytest.mark.parametrize(
    "title,body",
    [
        ("", ""),
        ("T", "B"),
        ("A" * 255, "B" * 5000),
    ],
)
def test_bva_string_length_boundaries_on_news(bb_client, title, body):
    assert _register(bb_client, "alice", "alice@example.com", "Pass!1").status_code == 201

    assert bb_client.post("/api/news", json={"title": title, "body": body}).status_code == 201
    items = bb_client.get("/api/news").get_json()
    assert len(items) == 1
    assert items[0]["title"] == title
    assert items[0]["body"] == body


@pytest.mark.parametrize(
    "username,password",
    [
        ("a", "1"),
        ("u" * 100, "p" * 128),
    ],
)
def test_bva_username_and_password_length_boundaries(bb_client, username, password):
    assert _register(bb_client, username, f"{username}@example.com", password).status_code == 201
    assert bb_client.post("/api/auth/logout").status_code == 200

    login_resp = bb_client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert login_resp.status_code == 200
    assert login_resp.get_json()["user"]["username"] == username


def test_bva_collection_empty_single_and_reverse_ordering(bb_client):
    assert _register(bb_client, "alice", "alice@example.com", "Pass!1").status_code == 201
    assert bb_client.get("/api/news").get_json() == []
    assert len(bb_client.get("/api/users").get_json()) == 1

    assert bb_client.post("/api/auth/logout").status_code == 200
    bob_id = _register(bb_client, "bob", "bob@example.com", "Pass!2").get_json()["user"]["id"]

    users = bb_client.get("/api/users").get_json()
    assert [u["username"] for u in users] == ["bob", "alice"]

    for title in ("First", "Second", "Third"):
        assert bb_client.post("/api/news", json={"title": title, "body": "Body"}).status_code == 201

    all_news = bb_client.get("/api/news").get_json()
    bob_news = bb_client.get(f"/api/users/{bob_id}/news").get_json()
    assert [n["title"] for n in all_news] == ["Third", "Second", "First"]
    assert [n["title"] for n in bob_news] == ["Third", "Second", "First"]


def test_bva_resource_id_boundaries(bb_client):
    assert _register(bb_client, "alice", "alice@example.com", "Pass!1").status_code == 201
    assert bb_client.post("/api/news", json={"title": "Seed", "body": "Body"}).status_code == 201

    user_payload = {"username": "x", "email": "x@y.com", "age": 20, "contact_number": "0"}
    news_payload = {"title": "T", "body": "B"}

    for boundary_id in (0, 999999):
        assert bb_client.put(f"/api/users/{boundary_id}", json=user_payload).status_code == 403
        assert bb_client.delete(f"/api/users/{boundary_id}").status_code == 403
        assert bb_client.put(f"/api/news/{boundary_id}", json=news_payload).status_code == 404
        assert bb_client.delete(f"/api/news/{boundary_id}").status_code == 404
        assert bb_client.get(f"/api/users/{boundary_id}/news").get_json() == []

    for invalid_id in ("-1", "abc"):
        assert bb_client.put(f"/api/users/{invalid_id}", json=user_payload).status_code == 404
        assert bb_client.delete(f"/api/users/{invalid_id}").status_code == 404
        assert bb_client.put(f"/api/news/{invalid_id}", json=news_payload).status_code == 404
        assert bb_client.delete(f"/api/news/{invalid_id}").status_code == 404


# --- 3. DECISION TABLE TESTING ---


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
@pytest.mark.parametrize(
    "authenticated,exists,is_owner,expected_status",
    [
        (False, True, False, 302),
        (True, False, False, 404),
        (True, True, False, 403),
        (True, True, True, 200),
    ],
)
def test_dt_news_mutation_access_matrix(
    bb_client, method, authenticated, exists, is_owner, expected_status
):
    assert _register(bb_client, "alice", "alice@example.com", "Pass!1").status_code == 201
    assert bb_client.post("/api/news", json={"title": "Alice Post", "body": "Original"}).status_code == 201
    news_id = bb_client.get("/api/news").get_json()[0]["news_id"]

    if not authenticated:
        bb_client.post("/api/auth/logout")
    elif not is_owner and exists:
        bb_client.post("/api/auth/logout")
        _register(bb_client, "bob", "bob@example.com", "Pass!2")

    target_id = news_id if exists else 9999
    kwargs = {"json": {"title": "Edited", "body": "New"}} if method == "PUT" else {}
    resp = bb_client.open(f"/api/news/{target_id}", method=method, **kwargs)
    assert resp.status_code == expected_status

    if authenticated and exists and not is_owner:
        stored = bb_client.get("/api/news").get_json()
        assert len(stored) == 1
        assert stored[0]["title"] == "Alice Post"
        assert stored[0]["body"] == "Original"


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
@pytest.mark.parametrize(
    "authenticated,is_self,expected_status",
    [
        (False, False, 302),
        (True, False, 403),
        (True, True, 200),
    ],
)
def test_dt_user_mutation_access_matrix(bb_client, method, authenticated, is_self, expected_status):
    alice_id = _register(bb_client, "alice", "alice@example.com", "Pass!1").get_json()["user"]["id"]

    if not authenticated:
        bb_client.post("/api/auth/logout")
    elif not is_self:
        bb_client.post("/api/auth/logout")
        _register(bb_client, "bob", "bob@example.com", "Pass!2")

    kwargs = (
        {
            "json": {
                "username": "alice_edited",
                "email": "edited@example.com",
                "age": 30,
                "contact_number": "999",
            }
        }
        if method == "PUT"
        else {}
    )
    resp = bb_client.open(f"/api/users/{alice_id}", method=method, **kwargs)
    assert resp.status_code == expected_status

    if authenticated and not is_self:
        users = bb_client.get("/api/users").get_json()
        alice_row = next(u for u in users if u["user_id"] == alice_id)
        assert alice_row["username"] == "alice"


@pytest.mark.parametrize(
    "scenario,expected_status,expected_auth",
    [
        ("unknown_user", 401, False),
        ("passwordless_user", 401, False),
        ("wrong_password", 401, False),
        ("valid_credentials", 200, True),
    ],
)
def test_dt_login_decision_table(bb_client, scenario, expected_status, expected_auth):
    assert _register(bb_client, "alice", "alice@example.com", "RealPass!1").status_code == 201
    assert (
        bb_client.post(
            "/api/users",
            json={
                "username": "legacy_user",
                "email": "legacy@example.com",
                "age": 40,
                "contact_number": "555-0000",
            },
        ).status_code
        == 201
    )
    assert bb_client.post("/api/auth/logout").status_code == 200

    creds = {
        "unknown_user": {"username": "nobody", "password": "RealPass!1"},
        "passwordless_user": {"username": "legacy_user", "password": ""},
        "wrong_password": {"username": "alice", "password": "BadPassword"},
        "valid_credentials": {"username": "alice", "password": "RealPass!1"},
    }[scenario]

    resp = bb_client.post("/api/auth/login", json=creds)
    assert resp.status_code == expected_status
    assert bb_client.get("/api/auth/me").get_json()["authenticated"] is expected_auth


@pytest.mark.parametrize(
    "authenticated,path,expected_status,expected_marker",
    [
        (False, "/", 302, "/login"),
        (False, "/login", 200, "loginForm"),
        (True, "/", 200, "NAUU"),
        (True, "/login", 302, "/"),
    ],
)
def test_dt_view_routes_decision_table(bb_client, authenticated, path, expected_status, expected_marker):
    if authenticated:
        assert _register(bb_client, "alice", "alice@example.com", "Pass!1").status_code == 201

    resp = bb_client.get(path)
    assert resp.status_code == expected_status
    if expected_status == 302:
        assert expected_marker in resp.headers["Location"]
    else:
        assert expected_marker in resp.get_data(as_text=True)


# --- 4. STATE TRANSITION TESTING ---


def test_st_auth_and_account_lifecycle_transitions(bb_client):
    # State 1: Anonymous
    assert bb_client.get("/api/auth/me").get_json() == {"authenticated": False}
    assert bb_client.post("/api/auth/logout").status_code == 302
    assert bb_client.get("/api/news").status_code == 302

    # Transition: Anonymous --register--> Authenticated
    reg = _register(bb_client, "alice", "alice@example.com", "Pass!1")
    assert reg.status_code == 201
    alice_id = reg.get_json()["user"]["id"]
    assert bb_client.get("/api/auth/me").get_json()["authenticated"] is True
    assert bb_client.get("/api/news").status_code == 200

    # Transition: Authenticated --logout--> Anonymous
    assert bb_client.post("/api/auth/logout").status_code == 200
    assert bb_client.get("/api/auth/me").get_json() == {"authenticated": False}
    assert bb_client.get("/api/news").status_code == 302

    # Transition: Anonymous --login--> Authenticated
    assert bb_client.post("/api/auth/login", json={"username": "alice", "password": "Pass!1"}).status_code == 200
    assert bb_client.get("/api/auth/me").get_json()["authenticated"] is True

    # Transition: Authenticated --delete self--> Deleted / Anonymous
    assert bb_client.delete(f"/api/users/{alice_id}").status_code == 200
    assert bb_client.get("/api/auth/me").get_json() == {"authenticated": False}
    assert bb_client.post("/api/auth/login", json={"username": "alice", "password": "Pass!1"}).status_code == 401


def test_st_news_crud_lifecycle_transitions(bb_client):
    uid = _register(bb_client, "alice", "alice@example.com", "Pass!1").get_json()["user"]["id"]

    # State: Non-existent
    assert bb_client.put("/api/news/1", json={"title": "T", "body": "B"}).status_code == 404
    assert bb_client.delete("/api/news/1").status_code == 404

    # Transition: Non-existent --create--> Active
    assert bb_client.post("/api/news", json={"title": "Draft 1", "body": "Body 1"}).status_code == 201
    feed = bb_client.get("/api/news").get_json()
    assert len(feed) == 1
    nid = feed[0]["news_id"]
    assert len(bb_client.get(f"/api/users/{uid}/news").get_json()) == 1

    # Transition: Active --update--> Updated
    assert bb_client.put(f"/api/news/{nid}", json={"title": "Draft 2", "body": "Body 2"}).status_code == 200
    updated_feed = bb_client.get("/api/news").get_json()
    assert updated_feed[0]["title"] == "Draft 2"
    assert updated_feed[0]["body"] == "Body 2"

    # Transition: Updated --delete--> Deleted
    assert bb_client.delete(f"/api/news/{nid}").status_code == 200
    assert bb_client.get("/api/news").get_json() == []

    # Post-delete state
    assert bb_client.put(f"/api/news/{nid}", json={"title": "T", "body": "B"}).status_code == 404
    assert bb_client.delete(f"/api/news/{nid}").status_code == 404


def test_st_user_deletion_cascades_owned_news(bb_client):
    alice_id = _register(bb_client, "alice", "alice@example.com", "Pass!1").get_json()["user"]["id"]
    assert bb_client.post("/api/news", json={"title": "Alice 1", "body": "B1"}).status_code == 201
    assert bb_client.post("/api/news", json={"title": "Alice 2", "body": "B2"}).status_code == 201
    assert bb_client.post("/api/auth/logout").status_code == 200

    assert _register(bb_client, "bob", "bob@example.com", "Pass!2").status_code == 201
    assert bb_client.post("/api/news", json={"title": "Bob 1", "body": "B3"}).status_code == 201
    assert bb_client.post("/api/auth/logout").status_code == 200

    assert bb_client.post("/api/auth/login", json={"username": "alice", "password": "Pass!1"}).status_code == 200
    assert bb_client.delete(f"/api/users/{alice_id}").status_code == 200
    assert bb_client.get("/api/auth/me").get_json() == {"authenticated": False}

    assert bb_client.post("/api/auth/login", json={"username": "bob", "password": "Pass!2"}).status_code == 200
    news_items = bb_client.get("/api/news").get_json()
    users = bb_client.get("/api/users").get_json()
    assert [n["title"] for n in news_items] == ["Bob 1"]
    assert [u["username"] for u in users] == ["bob"]


def test_st_account_switch_transition(bb_client):
    alice_id = _register(bb_client, "alice", "alice@example.com", "Pass!1").get_json()["user"]["id"]
    assert bb_client.post("/api/auth/logout").status_code == 200
    bob_id = _register(bb_client, "bob", "bob@example.com", "Pass!2").get_json()["user"]["id"]
    assert bb_client.post("/api/auth/logout").status_code == 200

    assert bb_client.post("/api/auth/login", json={"username": "alice", "password": "Pass!1"}).status_code == 200
    assert bb_client.post("/api/auth/login", json={"username": "bob", "password": "Pass!2"}).status_code == 200

    assert bb_client.get("/api/auth/me").get_json() == {
        "authenticated": True,
        "user": {"id": bob_id, "username": "bob"},
    }
    assert (
        bb_client.put(
            f"/api/users/{alice_id}",
            json={"username": "x", "email": "x@y.com", "age": 20, "contact_number": "0"},
        ).status_code
        == 403
    )
    assert (
        bb_client.put(
            f"/api/users/{bob_id}",
            json={"username": "bob2", "email": "bob2@example.com", "age": 26, "contact_number": "1"},
        ).status_code
        == 200
    )


# --- 5. ERROR GUESSING & API RESPONSE CONTRACTS ---


def test_contract_json_response_schemas(bb_client):
    assert bb_client.get("/api/auth/me").get_json() == {"authenticated": False}

    reg = _register(bb_client, "alice", "alice@example.com", "Pass!1")
    assert reg.status_code == 201
    reg_body = reg.get_json()
    assert set(reg_body.keys()) == {"message", "user"}
    assert set(reg_body["user"].keys()) == {"id", "username"}
    uid = reg_body["user"]["id"]

    me = bb_client.get("/api/auth/me").get_json()
    assert set(me.keys()) == {"authenticated", "user"}
    assert set(me["user"].keys()) == {"id", "username"}

    create_news = bb_client.post("/api/news", json={"title": "Contract", "body": "Schema"})
    assert create_news.status_code == 201
    assert create_news.get_json() == {"message": "News added"}

    users_list = bb_client.get("/api/users").get_json()
    assert len(users_list) == 1
    assert set(users_list[0].keys()) == {"user_id", "username", "email", "age", "contact_number"}

    news_list = bb_client.get("/api/news").get_json()
    assert len(news_list) == 1
    assert {"news_id", "title", "body", "image_url", "user_id", "created_at", "username"}.issubset(
        news_list[0].keys()
    )

    user_news = bb_client.get(f"/api/users/{uid}/news").get_json()
    assert len(user_news) == 1
    assert {"news_id", "title", "body", "image_url", "user_id", "created_at"}.issubset(
        user_news[0].keys()
    )

    logout_resp = bb_client.post("/api/auth/logout")
    assert logout_resp.status_code == 200
    assert logout_resp.get_json() == {"message": "Logged out successfully"}

    login_resp = bb_client.post("/api/auth/login", json={"username": "alice", "password": "Pass!1"})
    assert login_resp.status_code == 200
    login_body = login_resp.get_json()
    assert set(login_body.keys()) == {"message", "user"}
    assert set(login_body["user"].keys()) == {"id", "username"}


def test_eg_re_register_after_account_deletion_succeeds(bb_client):
    alice_id = _register(bb_client, "alice", "alice@example.com", "Pass!1").get_json()["user"]["id"]
    assert bb_client.delete(f"/api/users/{alice_id}").status_code == 200

    re_reg = _register(bb_client, "alice", "alice@example.com", "NewPass!2")
    assert re_reg.status_code == 201
    assert re_reg.get_json()["user"]["username"] == "alice"


def test_eg_login_uses_updated_username_after_profile_rename(bb_client):
    alice_id = _register(bb_client, "alice", "alice@example.com", "Pass!1").get_json()["user"]["id"]

    assert (
        bb_client.put(
            f"/api/users/{alice_id}",
            json={
                "username": "alice_v2",
                "email": "alice@example.com",
                "age": 25,
                "contact_number": "555-0100",
            },
        ).status_code
        == 200
    )
    assert bb_client.post("/api/auth/logout").status_code == 200

    assert bb_client.post("/api/auth/login", json={"username": "alice", "password": "Pass!1"}).status_code == 401
    assert bb_client.post("/api/auth/login", json={"username": "alice_v2", "password": "Pass!1"}).status_code == 200


def test_eg_user_news_filter_isolates_authors(bb_client):
    alice_id = _register(bb_client, "alice", "alice@example.com", "Pass!1").get_json()["user"]["id"]
    assert bb_client.post("/api/news", json={"title": "A1", "body": "B1"}).status_code == 201
    assert bb_client.post("/api/news", json={"title": "A2", "body": "B2"}).status_code == 201
    assert bb_client.post("/api/auth/logout").status_code == 200

    bob_id = _register(bb_client, "bob", "bob@example.com", "Pass!2").get_json()["user"]["id"]
    assert bb_client.post("/api/news", json={"title": "B1", "body": "B3"}).status_code == 201

    alice_news = bb_client.get(f"/api/users/{alice_id}/news").get_json()
    bob_news = bb_client.get(f"/api/users/{bob_id}/news").get_json()
    all_news = bb_client.get("/api/news").get_json()

    assert [n["title"] for n in alice_news] == ["A2", "A1"]
    assert [n["title"] for n in bob_news] == ["B1"]
    assert len(all_news) == 3
    assert {n["title"]: n["username"] for n in all_news} == {
        "A1": "alice",
        "A2": "alice",
        "B1": "bob",
    }


def test_eg_invalid_content_type_malformed_json_and_unknown_routes(bb_error_client):
    assert _register(bb_error_client, "alice", "alice@example.com", "Pass!1").status_code == 201
    assert bb_error_client.post("/api/news", json={"title": "Seed", "body": "Body"}).status_code == 201

    for method, path in (
        ("POST", "/api/auth/register"),
        ("POST", "/api/auth/login"),
        ("POST", "/api/users"),
        ("PUT", "/api/users/1"),
        ("PUT", "/api/news/1"),
    ):
        assert bb_error_client.open(path, method=method, data="raw text", content_type="text/plain").status_code == 415
        assert bb_error_client.open(path, method=method, data="{bad", content_type="application/json").status_code == 400

    assert bb_error_client.post("/api/news", data="raw text", content_type="text/plain").status_code == 500
    assert bb_error_client.post("/api/news", data="{bad", content_type="application/json").status_code == 500

    assert bb_error_client.get("/api/does-not-exist").status_code == 404
    assert bb_error_client.get("/api/auth/login").status_code == 405
    assert bb_error_client.delete("/api/news").status_code == 405
