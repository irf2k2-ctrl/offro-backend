"""NOTE: sorts after test_banner_media.py on purpose (see test_guest_marketplace.py).
Contact OffrO: GET /support/associate - the associate WhatsApp number of the customer's CITY + COUNTRY, never anything else.
Run:  python -m pytest test_banner_media.py test_support_associate.py -q -W ignore"""
import sys
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import server

DB = sys.modules["database"].db
web = TestClient(server.app)
_n = [0]


def user(country, cities, wa, status="active", age=0, **extra):
    _n[0] += 1
    DB.dashboard_users.insert_one({"full_name": "Assoc %d" % _n[0], "mobile": "90000%05d" % _n[0], "email": "private@x.com", "country": country,
        "assigned_cities": cities, "whatsapp_number": wa, "status": status, "created_at": datetime.utcnow() - timedelta(days=age), **extra})


def get(country, city):
    return web.get("/support/associate", params={"country": country, "city": city})


@pytest.fixture(autouse=True)
def world():
    DB.dashboard_users.delete_many({})


def test_mumbai_customer_gets_the_mumbai_associate_only_as_digits():
    user("IN", ["Mumbai"], "+919876500001")
    user("IN", ["Pune"], "+919876500002")
    user("SA", ["Mumbai"], "+966501234567")          # same city name, other country
    r = get("IN", "Mumbai")
    assert r.status_code == 200 and r.json() == {"available": True, "whatsapp": "919876500001"}   # nothing else about the associate


def test_matching_is_case_and_space_tolerant():
    user("IN", ["Navi  Mumbai"], "+919876500003")
    assert get("in", " navi mumbai ").json()["whatsapp"] == "919876500003"


def test_no_city_match_means_not_available_never_a_country_only_or_global_fallback():
    user("IN", ["Pune"], "+919876500002")
    user("IN", ["*"], "+919876500009")                # "all cities" is not an assignment to Mumbai
    DB.settings.insert_one({"key": "social_links", "whatsapp": "919999999999"})
    assert get("IN", "Mumbai").json() == {"available": False}


def test_missing_or_invalid_inputs_are_safe():
    user("IN", ["Mumbai"], "+919876500001")
    for c, ci in (("", "Mumbai"), ("IN", ""), ("ZZ", "Mumbai"), (" ", " ")):
        assert get(c, ci).json() == {"available": False}
    assert web.get("/support/associate").json() == {"available": False}


def test_inactive_user_or_missing_or_invalid_number_is_ignored():
    user("IN", ["Mumbai"], "+919876500001", status="inactive")
    user("IN", ["Mumbai"], "")
    user("IN", ["Mumbai"], "12")
    assert get("IN", "Mumbai").json() == {"available": False}


def test_earliest_created_qualifying_associate_wins():
    user("IN", ["Mumbai"], "+919876500011", age=1)
    user("IN", ["Mumbai"], "+919876500010", age=5)
    assert get("IN", "Mumbai").json()["whatsapp"] == "919876500010"
