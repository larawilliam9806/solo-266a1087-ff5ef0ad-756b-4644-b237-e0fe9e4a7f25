from __future__ import annotations

import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"


class TrafficRouteTests(unittest.TestCase):
    def setUp(self):
        try:
            import flask  # noqa: F401
        except ImportError:
            self.skipTest("Flask is not installed in this environment")
        from app import create_app

        self.client = create_app().test_client()
        self.snapshot = json.loads((EXAMPLES / "traffic-snapshot.json").read_text(encoding="utf-8"))
        self.manifest = json.loads((EXAMPLES / "traffic-manifest.json").read_text(encoding="utf-8"))
        self.relist_manifest = json.loads(
            (EXAMPLES / "traffic-manifest-relist.json").read_text(encoding="utf-8")
        )
        self.watch = json.loads((EXAMPLES / "traffic-watch.json").read_text(encoding="utf-8"))

    def _session(self, nodes=("node-a", "node-b", "node-c", "node-d")):
        response = self.client.post(
            "/api/traffic/session", json={"snapshot": self.snapshot, "trafficNodes": list(nodes)}
        )
        self.assertEqual(200, response.status_code, response.get_data(as_text=True))
        body = response.get_json()
        return body["state"], body["view"]

    def test_traffic_page_and_examples_are_served(self):
        self.assertEqual(200, self.client.get("/traffic").status_code)
        self.assertEqual(200, self.client.get("/examples/traffic-manifest.json").status_code)

    def test_full_flow_import_watch_410_relist(self):
        state, view = self._session()
        self.assertEqual(4, len(view["entries"]))

        response = self.client.post("/api/traffic/manifest", json={"state": state, "manifest": self.manifest})
        self.assertEqual(200, response.status_code)
        state = response.get_json()["state"]
        view = response.get_json()["view"]
        manifest_id = view["manifestId"]
        self.assertEqual("Local", view["service"]["externalTrafficPolicy"])
        self.assertEqual(["node-d"], view["removalCandidates"])

        # MODIFIED + DELETED batch.
        response = self.client.post(
            "/api/traffic/watch", json={"state": state, "records": self.watch[:2], "manifestId": manifest_id}
        )
        self.assertEqual(200, response.status_code)
        state = response.get_json()["state"]
        view = response.get_json()["view"]
        self.assertEqual(["node-a", "node-b", "node-d"], sorted(view["removalCandidates"]))
        # Surviving slice keeps node-c's ready endpoint counted.
        self.assertEqual(1, next(e for e in view["entries"] if e["node"] == "node-c")["readyLocalEndpointCount"])

        # 410 Gone.
        response = self.client.post(
            "/api/traffic/watch", json={"state": state, "records": [self.watch[2]], "manifestId": manifest_id}
        )
        state = response.get_json()["state"]
        view = response.get_json()["view"]
        self.assertTrue(view["stale"])
        self.assertTrue(view["recommendationsPaused"])

        # Events rejected while stale.
        stale_response = self.client.post(
            "/api/traffic/watch",
            json={
                "state": state,
                "records": [{"type": "ADDED", "object": {"kind": "EndpointSlice", "metadata": {"name": "x"}, "endpoints": []}}],
                "manifestId": manifest_id,
            },
        )
        self.assertEqual(400, stale_response.status_code)

        # Relist restores a fresh view.
        response = self.client.post("/api/traffic/relist", json={"state": state, "manifest": self.relist_manifest})
        self.assertEqual(200, response.status_code)
        state = response.get_json()["state"]
        view = response.get_json()["view"]
        self.assertFalse(view["stale"])
        self.assertEqual([], view["removalCandidates"])
        self.assertNotEqual(manifest_id, view["manifestId"])

    def test_late_record_from_old_manifest_cannot_change_new_view(self):
        state, _ = self._session()
        state = self.client.post(
            "/api/traffic/manifest", json={"state": state, "manifest": self.manifest}
        ).get_json()["state"]
        old_manifest_id = state["manifestId"]
        state = self.client.post(
            "/api/traffic/watch",
            json={"state": state, "records": [self.watch[2]], "manifestId": old_manifest_id},
        ).get_json()["state"]
        state = self.client.post(
            "/api/traffic/relist", json={"state": state, "manifest": self.relist_manifest}
        ).get_json()["state"]

        snapshot_before = json.dumps(state, sort_keys=True)
        response = self.client.post(
            "/api/traffic/watch",
            json={
                "state": state,
                "records": [
                    {
                        "type": "MODIFIED",
                        "object": {
                            "kind": "EndpointSlice",
                            "metadata": {"name": "checkout-abc1", "labels": {"kubernetes.io/service-name": "checkout"}},
                            "endpoints": [
                                {"addresses": ["8.8.8.8"], "nodeName": "node-a", "conditions": {"ready": True}}
                            ],
                        },
                    }
                ],
                "manifestId": old_manifest_id,
            },
        )
        self.assertEqual(400, response.status_code)
        self.assertEqual(snapshot_before, json.dumps(state, sort_keys=True))

    def test_validation_errors_return_400(self):
        state, _ = self._session()
        non_local = {
            "service": {
                "kind": "Service",
                "metadata": {"name": "checkout"},
                "spec": {"externalTrafficPolicy": "Cluster"},
            },
            "kind": "EndpointSliceList",
            "items": [
                {
                    "kind": "EndpointSlice",
                    "metadata": {"name": "s", "labels": {"kubernetes.io/service-name": "checkout"}},
                    "endpoints": [],
                }
            ],
        }
        self.assertEqual(
            400,
            self.client.post("/api/traffic/manifest", json={"state": state, "manifest": non_local}).status_code,
        )
        self.assertEqual(
            400,
            self.client.post(
                "/api/traffic/session", json={"snapshot": {"nodes": [], "pods": []}}
            ).status_code,
        )

    def test_node_selection_endpoint(self):
        state, _ = self._session()
        response = self.client.post(
            "/api/traffic/nodes", json={"state": state, "trafficNodes": ["node-a"]}
        )
        self.assertEqual(200, response.status_code)
        self.assertEqual(["node-a"], response.get_json()["view"]["trafficNodes"])


if __name__ == "__main__":
    unittest.main()
