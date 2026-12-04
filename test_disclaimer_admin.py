"""Feature 1: Administrator > Content & Settings > Disclaimer (Super Admin only), stored by the existing Legal Documents / Translations
architecture (slug "disclaimer"). Run:  python -m pytest test_disclaimer_admin.py -q -W ignore"""
import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import public as PUB
from routers import translations_admin as TA
from routers import translations_public as TP
from translation_test_support import DB, add_ar, editor, fake_super, put, publish, setup_env, super_admin, sync_fixture_keys, viewer

HERE = os.path.dirname(os.path.abspath(__file__))
app = FastAPI()
app.include_router(TA.router, prefix="/admin")
app.include_router(TP.router)
app.include_router(PUB.router)
web = TestClient(app)
EN = "Please note that OffrO is an online marketplace and intermediary. Listings are provided by third parties."
AR = "يرجى العلم أن أوفرو سوق إلكتروني ووسيط."


@pytest.fixture(autouse=True)
def staging(monkeypatch):
    setup_env(monkeypatch, "staging")
    sync_fixture_keys()


def legal(lang=None):
    return web.get("/legal/disclaimer", params={"lang": lang} if lang else None)


class TestNoHardcodedContent:
    def test_nothing_is_served_until_an_administrator_enters_it(self):
        assert legal().status_code == 404 and legal("ar").status_code == 404
        assert "disclaimer" not in [d["slug"] for d in web.get("/legal/documents").json()["documents"]]       # hidden while it has no text

    def test_no_wording_is_hardcoded_in_the_page_script_or_backend_catalog(self):
        html = open(os.path.join(HERE, "templates", "admin_dashboard.html"), encoding="utf-8").read()
        js = open(os.path.join(HERE, "static", "js", "disclaimer.js"), encoding="utf-8").read()
        for text in (html, js):
            assert "online marketplace" not in text and "intermediary" not in text


class TestEnglishFlow:
    def test_first_save_creates_then_later_saves_update(self):
        sa = super_admin()
        r = web.post("/admin/translations/documents", headers=sa, json={"slug": "disclaimer", "title": "Disclaimer", "content": EN, "audience": "customer"})
        assert r.status_code == 200, r.text
        assert legal().json()["content"] == EN and legal().json()["slug"] == "disclaimer"
        r = web.put("/admin/translations/documents/disclaimer/english", headers=sa, json={"content": EN + " Updated."})
        assert r.status_code == 200 and legal().json()["content"] == EN + " Updated."          # live at once, no app build
        assert {"slug": "disclaimer", "title": "Disclaimer", "audience": "customer"} in web.get("/legal/documents").json()["documents"]

    def test_empty_text_is_refused(self):
        sa = super_admin()
        assert web.post("/admin/translations/documents", headers=sa, json={"slug": "disclaimer", "title": "Disclaimer", "content": "  "}).status_code == 422

    def test_creating_twice_is_refused_so_the_page_switches_to_update(self):
        sa = super_admin()
        web.post("/admin/translations/documents", headers=sa, json={"slug": "disclaimer", "title": "Disclaimer", "content": EN})
        assert web.post("/admin/translations/documents", headers=sa, json={"slug": "disclaimer", "title": "Disclaimer", "content": "x"}).status_code == 409


class TestLanguagesAreIndependent:
    def test_translation_is_a_draft_until_published_and_then_served_for_that_language_only(self):
        sa = super_admin()
        assert add_ar(sa).status_code == 200
        web.post("/admin/translations/documents", headers=sa, json={"slug": "disclaimer", "title": "Disclaimer", "content": EN})
        v = web.get("/admin/translations/documents/disclaimer", headers=sa, params={"lang": "ar"}).json()
        assert v["english"] == EN and v["value"] is None and v["status"] == "missing"
        assert put(sa, "doc_disclaimer", AR, "ar").status_code == 200
        assert legal("ar").json()["content"] == EN and legal("ar").json()["translated"] is False         # a draft is never served
        assert publish(sa, "ar", "documents").status_code == 200
        j = legal("ar").json()
        assert j["content"] == AR and j["translated"] is True and j["direction"] == "rtl"
        assert legal().json()["content"] == EN                                                          # English untouched
        web.put("/admin/translations/documents/disclaimer/english", headers=sa, json={"content": EN + " v2"})
        assert legal("ar").json()["content"] == AR                                                      # the translation is not overwritten

    def test_a_language_without_a_published_translation_gets_english(self):
        sa = super_admin()
        web.post("/admin/translations/documents", headers=sa, json={"slug": "disclaimer", "title": "Disclaimer", "content": EN})
        assert legal("hi").json()["content"] == EN and legal("fr").json()["translated"] is False


class TestSuperAdminOnly:
    def test_other_roles_cannot_create_edit_or_publish(self):
        sa = super_admin()
        web.post("/admin/translations/documents", headers=sa, json={"slug": "disclaimer", "title": "Disclaimer", "content": EN})
        add_ar(sa)
        for h in (editor(), viewer(), fake_super()):
            assert web.post("/admin/translations/documents", headers=h, json={"slug": "x_doc", "title": "X", "content": "x"}).status_code == 403
            assert web.put("/admin/translations/documents/disclaimer/english", headers=h, json={"content": "hack"}).status_code == 403
            assert web.post("/admin/translations/publish", headers=h, json={"lang": "ar", "track": "documents"}).status_code == 403
        assert legal().json()["content"] == EN
        assert web.put("/admin/translations/documents/disclaimer/english", json={"content": "x"}).status_code in (401, 403)

    def test_the_page_hides_the_tab_from_everyone_but_super_admin(self):
        html = open(os.path.join(HERE, "templates", "admin_dashboard.html"), encoding="utf-8").read()
        assert '"__super_admin_only": ["about","overview","disclaimer"]' in html


class TestPageWiring:
    @pytest.fixture(scope="class")
    def html(self):
        return open(os.path.join(HERE, "templates", "admin_dashboard.html"), encoding="utf-8").read()

    def test_tab_sits_next_to_terms_and_conditions(self, html):
        a = html.index("showSection('terms',this)"); b = html.index("showSection('disclaimer',this)"); c = html.index("showSection('policies',this)")
        assert a < b < c
        assert 'id="section-disclaimer"' in html and "DisclaimerAdmin.open()" in html and "/static/js/disclaimer.js" in html

    def test_existing_terms_tab_is_unchanged(self, html):
        for needle in ('id="merchant_terms"', 'id="user_terms"', "saveTerms('merchant')", "saveTerms('user')", 'fetch("/admin/terms/"+type'):
            assert needle in html
