import os
import sys
from unittest.mock import MagicMock, patch

import mysql.connector
import pytest
from werkzeug.security import check_password_hash, generate_password_hash

# Ensure imports resolve to this repository even when pytest runs from a parent folder.
REPO_DIR = os.path.dirname(os.path.abspath(__file__))
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

import app as app_module  # noqa: E402
import database_setup  # noqa: E402


def make_db_mock(fetchone=None, fetchall=None, lastrowid=1, execute_side_effect=None):
    """Create a mocked MySQL connection and cursor pair."""
    mock_cursor = MagicMock()
    mock_cursor.fetchone.return_value = fetchone
    mock_cursor.fetchall.return_value = [] if fetchall is None else fetchall
    mock_cursor.lastrowid = lastrowid
    if execute_side_effect is not None:
        mock_cursor.execute.side_effect = execute_side_effect

    mock_conn = MagicMock()
    mock_conn.cursor.return_value = mock_cursor
    return mock_conn, mock_cursor


def make_auth_conn(user_id=1, username="alice", email="alice@example.com"):
    """Create a mock DB connection that resolves load_user for an active session."""
    conn, _ = make_db_mock(
        fetchone={"user_id": user_id, "username": username, "email": email}
    )
    return conn


def login_session(client, user_id=1):
    """Populate Flask-Login's session key so subsequent requests load the user."""
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user_id)
        sess["_fresh"] = True


@pytest.fixture
def client():
    """Return a Flask test client with TESTING enabled."""
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as test_client:
        yield test_client


# --- MODEL & DB CONNECTION TESTS ---


def test_user_model_attributes():
    user = app_module.User(7, "bob", "bob@example.com", role="admin")
    assert user.id == 7
    assert user.username == "bob"
    assert user.email == "bob@example.com"
    assert user.role == "admin"
    assert user.is_authenticated is True
    assert user.get_id() == "7"


def test_user_model_default_role():
    user = app_module.User(1, "alice", "alice@example.com")
    assert user.role == "user"


def test_get_db_connection_success():
    fake_conn = MagicMock()
    with patch.object(app_module.mysql.connector, "connect", return_value=fake_conn) as mock_connect:
        conn = app_module.get_db_connection()

    assert conn is fake_conn
    mock_connect.assert_called_once_with(**app_module.DB_CONFIG)


def test_get_db_connection_error_returns_none():
    with patch.object(
        app_module.mysql.connector,
        "connect",
        side_effect=mysql.connector.Error("connection refused"),
    ):
        assert app_module.get_db_connection() is None


def test_load_user_found():
    conn, cursor = make_db_mock(
        fetchone={"user_id": 5, "username": "eve", "email": "eve@example.com"}
    )
    with patch.object(app_module, "get_db_connection", return_value=conn):
        user = app_module.load_user("5")

    assert isinstance(user, app_module.User)
    assert user.id == 5
    assert user.username == "eve"
    assert user.email == "eve@example.com"
    cursor.execute.assert_called_once_with("SELECT * FROM users WHERE user_id = %s", ("5",))
    cursor.close.assert_called_once()
    conn.close.assert_called_once()


def test_load_user_not_found():
    conn, cursor = make_db_mock(fetchone=None)
    with patch.object(app_module, "get_db_connection", return_value=conn):
        user = app_module.load_user("999")

    assert user is None
    cursor.close.assert_called_once()
    conn.close.assert_called_once()


def test_load_user_db_failure():
    with patch.object(app_module, "get_db_connection", return_value=None):
        assert app_module.load_user("1") is None


# --- VIEW ROUTES ---


def test_index_requires_login(client):
    resp = client.get("/")
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]


def test_index_authenticated_renders_template(client):
    login_session(client, user_id=1)
    auth_conn = make_auth_conn(user_id=1, username="alice")
    with (
        patch.object(app_module, "get_db_connection", return_value=auth_conn),
        patch.object(app_module, "render_template", return_value="INDEX_OK") as mock_render,
    ):
        resp = client.get("/")

    assert resp.status_code == 200
    assert resp.get_data(as_text=True) == "INDEX_OK"
    mock_render.assert_called_once()
    args, kwargs = mock_render.call_args
    assert args[0] == "index.html"
    assert kwargs["current_user"].id == 1


def test_login_page_unauthenticated(client):
    with patch.object(app_module, "render_template", return_value="LOGIN_OK") as mock_render:
        resp = client.get("/login")

    assert resp.status_code == 200
    assert resp.get_data(as_text=True) == "LOGIN_OK"
    mock_render.assert_called_once_with("login.html")


def test_login_page_authenticated_redirects_home(client):
    login_session(client, user_id=1)
    auth_conn = make_auth_conn(user_id=1)
    with patch.object(app_module, "get_db_connection", return_value=auth_conn):
        resp = client.get("/login")

    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/")


# --- AUTH API ---


def test_register_success(client):
    conn, cursor = make_db_mock(fetchone=None, lastrowid=42)
    payload = {
        "username": "newuser",
        "email": "new@example.com",
        "password": "secret-password",
        "age": 25,
        "contact_number": "555-0199",
    }
    with patch.object(app_module, "get_db_connection", return_value=conn):
        resp = client.post("/api/auth/register", json=payload)

    assert resp.status_code == 201
    body = resp.get_json()
    assert body == {
        "message": "Registered successfully",
        "user": {"id": 42, "username": "newuser"},
    }
    assert cursor.execute.call_count == 2
    insert_args = cursor.execute.call_args_list[1][0][1]
    assert insert_args[0] == "newuser"
    assert insert_args[1] == "new@example.com"
    assert check_password_hash(insert_args[2], "secret-password")
    assert insert_args[3] == 25
    assert insert_args[4] == "555-0199"
    conn.commit.assert_called_once()
    cursor.close.assert_called_once()
    conn.close.assert_called_once()


def test_register_optional_fields_default_none(client):
    conn, cursor = make_db_mock(fetchone=None, lastrowid=12)
    payload = {"username": "minimal", "email": "min@example.com", "password": "pw"}
    with patch.object(app_module, "get_db_connection", return_value=conn):
        resp = client.post("/api/auth/register", json=payload)

    assert resp.status_code == 201
    insert_args = cursor.execute.call_args_list[1][0][1]
    assert insert_args[3] is None
    assert insert_args[4] is None


def test_register_duplicate_user(client):
    conn, cursor = make_db_mock(fetchone=(1,))
    with patch.object(app_module, "get_db_connection", return_value=conn):
        resp = client.post(
            "/api/auth/register",
            json={"username": "dup", "email": "dup@example.com", "password": "pw"},
        )

    assert resp.status_code == 400
    assert resp.get_json() == {"error": "Username or Email already exists"}
    conn.commit.assert_not_called()
    cursor.close.assert_called_once()
    conn.close.assert_called_once()


def test_register_db_connection_failed(client):
    with patch.object(app_module, "get_db_connection", return_value=None):
        resp = client.post(
            "/api/auth/register",
            json={"username": "a", "email": "a@b.com", "password": "pw"},
        )

    assert resp.status_code == 500
    assert resp.get_json() == {"error": "Database connection failed"}


def test_register_mysql_error(client):
    conn, cursor = make_db_mock(execute_side_effect=mysql.connector.Error("insert error"))
    with patch.object(app_module, "get_db_connection", return_value=conn):
        resp = client.post(
            "/api/auth/register",
            json={"username": "a", "email": "a@b.com", "password": "pw"},
        )

    assert resp.status_code == 500
    assert "insert error" in resp.get_json()["error"]
    cursor.close.assert_called_once()
    conn.close.assert_called_once()


def test_login_success_and_me_and_logout_flow(client):
    hashed = generate_password_hash("correct-horse")
    login_conn, _ = make_db_mock(
        fetchone={
            "user_id": 10,
            "username": "alice",
            "email": "alice@example.com",
            "password_hash": hashed,
        }
    )
    me_auth_conn = make_auth_conn(user_id=10, username="alice")
    logout_auth_conn = make_auth_conn(user_id=10, username="alice")

    with patch.object(
        app_module,
        "get_db_connection",
        side_effect=[login_conn, me_auth_conn, logout_auth_conn],
    ):
        login_resp = client.post(
            "/api/auth/login", json={"username": "alice", "password": "correct-horse"}
        )
        assert login_resp.status_code == 200
        assert login_resp.get_json() == {
            "message": "Logged in successfully",
            "user": {"id": 10, "username": "alice"},
        }

        me_resp = client.get("/api/auth/me")
        assert me_resp.status_code == 200
        assert me_resp.get_json() == {
            "authenticated": True,
            "user": {"id": 10, "username": "alice"},
        }

        logout_resp = client.post("/api/auth/logout")
        assert logout_resp.status_code == 200
        assert logout_resp.get_json() == {"message": "Logged out successfully"}

    after_logout = client.get("/api/auth/me")
    assert after_logout.status_code == 200
    assert after_logout.get_json() == {"authenticated": False}


@pytest.mark.parametrize(
    "db_user",
    [
        None,
        {
            "user_id": 1,
            "username": "alice",
            "email": "alice@example.com",
            "password_hash": generate_password_hash("real-pass"),
        },
        {
            "user_id": 2,
            "username": "legacy",
            "email": "legacy@example.com",
            "password_hash": None,
        },
    ],
)
def test_login_invalid_credentials(client, db_user):
    conn, cursor = make_db_mock(fetchone=db_user)
    with patch.object(app_module, "get_db_connection", return_value=conn):
        resp = client.post(
            "/api/auth/login", json={"username": "alice", "password": "wrong-pass"}
        )

    assert resp.status_code == 401
    assert resp.get_json() == {"error": "Invalid username or password"}
    cursor.close.assert_called_once()
    conn.close.assert_called_once()


def test_login_db_connection_failed(client):
    with patch.object(app_module, "get_db_connection", return_value=None):
        resp = client.post("/api/auth/login", json={"username": "a", "password": "b"})

    assert resp.status_code == 500
    assert resp.get_json() == {"error": "Database connection failed"}


def test_logout_requires_login(client):
    resp = client.post("/api/auth/logout")
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]


def test_me_unauthenticated(client):
    resp = client.get("/api/auth/me")
    assert resp.status_code == 200
    assert resp.get_json() == {"authenticated": False}


# --- USERS API ---


def test_get_users_requires_login(client):
    resp = client.get("/api/users")
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]


def test_get_users_success(client):
    login_session(client, user_id=1)
    users_rows = [
        {"user_id": 2, "username": "bob", "email": "bob@example.com", "age": 30, "contact_number": "123"},
        {"user_id": 1, "username": "alice", "email": "alice@example.com", "age": 28, "contact_number": "456"},
    ]
    route_conn, cursor = make_db_mock(fetchall=users_rows)
    with patch.object(
        app_module, "get_db_connection", side_effect=[make_auth_conn(), route_conn]
    ):
        resp = client.get("/api/users")

    assert resp.status_code == 200
    assert resp.get_json() == users_rows
    cursor.close.assert_called_once()
    route_conn.close.assert_called_once()


def test_get_users_db_connection_failed(client):
    login_session(client, user_id=1)
    with patch.object(
        app_module, "get_db_connection", side_effect=[make_auth_conn(), None]
    ):
        resp = client.get("/api/users")

    assert resp.status_code == 500
    assert resp.get_json() == {"error": "Database connection failed"}


def test_create_user_success(client):
    login_session(client, user_id=1)
    route_conn, cursor = make_db_mock(lastrowid=99)
    payload = {
        "username": "charlie",
        "email": "charlie@example.com",
        "age": 33,
        "contact_number": "555-3333",
    }
    with patch.object(
        app_module, "get_db_connection", side_effect=[make_auth_conn(), route_conn]
    ):
        resp = client.post("/api/users", json=payload)

    assert resp.status_code == 201
    assert resp.get_json() == {"message": "User created", "id": 99}
    route_conn.commit.assert_called_once()
    cursor.close.assert_called_once()
    route_conn.close.assert_called_once()


def test_create_user_mysql_error(client):
    login_session(client, user_id=1)
    route_conn, _ = make_db_mock(execute_side_effect=mysql.connector.Error("bad query"))
    with patch.object(
        app_module, "get_db_connection", side_effect=[make_auth_conn(), route_conn]
    ):
        resp = client.post(
            "/api/users",
            json={"username": "x", "email": "x@y.com", "age": 20, "contact_number": "0"},
        )

    assert resp.status_code == 500
    assert "bad query" in resp.get_json()["error"]


def test_update_user_self_success(client):
    login_session(client, user_id=1)
    route_conn, cursor = make_db_mock()
    payload = {
        "username": "alice_updated",
        "email": "alice2@example.com",
        "age": 29,
        "contact_number": "999",
    }
    with patch.object(
        app_module,
        "get_db_connection",
        side_effect=[make_auth_conn(user_id=1), route_conn],
    ):
        resp = client.put("/api/users/1", json=payload)

    assert resp.status_code == 200
    assert resp.get_json() == {"message": "User updated"}
    cursor.execute.assert_called_once()
    route_conn.commit.assert_called_once()


def test_update_user_other_user_forbidden(client):
    login_session(client, user_id=1)
    with patch.object(app_module, "get_db_connection", return_value=make_auth_conn(user_id=1)):
        resp = client.put(
            "/api/users/2",
            json={"username": "hacker", "email": "h@x.com", "age": 20, "contact_number": "0"},
        )

    assert resp.status_code == 403
    assert resp.get_json() == {"error": "Unauthorized"}


def test_update_user_db_connection_failed(client):
    login_session(client, user_id=1)
    with patch.object(
        app_module, "get_db_connection", side_effect=[make_auth_conn(user_id=1), None]
    ):
        resp = client.put(
            "/api/users/1",
            json={"username": "a", "email": "a@b.com", "age": 20, "contact_number": "0"},
        )

    assert resp.status_code == 500
    assert resp.get_json() == {"error": "Database connection failed"}


def test_delete_user_self_success_and_logs_out(client):
    login_session(client, user_id=1)
    route_conn, cursor = make_db_mock()
    with patch.object(
        app_module,
        "get_db_connection",
        side_effect=[make_auth_conn(user_id=1), route_conn],
    ):
        resp = client.delete("/api/users/1")

    assert resp.status_code == 200
    assert resp.get_json() == {"message": "User deleted"}
    cursor.execute.assert_called_once_with("DELETE FROM users WHERE user_id = %s", (1,))
    route_conn.commit.assert_called_once()

    me_resp = client.get("/api/auth/me")
    assert me_resp.get_json() == {"authenticated": False}


def test_delete_user_other_user_forbidden(client):
    login_session(client, user_id=1)
    with patch.object(app_module, "get_db_connection", return_value=make_auth_conn(user_id=1)):
        resp = client.delete("/api/users/99")

    assert resp.status_code == 403
    assert resp.get_json() == {"error": "Unauthorized"}


def test_delete_user_mysql_error(client):
    login_session(client, user_id=1)
    route_conn, _ = make_db_mock(execute_side_effect=mysql.connector.Error("fk error"))
    with patch.object(
        app_module,
        "get_db_connection",
        side_effect=[make_auth_conn(user_id=1), route_conn],
    ):
        resp = client.delete("/api/users/1")

    assert resp.status_code == 500
    assert "fk error" in resp.get_json()["error"]


def test_get_user_news_success(client):
    login_session(client, user_id=1)
    expected = [{"news_id": 3, "title": "Hello", "body": "World", "user_id": 4}]
    route_conn, cursor = make_db_mock(fetchall=expected)
    with patch.object(
        app_module, "get_db_connection", side_effect=[make_auth_conn(), route_conn]
    ):
        resp = client.get("/api/users/4/news")

    assert resp.status_code == 200
    assert resp.get_json() == expected
    cursor.execute.assert_called_once_with(
        "SELECT * FROM news WHERE user_id = %s ORDER BY created_at DESC", (4,)
    )


def test_get_user_news_db_connection_failed(client):
    login_session(client, user_id=1)
    with patch.object(
        app_module, "get_db_connection", side_effect=[make_auth_conn(), None]
    ):
        resp = client.get("/api/users/4/news")

    assert resp.status_code == 500
    assert resp.get_json() == {"error": "Database connection failed"}


# --- NEWS API ---


def test_get_news_requires_login(client):
    resp = client.get("/api/news")
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]


def test_get_news_success(client):
    login_session(client, user_id=1)
    articles = [
        {"news_id": 1, "title": "Breaking", "body": "Story", "username": "alice"}
    ]
    route_conn, cursor = make_db_mock(fetchall=articles)
    with patch.object(
        app_module, "get_db_connection", side_effect=[make_auth_conn(), route_conn]
    ):
        resp = client.get("/api/news")

    assert resp.status_code == 200
    assert resp.get_json() == articles
    cursor.close.assert_called_once()
    route_conn.close.assert_called_once()


def test_get_news_db_connection_failed(client):
    login_session(client, user_id=1)
    with patch.object(
        app_module, "get_db_connection", side_effect=[make_auth_conn(), None]
    ):
        resp = client.get("/api/news")

    assert resp.status_code == 500
    assert resp.get_json() == {"error": "Database connection failed"}


def test_create_news_success_starts_background_thread(client):
    login_session(client, user_id=7)
    route_conn, cursor = make_db_mock(lastrowid=55)
    mock_thread = MagicMock()
    with (
        patch.object(
            app_module,
            "get_db_connection",
            side_effect=[make_auth_conn(user_id=7), route_conn],
        ),
        patch.object(app_module.threading, "Thread", return_value=mock_thread) as mock_thread_cls,
    ):
        resp = client.post(
            "/api/news", json={"title": "AI News", "body": "Detailed article body."}
        )

    assert resp.status_code == 201
    assert resp.get_json() == {"message": "News added"}
    cursor.execute.assert_called_once_with(
        "INSERT INTO news (title, body, user_id) VALUES (%s, %s, %s)",
        ("AI News", "Detailed article body.", 7),
    )
    route_conn.commit.assert_called_once()
    mock_thread_cls.assert_called_once_with(
        target=app_module.generate_news_image,
        args=(55, "AI News", "Detailed article body."),
    )
    mock_thread.start.assert_called_once()


def test_create_news_error_returns_500(client):
    login_session(client, user_id=1)
    route_conn, _ = make_db_mock()
    with patch.object(
        app_module, "get_db_connection", side_effect=[make_auth_conn(), route_conn]
    ):
        resp = client.post("/api/news", json={"title": "Missing body"})

    assert resp.status_code == 500
    assert "error" in resp.get_json()


def test_update_news_owner_success(client):
    login_session(client, user_id=1)
    route_conn, cursor = make_db_mock(fetchone={"user_id": 1})
    with patch.object(
        app_module, "get_db_connection", side_effect=[make_auth_conn(user_id=1), route_conn]
    ):
        resp = client.put("/api/news/10", json={"title": "New Title", "body": "New Body"})

    assert resp.status_code == 200
    assert resp.get_json() == {"message": "Success"}
    assert cursor.execute.call_count == 2
    assert cursor.execute.call_args_list[1][0][1] == ("New Title", "New Body", 10)
    route_conn.commit.assert_called_once()


def test_update_news_not_found(client):
    login_session(client, user_id=1)
    route_conn, _ = make_db_mock(fetchone=None)
    with patch.object(
        app_module, "get_db_connection", side_effect=[make_auth_conn(user_id=1), route_conn]
    ):
        resp = client.put("/api/news/404", json={"title": "T", "body": "B"})

    assert resp.status_code == 404
    assert resp.get_json() == {"error": "News not found"}


def test_update_news_not_owner_forbidden(client):
    login_session(client, user_id=1)
    route_conn, _ = make_db_mock(fetchone={"user_id": 99})
    with patch.object(
        app_module, "get_db_connection", side_effect=[make_auth_conn(user_id=1), route_conn]
    ):
        resp = client.put("/api/news/10", json={"title": "T", "body": "B"})

    assert resp.status_code == 403
    assert resp.get_json() == {"error": "Unauthorized"}


def test_delete_news_owner_success(client):
    login_session(client, user_id=1)
    route_conn, cursor = make_db_mock(fetchone={"user_id": 1})
    with patch.object(
        app_module, "get_db_connection", side_effect=[make_auth_conn(user_id=1), route_conn]
    ):
        resp = client.delete("/api/news/10")

    assert resp.status_code == 200
    assert resp.get_json() == {"message": "Success"}
    assert cursor.execute.call_args_list[1][0] == (
        "DELETE FROM news WHERE news_id=%s",
        (10,),
    )
    route_conn.commit.assert_called_once()


def test_delete_news_not_found(client):
    login_session(client, user_id=1)
    route_conn, _ = make_db_mock(fetchone=None)
    with patch.object(
        app_module, "get_db_connection", side_effect=[make_auth_conn(user_id=1), route_conn]
    ):
        resp = client.delete("/api/news/404")

    assert resp.status_code == 404
    assert resp.get_json() == {"error": "News not found"}


def test_delete_news_not_owner_forbidden(client):
    login_session(client, user_id=1)
    route_conn, _ = make_db_mock(fetchone={"user_id": 2})
    with patch.object(
        app_module, "get_db_connection", side_effect=[make_auth_conn(user_id=1), route_conn]
    ):
        resp = client.delete("/api/news/10")

    assert resp.status_code == 403
    assert resp.get_json() == {"error": "Unauthorized"}


def test_news_item_db_connection_failed(client):
    login_session(client, user_id=1)
    with patch.object(
        app_module, "get_db_connection", side_effect=[make_auth_conn(user_id=1), None]
    ):
        resp = client.delete("/api/news/10")

    assert resp.status_code == 500
    assert resp.get_json() == {"error": "Database connection failed"}


def test_news_item_mysql_error(client):
    login_session(client, user_id=1)
    route_conn, _ = make_db_mock(execute_side_effect=mysql.connector.Error("db err"))
    with patch.object(
        app_module, "get_db_connection", side_effect=[make_auth_conn(user_id=1), route_conn]
    ):
        resp = client.put("/api/news/10", json={"title": "T", "body": "B"})

    assert resp.status_code == 500
    assert "db err" in resp.get_json()["error"]


# --- BACKGROUND IMAGE GENERATION ---


def test_generate_news_image_flux_success(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module.app, "root_path", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    fake_response = MagicMock()
    fake_response.__enter__.return_value = fake_response
    fake_response.__exit__.return_value = False
    fake_response.read.return_value = b"JPEG_IMAGE_BYTES"

    db_conn, db_cursor = make_db_mock()

    with (
        patch.object(app_module.urllib.request, "urlopen", return_value=fake_response) as mock_open,
        patch.object(app_module.mysql.connector, "connect", return_value=db_conn),
    ):
        app_module.generate_news_image(12, "Tech Launch", "A" * 80)

    expected_img = tmp_path / "static" / "news_images" / "news_12.jpg"
    assert expected_img.read_bytes() == b"JPEG_IMAGE_BYTES"
    mock_open.assert_called_once()
    req_arg = mock_open.call_args[0][0]
    assert "model=flux" in req_arg.full_url
    assert "seed=12" in req_arg.full_url
    db_cursor.execute.assert_called_once_with(
        "UPDATE news SET image_url = %s WHERE news_id = %s",
        ("/static/news_images/news_12.jpg", 12),
    )
    db_conn.commit.assert_called_once()
    db_cursor.close.assert_called_once()
    db_conn.close.assert_called_once()


def test_generate_news_image_falls_back_to_turbo(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module.app, "root_path", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    fake_response = MagicMock()
    fake_response.__enter__.return_value = fake_response
    fake_response.__exit__.return_value = False
    fake_response.read.return_value = b"TURBO_BYTES"

    db_conn, db_cursor = make_db_mock()

    with (
        patch.object(
            app_module.urllib.request,
            "urlopen",
            side_effect=[RuntimeError("flux timeout"), fake_response],
        ) as mock_open,
        patch.object(app_module.mysql.connector, "connect", return_value=db_conn),
    ):
        app_module.generate_news_image(15, "Design", "Short body")

    assert mock_open.call_count == 2
    assert "model=flux" in mock_open.call_args_list[0][0][0].full_url
    assert "model=turbo" in mock_open.call_args_list[1][0][0].full_url
    assert (tmp_path / "static" / "news_images" / "news_15.jpg").read_bytes() == b"TURBO_BYTES"
    log_text = (tmp_path / "debug_log.txt").read_text()
    assert "[15] ERROR with flux: flux timeout" in log_text
    db_conn.commit.assert_called_once()
    db_cursor.close.assert_called_once()
    db_conn.close.assert_called_once()


def test_generate_news_image_all_models_fail(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module.app, "root_path", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    with (
        patch.object(
            app_module.urllib.request,
            "urlopen",
            side_effect=[RuntimeError("flux down"), RuntimeError("turbo down")],
        ),
        patch.object(app_module.mysql.connector, "connect") as mock_connect,
    ):
        app_module.generate_news_image(20, "Fail Case", "Body")

    mock_connect.assert_not_called()
    log_text = (tmp_path / "debug_log.txt").read_text()
    assert "[20] ERROR with flux: flux down" in log_text
    assert "[20] ERROR with turbo: turbo down" in log_text


# --- DATABASE SETUP TESTS ---


def test_init_db_seeds_when_empty():
    conn, cursor = make_db_mock()
    cursor.fetchone.return_value = (0,)
    cursor.fetchall.return_value = [(i,) for i in range(1, 11)]

    with patch.object(database_setup.mysql.connector, "connect", return_value=conn) as mock_connect:
        database_setup.init_db()

    mock_connect.assert_called_once_with(**database_setup.db_config)
    assert cursor.executemany.call_count == 2
    users_batch = cursor.executemany.call_args_list[0][0][1]
    news_batch = cursor.executemany.call_args_list[1][0][1]
    assert len(users_batch) == 10
    assert len(news_batch) == 30
    assert conn.commit.call_count == 2
    cursor.close.assert_called_once()
    conn.close.assert_called_once()


def test_init_db_skips_seed_when_data_exists():
    conn, cursor = make_db_mock()
    cursor.fetchone.return_value = (10,)

    with patch.object(database_setup.mysql.connector, "connect", return_value=conn):
        database_setup.init_db()

    cursor.executemany.assert_not_called()
    conn.commit.assert_not_called()
    cursor.close.assert_called_once()
    conn.close.assert_called_once()


def test_init_db_handles_mysql_error():
    with patch.object(
        database_setup.mysql.connector,
        "connect",
        side_effect=mysql.connector.Error("XAMPP offline"),
    ):
        database_setup.init_db()


# --- WHITE-BOX AUTH GUARDS, METHOD VALIDATION, CLEANUP & IMAGE EDGE CASES ---


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", "/api/users"),
        ("PUT", "/api/users/1"),
        ("DELETE", "/api/users/1"),
        ("GET", "/api/users/1/news"),
        ("POST", "/api/news"),
        ("PUT", "/api/news/1"),
        ("DELETE", "/api/news/1"),
    ],
)
def test_protected_endpoints_redirect_when_unauthenticated(client, method, path):
    resp = client.open(path, method=method)
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]


@pytest.mark.parametrize(
    "method,path,expected_status",
    [
        ("GET", "/api/auth/login", 405),
        ("DELETE", "/api/news", 405),
        ("GET", "/api/users/abc", 404),
        ("PUT", "/api/news/abc", 404),
    ],
)
def test_http_method_and_path_validation(client, method, path, expected_status):
    resp = client.open(path, method=method)
    assert resp.status_code == expected_status


def test_load_user_closes_resources_on_query_error():
    conn, cursor = make_db_mock(execute_side_effect=mysql.connector.Error("select failed"))
    with patch.object(app_module, "get_db_connection", return_value=conn):
        with pytest.raises(mysql.connector.Error):
            app_module.load_user("1")

    cursor.close.assert_called_once()
    conn.close.assert_called_once()


def test_handle_users_get_closes_resources_on_error(client):
    login_session(client, user_id=1)
    route_conn, cursor = make_db_mock(execute_side_effect=mysql.connector.Error("users query err"))
    with patch.object(
        app_module, "get_db_connection", side_effect=[make_auth_conn(), route_conn]
    ):
        resp = client.get("/api/users")

    assert resp.status_code == 500
    assert "users query err" in resp.get_json()["error"]
    cursor.close.assert_called_once()
    route_conn.close.assert_called_once()


def test_handle_single_user_put_closes_resources_on_error(client):
    login_session(client, user_id=1)
    route_conn, cursor = make_db_mock(execute_side_effect=mysql.connector.Error("update err"))
    with patch.object(
        app_module, "get_db_connection", side_effect=[make_auth_conn(user_id=1), route_conn]
    ):
        resp = client.put(
            "/api/users/1",
            json={"username": "a", "email": "a@b.com", "age": 20, "contact_number": "0"},
        )

    assert resp.status_code == 500
    assert "update err" in resp.get_json()["error"]
    cursor.close.assert_called_once()
    route_conn.close.assert_called_once()


def test_handle_news_get_closes_resources_on_error(client):
    login_session(client, user_id=1)
    route_conn, cursor = make_db_mock(execute_side_effect=mysql.connector.Error("news query err"))
    with patch.object(
        app_module, "get_db_connection", side_effect=[make_auth_conn(), route_conn]
    ):
        resp = client.get("/api/news")

    assert resp.status_code == 500
    assert "news query err" in resp.get_json()["error"]
    cursor.close.assert_called_once()
    route_conn.close.assert_called_once()


def test_handle_news_item_closes_resources_on_error(client):
    login_session(client, user_id=1)
    route_conn, cursor = make_db_mock(execute_side_effect=mysql.connector.Error("news item err"))
    with patch.object(
        app_module, "get_db_connection", side_effect=[make_auth_conn(user_id=1), route_conn]
    ):
        resp = client.delete("/api/news/10")

    assert resp.status_code == 500
    assert "news item err" in resp.get_json()["error"]
    cursor.close.assert_called_once()
    route_conn.close.assert_called_once()


def test_get_user_news_closes_resources_on_error(client):
    login_session(client, user_id=1)
    route_conn, cursor = make_db_mock(execute_side_effect=mysql.connector.Error("user news err"))
    with patch.object(
        app_module, "get_db_connection", side_effect=[make_auth_conn(), route_conn]
    ):
        with pytest.raises(mysql.connector.Error):
            client.get("/api/users/1/news")

    cursor.close.assert_called_once()
    route_conn.close.assert_called_once()


def test_generate_news_image_truncates_body_encodes_url_headers_and_reuses_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module.app, "root_path", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    existing_dir = tmp_path / "static" / "news_images"
    existing_dir.mkdir(parents=True)

    fake_response = MagicMock()
    fake_response.__enter__.return_value = fake_response
    fake_response.__exit__.return_value = False
    fake_response.read.return_value = b"REUSED_DIR_BYTES"
    db_conn, _ = make_db_mock()

    title = "AI & Tech: 100%?"
    long_body = "B" * 80

    with (
        patch.object(app_module.urllib.request, "urlopen", return_value=fake_response) as mock_open,
        patch.object(app_module.mysql.connector, "connect", return_value=db_conn),
    ):
        app_module.generate_news_image(33, title, long_body)

    req_arg = mock_open.call_args[0][0]
    expected_encoded = app_module.urllib.parse.quote(f"{title} {'B' * 50}".strip())
    assert f"/p/{expected_encoded}?" in req_arg.full_url
    assert "B" * 51 not in req_arg.full_url
    assert req_arg.get_header("User-agent").startswith("Mozilla/5.0")
    assert req_arg.get_header("Referer") == "https://pollinations.ai/"
    assert "image/*" in req_arg.get_header("Accept")
    assert (existing_dir / "news_33.jpg").read_bytes() == b"REUSED_DIR_BYTES"

