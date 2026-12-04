"""Feature 3 (UI): the City dropdown and WhatsApp field of the Dashboard user form - the real page and JS in a headless browser against
mocked API responses. Run:  python -m pytest test_user_management_city_whatsapp_ui.py -q -W ignore"""
import json

import pytest

import test_dashboard_country_ui as base
from test_dashboard_country_ui import html, open_page, pw  # noqa: F401  (fixture + helpers of the sibling UI test)

CITIES = {"SA": [{"id": "1", "name": "Riyadh", "state": ""}, {"id": "2", "name": "Jeddah", "state": ""}],
          "JO": [{"id": "3", "name": "Amman", "state": ""}], "NP": []}


def handler(req, path):
    if path.startswith("/admin/auth/cities"):
        iso = path.split("country=")[1].split("&")[0] if "country=" in path else ""
        return {"body": json.dumps(CITIES.get(iso, [])), "content_type": "application/json"}


def options(pg):
    return pg.eval_on_selector_all("#rbac_user_city option", "els => els.map(e => e.textContent)")


def test_city_follows_the_selected_country_and_is_sent_on_save(html):
    with pw.sync_playwright() as p:
        b, pg, calls = open_page(p, html, handler)
        pg.evaluate("rbacShowUserModal()")
        pg.wait_for_selector("#rbac_user_country option[value='SA']", state="attached")
        assert pg.is_disabled("#rbac_user_city") and options(pg) == ["Select a country first"]
        pg.select_option("#rbac_user_country", "SA")
        pg.wait_for_function("document.querySelectorAll('#rbac_user_city option').length === 3")
        assert options(pg) == ["Select city...", "Riyadh", "Jeddah"] and not pg.is_disabled("#rbac_user_city")
        pg.select_option("#rbac_user_city", "Jeddah")
        pg.select_option("#rbac_user_country", "JO")                                   # changing the country reloads and clears the city
        pg.wait_for_function("document.querySelector('#rbac_user_city').textContent.includes('Amman')")
        assert options(pg) == ["Select city...", "Amman"] and pg.input_value("#rbac_user_city") == ""
        pg.select_option("#rbac_user_country", "NP")                                   # a country without cities
        pg.wait_for_function("document.querySelector('#rbac_user_city').textContent.includes('No cities')")
        assert pg.is_disabled("#rbac_user_city")
        pg.select_option("#rbac_user_country", "SA")
        pg.wait_for_function("document.querySelectorAll('#rbac_user_city option').length === 3")
        pg.select_option("#rbac_user_city", "Riyadh")
        pg.fill("#rbac_user_name", "Sami"); pg.fill("#rbac_user_mobile", "9000000077"); pg.fill("#rbac_user_pin", "1234")
        pg.fill("#rbac_user_whatsapp", "0501234567")
        pg.evaluate("document.getElementById('rbac_user_role').innerHTML = '<option value=\"r1\">Manager</option>'; document.getElementById('rbac_user_role').value='r1'")
        pg.evaluate("rbacSaveUser()")
        pg.wait_for_function("true")
        post = next(c for c in calls if c[0] == "POST" and c[1] == "/admin/auth/users")
        body = json.loads(post[2])
        assert body["city"] == "Riyadh" and body["whatsapp_number"] == "0501234567" and body["mobile"] == "9000000077" and body["country"] == "SA"
        assert "assigned_cities" in body
        b.close()


def test_editing_shows_the_saved_city_and_whatsapp_and_keeps_assigned_cities(html, monkeypatch):
    users = [{"id": "u1", "full_name": "Asha", "mobile": "9000000011", "designation": "", "role_id": "r1", "role_name": "Manager", "status": "active",
              "assigned_cities": ["Ballari"], "country": "SA", "country_name": "Saudi Arabia", "city": "Jeddah", "whatsapp_number": "+966501234567"}]
    monkeypatch.setattr(base, "USERS", users)
    with pw.sync_playwright() as p:
        b, pg, calls = open_page(p, html, handler)
        pg.evaluate("rbacShowUserModal('u1')")
        pg.wait_for_function("document.querySelector('#rbac_user_city').value === 'Jeddah'")
        assert pg.input_value("#rbac_user_whatsapp") == "+966501234567" and pg.input_value("#rbac_user_mobile") == "9000000011"
        assert pg.is_checked(".rbac-city-chk[value='Ballari']")                          # Assigned Cities untouched
        b.close()
