"""Usability and Accessibility (WCAG 2.1) Test Suite for NAUU News Portal.

Author: MD. ABU IMTIAZ

Verifies frontend HTML semantics, accessibility (a11y), form usability,
keyboard & modal behavior, color contrast, and user-facing feedback across:
    1. Document Metadata, Language & Responsive Viewport (WCAG 2.4.2, 3.1.1, 1.4.4)
    2. Semantic Landmarks, Skip Navigation & Heading Hierarchy (WCAG 1.3.1, 2.4.1, 2.4.6)
    3. Image Alt Text & Decorative SVG Handling (WCAG 1.1.1)
    4. Accessible Controls, Buttons, Links & ARIA State (WCAG 2.1.1, 4.1.2)
    5. Form Labels, Validation, Autocomplete & Error Clarity (WCAG 1.3.5, 3.3.1, 3.3.2)
    6. Modal Dialog Semantics, Focus & Keyboard Navigation (WCAG 2.1.1, 2.1.2, 4.1.2)
    7. Color Contrast (WCAG 1.4.3) & User-Facing Feedback / Usability
"""

from html.parser import HTMLParser
import os
import re
import sqlite3
import sys
from unittest.mock import MagicMock, patch

import jinja2
import mysql.connector
import pytest

REPO_DIR = os.path.dirname(os.path.abspath(__file__))
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

import app as app_module  # noqa: E402
import database_setup  # noqa: E402


# --- SELF-CONTAINED SQLITE ADAPTER & HTML INSPECTOR ---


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


class _UsabilitySQLiteCursor:
    """DB-API cursor mimicking mysql-connector dictionary/tuple cursors over SQLite."""

    def __init__(self, conn: sqlite3.Connection, dictionary: bool = False):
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


class _UsabilitySQLiteConnection:
    """MySQL-compatible connection backed by a shared SQLite database file."""

    def __init__(self, db_path: str):
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=10.0)
        self._conn.execute("PRAGMA foreign_keys = ON")

    def cursor(self, dictionary: bool = False):
        return _UsabilitySQLiteCursor(self._conn, dictionary=dictionary)

    def commit(self):
        self._conn.commit()

    def close(self):
        self._conn.close()


class _HTMLInspector(HTMLParser):
    """Lightweight stdlib HTML DOM analyzer that skips <script> and <style> contents."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.doctypes: list[str] = []
        self.html_attrs: dict[str, str | None] = {}
        self.metas: list[dict[str, str | None]] = []
        self.titles: list[str] = []
        self.landmarks: list[dict] = []
        self.headings: list[dict] = []
        self.images: list[dict[str, str | None]] = []
        self.svgs: list[dict[str, str | None]] = []
        self.buttons: list[dict] = []
        self.links: list[dict] = []
        self.labels: list[dict] = []
        self.controls: list[dict] = []
        self.forms: list[dict[str, str | None]] = []
        self.dialogs: list[dict[str, str | None]] = []
        self.groups: list[dict[str, str | None]] = []
        self.elements_by_id: dict[str, dict] = {}

        self._script_depth = 0
        self._style_depth = 0
        self._in_title = False
        self._title_parts: list[str] = []
        self._open_buttons: list[dict] = []
        self._open_labels: list[dict] = []
        self._open_headings: list[dict] = []
        self._open_links: list[dict] = []

    def handle_decl(self, decl: str):
        self.doctypes.append(decl.strip())

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]):
        tag_l = tag.lower()
        if tag_l == "script":
            self._script_depth += 1
            return
        if tag_l == "style":
            self._style_depth += 1
            return
        if self._script_depth or self._style_depth:
            return

        attr_map = dict(attrs)
        elem_id = attr_map.get("id")
        if elem_id:
            self.elements_by_id[elem_id] = {"tag": tag_l, "attrs": attr_map}

        if tag_l == "html":
            self.html_attrs = attr_map
        elif tag_l == "meta":
            self.metas.append(attr_map)
        elif tag_l == "title":
            self._in_title = True
            self._title_parts = []
        elif tag_l in ("nav", "main", "aside"):
            self.landmarks.append({"tag": tag_l, "attrs": attr_map})
        elif tag_l in ("h1", "h2", "h3", "h4", "h5", "h6"):
            entry = {"level": int(tag_l[1]), "attrs": attr_map, "_text": []}
            self.headings.append(entry)
            self._open_headings.append(entry)
        elif tag_l == "img":
            self.images.append(attr_map)
        elif tag_l == "svg":
            self.svgs.append(attr_map)
        elif tag_l == "button":
            entry = {"attrs": attr_map, "_text": []}
            self.buttons.append(entry)
            self._open_buttons.append(entry)
        elif tag_l == "a":
            entry = {"attrs": attr_map, "_text": []}
            self.links.append(entry)
            self._open_links.append(entry)
        elif tag_l == "label":
            entry = {"attrs": attr_map, "_text": []}
            self.labels.append(entry)
            self._open_labels.append(entry)
        elif tag_l in ("input", "textarea", "select"):
            self.controls.append({"tag": tag_l, "attrs": attr_map})
        elif tag_l == "form":
            self.forms.append(attr_map)

        if attr_map.get("role") == "dialog":
            self.dialogs.append(attr_map)
        if attr_map.get("role") == "group":
            self.groups.append(attr_map)

    def handle_endtag(self, tag: str):
        tag_l = tag.lower()
        if tag_l == "script":
            self._script_depth = max(0, self._script_depth - 1)
            return
        if tag_l == "style":
            self._style_depth = max(0, self._style_depth - 1)
            return
        if self._script_depth or self._style_depth:
            return

        if tag_l == "title" and self._in_title:
            self._in_title = False
            self.titles.append("".join(self._title_parts).strip())
        elif tag_l == "button" and self._open_buttons:
            btn = self._open_buttons.pop()
            btn["text"] = " ".join("".join(btn.pop("_text")).split())
        elif tag_l == "a" and self._open_links:
            link = self._open_links.pop()
            link["text"] = " ".join("".join(link.pop("_text")).split())
        elif tag_l == "label" and self._open_labels:
            lbl = self._open_labels.pop()
            lbl["text"] = " ".join("".join(lbl.pop("_text")).split())
        elif tag_l in ("h1", "h2", "h3", "h4", "h5", "h6") and self._open_headings:
            heading = self._open_headings.pop()
            heading["text"] = " ".join("".join(heading.pop("_text")).split())

    def handle_data(self, data: str):
        if self._script_depth or self._style_depth:
            return
        if self._in_title:
            self._title_parts.append(data)
        for container_list in (
            self._open_buttons,
            self._open_links,
            self._open_labels,
            self._open_headings,
        ):
            if container_list:
                container_list[-1]["_text"].append(data)


def _inspect_html(html_text: str) -> _HTMLInspector:
    """Parse an HTML document and return a populated _HTMLInspector."""
    inspector = _HTMLInspector()
    inspector.feed(html_text)
    inspector.close()
    return inspector


def _read_template(name: str) -> str:
    """Read raw template source from the repository directory."""
    with open(os.path.join(REPO_DIR, name), encoding="utf-8") as fh:
        return fh.read()


def _relative_luminance(hex_color: str) -> float:
    """Compute WCAG 2.1 relative luminance for a #RRGGBB hex color."""
    hex_val = hex_color.lstrip("#")
    channels = [int(hex_val[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
    linear = [
        c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
        for c in channels
    ]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    """Compute WCAG 2.1 contrast ratio between foreground and background hex colors."""
    l1 = _relative_luminance(fg_hex)
    l2 = _relative_luminance(bg_hex)
    lighter, darker = max(l1, l2), min(l1, l2)
    return (lighter + 0.05) / (darker + 0.05)


# --- FIXTURES ---


@pytest.fixture
def ui_client(tmp_path, monkeypatch):
    """Provide an isolated Flask test client wired to SQLite and repository templates."""
    db_path = str(tmp_path / "usability_news.db")
    monkeypatch.setitem(app_module.app.config, "TESTING", True)
    monkeypatch.setitem(app_module.app.config, "PROPAGATE_EXCEPTIONS", False)
    monkeypatch.setattr(app_module.app, "jinja_loader", jinja2.FileSystemLoader(REPO_DIR))

    def _connect(**kwargs):
        return _UsabilitySQLiteConnection(db_path)

    with (
        patch.object(app_module.mysql.connector, "connect", side_effect=_connect),
        patch.object(database_setup.mysql.connector, "connect", side_effect=_connect),
        patch.object(app_module.threading, "Thread", return_value=MagicMock()),
    ):
        database_setup.init_db(seed=False)
        with app_module.app.test_client() as client:
            yield client


@pytest.fixture
def rendered_pages(ui_client):
    """Render both unauthenticated /login and authenticated / pages once per test."""
    login_resp = ui_client.get("/login")
    assert login_resp.status_code == 200
    login_html = login_resp.get_data(as_text=True)

    reg_resp = ui_client.post(
        "/api/auth/register",
        json={
            "username": "imtiaz_reader",
            "email": "imtiaz@example.com",
            "password": "StrongPass!1",
            "gender": "Male",
            "age": "24",
            "contact_number": "555-0142",
        },
    )
    assert reg_resp.status_code == 201

    index_resp = ui_client.get("/")
    assert index_resp.status_code == 200
    index_html = index_resp.get_data(as_text=True)

    return {
        "client": ui_client,
        "login_html": login_html,
        "index_html": index_html,
        "login_dom": _inspect_html(login_html),
        "index_dom": _inspect_html(index_html),
    }


# --- 1. DOCUMENT METADATA, LANGUAGE & RESPONSIVE VIEWPORT (WCAG 2.4.2, 3.1.1, 1.4.4) ---


@pytest.mark.parametrize("page_key,expected_title", [("login_dom", "NAUU News Portal - Login"), ("index_dom", "NAUU News Portal")])
def test_a11y_document_doctype_lang_charset_and_title(rendered_pages, page_key, expected_title):
    dom = rendered_pages[page_key]
    assert any(d.lower() == "doctype html" for d in dom.doctypes)
    assert dom.html_attrs.get("lang") == "en"
    assert any((m.get("charset") or "").upper() == "UTF-8" for m in dom.metas)
    assert dom.titles == [expected_title]


@pytest.mark.parametrize("page_key", ["login_dom", "index_dom"])
def test_usability_responsive_viewport_allows_pinch_zoom(rendered_pages, page_key):
    dom = rendered_pages[page_key]
    viewports = [m for m in dom.metas if m.get("name") == "viewport"]
    assert len(viewports) == 1
    content = (viewports[0].get("content") or "").lower()
    assert "width=device-width" in content
    assert "initial-scale=1.0" in content
    assert "user-scalable=no" not in content
    assert "maximum-scale=1" not in content


def test_usability_portal_feed_uses_responsive_grid_breakpoints(rendered_pages):
    dom = rendered_pages["index_dom"]
    feed = dom.elements_by_id["newsFeed"]
    classes = (feed["attrs"].get("class") or "").split()
    for expected in ("grid-cols-1", "md:grid-cols-2", "lg:grid-cols-3", "xl:grid-cols-4"):
        assert expected in classes


# --- 2. SEMANTIC LANDMARKS, SKIP NAVIGATION & HEADING HIERARCHY (WCAG 1.3.1, 2.4.1, 2.4.6) ---


def test_a11y_login_page_has_main_landmark_and_single_h1(rendered_pages):
    dom = rendered_pages["login_dom"]
    assert [lm["tag"] for lm in dom.landmarks].count("main") == 1
    h1_headings = [h for h in dom.headings if h["level"] == 1]
    assert len(h1_headings) == 1
    assert "NAUU" in h1_headings[0]["text"]


def test_a11y_portal_has_labeled_landmarks_and_skip_to_main_link(rendered_pages):
    dom = rendered_pages["index_dom"]
    tags = [lm["tag"] for lm in dom.landmarks]
    assert tags.count("nav") == 1
    assert tags.count("aside") == 1
    assert tags.count("main") == 1

    nav = next(lm for lm in dom.landmarks if lm["tag"] == "nav")
    aside = next(lm for lm in dom.landmarks if lm["tag"] == "aside")
    main = next(lm for lm in dom.landmarks if lm["tag"] == "main")
    assert nav["attrs"].get("aria-label")
    assert aside["attrs"].get("aria-label")
    assert main["attrs"].get("id") == "mainContent"

    skip_links = [link for link in dom.links if link["attrs"].get("href") == "#mainContent"]
    assert len(skip_links) == 1
    assert "skip" in skip_links[0]["text"].lower()


@pytest.mark.parametrize("page_key", ["login_dom", "index_dom"])
def test_a11y_heading_hierarchy_never_skips_levels(rendered_pages, page_key):
    dom = rendered_pages[page_key]
    levels = [h["level"] for h in dom.headings]
    assert levels[0] == 1
    assert levels.count(1) == 1
    for prev_level, curr_level in zip(levels, levels[1:]):
        assert curr_level - prev_level <= 1, f"Skipped heading level from h{prev_level} to h{curr_level}"


def test_a11y_dynamic_js_card_headings_respect_hierarchy():
    index_src = _read_template("index.html")
    # Under <h2>Community</h2>, dynamic user cards must use <h3> rather than skipping to <h4>.
    assert '<h3 class="text-sm font-medium text-gray-200' in index_src
    # Under <h3>My Stories</h3>, dynamic user stories must use <h4> rather than skipping to <h5>.
    assert '<h4 class="font-bold text-sm text-gray-200' in index_src


# --- 3. IMAGE ALT TEXT & DECORATIVE SVG HANDLING (WCAG 1.1.1) ---


@pytest.mark.parametrize("page_key", ["login_dom", "index_dom"])
def test_a11y_all_static_images_have_non_empty_alt_attributes(rendered_pages, page_key):
    dom = rendered_pages[page_key]
    assert dom.images, "Expected rendered template to include <img> elements"
    for img in dom.images:
        alt = img.get("alt")
        assert alt is not None and alt.strip() != "", f"Missing alt attribute on <img>: {img}"


def test_a11y_dynamic_template_images_include_alt_attributes():
    index_src = _read_template("index.html")
    # Every dynamic <img tag generated inside JS template literals must specify alt=.
    dynamic_imgs = re.findall(r"<img\b[^>]*\$\{[^>]*>", index_src)
    assert len(dynamic_imgs) >= 6
    for tag in dynamic_imgs:
        assert "alt=" in tag, f"Dynamic <img> template missing alt attribute: {tag}"


@pytest.mark.parametrize("page_key", ["login_dom", "index_dom"])
def test_a11y_decorative_svgs_are_hidden_from_screen_readers(rendered_pages, page_key):
    dom = rendered_pages[page_key]
    assert dom.svgs, "Expected rendered template to include <svg> icons"
    for svg in dom.svgs:
        assert svg.get("aria-hidden") == "true", f"Decorative <svg> missing aria-hidden='true': {svg}"


# --- 4. ACCESSIBLE CONTROLS, BUTTONS, LINKS & ARIA STATE (WCAG 2.1.1, 4.1.2) ---


@pytest.mark.parametrize("page_key", ["login_dom", "index_dom"])
def test_a11y_all_buttons_have_accessible_names_and_explicit_types(rendered_pages, page_key):
    dom = rendered_pages[page_key]
    assert dom.buttons
    for btn in dom.buttons:
        attrs = btn["attrs"]
        btn_type = attrs.get("type")
        assert btn_type in ("button", "submit", "reset"), f"Button missing explicit type: {btn}"
        accessible_name = (attrs.get("aria-label") or btn.get("text") or "").strip()
        assert accessible_name != "", f"Icon or empty button lacks aria-label/text: {btn}"


def test_a11y_dynamic_story_action_buttons_have_types_and_labels():
    index_src = _read_template("index.html")
    assert 'type="button" aria-label="Edit story"' in index_src
    assert 'type="button" aria-label="Delete story"' in index_src


@pytest.mark.parametrize("page_key", ["login_dom", "index_dom"])
def test_usability_no_dead_placeholder_or_javascript_links(rendered_pages, page_key):
    dom = rendered_pages[page_key]
    for link in dom.links:
        href = (link["attrs"].get("href") or "").strip().lower()
        assert href not in ("", "#"), f"Dead anchor href found (use <button type='button'>): {link}"
        assert not href.startswith("javascript:"), f"javascript: href found: {link}"


def test_a11y_category_filters_expose_group_and_aria_pressed_state(rendered_pages):
    dom = rendered_pages["index_dom"]
    assert any(g.get("aria-label") == "Filter stories by category" for g in dom.groups)

    assert dom.elements_by_id["btn-All"]["attrs"].get("aria-pressed") == "true"
    assert dom.elements_by_id["btn-Tech"]["attrs"].get("aria-pressed") == "false"
    assert dom.elements_by_id["btn-Design"]["attrs"].get("aria-pressed") == "false"

    index_src = _read_template("index.html")
    assert "btn.setAttribute('aria-pressed', f === filter ? 'true' : 'false');" in index_src


def test_a11y_sidebar_toggle_exposes_aria_controls_and_expanded_state(rendered_pages):
    dom = rendered_pages["index_dom"]
    tray_btn = dom.elements_by_id["toggleTrayBtn"]["attrs"]
    assert tray_btn.get("aria-controls") == "userSidebar"
    assert tray_btn.get("aria-expanded") == "false"
    assert tray_btn.get("aria-label")

    index_src = _read_template("index.html")
    assert "toggleBtn.setAttribute('aria-expanded', isExpanded ? 'true' : 'false')" in index_src
    assert "toggleBtn.setAttribute('aria-expanded', 'false')" in index_src


# --- 5. FORM LABELS, VALIDATION, AUTOCOMPLETE & ERROR CLARITY (WCAG 1.3.5, 3.3.1, 3.3.2) ---


@pytest.mark.parametrize("page_key", ["login_dom", "index_dom"])
def test_a11y_all_visible_form_controls_have_valid_labels(rendered_pages, page_key):
    dom = rendered_pages[page_key]
    for_targets: set[str] = set()
    for lbl in dom.labels:
        target_id = lbl["attrs"].get("for")
        assert target_id, f"<label> missing 'for' attribute: {lbl}"
        assert target_id in dom.elements_by_id, f"<label for='{target_id}'> points to missing element"
        assert lbl.get("text", "").strip() != "", f"<label for='{target_id}'> has empty text"
        for_targets.add(target_id)

    for ctrl in dom.controls:
        attrs = ctrl["attrs"]
        if (attrs.get("type") or "").lower() == "hidden":
            continue
        ctrl_id = attrs.get("id")
        has_label = bool(ctrl_id and ctrl_id in for_targets)
        has_aria_label = bool((attrs.get("aria-label") or "").strip())
        assert has_label or has_aria_label, f"Visible form control lacks label or aria-label: {ctrl}"


def test_usability_form_input_types_validation_and_autocomplete(rendered_pages):
    login_dom = rendered_pages["login_dom"]
    index_dom = rendered_pages["index_dom"]

    # Login & Registration input types, required constraints, and autocomplete tokens
    assert login_dom.elements_by_id["loginUsername"]["attrs"].get("autocomplete") == "username"
    assert "required" in login_dom.elements_by_id["loginUsername"]["attrs"]
    assert login_dom.elements_by_id["loginPassword"]["attrs"].get("type") == "password"
    assert login_dom.elements_by_id["loginPassword"]["attrs"].get("autocomplete") == "current-password"
    assert "required" in login_dom.elements_by_id["loginPassword"]["attrs"]

    assert login_dom.elements_by_id["regEmail"]["attrs"].get("type") == "email"
    assert login_dom.elements_by_id["regEmail"]["attrs"].get("autocomplete") == "email"
    assert "required" in login_dom.elements_by_id["regEmail"]["attrs"]
    assert login_dom.elements_by_id["regPassword"]["attrs"].get("autocomplete") == "new-password"
    assert login_dom.elements_by_id["regContact"]["attrs"].get("autocomplete") == "tel"
    assert login_dom.elements_by_id["regAge"]["attrs"].get("type") == "number"
    assert "required" not in login_dom.elements_by_id["regAge"]["attrs"]
    assert login_dom.elements_by_id["regAge"]["attrs"].get("min") == "1"

    # Portal search, profile, and story forms
    assert index_dom.elements_by_id["searchInput"]["attrs"].get("type") == "search"
    assert "required" in index_dom.elements_by_id["modalUsername"]["attrs"]
    assert "required" in index_dom.elements_by_id["modalEmail"]["attrs"]
    assert index_dom.elements_by_id["modalEmail"]["attrs"].get("type") == "email"
    assert index_dom.elements_by_id["modalAge"]["attrs"].get("type") == "number"
    assert "required" not in index_dom.elements_by_id["modalAge"]["attrs"]
    assert "required" in index_dom.elements_by_id["newsTitle"]["attrs"]
    assert "required" in index_dom.elements_by_id["newsBody"]["attrs"]
    assert "required" in index_dom.elements_by_id["switchPasswordInput"]["attrs"]


def test_usability_api_error_messages_are_clear_and_actionable(ui_client):
    client = ui_client
    assert client.post(
        "/api/auth/register",
        json={"username": "u1", "email": "u1@example.com", "password": "Pass!1"},
    ).status_code == 201

    # Duplicate account
    dup = client.post(
        "/api/auth/register",
        json={"username": "u1", "email": "u1@example.com", "password": "Pass!2"},
    )
    assert dup.status_code == 400
    assert dup.get_json()["error"] == "Username or Email already exists"

    # Invalid login
    assert client.post("/api/auth/logout").status_code == 200
    bad_login = client.post(
        "/api/auth/login",
        json={"username": "u1", "password": "WrongPassword"},
    )
    assert bad_login.status_code == 401
    assert bad_login.get_json()["error"] == "Invalid username or password"

    # Nonexistent story & unauthorized action
    assert client.post(
        "/api/auth/register",
        json={"username": "u2", "email": "u2@example.com", "password": "Pass!2"},
    ).status_code == 201
    missing = client.put("/api/news/9999", json={"title": "T", "body": "B"})
    assert missing.status_code == 404
    assert missing.get_json()["error"] == "News not found"


# --- 6. MODAL DIALOG SEMANTICS, FOCUS & KEYBOARD NAVIGATION (WCAG 2.1.1, 2.1.2, 4.1.2) ---


@pytest.mark.parametrize("modal_id", ["switchUserModal", "userModal", "readModal"])
def test_a11y_modals_expose_dialog_role_aria_modal_and_valid_title(rendered_pages, modal_id):
    dom = rendered_pages["index_dom"]
    modal_attrs = dom.elements_by_id[modal_id]["attrs"]
    assert modal_attrs.get("role") == "dialog"
    assert modal_attrs.get("aria-modal") == "true"

    title_id = modal_attrs.get("aria-labelledby")
    assert title_id and title_id in dom.elements_by_id
    assert dom.elements_by_id[title_id]["tag"] in ("h1", "h2", "h3", "h4")


def test_a11y_modals_support_escape_key_dismissal_and_live_feed(rendered_pages):
    dom = rendered_pages["index_dom"]
    assert dom.elements_by_id["newsFeed"]["attrs"].get("aria-live") == "polite"

    index_src = _read_template("index.html")
    assert "e.key !== 'Escape'" in index_src
    assert "closeReadModal()" in index_src
    assert "closeSwitchModal()" in index_src
    assert "closeUserModal()" in index_src


def test_a11y_templates_preserve_visible_focus_indicators():
    login_src = _read_template("login.html")
    assert ".glass-input:focus" in login_src
    assert "box-shadow:" in login_src and "border-color:" in login_src

    index_src = _read_template("index.html")
    assert ".glass-input:focus" in index_src
    assert "focus:border-accent-" in index_src


# --- 7. COLOR CONTRAST (WCAG 1.4.3) & USER-FACING FEEDBACK / USABILITY ---


@pytest.mark.parametrize(
    "fg_hex,bg_hex,min_ratio,context",
    [
        ("#e5e5e5", "#050505", 7.0, "Primary body text on page background"),
        ("#ffffff", "#121212", 7.0, "Modal headings on modal surface"),
        ("#ffffff", "#171717", 7.0, "Card titles on card surface"),
        ("#ffffff", "#262626", 7.0, "Input text on input surface"),
        ("#9ca3af", "#050505", 4.5, "Muted gray-400 labels on page background"),
        ("#9ca3af", "#121212", 4.5, "Muted gray-400 text on modal background"),
        ("#9ca3af", "#262626", 4.5, "Muted gray-400 text on card item surface"),
        ("#ffffff", "#6366f1", 3.0, "Bold white button text on accent-primary"),
    ],
)
def test_a11y_color_palette_meets_wcag_contrast_ratios(fg_hex, bg_hex, min_ratio, context):
    ratio = _contrast_ratio(fg_hex, bg_hex)
    assert ratio >= min_ratio, f"{context} ({fg_hex} on {bg_hex}) contrast {ratio:.2f} < {min_ratio}"


def test_usability_portal_provides_empty_loading_and_confirmation_feedback():
    index_src = _read_template("index.html")
    assert "No stories found." in index_src
    assert "No stories yet." in index_src
    assert "Generating Magic..." in index_src
    assert 'confirm("Delete this story?")' in index_src
    assert "btn.innerText = 'Switching...';" in index_src
    assert "btn.disabled = true;" in index_src


def test_usability_personalized_greeting_tracks_signed_in_reader(rendered_pages):
    client = rendered_pages["client"]
    assert "imtiaz_reader" in rendered_pages["index_html"]

    me = client.get("/api/auth/me").get_json()["user"]
    uid = me["id"]
    assert client.put(
        f"/api/users/{uid}",
        json={
            "username": "md_abu_imtiaz",
            "email": "imtiaz@example.com",
            "age": "24",
            "contact_number": "555-0142",
        },
    ).status_code == 200

    refreshed_html = client.get("/").get_data(as_text=True)
    assert "md_abu_imtiaz" in refreshed_html
    assert "imtiaz_reader" not in refreshed_html
