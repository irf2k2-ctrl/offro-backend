"""NOTE: sorts AFTER test_banner_media.py on purpose (it swaps the shared fake `database` at import).
Guest marketplace trace: the exact requests the Flutter app sends for a guest (no token) once its country + city are known -
GET /stores?limit=100&skip=0&city=<city>&country=<ISO>  and  GET /products-public?city=<city>&country=<ISO>.
Checks: country + city are applied, only ACTIVE stores (with a valid subscription) and only APPROVED / active / in-date products come
back, and a guest gets exactly what a signed-in customer gets (these public routes do not look at the caller).
Run:  python -m pytest test_guest_marketplace.py -q -W ignore"""
import sys
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

import server
from services import products as P

fake = sys.modules["database"].db
c = TestClient(server.app)


@pytest.fixture(autouse=True)
def _world():
    for col in ("accounts", "stores", "merchant_products", "subscriptions"):
        fake[col].delete_many({})
    fake.accounts.insert_one({"merchant_id": "m_in", "name": "Indian", "phone": "9876543210", "roles": ["merchant"]})
    fake.accounts.insert_one({"merchant_id": "m_sa", "name": "Saudi", "phone": "+966501234567", "phone_country": "SA", "roles": ["merchant"]})
    yield


def _store(mid, city, name, status="active", subscribed=True):
    sid = str(fake.stores.insert_one({"merchant_id": mid, "store_name": name, "city": city, "status": status}).inserted_id)
    if subscribed:
        fake.subscriptions.insert_one({"store_id": sid, "status": "active", "end_date": None})
    return sid


def _product(mid, sid, city, title, status="approved", is_active=True, days_left=20):
    fake.merchant_products.insert_one({
        "merchant_id": mid, "store_id": sid, "city": city, "title": title, "price": "10", "status": status, "is_active": is_active,
        "start_date": P.ist_today(), "end_date": P.ist_today() + timedelta(days=days_left), "description": "d", "image_url": "u"})


def _names(rows, key):
    return sorted(r[key] for r in rows)


def _world_two_countries():
    s_sa = _store("m_sa", "Riyadh", "SA live")
    s_in = _store("m_in", "Riyadh", "IN same-name city")          # same city name, other country: must never mix
    _store("m_sa", "Riyadh", "SA inactive", status="inactive")
    _store("m_sa", "Riyadh", "SA no subscription", subscribed=False)
    _store("m_sa", "Jeddah", "SA other city")
    _product("m_sa", s_sa, "Riyadh", "SA live product")
    _product("m_sa", s_sa, "Riyadh", "SA pending product", status="pending")
    _product("m_sa", s_sa, "Riyadh", "SA disabled product", is_active=False)
    _product("m_sa", s_sa, "Riyadh", "SA expired product", days_left=-3)
    _product("m_in", s_in, "Riyadh", "IN product")
    return s_sa


def test_guest_stores_request_applies_country_and_city():
    _world_two_countries()
    rows = c.get("/stores?limit=100&skip=0&city=Riyadh&country=SA").json()   # exactly what Api.fetchStores builds for a guest in SA
    assert _names(rows, "store_name") == ["SA live"]                            # active + subscribed + SA + Riyadh only


def test_guest_products_request_returns_only_published_products_of_that_country_and_city():
    _world_two_countries()
    rows = c.get("/products-public?city=Riyadh&country=SA").json()
    assert _names(rows, "title") == ["SA live product"]                         # approved + active + in date; no other country


def test_guest_and_signed_in_customer_get_identical_results():
    _world_two_countries()
    for path in ("/stores?limit=100&skip=0&city=Riyadh&country=SA", "/products-public?city=Riyadh&country=SA"):
        guest = c.get(path)
        signed_in = c.get(path, headers={"Authorization": "Bearer some-customer-token"})
        assert guest.status_code == signed_in.status_code == 200
        assert guest.json() == signed_in.json() and guest.json()


def test_each_country_only_sees_its_own_stores_and_products():
    _world_two_countries()
    assert _names(c.get("/stores?city=Riyadh&country=IN").json(), "store_name") == ["IN same-name city"]
    assert _names(c.get("/products-public?city=Riyadh&country=IN").json(), "title") == ["IN product"]
