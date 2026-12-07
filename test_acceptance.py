"""User Acceptance Testing (UAT) Suite for NAUU News Portal.

Author: Syed Sultan Mortuza

Validates business requirements and end-user acceptance criteria (Given-When-Then)
across the NAUU News Portal user stories:
    - US-01: Visitor Access & Authentication Gate
    - US-02: Reader Onboarding, Sign-In, Account Switching & Sign-Out
    - US-03: News Story Publishing, Reading & Feed Discovery
    - US-04: Author Story Editing, Deletion & Ownership Protection
    - US-05: Profile Management, Community Directory & Account Deletion Cascade
    - US-06: Automated AI News Image Generation & Graceful Degradation
    - US-07: Portal UI Delivery & Database Outage Resilience
"""

import os
import re
import sqlite3
import sys
import threading
import time
from unittest.mock import MagicMock, patch

import jinja2
import mysql.connector
import pytest

REPO_DIR = os.path.dirname(os.path.abspath(__file__))
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

import app as app_module  # noqa: E402
import database_setup  # noqa: E402


# --- SELF-CONTAINED SQLITE RELATIONAL ADAPTER FOR ACCEPTANCE TESTING ---


def _translate_mysql_to_sqlite(query: str) -> str | None:
    """Translate MySQL DDL/DML statements used by app.py and database_setup.py to SQLite."""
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


class _AcceptanceSQLiteCursor:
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


class _AcceptanceSQLiteConnection:
    """MySQL-compatible connection backed by a shared SQLite database file."""

    def __init__(self, db_path: str):
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=10.0)
        self._conn.execute("PRAGMA foreign_keys = ON")

    def cursor(self, dictionary: bool = False):
        return _AcceptanceSQLiteCursor(self._conn, dictionary=dictionary)

    def commit(self):
        self._conn.commit()

    def close(self):
        self._conn.close()


class _FakeHTTPResponse:
    """Thread-safe context manager simulating urllib.request.urlopen responses."""

    def __init__(self, payload: bytes):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def read(self) -> bytes:
        return self._payload


def _register_reader(
    client,
    username: str,
    email: str,
    password: str,
    age: str | int | None = "25",
    contact: str = "555-0100",
    gender: str = "Male",
):
    """Register a user using the exact JSON payload contract from login.html."""
    return client.post(
        "/api/auth/register",
        json={
            "username": username,
            "email": email,
            "password": password,
            "gender": gender,
            "age": age,
            "contact_number": contact,
        },
    )


def _publish_story(client, title: str, body: str):
    """Publish a news story through POST /api/news."""
    return client.post("/api/news", json={"title": title, "body": body})


# --- ACCEPTANCE TEST FIXTURES ---


@pytest.fixture
def uat_env(tmp_path, monkeypatch):
    """Provide an isolated SQLite relational backend wired to app.py and database_setup.py."""
    db_path = str(tmp_path / "acceptance_news.db")
    monkeypatch.setitem(app_module.app.config, "TESTING", True)
    monkeypatch.setitem(app_module.app.config, "PROPAGATE_EXCEPTIONS", False)
    monkeypatch.setattr(app_module.app, "jinja_loader", jinja2.FileSystemLoader(REPO_DIR))

    def _connect(**kwargs):
        return _AcceptanceSQLiteConnection(db_path)

    with (
        patch.object(app_module.mysql.connector, "connect", side_effect=_connect),
        patch.object(database_setup.mysql.connector, "connect", side_effect=_connect),
    ):
        database_setup.init_db(seed=False)
        yield db_path


@pytest.fixture
def uat_client(uat_env):
    """Yield a client factory and DB path with background image threads stubbed out."""
    created_clients = []

    def _make_client():
        client = app_module.app.test_client()
        created_clients.append(client)
        return client

    with patch.object(app_module.threading, "Thread", return_value=MagicMock()):
        yield _make_client, uat_env


@pytest.fixture
def uat_live_image_env(uat_env, tmp_path, monkeypatch):
    """Provide a test client that executes real image-generation threads inside tmp_path."""
    monkeypatch.setattr(app_module.app, "root_path", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    spawned_threads: list[threading.Thread] = []
    real_thread_cls = threading.Thread

    def _tracked_thread(*args, **kwargs):
        thread = real_thread_cls(*args, **kwargs)
        spawned_threads.append(thread)
        return thread

    try:
        with (
            patch.object(app_module.threading, "Thread", side_effect=_tracked_thread),
            app_module.app.test_client() as client,
        ):
            yield client, uat_env, tmp_path, spawned_threads
    finally:
        for thread in spawned_threads:
            thread.join(timeout=5)


# --- US-01: VISITOR ACCESS & AUTHENTICATION GATE ---


def test_uat_us01_unauthenticated_visitor_redirected_to_login_portal(uat_client):
    """
    Given an unauthenticated visitor,
    When they visit the home page or check their auth status,
    Then they are redirected to /login with sign-in/register forms and reported unauthenticated.
    """
    make_client, _ = uat_client
    visitor = make_client()

    home_resp = visitor.get("/", follow_redirects=False)
    assert home_resp.status_code == 302
    assert "/login" in home_resp.headers["Location"]

    login_resp = visitor.get("/", follow_redirects=True)
    assert login_resp.status_code == 200
    login_html = login_resp.get_data(as_text=True)
    assert 'id="loginForm"' in login_html
    assert 'id="registerForm"' in login_html

    me_resp = visitor.get("/api/auth/me")
    assert me_resp.status_code == 200
    assert me_resp.get_json() == {"authenticated": False}


@pytest.mark.parametrize(
    "method,endpoint,payload",
    [
        ("GET", "/api/users", None),
        ("POST", "/api/users", {"username": "x", "email": "x@x.com", "age": 20, "contact_number": "1"}),
        ("PUT", "/api/users/1", {"username": "x", "email": "x@x.com", "age": 20, "contact_number": "1"}),
        ("DELETE", "/api/users/1", None),
        ("GET", "/api/news", None),
        ("POST", "/api/news", {"title": "T", "body": "B"}),
        ("PUT", "/api/news/1", {"title": "T", "body": "B"}),
        ("DELETE", "/api/news/1", None),
        ("GET", "/api/users/1/news", None),
        ("POST", "/api/auth/logout", None),
    ],
)
def test_uat_us01_unauthenticated_visitor_blocked_from_protected_apis(uat_client, method, endpoint, payload):
    """
    Given an unauthenticated visitor,
    When they request any protected user, news, or logout endpoint,
    Then access is denied via redirect to the login page.
    """
    make_client, _ = uat_client
    visitor = make_client()

    resp = visitor.open(endpoint, method=method, json=payload)
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]


def test_uat_us01_authenticated_reader_visiting_login_redirected_to_portal(uat_client):
    """
    Given an already signed-in reader,
    When they navigate to /login,
    Then they are redirected straight back to the main news portal.
    """
    make_client, _ = uat_client
    reader = make_client()
    assert _register_reader(reader, "sultan_reader", "sultan@example.com", "Pass!123").status_code == 201

    login_resp = reader.get("/login", follow_redirects=False)
    assert login_resp.status_code == 302
    assert login_resp.headers["Location"].endswith("/")


# --- US-02: READER ONBOARDING, SIGN-IN, ACCOUNT SWITCHING & SIGN-OUT ---


def test_uat_us02_new_reader_registers_and_enters_portal_immediately(uat_client):
    """
    Given a first-time reader on the login page,
    When they submit valid registration details,
    Then their account is created, they are signed in automatically, and / loads their portal.
    """
    make_client, _ = uat_client
    reader = make_client()

    reg = _register_reader(reader, "sultan_mortuza", "sultan.mortuza@example.com", "SecurePass!1", age="24")
    assert reg.status_code == 201
    reg_body = reg.get_json()
    assert reg_body["message"] == "Registered successfully"
    assert reg_body["user"]["username"] == "sultan_mortuza"
    assert isinstance(reg_body["user"]["id"], int)

    me = reader.get("/api/auth/me").get_json()
    assert me == {
        "authenticated": True,
        "user": {"id": reg_body["user"]["id"], "username": "sultan_mortuza"},
    }

    portal = reader.get("/")
    assert portal.status_code == 200
    portal_html = portal.get_data(as_text=True)
    assert "sultan_mortuza" in portal_html
    assert 'id="newsFeed"' in portal_html


def test_uat_us02_registration_accepts_blank_optional_age_from_form(uat_client):
    """
    Given a reader leaving the optional age input blank in the registration form,
    When they register,
    Then registration succeeds and their stored age is None.
    """
    make_client, _ = uat_client
    reader = make_client()

    reg = _register_reader(reader, "optional_age_user", "optage@example.com", "SecurePass!1", age="")
    assert reg.status_code == 201
    uid = reg.get_json()["user"]["id"]

    users = reader.get("/api/users").get_json()
    me = next(u for u in users if u["user_id"] == uid)
    assert me["age"] is None


@pytest.mark.parametrize(
    "dup_username,dup_email",
    [
        ("existing_reader", "fresh@example.com"),
        ("fresh_reader", "existing@example.com"),
    ],
)
def test_uat_us02_duplicate_username_or_email_rejected(uat_client, dup_username, dup_email):
    """
    Given an existing registered reader,
    When a second signup reuses the same username or email,
    Then registration is rejected with HTTP 400 and a duplicate-account error.
    """
    make_client, _ = uat_client
    first = make_client()
    second = make_client()
    assert _register_reader(first, "existing_reader", "existing@example.com", "StrongPass!1").status_code == 201

    dup = _register_reader(second, dup_username, dup_email, "StrongPass!2")
    assert dup.status_code == 400
    assert dup.get_json() == {"error": "Username or Email already exists"}


def test_uat_us02_returning_reader_signs_out_and_signs_back_in(uat_client):
    """
    Given a registered reader who signs out,
    When they revisit / and then sign back in with valid credentials,
    Then logout revokes portal access and login restores their authenticated session.
    """
    make_client, _ = uat_client
    reader = make_client()
    reg = _register_reader(reader, "returning_reader", "return@example.com", "MySecret!9")
    assert reg.status_code == 201
    uid = reg.get_json()["user"]["id"]

    logout_resp = reader.post("/api/auth/logout")
    assert logout_resp.status_code == 200
    assert logout_resp.get_json() == {"message": "Logged out successfully"}
    assert reader.get("/api/auth/me").get_json() == {"authenticated": False}
    assert reader.get("/", follow_redirects=False).status_code == 302

    login_resp = reader.post(
        "/api/auth/login",
        json={"username": "returning_reader", "password": "MySecret!9"},
    )
    assert login_resp.status_code == 200
    assert login_resp.get_json() == {
        "message": "Logged in successfully",
        "user": {"id": uid, "username": "returning_reader"},
    }
    assert reader.get("/").status_code == 200


def test_uat_us02_invalid_credentials_rejected(uat_client):
    """
    Given a registered reader account,
    When someone attempts login with a wrong password or unknown username,
    Then HTTP 401 is returned and the session remains unauthenticated.
    """
    make_client, _ = uat_client
    owner = make_client()
    assert _register_reader(owner, "valid_user", "valid@example.com", "Correct!1").status_code == 201

    attacker = make_client()
    for payload in (
        {"username": "valid_user", "password": "WrongPassword"},
        {"username": "nonexistent_user", "password": "Correct!1"},
    ):
        resp = attacker.post("/api/auth/login", json=payload)
        assert resp.status_code == 401
        assert resp.get_json() == {"error": "Invalid username or password"}
        assert attacker.get("/api/auth/me").get_json() == {"authenticated": False}


def test_uat_us02_community_sidebar_account_switch_workflow(uat_client):
    """
    Given Reader A and Reader B exist and Reader A is signed in on the portal,
    When Reader A uses the Switch Account login flow with Reader B's password,
    Then the active session and rendered portal switch to Reader B.
    """
    make_client, _ = uat_client
    reader_a = make_client()
    reader_b = make_client()

    assert _register_reader(reader_a, "reader_alpha", "alpha@example.com", "AlphaPass!1").status_code == 201
    reg_b = _register_reader(reader_b, "reader_beta", "beta@example.com", "BetaPass!2")
    assert reg_b.status_code == 201
    beta_id = reg_b.get_json()["user"]["id"]

    switch_resp = reader_a.post(
        "/api/auth/login",
        json={"username": "reader_beta", "password": "BetaPass!2"},
    )
    assert switch_resp.status_code == 200
    assert reader_a.get("/api/auth/me").get_json() == {
        "authenticated": True,
        "user": {"id": beta_id, "username": "reader_beta"},
    }

    home_html = reader_a.get("/").get_data(as_text=True)
    assert "reader_beta" in home_html
    assert f"openUserModal({beta_id})" in home_html


# --- US-03: NEWS STORY PUBLISHING, READING & FEED DISCOVERY ---


def test_uat_us03_author_publishes_story_visible_in_main_and_author_feeds(uat_client):
    """
    Given a signed-in author,
    When they publish a news story,
    Then it is saved and appears in both the global news feed with their username and their personal stories list.
    """
    make_client, _ = uat_client
    author = make_client()
    uid = _register_reader(author, "reporter_sultan", "reporter@example.com", "Pass!123").get_json()["user"]["id"]

    pub = _publish_story(author, "Campus Tech Fair 2026", "Students showcased robotics and AI projects.")
    assert pub.status_code == 201
    assert pub.get_json() == {"message": "News added"}

    global_feed = author.get("/api/news").get_json()
    assert len(global_feed) == 1
    assert global_feed[0]["title"] == "Campus Tech Fair 2026"
    assert global_feed[0]["body"] == "Students showcased robotics and AI projects."
    assert global_feed[0]["username"] == "reporter_sultan"
    assert global_feed[0]["user_id"] == uid

    my_stories = author.get(f"/api/users/{uid}/news").get_json()
    assert len(my_stories) == 1
    assert my_stories[0]["news_id"] == global_feed[0]["news_id"]
    assert my_stories[0]["title"] == "Campus Tech Fair 2026"


def test_uat_us03_news_feed_lists_newest_stories_first(uat_client):
    """
    Given an author publishes multiple stories sequentially,
    When readers load the main feed or the author's story list,
    Then stories are returned newest-first.
    """
    make_client, _ = uat_client
    author = make_client()
    uid = _register_reader(author, "chrono_author", "chrono@example.com", "Pass!123").get_json()["user"]["id"]

    titles = ["Morning Briefing", "Midday Update", "Evening Breaking News"]
    for title in titles:
        assert _publish_story(author, title, f"Body for {title}").status_code == 201
        time.sleep(0.015)

    feed_titles = [item["title"] for item in author.get("/api/news").get_json()]
    author_titles = [item["title"] for item in author.get(f"/api/users/{uid}/news").get_json()]
    assert feed_titles == list(reversed(titles))
    assert author_titles == list(reversed(titles))


def test_uat_us03_seeded_portal_provides_initial_community_and_stories(uat_env):
    """
    Given the database is initialized with default seed data,
    When a new reader registers and loads community members and news,
    Then the 10 seeded users plus the new reader and all 30 seeded stories are available.
    """
    database_setup.init_db(seed=True)
    with (
        patch.object(app_module.threading, "Thread", return_value=MagicMock()),
        app_module.app.test_client() as client,
    ):
        assert _register_reader(client, "seed_viewer", "viewer@example.com", "Pass!123").status_code == 201

        users = client.get("/api/users").get_json()
        news = client.get("/api/news").get_json()

        assert len(users) == 11
        assert any(u["username"] == "seed_viewer" for u in users)
        assert len(news) == 30
        assert all(item["username"].startswith("User_") for item in news)


def test_uat_us03_feed_payload_supports_portal_search_and_category_filters(uat_client):
    """
    Given stories across Tech, Design, and General topics,
    When the portal requests GET /api/news,
    Then each item provides the fields and content needed for frontend search and category filtering.
    """
    make_client, _ = uat_client
    author = make_client()
    assert _register_reader(author, "curator", "curator@example.com", "Pass!123").status_code == 201

    assert _publish_story(author, "Flask & Python Tips", "Clean SQL endpoints with AI models.").status_code == 201
    assert _publish_story(author, "Modern Web Design", "Glassmorphism UI and UX patterns in CSS.").status_code == 201
    assert _publish_story(author, "Local Food Festival", "Downtown street vendors gather this weekend.").status_code == 201

    stories = author.get("/api/news").get_json()
    required_keys = {"news_id", "title", "body", "image_url", "created_at", "user_id", "username"}
    assert all(required_keys.issubset(item.keys()) for item in stories)

    tech_matches = [
        item for item in stories
        if re.search(r"python|sql|flask|ai|data|tech", f"{item['title']} {item['body']}".lower())
    ]
    design_matches = [
        item for item in stories
        if re.search(r"design|css|web|ui|ux", f"{item['title']} {item['body']}".lower())
    ]
    search_matches = [
        item for item in stories
        if "festival" in item["title"].lower() or "festival" in item["body"].lower()
    ]

    assert [item["title"] for item in tech_matches] == ["Flask & Python Tips"]
    assert [item["title"] for item in design_matches] == ["Modern Web Design"]
    assert [item["title"] for item in search_matches] == ["Local Food Festival"]


# --- US-04: AUTHOR STORY EDITING, DELETION & OWNERSHIP PROTECTION ---


def test_uat_us04_author_can_edit_own_story(uat_client):
    """
    Given an author has published a story,
    When they update its title and body via PUT /api/news/<id>,
    Then the update succeeds and the edited content appears in both global and author feeds.
    """
    make_client, _ = uat_client
    author = make_client()
    uid = _register_reader(author, "editor_alice", "alice@example.com", "Pass!123").get_json()["user"]["id"]
    assert _publish_story(author, "Draft Headline", "Initial draft body.").status_code == 201

    news_id = author.get(f"/api/users/{uid}/news").get_json()[0]["news_id"]
    upd = author.put(
        f"/api/news/{news_id}",
        json={"title": "Final Published Headline", "body": "Corrected and expanded story body."},
    )
    assert upd.status_code == 200
    assert upd.get_json() == {"message": "Success"}

    feed_item = author.get("/api/news").get_json()[0]
    assert feed_item["title"] == "Final Published Headline"
    assert feed_item["body"] == "Corrected and expanded story body."


def test_uat_us04_author_can_delete_own_story(uat_client):
    """
    Given an author has two published stories,
    When they delete one story via DELETE /api/news/<id>,
    Then only that story is removed while their other story stays published.
    """
    make_client, _ = uat_client
    author = make_client()
    uid = _register_reader(author, "cleaner", "cleaner@example.com", "Pass!123").get_json()["user"]["id"]

    assert _publish_story(author, "Story To Keep", "Keep this content.").status_code == 201
    assert _publish_story(author, "Story To Delete", "Remove this content.").status_code == 201

    stories = author.get(f"/api/users/{uid}/news").get_json()
    delete_id = next(item["news_id"] for item in stories if item["title"] == "Story To Delete")

    del_resp = author.delete(f"/api/news/{delete_id}")
    assert del_resp.status_code == 200
    assert del_resp.get_json() == {"message": "Success"}

    remaining_titles = [item["title"] for item in author.get("/api/news").get_json()]
    assert remaining_titles == ["Story To Keep"]


def test_uat_us04_other_reader_cannot_edit_or_delete_another_authors_story(uat_client):
    """
    Given Author A published a story and Author B is signed in separately,
    When Author B tries to edit or delete Author A's story,
    Then both requests are rejected with HTTP 403 Unauthorized and the story remains unchanged.
    """
    make_client, _ = uat_client
    author_a = make_client()
    author_b = make_client()

    assert _register_reader(author_a, "author_a", "a@example.com", "PassA!123").status_code == 201
    assert _register_reader(author_b, "author_b", "b@example.com", "PassB!123").status_code == 201
    assert _publish_story(author_a, "Author A Original", "Untouched body.").status_code == 201

    story_id = author_a.get("/api/news").get_json()[0]["news_id"]

    put_resp = author_b.put(f"/api/news/{story_id}", json={"title": "Hijacked", "body": "Tampered"})
    del_resp = author_b.delete(f"/api/news/{story_id}")
    assert put_resp.status_code == 403
    assert put_resp.get_json() == {"error": "Unauthorized"}
    assert del_resp.status_code == 403
    assert del_resp.get_json() == {"error": "Unauthorized"}

    feed_item = author_a.get("/api/news").get_json()[0]
    assert feed_item["title"] == "Author A Original"
    assert feed_item["body"] == "Untouched body."


def test_uat_us04_edit_or_delete_nonexistent_story_returns_404(uat_client):
    """
    Given an authenticated reader,
    When they attempt to edit or delete a story ID that does not exist,
    Then the API returns HTTP 404 News not found.
    """
    make_client, _ = uat_client
    reader = make_client()
    assert _register_reader(reader, "reader404", "r404@example.com", "Pass!123").status_code == 201

    put_resp = reader.put("/api/news/999999", json={"title": "Missing", "body": "Missing"})
    del_resp = reader.delete("/api/news/999999")
    assert put_resp.status_code == 404
    assert put_resp.get_json() == {"error": "News not found"}
    assert del_resp.status_code == 404
    assert del_resp.get_json() == {"error": "News not found"}


# --- US-05: PROFILE MANAGEMENT, COMMUNITY DIRECTORY & ACCOUNT DELETION CASCADE ---


def test_uat_us05_community_directory_hides_password_hashes(uat_client):
    """
    Given multiple registered readers,
    When an authenticated user loads the Community directory via GET /api/users,
    Then members appear newest-first with public profile fields only and never expose password_hash.
    """
    make_client, _ = uat_client
    user1 = make_client()
    user2 = make_client()

    id1 = _register_reader(user1, "first_member", "first@example.com", "Pass1!123").get_json()["user"]["id"]
    id2 = _register_reader(user2, "second_member", "second@example.com", "Pass2!123").get_json()["user"]["id"]

    directory = user2.get("/api/users").get_json()
    assert [u["user_id"] for u in directory] == [id2, id1]
    for member in directory:
        assert set(member.keys()) == {"user_id", "username", "email", "age", "contact_number"}
        assert "password_hash" not in member


def test_uat_us05_user_updates_own_profile_with_numeric_and_blank_age(uat_client):
    """
    Given an authenticated user viewing their profile,
    When they update username, email, contact, and age (including numeric string and blank string),
    Then changes persist cleanly in the database and render on the portal.
    """
    make_client, _ = uat_client
    reader = make_client()
    uid = _register_reader(reader, "old_profile", "old@example.com", "Pass!123", age="22").get_json()["user"]["id"]

    upd_num = reader.put(
        f"/api/users/{uid}",
        json={
            "username": "updated_sultan",
            "email": "updated@example.com",
            "age": "31",
            "contact_number": "555-9999",
        },
    )
    assert upd_num.status_code == 200
    assert upd_num.get_json() == {"message": "User updated"}

    profile = next(u for u in reader.get("/api/users").get_json() if u["user_id"] == uid)
    assert profile["username"] == "updated_sultan"
    assert profile["email"] == "updated@example.com"
    assert profile["age"] == 31
    assert profile["contact_number"] == "555-9999"
    assert "updated_sultan" in reader.get("/").get_data(as_text=True)

    upd_blank = reader.put(
        f"/api/users/{uid}",
        json={
            "username": "updated_sultan",
            "email": "updated@example.com",
            "age": "",
            "contact_number": "555-9999",
        },
    )
    assert upd_blank.status_code == 200
    profile_after_blank = next(u for u in reader.get("/api/users").get_json() if u["user_id"] == uid)
    assert profile_after_blank["age"] is None


def test_uat_us05_user_cannot_update_or_delete_another_users_profile(uat_client):
    """
    Given User A and User B exist,
    When User B tries to modify or delete User A's profile,
    Then both actions fail with HTTP 403 Unauthorized and User A remains unchanged.
    """
    make_client, _ = uat_client
    user_a = make_client()
    user_b = make_client()

    id_a = _register_reader(user_a, "protected_user", "prot@example.com", "PassA!123").get_json()["user"]["id"]
    assert _register_reader(user_b, "other_user", "other@example.com", "PassB!123").status_code == 201

    put_resp = user_b.put(
        f"/api/users/{id_a}",
        json={"username": "hacked", "email": "hack@example.com", "age": "99", "contact_number": "000"},
    )
    del_resp = user_b.delete(f"/api/users/{id_a}")
    assert put_resp.status_code == 403
    assert put_resp.get_json() == {"error": "Unauthorized"}
    assert del_resp.status_code == 403
    assert del_resp.get_json() == {"error": "Unauthorized"}

    target = next(u for u in user_a.get("/api/users").get_json() if u["user_id"] == id_a)
    assert target["username"] == "protected_user"


def test_uat_us05_deleting_own_account_logs_out_and_cascades_stories(uat_client):
    """
    Given User A and User B both have published stories,
    When User A deletes their own account,
    Then User A is logged out, User A and their stories are removed via CASCADE, and User B's data remains intact.
    """
    make_client, _ = uat_client
    user_a = make_client()
    user_b = make_client()

    id_a = _register_reader(user_a, "departing_user", "depart@example.com", "PassA!123").get_json()["user"]["id"]
    id_b = _register_reader(user_b, "staying_user", "stay@example.com", "PassB!123").get_json()["user"]["id"]

    assert _publish_story(user_a, "Departing Story 1", "Will cascade delete.").status_code == 201
    assert _publish_story(user_a, "Departing Story 2", "Will cascade delete.").status_code == 201
    assert _publish_story(user_b, "Staying Story", "Must remain visible.").status_code == 201

    del_resp = user_a.delete(f"/api/users/{id_a}")
    assert del_resp.status_code == 200
    assert del_resp.get_json() == {"message": "User deleted"}
    assert user_a.get("/api/auth/me").get_json() == {"authenticated": False}

    remaining_users = user_b.get("/api/users").get_json()
    assert [u["user_id"] for u in remaining_users] == [id_b]

    remaining_news = user_b.get("/api/news").get_json()
    assert len(remaining_news) == 1
    assert remaining_news[0]["title"] == "Staying Story"
    assert remaining_news[0]["user_id"] == id_b


def test_uat_us05_authenticated_user_can_add_member_via_users_api(uat_client):
    """
    Given an authenticated user,
    When they submit a new member profile to POST /api/users,
    Then HTTP 201 is returned with the created user ID and the member appears in GET /api/users.
    """
    make_client, _ = uat_client
    admin_like = make_client()
    assert _register_reader(admin_like, "portal_member", "member@example.com", "Pass!123").status_code == 201

    create_resp = admin_like.post(
        "/api/users",
        json={
            "username": "guest_writer",
            "email": "guest@example.com",
            "age": "29",
            "contact_number": "555-0199",
        },
    )
    assert create_resp.status_code == 201
    body = create_resp.get_json()
    assert body["message"] == "User created"
    assert isinstance(body["id"], int)

    users = admin_like.get("/api/users").get_json()
    created = next(u for u in users if u["user_id"] == body["id"])
    assert created["username"] == "guest_writer"
    assert created["age"] == 29


# --- US-06: AUTOMATED AI NEWS IMAGE GENERATION & GRACEFUL DEGRADATION ---


def test_uat_us06_publishing_story_generates_ai_image_and_updates_feed(uat_live_image_env):
    """
    Given a signed-in author publishes a new story while the AI image service is available,
    When the background image task completes,
    Then static/news_images/news_<id>.jpg is saved and image_url is updated in GET /api/news.
    """
    client, _, tmp_path, spawned_threads = uat_live_image_env
    assert _register_reader(client, "visual_author", "visual@example.com", "Pass!123").status_code == 201

    fake_jpeg = b"\xff\xd8\xff\xe0FAKE_ACCEPTANCE_IMAGE"
    with patch.object(app_module.urllib.request, "urlopen", return_value=_FakeHTTPResponse(fake_jpeg)):
        pub = _publish_story(client, "AI Astronomy Breakthrough", "Telescopes capture distant exoplanets.")
        assert pub.status_code == 201
        assert len(spawned_threads) == 1
        spawned_threads[0].join(timeout=5)
        assert not spawned_threads[0].is_alive()

    items = client.get("/api/news").get_json()
    assert len(items) == 1
    news_id = items[0]["news_id"]
    expected_url = f"/static/news_images/news_{news_id}.jpg"
    assert items[0]["image_url"] == expected_url

    img_path = tmp_path / "static" / "news_images" / f"news_{news_id}.jpg"
    assert img_path.exists()
    assert img_path.read_bytes() == fake_jpeg


def test_uat_us06_ai_image_generation_falls_back_to_turbo_when_flux_fails(uat_live_image_env):
    """
    Given the primary 'flux' AI image model fails during story creation,
    When the background generator automatically retries with 'turbo',
    Then the story receives its generated image file and updated image_url.
    """
    client, _, tmp_path, spawned_threads = uat_live_image_env
    assert _register_reader(client, "fallback_author", "fb@example.com", "Pass!123").status_code == 201

    turbo_jpeg = b"\xff\xd8\xff\xe0TURBO_FALLBACK_IMAGE"

    def _urlopen_flux_fails(req, timeout=30):
        if "model=flux" in req.full_url:
            raise RuntimeError("flux model unavailable")
        return _FakeHTTPResponse(turbo_jpeg)

    with patch.object(app_module.urllib.request, "urlopen", side_effect=_urlopen_flux_fails):
        assert _publish_story(client, "Fallback Image Test", "Testing turbo fallback.").status_code == 201
        assert len(spawned_threads) == 1
        spawned_threads[0].join(timeout=5)

    items = client.get("/api/news").get_json()
    news_id = items[0]["news_id"]
    assert items[0]["image_url"] == f"/static/news_images/news_{news_id}.jpg"
    assert (tmp_path / "static" / "news_images" / f"news_{news_id}.jpg").read_bytes() == turbo_jpeg


def test_uat_us06_story_stays_published_when_all_ai_image_models_fail(uat_live_image_env):
    """
    Given both 'flux' and 'turbo' AI image models are unreachable,
    When an author publishes a story,
    Then the story still publishes with HTTP 201, image_url stays None, and failures are logged to debug_log.txt.
    """
    client, _, tmp_path, spawned_threads = uat_live_image_env
    assert _register_reader(client, "resilient_author", "res@example.com", "Pass!123").status_code == 201

    with patch.object(app_module.urllib.request, "urlopen", side_effect=RuntimeError("network unreachable")):
        pub = _publish_story(client, "Story Without Image", "Content remains readable even if AI fails.")
        assert pub.status_code == 201
        assert len(spawned_threads) == 1
        spawned_threads[0].join(timeout=5)

    items = client.get("/api/news").get_json()
    assert len(items) == 1
    assert items[0]["title"] == "Story Without Image"
    assert items[0]["image_url"] is None

    news_id = items[0]["news_id"]
    log_path = tmp_path / "debug_log.txt"
    assert log_path.exists()
    log_text = log_path.read_text()
    assert f"[{news_id}] ERROR with flux:" in log_text
    assert f"[{news_id}] ERROR with turbo:" in log_text


# --- US-07: PORTAL UI DELIVERY & DATABASE OUTAGE RESILIENCE ---


def test_uat_us07_portal_renders_required_reader_and_login_ui_components(uat_client):
    """
    Given a user visits /login unauthenticated and / once authenticated,
    When the HTML pages render,
    Then all expected UI containers, filters, search input, and modals are present.
    """
    make_client, _ = uat_client
    client = make_client()

    login_html = client.get("/login").get_data(as_text=True)
    for element_id in ('id="loginForm"', 'id="registerForm"', 'id="bearBox"'):
        assert element_id in login_html

    assert _register_reader(client, "ui_reader", "ui@example.com", "Pass!123").status_code == 201

    portal_html = client.get("/").get_data(as_text=True)
    for element_id in (
        'id="userSidebar"',
        'id="storiesReel"',
        'id="newsFeed"',
        'id="searchInput"',
        'id="btn-All"',
        'id="btn-Tech"',
        'id="btn-Design"',
        'id="userModal"',
        'id="readModal"',
        'id="switchUserModal"',
    ):
        assert element_id in portal_html


def test_uat_us07_database_outage_returns_graceful_errors(uat_client):
    """
    Given the MySQL database is unreachable,
    When users submit auth requests or authenticated readers hit protected feed/user endpoints,
    Then the API fails gracefully with HTTP 500 and a JSON Database connection failed message.
    """
    make_client, db_path = uat_client
    authed_client = make_client()
    assert _register_reader(authed_client, "outage_user", "outage@example.com", "Pass!123").status_code == 201

    anon_client = make_client()
    with patch.object(app_module, "get_db_connection", return_value=None):
        reg_fail = anon_client.post(
            "/api/auth/register",
            json={"username": "u", "email": "u@example.com", "password": "p"},
        )
        login_fail = anon_client.post(
            "/api/auth/login",
            json={"username": "outage_user", "password": "Pass!123"},
        )
        assert reg_fail.status_code == 500
        assert reg_fail.get_json() == {"error": "Database connection failed"}
        assert login_fail.status_code == 500
        assert login_fail.get_json() == {"error": "Database connection failed"}

    for endpoint in ("/api/news", "/api/users"):
        # First connection resolves Flask-Login's load_user; second fails inside the route handler.
        with patch.object(
            app_module,
            "get_db_connection",
            side_effect=[_AcceptanceSQLiteConnection(db_path), None],
        ):
            resp = authed_client.get(endpoint)
            assert resp.status_code == 500
            assert resp.get_json() == {"error": "Database connection failed"}
