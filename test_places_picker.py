"""Store location picker, backend part: /places/autocomplete and /places/details (Google Places API (New), mocked - no key, no network)
and the additive postal_code of /reverse-geocode. (Sorts after test_banner_media.py on purpose: tests that import `server` come after it.)
Run:  python -m pytest test_places_picker.py -q -W ignore"""
import sys
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

import routers.places as PL
import routers.public as PUB
import server

DB = sys.modules["database"].db
web = TestClient(server.app, raise_server_exceptions=False)
H = {"Authorization": "Bearer tok-1"}

DETAILS = {"id": "ChIJabcdefghij", "displayName": {"text": "Sunrise Bakery"}, "formattedAddress": "12 MG Road, Bengaluru, Karnataka 560001, India",
           "location": {"latitude": 12.9716, "longitude": 77.5946},
           "addressComponents": [
               {"longText": "MG Road", "shortText": "MG Road", "types": ["sublocality_level_1", "sublocality", "political"]},
               {"longText": "Bengaluru", "shortText": "Bengaluru", "types": ["locality", "political"]},
               {"longText": "Karnataka", "shortText": "KA", "types": ["administrative_area_level_1", "political"]},
               {"longText": "India", "shortText": "IN", "types": ["country", "political"]},
               {"longText": "560001", "shortText": "560001", "types": ["postal_code"]}]}
SUGG = {"suggestions": [
    {"placePrediction": {"placeId": "ChIJabcdefghij", "text": {"text": "Sunrise Bakery, MG Road, Bengaluru"},
                         "structuredFormat": {"mainText": {"text": "Sunrise Bakery"}, "secondaryText": {"text": "MG Road, Bengaluru"}}}},
    {"queryPrediction": {"text": {"text": "not a place"}}},
    {"placePrediction": {"placeId": "ChIJzzzzzzzzzz", "text": {"text": "Sunrise Cafe, Mysuru"}}}]}


class Resp:
    def __init__(self, status=200, body=None):
        self.status_code, self._b = status, body

    def json(self):
        if self._b is None:
            raise ValueError("no json")
        return self._b


@pytest.fixture(autouse=True)
def world(monkeypatch):
    DB.accounts.delete_many({})
    DB.accounts.insert_one({"name": "M", "phone": "9876543210", "roles": ["merchant"], "token": "tok-1", "status": "active",
                            "created_at": datetime.utcnow()})
    PL._hits.clear(); PL._cache.clear()
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "test-key-not-real")
    calls = []

    def fake(method, url, **kw):
        calls.append((method, url, kw))
        return fake.reply
    fake.reply = Resp(200, SUGG)
    monkeypatch.setattr(PL.requests, "request", fake)
    return calls, fake


class TestAutocomplete:
    def test_returns_clean_predictions_and_skips_non_places(self, world):
        r = web.get("/places/autocomplete", headers=H, params={"q": "Sunrise", "session": "sess-12345678", "country": "in"})
        assert r.status_code == 200
        p = r.json()["predictions"]
        assert [x["place_id"] for x in p] == ["ChIJabcdefghij", "ChIJzzzzzzzzzz"]
        assert p[0]["main"] == "Sunrise Bakery" and p[0]["secondary"] == "MG Road, Bengaluru" and p[1]["main"] == "Sunrise Cafe, Mysuru"

    def test_google_gets_the_session_region_language_and_key_header_only(self, world):
        calls, _ = world
        web.get("/places/autocomplete", headers=H, params={"q": "Sunrise", "session": "sess-12345678", "country": "SA", "lang": "ar-SA", "lat": 24.7, "lng": 46.7})
        m, url, kw = calls[0]
        assert m == "POST" and url.endswith("places:autocomplete")
        assert kw["json"]["sessionToken"] == "sess-12345678" and kw["json"]["includedRegionCodes"] == ["sa"] and kw["json"]["languageCode"] == "ar"
        assert kw["json"]["locationBias"]["circle"]["center"] == {"latitude": 24.7, "longitude": 46.7}
        assert kw["headers"]["X-Goog-Api-Key"] == "test-key-not-real" and "key" not in (kw.get("params") or {})

    def test_short_or_blank_query_costs_nothing(self, world):
        calls, _ = world
        assert web.get("/places/autocomplete", headers=H, params={"q": " a "}).json() == {"predictions": []}
        assert web.get("/places/autocomplete", headers=H).json() == {"predictions": []}
        assert calls == []

    def test_login_is_required(self, world):
        assert web.get("/places/autocomplete", params={"q": "Sunrise"}).status_code == 401
        assert web.get("/places/autocomplete", headers={"Authorization": "Bearer nope"}, params={"q": "Sunrise"}).status_code == 401

    def test_bad_session_token_is_dropped_not_forwarded(self, world):
        calls, _ = world
        web.get("/places/autocomplete", headers=H, params={"q": "Sunrise", "session": "bad token!!"})
        assert "sessionToken" not in calls[0][2]["json"]

    def test_repeat_query_is_served_from_the_short_cache(self, world):
        calls, _ = world
        for _ in range(3):
            assert web.get("/places/autocomplete", headers=H, params={"q": "Sunrise"}).status_code == 200
        assert len(calls) == 1

    def test_per_account_rate_limit(self, world):
        for i in range(PL._LIMIT_PER_MINUTE):
            assert web.get("/places/autocomplete", headers=H, params={"q": "Sunrise %d" % i}).status_code == 200
        assert web.get("/places/autocomplete", headers=H, params={"q": "one more"}).status_code == 429

    @pytest.mark.parametrize("status,expect,code", [(403, 502, "places_denied"), (500, 502, "places_error"), (429, 503, "places_quota")])
    def test_google_errors_become_short_codes_and_never_leak_google_text(self, world, status, expect, code):
        _, fake = world
        fake.reply = Resp(status, {"error": {"message": "API key not valid. key=fake-key-for-test project 123"}})
        r = web.get("/places/autocomplete", headers=H, params={"q": "Sunrise"})
        assert r.status_code == expect and r.json()["detail"] == {"code": code} and "fake-key-for-test" not in r.text and "project" not in r.text

    def test_network_failure_and_missing_key(self, world, monkeypatch):
        def boom(*a, **k):
            raise PL.requests.ConnectionError("down")
        monkeypatch.setattr(PL.requests, "request", boom)
        r = web.get("/places/autocomplete", headers=H, params={"q": "Sunrise"})
        assert r.status_code == 502 and r.json()["detail"] == {"code": "places_unreachable"}
        for v in ("GOOGLE_MAPS_API_KEY", "MAPS_API_KEY", "GOOGLE_MAPS_PLATFORM_API_KEY"):
            monkeypatch.delenv(v, raising=False)
        r = web.get("/places/autocomplete", headers=H, params={"q": "Sunrise 2"})
        assert r.status_code == 503 and r.json()["detail"] == {"code": "places_not_configured"}


class TestDetails:
    def test_flat_result_for_the_form(self, world):
        _, fake = world
        fake.reply = Resp(200, DETAILS)
        r = web.get("/places/details", headers=H, params={"place_id": "ChIJabcdefghij", "session": "sess-12345678"})
        assert r.status_code == 200
        assert r.json() == {"lat": 12.9716, "lng": 77.5946, "state": "Karnataka", "city": "Bengaluru", "area": "MG Road",
                            "address": "12 MG Road, Bengaluru, Karnataka 560001, India", "country": "IN", "postal_code": "560001",
                            "place_name": "Sunrise Bakery"}

    def test_field_mask_session_and_language_are_sent(self, world):
        calls, fake = world
        fake.reply = Resp(200, DETAILS)
        web.get("/places/details", headers=H, params={"place_id": "ChIJabcdefghij", "session": "sess-12345678", "lang": "ar"})
        m, url, kw = calls[0]
        assert m == "GET" and url.endswith("/places/ChIJabcdefghij") and kw["params"] == {"languageCode": "ar", "sessionToken": "sess-12345678"}
        assert "location" in kw["headers"]["X-Goog-FieldMask"] and "addressComponents" in kw["headers"]["X-Goog-FieldMask"]

    @pytest.mark.parametrize("pid", ["", "x", "has space 123456789", "../../etc/passwd1234", "a" * 400])
    def test_a_malformed_place_id_never_reaches_google(self, world, pid):
        calls, _ = world
        assert web.get("/places/details", headers=H, params={"place_id": pid}).status_code == 422 and calls == []

    def test_unknown_place_and_place_without_location_are_404(self, world):
        _, fake = world
        fake.reply = Resp(404, {"error": {}})
        assert web.get("/places/details", headers=H, params={"place_id": "ChIJabcdefghij"}).status_code == 404
        fake.reply = Resp(200, {"formattedAddress": "x"})
        assert web.get("/places/details", headers=H, params={"place_id": "ChIJabcdefghij"}).status_code == 404

    def test_out_of_range_coordinates_are_rejected(self):
        assert PL.parse_details({"location": {"latitude": 91, "longitude": 10}}) == {}
        assert PL.parse_details({"location": {"latitude": "x", "longitude": 10}}) == {}
        assert PL.parse_details(None) == {}


class TestReverseGeocodePostalCode:
    def test_postal_code_is_added_without_changing_the_existing_fields(self, monkeypatch):
        class R:
            def json(self):
                return {"address": {"state": "Karnataka", "city": "Bengaluru", "suburb": "MG Road", "postcode": "560001", "country_code": "in"},
                        "display_name": "MG Road, Bengaluru, Karnataka, 560001, India"}
        monkeypatch.setattr("requests.get", lambda *a, **k: R())
        out = PUB._nominatim_reverse(12.97, 77.59, "en")
        assert out["postal_code"] == "560001" and out["city"] == "Bengaluru" and out["state"] == "Karnataka" and out["country"] == "IN" and out["area"] == "MG Road"


# ───────────── a store saved with a spot chosen on the map (the existing /merchant/stores API, unchanged) ─────────────
import routers.merchant_app as MA  # noqa: E402
from bson import ObjectId  # noqa: E402

MA._cloudinary_upload = lambda v, folder="": "http://img/x.png" if v else ""
MA._make_thumb_url = lambda u: u
PICK_H = {"Authorization": "Bearer pick_m"}


@pytest.fixture
def merchant():
    DB.accounts.delete_many({"token": "pick_m"})
    DB.stores.delete_many({})
    DB.accounts.insert_one({"token": "pick_m", "merchant_id": "m_pick", "name": "Picker", "phone": "9876543210", "roles": ["merchant"]})


def picked_body(**kw):
    # exactly what the Add Store form sends after "Pick on map" -> Confirm (6-decimal strings, address parts filled)
    d = {"store_name": "Sunrise Bakery", "category": "Bakery", "state": "Karnataka", "city": "Bengaluru", "area": "MG Road",
         "address": "12 MG Road, Bengaluru, Karnataka 560001, India", "phone": "9876543211", "lat": "12.971600", "lng": "77.594600", "about": ""}
    d.update(kw)
    return d


class TestStoreSavedWithAPickedLocation:
    def test_create_saves_coordinates_and_address(self, merchant):
        r = web.post("/merchant/stores", json=picked_body(), headers=PICK_H)
        assert r.status_code == 200, r.text
        s = DB.stores.find_one({"_id": ObjectId(r.json()["store_id"])})
        assert (s["lat"], s["lng"]) == (12.9716, 77.5946)
        assert s["address"] == "12 MG Road, Bengaluru, Karnataka 560001, India" and s["city"] == "Bengaluru" and s["state"] == "Karnataka" and s["area"] == "MG Road"

    @pytest.mark.parametrize("lat,lng", [("", ""), ("abc", "77.5"), ("95", "77.5"), ("12.9", "181"), ("0", "0")])
    def test_an_invalid_or_unconfirmed_location_is_refused(self, merchant, lat, lng):
        r = web.post("/merchant/stores", json=picked_body(lat=lat, lng=lng), headers=PICK_H)
        assert r.status_code in (400, 422) and DB.stores.count_documents({}) == 0

    def test_a_store_without_city_or_state_is_refused_even_with_coordinates(self, merchant):
        assert web.post("/merchant/stores", json=picked_body(city=""), headers=PICK_H).status_code in (400, 422)
        assert web.post("/merchant/stores", json=picked_body(state=""), headers=PICK_H).status_code in (400, 422)
        assert DB.stores.count_documents({}) == 0

    def test_editing_moves_the_store_to_a_new_picked_spot(self, merchant):
        sid = web.post("/merchant/stores", json=picked_body(), headers=PICK_H).json()["store_id"]
        r = web.put("/merchant/stores/" + sid, json=picked_body(lat="12.300000", lng="76.650000", city="Mysuru", area="Vijayanagar",
                                                              address="Vijayanagar, Mysuru, Karnataka 570017, India"), headers=PICK_H)
        assert r.status_code == 200, r.text
        s = DB.stores.find_one({"_id": ObjectId(sid)})
        assert (s["lat"], s["lng"]) == (12.3, 76.65) and s["city"] == "Mysuru" and s["address"].startswith("Vijayanagar")

    def test_editing_other_fields_without_a_new_spot_keeps_the_saved_location(self, merchant):
        sid = web.post("/merchant/stores", json=picked_body(), headers=PICK_H).json()["store_id"]
        r = web.put("/merchant/stores/" + sid, json={"store_name": "Renamed", "lat": "", "lng": ""}, headers=PICK_H)
        assert r.status_code == 200
        s = DB.stores.find_one({"_id": ObjectId(sid)})
        assert (s["lat"], s["lng"]) == (12.9716, 77.5946) and s["store_name"] == "Renamed"

    def test_editing_to_an_invalid_spot_is_refused_and_the_old_one_stays(self, merchant):
        sid = web.post("/merchant/stores", json=picked_body(), headers=PICK_H).json()["store_id"]
        assert web.put("/merchant/stores/" + sid, json={"lat": "95", "lng": "77"}, headers=PICK_H).status_code in (400, 422)
        s = DB.stores.find_one({"_id": ObjectId(sid)})
        assert (s["lat"], s["lng"]) == (12.9716, 77.5946)

    def test_another_merchant_cannot_move_the_store(self, merchant):
        sid = web.post("/merchant/stores", json=picked_body(), headers=PICK_H).json()["store_id"]
        DB.accounts.insert_one({"token": "other_m", "merchant_id": "m_other", "name": "Other", "phone": "9876500000", "roles": ["merchant"]})
        assert web.put("/merchant/stores/" + sid, json={"lat": "13", "lng": "77"}, headers={"Authorization": "Bearer other_m"}).status_code == 404
