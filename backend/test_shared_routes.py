import struct
import unittest
from unittest.mock import Mock, patch

from backend import app as app_module
from backend.route_preview import (
    PREVIEW_HEIGHT,
    PREVIEW_WIDTH,
    decode_png_rgb,
    encode_png_rgb,
    render_route_preview_png,
)


class RoutePreviewRendererTests(unittest.TestCase):
    def test_png_encode_decode_roundtrip(self):
        rgb = bytearray([10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 110, 120])
        png = encode_png_rgb(2, 2, rgb)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        w, h, decoded = decode_png_rgb(png)
        self.assertEqual((w, h), (2, 2))
        self.assertEqual(decoded, bytes(rgb))

    def test_render_route_preview_png_produces_valid_1200x630_png(self):
        png = render_route_preview_png(
            name="Pearl St to Valmont Bike Park",
            start_lat=40.0176,
            start_lon=-105.2797,
            end_lat=40.0301,
            end_lon=-105.2341,
            start_point_name="Pearl St Mall",
            end_point_name="Valmont Bike Park",
            waypoints=[{"lat": 40.0215, "lon": -105.2560, "name": "Creek Path", "kind": "stop"}],
            segments=[
                {
                    "coords": [[40.0176, -105.2797], [40.0215, -105.2560]],
                    "type": "separated_path",
                },
                {
                    "coords": [[40.0215, -105.2560], [40.0301, -105.2341]],
                    "type": "residential",
                },
            ],
            total_length_meters=4828.0,
            elevation_gain_meters=42.0,
            fetch_tiles=False,
        )
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        w, h, bit_depth, color_type = struct.unpack(">IIBB", png[16:26])
        self.assertEqual((w, h, bit_depth, color_type), (PREVIEW_WIDTH, PREVIEW_HEIGHT, 8, 2))
        self.assertGreater(len(png), 5000)


class SharedRoutesApiTests(unittest.TestCase):
    def setUp(self):
        self.client = app_module.app.test_client()
        with app_module._SHARED_PREVIEW_CACHE_LOCK:
            app_module._SHARED_PREVIEW_CACHE.clear()

    def _mock_response(self, status_code=200, payload=None, text=""):
        resp = Mock(status_code=status_code, text=text)
        resp.json.return_value = payload if payload is not None else {}
        return resp

    def test_create_and_fetch_shared_route_without_auth(self):
        stored = {}

        def fake_post(url, json=None, timeout=5):
            stored.update(json)
            stored["id"] = "sh_rec_1"
            stored["created"] = "2026-12-27 00:00:00.000Z"
            return self._mock_response(201, dict(stored))

        def fake_get(url, params=None, timeout=5):
            if stored and stored.get("share_token") in str(params):
                return self._mock_response(200, {"items": [dict(stored)]})
            return self._mock_response(200, {"items": []})

        with patch.object(app_module, "_compute_route_geometry_for_share", return_value=([], 4200.0, 35.0)), \
             patch.object(app_module.requests, "post", side_effect=fake_post), \
             patch.object(app_module.requests, "get", side_effect=fake_get):
            create_resp = self.client.post(
                "/api/shared-routes",
                headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "bike.lockdev.com"},
                json={
                    "name": "Morning Creek Ride",
                    "start_lat": 40.015,
                    "start_lon": -105.270,
                    "end_lat": 40.030,
                    "end_lon": -105.234,
                    "start_point_name": "Downtown Boulder",
                    "end_point_name": "Valmont Bike Park",
                },
            )
            self.assertEqual(create_resp.status_code, 201)
            created = create_resp.get_json()
            token = created["share_token"]
            self.assertTrue(app_module.SHARE_TOKEN_RE.match(token))
            self.assertEqual(created["share_url"], f"https://bike.lockdev.com/?share={token}")
            self.assertEqual(created["preview_image_url"], f"https://bike.lockdev.com/api/shared-routes/{token}/preview.png")
            self.assertEqual(created["total_length_meters"], 4200.0)
            self.assertNotIn("user", created)

            get_resp = self.client.get(
                f"/api/shared-routes/{token}",
                headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "bike.lockdev.com"},
            )
            self.assertEqual(get_resp.status_code, 200)
            fetched = get_resp.get_json()
            self.assertEqual(fetched["name"], "Morning Creek Ride")
            self.assertEqual(fetched["share_token"], token)

    def test_shared_route_invalid_and_missing_tokens(self):
        resp_bad = self.client.get("/api/shared-routes/bad!")
        self.assertEqual(resp_bad.status_code, 400)

        with patch.object(app_module.requests, "get", return_value=self._mock_response(200, {"items": []})):
            resp_missing = self.client.get("/api/shared-routes/AbCdEf123456")
            self.assertEqual(resp_missing.status_code, 404)

    def test_shared_route_preview_and_stateless_preview_return_png(self):
        fake_record = {
            "share_token": "AbCdEf123456",
            "name": "Creek Path",
            "start_lat": 40.015,
            "start_lon": -105.270,
            "end_lat": 40.030,
            "end_lon": -105.234,
            "start_point_name": "Pearl St",
            "end_point_name": "Valmont",
            "waypoints": [],
            "region": "boulder",
            "total_length_meters": 4500.0,
            "elevation_gain_meters": 30.0,
        }
        fake_segments = [
            {"coords": [[40.015, -105.270], [40.030, -105.234]], "type": "separated_path"}
        ]
        with patch.object(app_module.requests, "get", return_value=self._mock_response(200, {"items": [fake_record]})), \
             patch.object(app_module, "_compute_route_geometry_for_share", return_value=(fake_segments, 4500.0, 30.0)), \
             patch.object(app_module, "render_route_preview_png", wraps=lambda **kw: render_route_preview_png(**{**kw, "fetch_tiles": False})):
            resp = self.client.get("/api/shared-routes/AbCdEf123456/preview.png")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.content_type, "image/png")
            self.assertTrue(resp.data.startswith(b"\x89PNG\r\n\x1a\n"))

            stateless_resp = self.client.get(
                "/api/route-preview.png?start=40.015,-105.270&end=40.030,-105.234&name=Quick+Ride&sn=Start&en=End"
            )
            self.assertEqual(stateless_resp.status_code, 200)
            self.assertEqual(stateless_resp.content_type, "image/png")
            self.assertTrue(stateless_resp.data.startswith(b"\x89PNG\r\n\x1a\n"))

        bad_stateless = self.client.get("/api/route-preview.png?start=bad&end=40.03,-105.23")
        self.assertEqual(bad_stateless.status_code, 400)

    def test_untrusted_forwarded_host_falls_back_to_canonical_origin(self):
        fake_record = {
            "share_token": "AbCdEf123456",
            "name": "Creek Path",
            "start_lat": 40.015,
            "start_lon": -105.270,
            "end_lat": 40.030,
            "end_lon": -105.234,
        }
        with patch.object(app_module.requests, "get", return_value=self._mock_response(200, {"items": [fake_record]})):
            resp = self.client.get(
                "/api/shared-routes/AbCdEf123456",
                headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "evil.example.com"},
            )
            self.assertEqual(resp.status_code, 200)
            body = resp.get_json()
            self.assertEqual(body["share_url"], "https://bike.lockdev.com/?share=AbCdEf123456")
            self.assertEqual(body["preview_image_url"], "https://bike.lockdev.com/api/shared-routes/AbCdEf123456/preview.png")


if __name__ == "__main__":
    unittest.main()
