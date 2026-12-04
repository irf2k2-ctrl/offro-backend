"""UI: the City multi-select and WhatsApp field of the Dashboard user form - the real page and JS in a headless browser against
mocked API responses. Run:  python -m pytest test_user_management_city_whatsapp_ui.py -q -W ignore"""
import json

import pytest

import test_dashboard_country_ui as base
from test_dashboard_country_ui import html, open_page, pw  # noqa: F401  (fixture + helpers of the sibling UI test)

CITIES = {"SA": [{"id": "1", "name": "Riyadh", "state": "", "country": "SA"}, {"id": "2", "name": "Jeddah", "state": "", "country": "SA"}],
          "JO": [{"id": "3", "name": "Amman", "state": "", "country": "JO"}], "NP": []}


def handler(req, path):
    if path.startswith("/admin/auth/cities"):
        iso = path.split("country=")[1].split("&")[0] if "country=" in path else ""
        rows = CITIES.get(iso, []) if iso else [c for v in CITIES.values() for c in v]
        return {"body": json.dumps(rows), "content_type": "application/json"}


def options(pg):
    return pg.eval_on_selector_all("#rbac_user_city_list .rbac-city-chk", "els => els.map(e => e.value)")


def label(pg):
    return pg.inner_text("#rbac_user_city_label")


def test_form_has_one_city_multiselect_and_no_assigned_cities_field(html):
    with pw.sync_playwright() as p:
        b, pg, calls = open_page(p, html, handler)
        pg.evaluate("rbacShowUserModal()")
        pg.wait_for_selector("#rbac_user_country option[value='SA']", state="attached")
        assert pg.query_selector("#rbac_city_checkboxes") is None and "Assigned Cities" not in pg.inner_text("#rbacUserModal")
        assert pg.query_selector("#rbac_user_country") and pg.query_selector("#rbac_user_whatsapp")
        b.close()


def test_cities_follow_the_selected_country_and_several_are_sent_on_save(html):
    with pw.sync_playwright() as p:
        b, pg, calls = open_page(p, html, handler)
        pg.evaluate("rbacShowUserModal()")
        pg.wait_for_selector("#rbac_user_country option[value='SA']", state="attached")
        pg.wait_for_function("document.querySelectorAll('#rbac_user_city_list .rbac-city-chk').length === 3")   # no country: every country's cities
        pg.select_option("#rbac_user_country", "SA")
        pg.wait_for_function("document.querySelectorAll('#rbac_user_city_list .rbac-city-chk').length === 2")
        assert options(pg) == ["Riyadh", "Jeddah"] and label(pg) == "Select cities..."
        pg.click("#rbac_user_city_btn")
        pg.check(".rbac-city-chk[value='Riyadh']"); pg.check(".rbac-city-chk[value='Jeddah']")
        assert label(pg) == "Riyadh, Jeddah"
        pg.select_option("#rbac_user_country", "JO")                                   # changing the country drops cities that do not belong
        pg.wait_for_function("document.querySelectorAll('#rbac_user_city_list .rbac-city-chk').length === 1")
        assert options(pg) == ["Amman"] and label(pg) == "Select cities..."
        pg.select_option("#rbac_user_country", "NP")                                   # a country without cities
        pg.wait_for_function("document.querySelector('#rbac_user_city_list').textContent.includes('No cities')")
        pg.select_option("#rbac_user_country", "SA")
        pg.wait_for_function("document.querySelectorAll('#rbac_user_city_list .rbac-city-chk').length === 2")
        pg.fill("#rbac_user_city_search", "jed")
        assert options(pg) == ["Jeddah"]
        pg.fill("#rbac_user_city_search", "")
        pg.check(".rbac-city-chk[value='Riyadh']"); pg.check(".rbac-city-chk[value='Jeddah']")
        pg.fill("#rbac_user_name", "Sami"); pg.fill("#rbac_user_mobile", "9000000077"); pg.fill("#rbac_user_pin", "1234")
        pg.fill("#rbac_user_whatsapp", "0501234567")
        pg.evaluate("document.getElementById('rbac_user_role').innerHTML = '<option value=\"r1\">Manager</option>'; document.getElementById('rbac_user_role').value='r1'")
        pg.evaluate("rbacSaveUser()")
        pg.wait_for_function("true")
        post = next(c for c in calls if c[0] == "POST" and c[1] == "/admin/auth/users")
        body = json.loads(post[2])
        assert body["assigned_cities"] == ["Riyadh", "Jeddah"] and body["country"] == "SA" and "city" not in body
        assert body["whatsapp_number"] == "0501234567" and body["mobile"] == "9000000077"
        b.close()


def test_all_cities_option(html):
    with pw.sync_playwright() as p:
        b, pg, calls = open_page(p, html, handler)
        pg.evaluate("rbacShowUserModal()")
        pg.wait_for_selector("#rbac_user_country option[value='SA']", state="attached")
        pg.click("#rbac_user_city_btn")
        pg.check(".rbac-city-all")
        assert label(pg) == "All cities" and pg.is_disabled(".rbac-city-chk[value='Riyadh']") if options(pg) else True
        assert pg.evaluate("Array.from(_rbacSelCities)") == ["*"]
        b.close()


def test_editing_loads_the_saved_cities_and_whatsapp(html, monkeypatch):
    users = [{"id": "u1", "full_name": "Asha", "mobile": "9000000011", "designation": "", "role_id": "r1", "role_name": "Manager", "status": "active",
              "assigned_cities": ["Jeddah", "Old Town"], "country": "SA", "country_name": "Saudi Arabia", "whatsapp_number": "+966501234567"}]
    monkeypatch.setattr(base, "USERS", users)
    with pw.sync_playwright() as p:
        b, pg, calls = open_page(p, html, handler)
        pg.evaluate("rbacShowUserModal('u1')")
        pg.wait_for_function("document.querySelector('#rbac_user_city_label').innerText === 'Jeddah, Old Town'")
        assert pg.input_value("#rbac_user_whatsapp") == "+966501234567" and pg.input_value("#rbac_user_mobile") == "9000000011"
        pg.click("#rbac_user_city_btn")
        assert pg.is_checked(".rbac-city-chk[value='Jeddah']") and pg.is_checked(".rbac-city-chk[value='Old Town']")   # saved city outside the master stays
        assert not pg.is_checked(".rbac-city-chk[value='Riyadh']")
        b.close()
