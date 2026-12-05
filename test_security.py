import os
import sys
import urllib.parse
from unittest.mock import MagicMock, patch

import jinja2
import pytest
from flask import Flask
from flask.sessions import SecureCookieSessionInterface
from werkzeug.security import check_password_hash

# Ensure imports resolve to this repository even when pytest runs from a parent folder.
REPO_DIR = os.path.dirname(os.path.abspath(__file__))
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

import app as app_module  # noqa: E402
from test_integration import InMemoryConnection, InMemoryDatabase  # noqa: E402

SQLI_PAYLOADS = [
    "' OR '1'='1",
    "admin' --",
    "' OR 1=1; DROP TABLE users; --",
    "' UNION SELECT 1, 'admin', 'a@b.com', 'hash', 30, '0' --",
    '" OR ""="',
]

XSS_PAYLOADS = [
    "<script>alert('xss')</script>",
    "<img src=x onerror=alert(1)>",
    "'\"><svg/onload=alert(document.cookie)>",
    "javascript:alert(1)",
]


def _make_db_mock(fetchone=None, fetchall=None, lastrowid=1, execute_side_effect=None):
    """Create a mocked MySQL connection and cursor pair for SQL inspection."""
    mock_cursor = MagicMock()
    mock_cursor.fetchone.return_value = fetchone
    mock_cursor.fetchall.return_value = [] if fetchall is None else fetchall
    mock_cursor.lastrowid = lastrowid
    if execute_side_effect is not None:
        mock_cursor.execute.side_effect = execute_side_effect

    mock_conn = MagicMock()
    mock_conn.cursor.return_value = mock_cursor
    return mock_conn, mock_cursor


def _make_auth_conn(user_id=1, username="alice", email="alice@example.com"):
    """Create a mock DB connection that resolves load_user for an active session."""
    conn, _ = _make_db_mock(
        fetchone={"user_id": user_id, "username": username, "email": email}
    )
    return conn


def _register(client, username, email, password, age=25, contact="555-0100"):
    """Register a user through /api/auth/register."""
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


@pytest.fixture
def sec_client(monkeypatch):
    """Provide a Flask test client wired to a fresh in-memory database."""
    db = InMemoryDatabase()
    monkeypatch.setitem(app_module.app.config, "TESTING", True)
    mock_thread = MagicMock()

    with (
        patch.object(
            app_module, "get_db_connection", side_effect=lambda: InMemoryConnection(db)
        ),
        patch.object(app_module.threading, "Thread", return_value=mock_thread),
    ):
        yield app_module.app.test_client(), db


@pytest.fixture
def prod_error_client(monkeypatch):
    """Provide a Flask test client configured to return HTTP error codes instead of raising."""
    db = InMemoryDatabase()
    monkeypatch.setitem(app_module.app.config, "TESTING", False)
    monkeypatch.setitem(app_module.app.config, "PROPAGATE_EXCEPTIONS", False)
    mock_thread = MagicMock()

    with (
        patch.object(
            app_module, "get_db_connection", side_effect=lambda: InMemoryConnection(db)
        ),
        patch.object(app_module.threading, "Thread", return_value=mock_thread),
    ):
        yield app_module.app.test_client(), db


# --- 1. SQL INJECTION (SQLI) PREVENTION ---


@pytest.mark.parametrize("payload", SQLI_PAYLOADS)
def test_sqli_login_bypass_blocked_stateful(sec_client, payload):
    client, db = sec_client
    assert _register(client, "alice", "alice@example.com", "StrongPass!1").status_code == 201
    assert client.post("/api/auth/logout").status_code == 200

    for attempt in (
        {"username": payload, "password": "wrong"},
        {"username": "alice", "password": payload},
        {"username": payload, "password": payload},
    ):
        resp = client.post("/api/auth/login", json=attempt)
        assert resp.status_code == 401
        assert resp.get_json() == {"error": "Invalid username or password"}
        assert client.get("/api/auth/me").get_json() == {"authenticated": False}

    assert len(db.users) == 1
    assert db.users[0]["username"] == "alice"


def test_sqli_login_uses_parameterized_query(monkeypatch):
    monkeypatch.setitem(app_module.app.config, "TESTING", True)
    payload = "' OR 1=1; DROP TABLE users; --"
    conn, cursor = _make_db_mock(fetchone=None)

    with (
        patch.object(app_module, "get_db_connection", return_value=conn),
        app_module.app.test_client() as client,
    ):
        resp = client.post(
            "/api/auth/login", json={"username": payload, "password": "any"}
        )

    assert resp.status_code == 401
    cursor.execute.assert_called_once_with(
        "SELECT * FROM users WHERE username = %s", (payload,)
    )


def test_sqli_register_uses_parameterized_queries(monkeypatch):
    monkeypatch.setitem(app_module.app.config, "TESTING", True)
    payload = "evil'; DROP TABLE users; --"
    conn, cursor = _make_db_mock(fetchone=None, lastrowid=1)

    with (
        patch.object(app_module, "get_db_connection", return_value=conn),
        app_module.app.test_client() as client,
    ):
        resp = _register(client, payload, "evil@example.com", "Pass!123", contact=payload)

    assert resp.status_code == 201
    assert cursor.execute.call_count == 2

    select_sql, select_params = cursor.execute.call_args_list[0][0]
    insert_sql, insert_params = cursor.execute.call_args_list[1][0]

    assert "%s" in select_sql
    assert payload not in select_sql
    assert select_params == (payload, "evil@example.com")

    assert "%s" in insert_sql
    assert payload not in insert_sql
    assert insert_params[0] == payload
    assert insert_params[1] == "evil@example.com"
    assert insert_params[4] == payload


def test_sqli_news_create_and_update_use_parameterized_queries(monkeypatch):
    monkeypatch.setitem(app_module.app.config, "TESTING", True)
    payload = "Title'); DELETE FROM news; --"
    create_conn, create_cursor = _make_db_mock(lastrowid=10)
    update_conn, update_cursor = _make_db_mock(fetchone={"user_id": 1})

    with (
        patch.object(
            app_module,
            "get_db_connection",
            side_effect=[
                _make_auth_conn(user_id=1),
                create_conn,
                _make_auth_conn(user_id=1),
                update_conn,
            ],
        ),
        patch.object(app_module.threading, "Thread", return_value=MagicMock()),
        app_module.app.test_client() as client,
    ):
        with client.session_transaction() as sess:
            sess["_user_id"] = "1"
            sess["_fresh"] = True

        post_resp = client.post("/api/news", json={"title": payload, "body": payload})
        put_resp = client.put("/api/news/10", json={"title": payload, "body": payload})

    assert post_resp.status_code == 201
    assert put_resp.status_code == 200

    post_sql, post_params = create_cursor.execute.call_args[0]
    assert "%s" in post_sql
    assert payload not in post_sql
    assert post_params == (payload, payload, 1)

    put_sql, put_params = update_cursor.execute.call_args_list[1][0]
    assert "%s" in put_sql
    assert payload not in put_sql
    assert put_params == (payload, payload, 10)


def test_sqli_user_update_uses_parameterized_query(monkeypatch):
    monkeypatch.setitem(app_module.app.config, "TESTING", True)
    payload = "alice', email='pwn@evil.com"
    update_conn, update_cursor = _make_db_mock()

    with (
        patch.object(
            app_module,
            "get_db_connection",
            side_effect=[_make_auth_conn(user_id=1), update_conn],
        ),
        app_module.app.test_client() as client,
    ):
        with client.session_transaction() as sess:
            sess["_user_id"] = "1"
            sess["_fresh"] = True

        resp = client.put(
            "/api/users/1",
            json={
                "username": payload,
                "email": "alice@example.com",
                "age": 26,
                "contact_number": payload,
            },
        )

    assert resp.status_code == 200
    sql, params = update_cursor.execute.call_args[0]
    assert "%s" in sql
    assert payload not in sql
    assert params == (payload, "alice@example.com", 26, payload, 1)


@pytest.mark.parametrize(
    "method,path",
    [
        ("PUT", "/api/users/1 OR 1=1"),
        ("DELETE", "/api/users/1;DROP TABLE users"),
        ("GET", "/api/users/1' UNION SELECT 1--/news"),
        ("PUT", "/api/news/1 OR 1=1"),
        ("DELETE", "/api/news/1;DELETE FROM news"),
        ("DELETE", "/api/users/-1"),
        ("DELETE", "/api/news/-5"),
    ],
)
def test_sqli_in_url_path_ids_rejected_by_int_converter(sec_client, method, path):
    client, _ = sec_client
    assert _register(client, "alice", "alice@example.com", "StrongPass!1").status_code == 201

    resp = client.open(path, method=method, json={"title": "x", "body": "y"})
    assert resp.status_code == 404


# --- 2. CROSS-SITE SCRIPTING (XSS) & OUTPUT HANDLING ---


@pytest.mark.parametrize("payload", XSS_PAYLOADS)
def test_xss_payloads_served_as_json_not_html(sec_client, payload):
    client, _ = sec_client
    uid = _register(client, "alice", "alice@example.com", "StrongPass!1").get_json()["user"]["id"]
    assert client.post("/api/news", json={"title": payload, "body": payload}).status_code == 201

    for endpoint in ("/api/news", f"/api/users/{uid}/news"):
        resp = client.get(endpoint)
        assert resp.status_code == 200
        assert resp.content_type.startswith("application/json")
        items = resp.get_json()
        assert len(items) == 1
        assert items[0]["title"] == payload
        assert items[0]["body"] == payload


@pytest.mark.parametrize(
    "payload",
    [
        "<script>alert('xss')</script>",
        "<img src=x onerror=alert(1)>",
        "'\"><svg/onload=alert(1)>",
        "</script><script>alert(1)</script>",
    ],
)
def test_xss_username_autoescaped_in_rendered_index_template(payload):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(REPO_DIR), autoescape=True)
    template = env.get_template("index.html")
    rendered = template.render(current_user=app_module.User(1, payload, "u@example.com"))

    assert payload not in rendered
    assert "&lt;" in rendered
    assert "&gt;" in rendered


def test_read_modal_uses_innertext_not_innerhtml_for_article_content():
    with open(os.path.join(REPO_DIR, "index.html"), encoding="utf-8") as fh:
        html_src = fh.read()

    assert "document.getElementById('readTitle').innerText = item.title;" in html_src
    assert "document.getElementById('readBody').innerText = item.body;" in html_src


# --- 3. AUTHENTICATION, PASSWORD HASHING & ENUMERATION PREVENTION ---


def test_password_is_salted_and_never_stored_in_plaintext(sec_client):
    client, db = sec_client
    shared_pw = "SameStrongPass!23"

    assert _register(client, "alice", "alice@example.com", shared_pw).status_code == 201
    client.post("/api/auth/logout")
    assert _register(client, "bob", "bob@example.com", shared_pw).status_code == 201

    hash_a = db.users[0]["password_hash"]
    hash_b = db.users[1]["password_hash"]

    assert hash_a != shared_pw
    assert hash_b != shared_pw
    assert shared_pw not in hash_a
    assert shared_pw not in hash_b
    assert hash_a != hash_b
    assert check_password_hash(hash_a, shared_pw)
    assert check_password_hash(hash_b, shared_pw)


def test_sensitive_fields_never_leaked_in_auth_and_user_responses(sec_client):
    client, db = sec_client
    secret = "TopSecretPass!99"

    reg_resp = _register(client, "alice", "alice@example.com", secret)
    assert reg_resp.status_code == 201
    stored_hash = db.users[0]["password_hash"]

    assert client.post("/api/news", json={"title": "Hello", "body": "World"}).status_code == 201
    assert client.post("/api/auth/logout").status_code == 200
    login_resp = client.post("/api/auth/login", json={"username": "alice", "password": secret})
    assert login_resp.status_code == 200

    responses = [
        reg_resp,
        login_resp,
        client.get("/api/auth/me"),
        client.get("/api/users"),
        client.get("/api/news"),
    ]
    for resp in responses:
        assert resp.status_code == 200 or resp.status_code == 201
        raw = resp.get_data(as_text=True)
        assert secret not in raw
        assert stored_hash not in raw
        payload = resp.get_json()
        if isinstance(payload, list):
            for entry in payload:
                assert "password_hash" not in entry
                assert "password" not in entry
        elif isinstance(payload, dict):
            assert "password_hash" not in payload
            assert "password" not in payload
            if isinstance(payload.get("user"), dict):
                assert "password_hash" not in payload["user"]
                assert "password" not in payload["user"]


def test_login_error_prevents_username_enumeration(sec_client):
    client, _ = sec_client
    assert _register(client, "alice", "alice@example.com", "RealPass!123").status_code == 201
    client.post("/api/auth/logout")

    existing_user_resp = client.post(
        "/api/auth/login", json={"username": "alice", "password": "WrongPassword"}
    )
    missing_user_resp = client.post(
        "/api/auth/login", json={"username": "nonexistent_user", "password": "WrongPassword"}
    )

    assert existing_user_resp.status_code == 401
    assert missing_user_resp.status_code == 401
    assert existing_user_resp.get_json() == missing_user_resp.get_json() == {
        "error": "Invalid username or password"
    }


def test_passwordless_user_created_via_api_users_cannot_login(sec_client):
    client, _ = sec_client
    assert _register(client, "alice", "alice@example.com", "RealPass!123").status_code == 201

    create_resp = client.post(
        "/api/users",
        json={
            "username": "ghost",
            "email": "ghost@example.com",
            "age": 30,
            "contact_number": "555-0000",
        },
    )
    assert create_resp.status_code == 201
    assert client.post("/api/auth/logout").status_code == 200

    for candidate in ("", "1234", "None"):
        resp = client.post(
            "/api/auth/login", json={"username": "ghost", "password": candidate}
        )
        assert resp.status_code == 401
        assert client.get("/api/auth/me").get_json() == {"authenticated": False}


# --- 4. AUTHORIZATION, IDOR & MASS ASSIGNMENT PREVENTION ---


def test_idor_cannot_modify_or_delete_other_users_profile(sec_client):
    client, db = sec_client
    alice_id = _register(client, "alice", "alice@example.com", "Pass1!").get_json()["user"]["id"]
    client.post("/api/auth/logout")
    _register(client, "bob", "bob@example.com", "Pass2!")

    put_resp = client.put(
        f"/api/users/{alice_id}",
        json={
            "username": "hijacked",
            "email": "hijacked@example.com",
            "age": 99,
            "contact_number": "000",
        },
    )
    del_resp = client.delete(f"/api/users/{alice_id}")

    assert put_resp.status_code == 403
    assert put_resp.get_json() == {"error": "Unauthorized"}
    assert del_resp.status_code == 403
    assert del_resp.get_json() == {"error": "Unauthorized"}

    alice = next(u for u in db.users if u["user_id"] == alice_id)
    assert alice["username"] == "alice"
    assert alice["email"] == "alice@example.com"


def test_idor_user_check_short_circuits_before_db_access(monkeypatch):
    monkeypatch.setitem(app_module.app.config, "TESTING", True)

    with (
        patch.object(
            app_module, "get_db_connection", return_value=_make_auth_conn(user_id=1)
        ) as mock_get_db,
        app_module.app.test_client() as client,
    ):
        with client.session_transaction() as sess:
            sess["_user_id"] = "1"
            sess["_fresh"] = True

        put_resp = client.put(
            "/api/users/2",
            json={"username": "x", "email": "x@y.com", "age": 20, "contact_number": "0"},
        )
        assert mock_get_db.call_count == 1

        mock_get_db.reset_mock()
        del_resp = client.delete("/api/users/2")
        assert mock_get_db.call_count == 1

    assert put_resp.status_code == 403
    assert del_resp.status_code == 403


def test_idor_cannot_modify_or_delete_other_users_news(sec_client):
    client, db = sec_client
    _register(client, "alice", "alice@example.com", "Pass1!")
    assert client.post("/api/news", json={"title": "Alice Story", "body": "Original"}).status_code == 201
    news_id = db.news[0]["news_id"]
    client.post("/api/auth/logout")

    _register(client, "bob", "bob@example.com", "Pass2!")

    put_resp = client.put(
        f"/api/news/{news_id}", json={"title": "Tampered", "body": "Hacked"}
    )
    del_resp = client.delete(f"/api/news/{news_id}")

    assert put_resp.status_code == 403
    assert put_resp.get_json() == {"error": "Unauthorized"}
    assert del_resp.status_code == 403
    assert del_resp.get_json() == {"error": "Unauthorized"}
    assert db.news[0]["title"] == "Alice Story"
    assert db.news[0]["body"] == "Original"


def test_mass_assignment_cannot_spoof_news_author_or_image_url(sec_client):
    client, db = sec_client
    alice_id = _register(client, "alice", "alice@example.com", "Pass1!").get_json()["user"]["id"]
    client.post("/api/auth/logout")
    bob_id = _register(client, "bob", "bob@example.com", "Pass2!").get_json()["user"]["id"]

    resp = client.post(
        "/api/news",
        json={
            "title": "Spoof Attempt",
            "body": "Body",
            "user_id": alice_id,
            "image_url": "/etc/passwd",
            "news_id": 999,
        },
    )
    assert resp.status_code == 201

    created = db.news[0]
    assert created["user_id"] == bob_id
    assert created["image_url"] is None
    assert created["news_id"] != 999

    api_items = client.get("/api/news").get_json()
    assert api_items[0]["username"] == "bob"
    assert api_items[0]["user_id"] == bob_id


def test_mass_assignment_on_register_cannot_override_user_id_or_role(sec_client):
    client, _ = sec_client
    resp = client.post(
        "/api/auth/register",
        json={
            "username": "attacker",
            "email": "attacker@example.com",
            "password": "Pass!123",
            "user_id": 999,
            "role": "admin",
        },
    )

    assert resp.status_code == 201
    assert resp.get_json()["user"]["id"] == 1
    loaded = app_module.load_user("1")
    assert loaded is not None
    assert loaded.role == "user"


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/"),
        ("POST", "/api/auth/logout"),
        ("GET", "/api/users"),
        ("POST", "/api/users"),
        ("PUT", "/api/users/1"),
        ("DELETE", "/api/users/1"),
        ("GET", "/api/users/1/news"),
        ("GET", "/api/news"),
        ("POST", "/api/news"),
        ("PUT", "/api/news/1"),
        ("DELETE", "/api/news/1"),
    ],
)
def test_unauthenticated_access_blocked_across_all_protected_routes(sec_client, method, path):
    client, _ = sec_client
    resp = client.open(path, method=method)
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]


# --- 5. SESSION & COOKIE SECURITY ---


def test_session_cookie_sets_httponly_flag(sec_client):
    client, _ = sec_client
    resp = _register(client, "alice", "alice@example.com", "StrongPass!1")
    assert resp.status_code == 201

    cookies = resp.headers.getlist("Set-Cookie")
    session_cookies = [c for c in cookies if c.startswith("session=")]
    assert session_cookies
    assert any("httponly" in c.lower() for c in session_cookies)


def test_tampered_session_cookie_is_rejected(sec_client):
    client, _ = sec_client
    assert _register(client, "alice", "alice@example.com", "StrongPass!1").status_code == 201

    token = client.get_cookie("session").value
    tampered = token[:-1] + ("A" if token[-1] != "A" else "B")
    assert tampered != token

    fresh_client = app_module.app.test_client()
    fresh_client.set_cookie("session", tampered)
    assert fresh_client.get("/api/auth/me").get_json() == {"authenticated": False}
    news_resp = fresh_client.get("/api/news")
    assert news_resp.status_code == 302
    assert "/login" in news_resp.headers["Location"]


def test_forged_cookie_with_wrong_secret_is_rejected(sec_client):
    client, _ = sec_client
    assert _register(client, "alice", "alice@example.com", "StrongPass!1").status_code == 201

    forger = Flask("forger")
    forger.secret_key = "wrong-secret-key"
    serializer = SecureCookieSessionInterface().get_signing_serializer(forger)
    forged_token = serializer.dumps({"_user_id": "1", "_fresh": True})

    fresh_client = app_module.app.test_client()
    fresh_client.set_cookie("session", forged_token)
    assert fresh_client.get("/api/auth/me").get_json() == {"authenticated": False}
    news_resp = fresh_client.get("/api/news")
    assert news_resp.status_code == 302
    assert "/login" in news_resp.headers["Location"]


def test_logout_invalidates_session_for_subsequent_protected_requests(sec_client):
    client, _ = sec_client
    assert _register(client, "alice", "alice@example.com", "StrongPass!1").status_code == 201
    assert client.get("/api/news").status_code == 200

    assert client.post("/api/auth/logout").status_code == 200
    assert client.get("/api/auth/me").get_json() == {"authenticated": False}

    for method, path in (
        ("GET", "/"),
        ("GET", "/api/news"),
        ("GET", "/api/users"),
        ("POST", "/api/news"),
    ):
        resp = client.open(path, method=method)
        assert resp.status_code == 302
        assert "/login" in resp.headers["Location"]


def test_deleted_user_stale_session_cookie_cannot_access_protected_routes(sec_client):
    client, _ = sec_client
    alice_id = _register(client, "alice", "alice@example.com", "StrongPass!1").get_json()["user"]["id"]
    stale_token = client.get_cookie("session").value

    assert client.delete(f"/api/users/{alice_id}").status_code == 200

    fresh_client = app_module.app.test_client()
    fresh_client.set_cookie("session", stale_token)
    assert fresh_client.get("/api/auth/me").get_json() == {"authenticated": False}
    news_resp = fresh_client.get("/api/news")
    assert news_resp.status_code == 302
    assert "/login" in news_resp.headers["Location"]


def test_switch_account_login_replaces_active_session_identity(sec_client):
    client, _ = sec_client
    alice_id = _register(client, "alice", "alice@example.com", "Pass1!").get_json()["user"]["id"]
    client.post("/api/auth/logout")
    bob_id = _register(client, "bob", "bob@example.com", "Pass2!").get_json()["user"]["id"]
    client.post("/api/auth/logout")

    assert client.post("/api/auth/login", json={"username": "alice", "password": "Pass1!"}).status_code == 200
    assert client.post("/api/auth/login", json={"username": "bob", "password": "Pass2!"}).status_code == 200

    me = client.get("/api/auth/me").get_json()
    assert me == {"authenticated": True, "user": {"id": bob_id, "username": "bob"}}

    assert (
        client.put(
            f"/api/users/{alice_id}",
            json={"username": "x", "email": "x@y.com", "age": 20, "contact_number": "0"},
        ).status_code
        == 403
    )
    assert (
        client.put(
            f"/api/users/{bob_id}",
            json={"username": "bob_new", "email": "bob@example.com", "age": 26, "contact_number": "1"},
        ).status_code
        == 200
    )


# --- 6. MALFORMED PAYLOADS, HTTP METHOD TAMPERING & ERROR HANDLING ---


@pytest.mark.parametrize(
    "method,path,expected_status",
    [
        ("POST", "/api/auth/register", 415),
        ("POST", "/api/auth/login", 415),
        ("POST", "/api/users", 415),
        ("PUT", "/api/users/1", 415),
        ("PUT", "/api/news/1", 415),
        ("POST", "/api/news", 500),
    ],
)
def test_non_json_content_type_rejected(prod_error_client, method, path, expected_status):
    client, _ = prod_error_client
    assert _register(client, "alice", "alice@example.com", "Pass1!").status_code == 201
    assert client.post("/api/news", json={"title": "Seed", "body": "Body"}).status_code == 201

    resp = client.open(path, method=method, data="plain text", content_type="text/plain")
    assert resp.status_code == expected_status


@pytest.mark.parametrize(
    "method,path,expected_status",
    [
        ("POST", "/api/auth/register", 400),
        ("POST", "/api/auth/login", 400),
        ("POST", "/api/users", 400),
        ("PUT", "/api/users/1", 400),
        ("PUT", "/api/news/1", 400),
        ("POST", "/api/news", 500),
    ],
)
def test_malformed_json_body_rejected(prod_error_client, method, path, expected_status):
    client, _ = prod_error_client
    assert _register(client, "alice", "alice@example.com", "Pass1!").status_code == 201
    assert client.post("/api/news", json={"title": "Seed", "body": "Body"}).status_code == 201

    resp = client.open(path, method=method, data="{not valid json", content_type="application/json")
    assert resp.status_code == expected_status


def test_missing_required_fields_rejected_without_mutating_db(prod_error_client):
    client, db = prod_error_client

    assert client.post("/api/auth/register", json={}).status_code == 500
    assert (
        client.post("/api/auth/register", data="null", content_type="application/json").status_code
        == 500
    )
    assert db.users == []

    assert client.post("/api/auth/login", json={}).status_code == 500
    assert client.get("/api/auth/me").get_json() == {"authenticated": False}

    assert _register(client, "alice", "alice@example.com", "Pass1!").status_code == 201
    assert client.post("/api/news", json={"title": "Seed", "body": "Body"}).status_code == 201

    for bad_news in ({}, {"title": "only"}):
        resp = client.post("/api/news", json=bad_news)
        assert resp.status_code == 500
        assert "error" in resp.get_json()
    assert len(db.news) == 1

    assert client.post("/api/users", json={"username": "partial"}).status_code == 500
    assert len(db.users) == 1

    assert client.put("/api/users/1", json={"username": "partial"}).status_code == 500
    assert db.users[0]["username"] == "alice"
    assert db.users[0]["email"] == "alice@example.com"

    assert client.put("/api/news/1", json={"title": "only"}).status_code == 500
    assert db.news[0]["title"] == "Seed"
    assert db.news[0]["body"] == "Body"


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/api/auth/register"),
        ("GET", "/api/auth/login"),
        ("GET", "/api/auth/logout"),
        ("POST", "/api/auth/me"),
        ("DELETE", "/api/users"),
        ("DELETE", "/api/news"),
        ("POST", "/api/users/1"),
        ("POST", "/api/news/1"),
        ("POST", "/api/users/1/news"),
    ],
)
def test_disallowed_http_methods_return_405(sec_client, method, path):
    client, _ = sec_client
    resp = client.open(path, method=method)
    assert resp.status_code == 405


# --- 7. BACKGROUND IMAGE GENERATION SECURITY ---


def test_generate_news_image_prevents_query_header_and_host_injection(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module.app, "root_path", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    fake_response = MagicMock()
    fake_response.__enter__.return_value = fake_response
    fake_response.__exit__.return_value = False
    fake_response.read.return_value = b"IMG"
    db_conn, _ = _make_db_mock()

    malicious_title = "Breaking &width=9999#frag@evil.com\r\nX-Injected: true"
    malicious_body = "?model=evil&seed=0"

    with (
        patch.object(app_module.urllib.request, "urlopen", return_value=fake_response) as mock_open,
        patch.object(app_module.mysql.connector, "connect", return_value=db_conn),
    ):
        app_module.generate_news_image(7, malicious_title, malicious_body)

    req = mock_open.call_args[0][0]
    assert mock_open.call_args.kwargs["timeout"] == 30
    assert "\r" not in req.full_url
    assert "\n" not in req.full_url

    parsed = urllib.parse.urlparse(req.full_url)
    assert parsed.scheme == "https"
    assert parsed.hostname == "pollinations.ai"
    assert urllib.parse.parse_qs(parsed.query) == {
        "width": ["800"],
        "height": ["400"],
        "seed": ["7"],
        "model": ["flux"],
    }


def test_generate_news_image_path_confinement_ignores_traversal_in_title_body(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module.app, "root_path", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    fake_response = MagicMock()
    fake_response.__enter__.return_value = fake_response
    fake_response.__exit__.return_value = False
    fake_response.read.return_value = b"SAFE_IMG"
    db_conn, _ = _make_db_mock()

    with (
        patch.object(app_module.urllib.request, "urlopen", return_value=fake_response),
        patch.object(app_module.mysql.connector, "connect", return_value=db_conn),
    ):
        app_module.generate_news_image(42, "../../etc/passwd", "..\\..\\app.py")

    expected_dir = tmp_path / "static" / "news_images"
    saved_path = expected_dir / "news_42.jpg"
    assert saved_path.read_bytes() == b"SAFE_IMG"
    assert os.path.commonpath([str(expected_dir), str(saved_path)]) == str(expected_dir)

    created_files = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert created_files == [saved_path]


def test_generate_news_image_caps_oversized_body_in_outbound_prompt(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module.app, "root_path", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    fake_response = MagicMock()
    fake_response.__enter__.return_value = fake_response
    fake_response.__exit__.return_value = False
    fake_response.read.return_value = b"CAP_IMG"
    db_conn, _ = _make_db_mock()

    with (
        patch.object(app_module.urllib.request, "urlopen", return_value=fake_response) as mock_open,
        patch.object(app_module.mysql.connector, "connect", return_value=db_conn),
    ):
        app_module.generate_news_image(9, "Title", "X" * 10000)

    req = mock_open.call_args[0][0]
    assert "X" * 50 in req.full_url
    assert "X" * 51 not in req.full_url
