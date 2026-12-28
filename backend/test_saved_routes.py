import unittest
from unittest.mock import Mock, patch

from backend import app as app_module


class SavedRoutesApiTests(unittest.TestCase):
    def setUp(self):
        self.client = app_module.app.test_client()
        self.auth_headers = {"Authorization": "Bearer test-token"}

    def _mock_response(self, status_code=200, payload=None, text=""):
        resp = Mock(status_code=status_code, text=text)
        resp.json.return_value = payload if payload is not None else {}
        return resp

    def test_sanitize_saved_route_payload_create_valid(self):
        payload, error = app_module.sanitize_saved_route_payload({
            "name": "  Morning Commute  ",
            "start_lat": 40.015,
            "start_lon": -105.270,
            "end_lat": 40.030,
            "end_lon": -105.234,
            "start_point_name": "Home",
            "end_point_name": "Valmont Bike Park",
            "waypoints": [{"lat": 40.020, "lon": -105.250, "name": "  Boulder Creek  ", "kind": "stop"}],
            "region": "boulder",
            "total_length_meters": 5200.5,
            "notes": "Quiet creek path",
        }, partial=False)
        self.assertIsNone(error)
        self.assertEqual(payload["name"], "Morning Commute")
        self.assertEqual(payload["start_lat"], 40.015)
        self.assertEqual(payload["end_lon"], -105.234)
        self.assertEqual(
            payload["waypoints"],
            [{"lat": 40.020, "lon": -105.250, "name": "Boulder Creek", "kind": "stop"}],
        )
        self.assertEqual(payload["total_length_meters"], 5200.5)

    def test_sanitize_saved_route_payload_rejects_invalid_inputs(self):
        _, err = app_module.sanitize_saved_route_payload({
            "name": "   ",
            "start_lat": 40.0,
            "start_lon": -105.2,
            "end_lat": 40.1,
            "end_lon": -105.3,
        }, partial=False)
        self.assertIn("name", err.lower())

        _, err = app_module.sanitize_saved_route_payload({
            "name": "Bad Coords",
            "start_lat": 95.0,
            "start_lon": -105.2,
            "end_lat": 40.1,
            "end_lon": -105.3,
        }, partial=False)
        self.assertIn("start_lat", err)

        _, err = app_module.sanitize_saved_route_payload({
            "name": "Bad Waypoint",
            "start_lat": 40.0,
            "start_lon": -105.2,
            "end_lat": 40.1,
            "end_lon": -105.3,
            "waypoints": [{"lat": "not-a-lat", "lon": -105.2}],
        }, partial=False)
        self.assertIn("waypoint", err.lower())

        _, err = app_module.sanitize_saved_route_payload({
            "name": "Legacy Array Rejected",
            "start_lat": 40.0,
            "start_lon": -105.2,
            "end_lat": 40.1,
            "end_lon": -105.3,
            "waypoints": [[40.01, -105.21]],
        }, partial=False)
        self.assertIn("object", err.lower())

        _, err = app_module.sanitize_saved_route_payload({
            "name": "Bad Kind",
            "start_lat": 40.0,
            "start_lon": -105.2,
            "end_lat": 40.1,
            "end_lon": -105.3,
            "waypoints": [{"lat": 40.01, "lon": -105.21, "kind": "invalid"}],
        }, partial=False)
        self.assertIn("kind", err.lower())

        _, err = app_module.sanitize_saved_route_payload({
            "name": "Too Many Waypoints",
            "start_lat": 40.0,
            "start_lon": -105.2,
            "end_lat": 40.1,
            "end_lon": -105.3,
            "waypoints": [{"lat": 40.01, "lon": -105.21, "kind": "via"}] * 26,
        }, partial=False)
        self.assertIn("25", err)

        _, err = app_module.sanitize_saved_route_payload({}, partial=True)
        self.assertIn("updatable", err.lower())

    def test_unauthenticated_requests_return_401(self):
        with patch.object(app_module, "get_auth_user_id", return_value=None):
            self.assertEqual(self.client.get("/api/saved-routes").status_code, 401)
            self.assertEqual(self.client.post("/api/saved-routes", json={"name": "Test"}).status_code, 401)
            self.assertEqual(self.client.patch("/api/saved-routes/abc", json={"name": "Renamed"}).status_code, 401)
            self.assertEqual(self.client.delete("/api/saved-routes/abc").status_code, 401)
            self.assertEqual(self.client.post("/api/saved-routes/sync", json={"routes": []}).status_code, 401)

    def test_list_and_create_saved_routes(self):
        record = {
            "id": "sr_1",
            "user": "user_1",
            "name": "Coffee Loop",
            "start_lat": 40.015,
            "start_lon": -105.270,
            "end_lat": 40.025,
            "end_lon": -105.255,
            "start_point_name": "Pearl St",
            "end_point_name": "North Boulder Park",
            "waypoints": [],
            "region": "boulder",
            "total_length_meters": 2800,
            "notes": "",
            "created": "2026-12-26 10:00:00.000Z",
            "updated": "2026-12-26 10:05:00.000Z",
        }
        with patch.object(app_module, "get_auth_user_id", return_value="user_1"):
            with patch.object(app_module.requests, "get", return_value=self._mock_response(200, {"items": [record]})):
                resp = self.client.get("/api/saved-routes", headers=self.auth_headers)
                self.assertEqual(resp.status_code, 200)
                data = resp.get_json()
                self.assertEqual(len(data), 1)
                self.assertEqual(data[0]["id"], "sr_1")
                self.assertEqual(data[0]["name"], "Coffee Loop")

            with patch.object(app_module.requests, "post", return_value=self._mock_response(201, record)) as mock_post:
                resp = self.client.post(
                    "/api/saved-routes",
                    headers=self.auth_headers,
                    json={
                        "name": "Coffee Loop",
                        "start_lat": 40.015,
                        "start_lon": -105.270,
                        "end_lat": 40.025,
                        "end_lon": -105.255,
                        "start_point_name": "Pearl St",
                        "end_point_name": "North Boulder Park",
                        "total_length_meters": 2800,
                    },
                )
                self.assertEqual(resp.status_code, 201)
                self.assertEqual(resp.get_json()["id"], "sr_1")
                sent_json = mock_post.call_args.kwargs["json"]
                self.assertEqual(sent_json["user"], "user_1")

    def test_list_saved_routes_paginates_all_pages(self):
        page1 = self._mock_response(200, {
            "page": 1,
            "totalPages": 2,
            "items": [{"id": "sr_1", "user": "user_1", "name": "Route 1", "start_lat": 40.0, "start_lon": -105.2, "end_lat": 40.1, "end_lon": -105.3, "updated": "2026-12-26 10:00:00.000Z"}],
        })
        page2 = self._mock_response(200, {
            "page": 2,
            "totalPages": 2,
            "items": [{"id": "sr_2", "user": "user_1", "name": "Route 2", "start_lat": 40.0, "start_lon": -105.2, "end_lat": 40.1, "end_lon": -105.3, "updated": "2026-12-26 11:00:00.000Z"}],
        })
        with patch.object(app_module, "get_auth_user_id", return_value="user_1"), \
             patch.object(app_module.requests, "get", side_effect=[page1, page2]) as mock_get:
            resp = self.client.get("/api/saved-routes", headers=self.auth_headers)
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertEqual([item["id"] for item in data], ["sr_2", "sr_1"])
            self.assertEqual(mock_get.call_count, 2)

    def test_rename_and_delete_enforces_ownership(self):
        other_record = {"id": "sr_other", "user": "user_2", "name": "Private"}
        own_record = {
            "id": "sr_own",
            "user": "user_1",
            "name": "Updated Name",
            "start_lat": 40.015,
            "start_lon": -105.270,
            "end_lat": 40.025,
            "end_lon": -105.255,
        }
        with patch.object(app_module, "get_auth_user_id", return_value="user_1"):
            with patch.object(app_module.requests, "get", return_value=self._mock_response(200, other_record)):
                resp = self.client.patch("/api/saved-routes/sr_other", headers=self.auth_headers, json={"name": "Hijack"})
                self.assertEqual(resp.status_code, 403)
                resp = self.client.delete("/api/saved-routes/sr_other", headers=self.auth_headers)
                self.assertEqual(resp.status_code, 403)

            with patch.object(app_module.requests, "get", return_value=self._mock_response(200, own_record)), \
                 patch.object(app_module.requests, "patch", return_value=self._mock_response(200, own_record)):
                resp = self.client.patch("/api/saved-routes/sr_own", headers=self.auth_headers, json={"name": "Updated Name"})
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.get_json()["name"], "Updated Name")

            with patch.object(app_module.requests, "get", return_value=self._mock_response(200, own_record)), \
                 patch.object(app_module.requests, "delete", return_value=self._mock_response(204)):
                resp = self.client.delete("/api/saved-routes/sr_own", headers=self.auth_headers)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.get_json()["status"], "success")

    def test_sync_saved_routes_upserts_and_deletes(self):
        created_record = {
            "id": "sr_new",
            "user": "user_1",
            "name": "Commute",
            "start_lat": 40.015,
            "start_lon": -105.270,
            "end_lat": 40.030,
            "end_lon": -105.234,
        }
        with patch.object(app_module, "get_auth_user_id", return_value="user_1"), \
             patch.object(app_module.requests, "post", return_value=self._mock_response(201, created_record)), \
             patch.object(app_module.requests, "delete", return_value=self._mock_response(204)):
            resp = self.client.post(
                "/api/saved-routes/sync",
                headers=self.auth_headers,
                json={
                    "routes": [
                        {
                            "local_id": "saved-local-1",
                            "name": "Commute",
                            "start_lat": 40.015,
                            "start_lon": -105.270,
                            "end_lat": 40.030,
                            "end_lon": -105.234,
                            "operation": "upsert",
                        },
                        {
                            "local_id": "saved-local-2",
                            "server_id": "sr_old",
                            "operation": "delete",
                        },
                    ]
                },
            )
            self.assertEqual(resp.status_code, 200)
            body = resp.get_json()
            self.assertEqual(len(body["synced_routes"]), 1)
            self.assertEqual(body["synced_routes"][0]["local_id"], "saved-local-1")
            self.assertEqual(body["synced_routes"][0]["server_id"], "sr_new")
            self.assertEqual(len(body["deleted_routes"]), 1)
            self.assertEqual(body["deleted_routes"][0]["server_id"], "sr_old")


if __name__ == "__main__":
    unittest.main()
