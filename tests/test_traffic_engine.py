from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest import mock

from app.normalize import normalize_snapshot
from app import traffic_engine as te
from app.traffic_engine import TrafficError

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"


def load_snapshot() -> dict:
    payload = json.loads((EXAMPLES / "traffic-snapshot.json").read_text(encoding="utf-8"))
    return normalize_snapshot(payload)


def load_manifest(name: str = "traffic-manifest.json"):
    return json.loads((EXAMPLES / name).read_text(encoding="utf-8"))


def load_watch():
    return json.loads((EXAMPLES / "traffic-watch.json").read_text(encoding="utf-8"))


def slice_obj(name: str, endpoints, *, labels_name="checkout", deletion_timestamp=None, rv=None):
    metadata = {
        "name": name,
        "namespace": "shop",
        "labels": {"kubernetes.io/service-name": labels_name},
    }
    if rv is not None:
        metadata["resourceVersion"] = rv
    if deletion_timestamp:
        metadata["deletionTimestamp"] = deletion_timestamp
        metadata["finalizers"] = [te.EPS_DELETION_FINALIZER]
    return {
        "apiVersion": "discovery.k8s.io/v1",
        "kind": "EndpointSlice",
        "metadata": metadata,
        "addressType": "IPv4",
        "endpoints": endpoints,
    }


def ep(address, node, *, ready=True, terminating=False):
    return {
        "addresses": [address],
        "nodeName": node,
        "targetRef": {"kind": "Pod", "name": f"pod-{address}"},
        "conditions": {"ready": ready, "serving": ready, "terminating": terminating},
    }


def service_payload(policy="Local"):
    return {
        "kind": "Service",
        "metadata": {"name": "checkout", "namespace": "shop"},
        "spec": {"type": "LoadBalancer", "externalTrafficPolicy": policy},
    }


def manifest(slices, *, service=None):
    return {
        "kind": "EndpointSliceList",
        "service": service if service is not None else service_payload(),
        "items": slices,
    }


def new_session(traffic_nodes=("node-a", "node-b", "node-c", "node-d")):
    return te.init_state(load_snapshot(), list(traffic_nodes))


class ImportAndViewTests(unittest.TestCase):
    def test_import_manifest_computes_ready_local_endpoints(self):
        state = new_session()
        state = te.import_manifest(state, load_manifest())

        view = te.build_view(state)
        by_node = {entry["node"]: entry for entry in view["entries"]}
        # abc1: node-a 1 ready + 1 not-ready; node-b 1 ready.
        # def2 is terminating (deletionTimestamp) -> none of its endpoints count.
        # ghi3: node-c 1 ready.
        self.assertEqual(1, by_node["node-a"]["readyLocalEndpointCount"])
        self.assertEqual(1, by_node["node-b"]["readyLocalEndpointCount"])
        self.assertEqual(1, by_node["node-c"]["readyLocalEndpointCount"])
        self.assertEqual(0, by_node["node-d"]["readyLocalEndpointCount"])
        self.assertTrue(by_node["node-a"]["hasReadyLocalEndpoint"])
        self.assertFalse(by_node["node-d"]["hasReadyLocalEndpoint"])
        self.assertEqual(["node-d"], view["removalCandidates"])
        self.assertFalse(view["stale"])
        self.assertTrue(view["watchActive"])

    def test_terminating_endpoint_and_slice_are_excluded(self):
        # Build an isolated manifest where node-b's only endpoint lives in a
        # terminating slice and node-c's ready endpoint comes from a live slice.
        slices = [
            slice_obj(
                "term-slice",
                [
                    ep("10.0.2.22", "node-b", terminating=True),
                    ep("10.0.3.31", "node-c"),
                ],
                deletion_timestamp="2026-11-26T03:00:00Z",
            ),
            slice_obj("live-slice", [ep("10.0.3.32", "node-c")]),
        ]
        state = new_session(("node-b", "node-c"))
        state = te.import_manifest(state, manifest(slices))
        view = te.build_view(state)
        by_node = {entry["node"]: entry for entry in view["entries"]}
        # Every endpoint of a terminating slice is excluded, even if its own
        # condition still says ready.
        self.assertEqual(0, by_node["node-b"]["readyLocalEndpointCount"])
        self.assertTrue(by_node["node-b"]["recommendRemove"])
        # node-c's ready endpoint in the terminating slice is excluded too, but
        # the second live slice keeps one counted ready local endpoint.
        self.assertEqual(1, by_node["node-c"]["readyLocalEndpointCount"])
        self.assertFalse(by_node["node-c"]["recommendRemove"])
        terminating_views = [e for e in by_node["node-b"]["endpoints"] if e["terminating"]]
        self.assertTrue(terminating_views)
        self.assertFalse(terminating_views[0]["countsAsReadyLocal"])

    def test_unknown_ready_condition_is_not_ready(self):
        # ready=None (unknown) must not count; only explicit True counts.
        slices = [
            slice_obj(
                "s1",
                [
                    {
                        "addresses": ["10.0.0.9"],
                        "nodeName": "node-a",
                        "conditions": {"ready": None, "serving": True, "terminating": None},
                    }
                ],
            )
        ]
        state = new_session(("node-a",))
        state = te.import_manifest(state, manifest(slices))
        view = te.build_view(state)
        self.assertEqual(0, view["entries"][0]["readyLocalEndpointCount"])
        self.assertEqual(["node-a"], view["removalCandidates"])

    def test_non_local_service_is_rejected(self):
        state = new_session()
        payload = manifest([slice_obj("s1", [ep("1.1.1.1", "node-a")])], service=service_payload("Cluster"))
        with self.assertRaises(TrafficError):
            te.import_manifest(state, payload)

    def test_mixed_services_in_one_manifest_are_rejected(self):
        state = new_session()
        payload = manifest(
            [
                slice_obj("s1", [ep("1.1.1.1", "node-a")], labels_name="checkout"),
                slice_obj("s2", [ep("2.2.2.2", "node-b")], labels_name="other-svc"),
            ]
        )
        with self.assertRaises(TrafficError):
            te.import_manifest(state, payload)

    def test_empty_manifest_is_rejected(self):
        state = new_session()
        with self.assertRaises(TrafficError):
            te.import_manifest(state, {"kind": "EndpointSliceList", "items": [], "service": service_payload()})

    def test_traffic_node_must_come_from_validated_snapshot(self):
        with self.assertRaises(TrafficError):
            te.init_state(load_snapshot(), ["node-zzz"])

    def test_non_traffic_nodes_do_not_generate_removal_advice(self):
        # Only node-a is behind the LB; ready endpoints on node-b are informational.
        state = new_session(("node-a",))
        state = te.import_manifest(state, load_manifest())
        view = te.build_view(state)
        self.assertEqual(["node-a"], [e["node"] for e in view["entries"]])
        others = {item["node"]: item["readyLocalEndpointCount"] for item in view["otherNodesWithReadyEndpoints"]}
        self.assertEqual(1, others.get("node-b"))
        self.assertEqual(1, others.get("node-c"))


class IncrementalWatchTests(unittest.TestCase):
    def _state_with_two_slices(self):
        slices = [
            slice_obj("s1", [ep("1.1.1.1", "node-a"), ep("1.1.1.2", "node-a")], rv="10"),
            slice_obj("s2", [ep("2.2.2.1", "node-b")], rv="11"),
        ]
        state = new_session()
        return te.import_manifest(state, manifest(slices))

    def test_single_slice_modified_does_not_rescan_other_slices(self):
        state = self._state_with_two_slices()
        self.assertEqual(2, state["readyByNode"]["node-a"])
        self.assertEqual(1, state["readyByNode"]["node-b"])

        original_summarize = te.summarize_slice
        seen_names: list[str] = []

        def spy(obj):
            seen_names.append(obj["metadata"]["name"])
            return original_summarize(obj)

        modified = slice_obj(
            "s1",
            [ep("1.1.1.1", "node-a"), ep("1.1.1.3", "node-c")],  # node-a drops to 1, node-c gains 1
            rv="12",
        )
        with mock.patch.object(te, "summarize_slice", side_effect=spy):
            state = te.apply_watch_record(
                state, {"type": "MODIFIED", "object": modified}, manifest_id=state["manifestId"]
            )

        # Only the changed slice was summarized; s2 was never re-read.
        self.assertEqual(["s1"], seen_names)
        self.assertEqual(1, state["readyByNode"]["node-a"])
        self.assertEqual(1, state["readyByNode"]["node-b"])
        self.assertEqual(1, state["readyByNode"]["node-c"])

    def test_delete_slice_keeps_ready_endpoints_reported_by_other_slices(self):
        state = self._state_with_two_slices()
        delete_event = {"type": "DELETED", "object": slice_obj("s1", [])}

        seen_names: list[str] = []
        original_summarize = te.summarize_slice

        def spy(obj):
            seen_names.append(obj["metadata"]["name"])
            return original_summarize(obj)

        with mock.patch.object(te, "summarize_slice", side_effect=spy):
            state = te.apply_watch_record(state, delete_event, manifest_id=state["manifestId"])

        # Deletion must not summarize any surviving slice (no rescan).
        self.assertEqual([], seen_names)
        self.assertNotIn("s1", state["slices"])
        self.assertIn("s2", state["slices"])
        self.assertNotIn("node-a", state["readyByNode"])
        self.assertEqual(1, state["readyByNode"]["node-b"])

        view = te.build_view(state)
        by_node = {e["node"]: e for e in view["entries"]}
        self.assertTrue(by_node["node-a"]["recommendRemove"])
        self.assertFalse(by_node["node-b"]["recommendRemove"])

    def test_added_slice_updates_counts_incrementally(self):
        state = self._state_with_two_slices()
        added = slice_obj("s3", [ep("3.3.3.1", "node-d"), ep("3.3.3.2", "node-d")], rv="13")
        state = te.apply_watch_record(
            state, {"type": "ADDED", "object": added}, manifest_id=state["manifestId"]
        )
        self.assertEqual(2, state["readyByNode"]["node-d"])
        self.assertEqual(3, len(state["slices"]))

    def test_delete_of_unknown_slice_is_idempotent_noop(self):
        state = self._state_with_two_slices()
        before = dict(state["readyByNode"])
        state = te.apply_watch_record(
            state, {"type": "DELETED", "object": slice_obj("ghost", [])},
            manifest_id=state["manifestId"],
        )
        self.assertEqual(before, state["readyByNode"])

    def test_modified_marks_endpoint_not_ready_and_flips_removal_advice(self):
        state = self._state_with_two_slices()
        view = te.build_view(state)
        self.assertNotIn("node-b", view["removalCandidates"])

        modified = slice_obj("s2", [ep("2.2.2.1", "node-b", ready=False)], rv="14")
        state = te.apply_watch_record(
            state, {"type": "MODIFIED", "object": modified}, manifest_id=state["manifestId"]
        )
        view = te.build_view(state)
        self.assertIn("node-b", view["removalCandidates"])
        self.assertNotIn("node-b", state["readyByNode"])

    def test_batch_replay_is_all_or_nothing(self):
        state = self._state_with_two_slices()
        good = {
            "type": "MODIFIED",
            "object": slice_obj("s2", [ep("2.2.2.9", "node-b")], rv="15"),
        }
        bad = {"type": "WEIRD", "object": slice_obj("s2", [])}
        with self.assertRaises(TrafficError):
            te.apply_watch_records(state, [good, bad], manifest_id=state["manifestId"])
        # State untouched after the failed batch.
        self.assertEqual(1, state["readyByNode"]["node-b"])
        pod_names = [e["id"] for s in state["slices"].values() for e in s["endpoints"]]
        self.assertIn("pod-2.2.2.1", pod_names)


class StaleAndRelistTests(unittest.TestCase):
    def test_410_pauses_recommendations_and_marks_view_stale(self):
        state = new_session()
        state = te.import_manifest(state, load_manifest())
        view_fresh = te.build_view(state)
        self.assertFalse(view_fresh["recommendationsPaused"])

        gone = {
            "type": "ERROR",
            "object": {"kind": "Status", "status": "Failure", "reason": "Expired", "code": 410},
        }
        state = te.apply_watch_record(state, gone, manifest_id=state["manifestId"])
        view = te.build_view(state)
        self.assertTrue(view["stale"])
        self.assertTrue(view["recommendationsPaused"])
        self.assertIn("410", view["staleReason"])
        # Last-known judgement remains visible but is explicitly frozen.
        self.assertEqual(["node-d"], view["removalCandidates"])
        entry_d = next(e for e in view["entries"] if e["node"] == "node-d")
        self.assertTrue(entry_d["recommendRemoveFrozen"])

    def test_events_while_stale_are_rejected_until_relist(self):
        state = new_session()
        state = te.import_manifest(state, load_manifest())
        gone = {"type": "ERROR", "object": {"kind": "Status", "code": 410}}
        state = te.apply_watch_record(state, gone, manifest_id=state["manifestId"])

        modified = {"type": "MODIFIED", "object": slice_obj("checkout-ghi3", [ep("9.9.9.9", "node-d")])}
        with self.assertRaises(TrafficError):
            te.apply_watch_record(state, modified, manifest_id=state["manifestId"])

    def test_relist_restores_fresh_view(self):
        state = new_session()
        state = te.import_manifest(state, load_manifest())
        old_manifest_id = state["manifestId"]
        gone = {"type": "ERROR", "object": {"kind": "Status", "code": 410}}
        state = te.apply_watch_record(state, gone, manifest_id=old_manifest_id)
        self.assertTrue(te.build_view(state)["stale"])

        state = te.relist(state, load_manifest("traffic-manifest-relist.json"))
        view = te.build_view(state)
        self.assertFalse(view["stale"])
        self.assertTrue(view["watchActive"])
        self.assertNotEqual(old_manifest_id, view["manifestId"])
        # New manifest gives every node a ready endpoint -> no removal advice.
        self.assertEqual([], view["removalCandidates"])
        for entry in view["entries"]:
            self.assertEqual(1, entry["readyLocalEndpointCount"])

    def test_late_records_from_old_watch_cannot_touch_new_view(self):
        state = new_session()
        state = te.import_manifest(state, load_manifest())
        old_manifest_id = state["manifestId"]
        gone = {"type": "ERROR", "object": {"kind": "Status", "code": 410}}
        state = te.apply_watch_record(state, gone, manifest_id=old_manifest_id)
        state = te.relist(state, load_manifest("traffic-manifest-relist.json"))

        snapshot_before = json.dumps(state, sort_keys=True)
        late_event = {
            "type": "MODIFIED",
            "object": slice_obj("checkout-abc1", [ep("8.8.8.8", "node-a")]),
        }
        # Operator picks the OLD manifest for the late record.
        with self.assertRaises(TrafficError):
            te.apply_watch_record(state, late_event, manifest_id=old_manifest_id)
        # And the new view is byte-for-byte unchanged.
        self.assertEqual(snapshot_before, json.dumps(state, sort_keys=True))

        # A record claiming the new manifest id applies normally.
        good_event = {
            "type": "MODIFIED",
            "object": slice_obj("checkout-relist-x1", [ep("10.0.1.21", "node-a")], rv="2100"),
        }
        state2 = te.apply_watch_record(state, good_event, manifest_id=state["manifestId"])
        self.assertIn("checkout-relist-x1", state2["slices"])

    def test_missing_manifest_selection_is_rejected(self):
        state = new_session()
        state = te.import_manifest(state, load_manifest())
        with self.assertRaises(TrafficError):
            te.apply_watch_record(
                state, {"type": "ADDED", "object": slice_obj("s9", [ep("1.1.1.1", "node-a")])}
            )

    def test_relist_rejects_different_service(self):
        state = new_session()
        state = te.import_manifest(state, load_manifest())
        foreign = manifest(
            [slice_obj("x", [ep("1.1.1.1", "node-a")], labels_name="billing")],
            service={
                "kind": "Service",
                "metadata": {"name": "billing", "namespace": "shop"},
                "spec": {"externalTrafficPolicy": "Local"},
            },
        )
        with self.assertRaises(TrafficError):
            te.relist(state, foreign)


class ExampleReplayTests(unittest.TestCase):
    def test_shipped_example_replay_end_to_end(self):
        state = new_session()
        state = te.import_manifest(state, load_manifest())
        records = load_watch()
        modified, deleted, gone = records

        state = te.apply_watch_record(state, modified, manifest_id=state["manifestId"])
        # MODIFIED abc1: node-a now has 2 ready, node-b loses its only ready.
        self.assertEqual(2, state["readyByNode"].get("node-a"))
        self.assertNotIn("node-b", state["readyByNode"])
        view = te.build_view(state)
        self.assertEqual(["node-b", "node-d"], view["removalCandidates"])

        state = te.apply_watch_record(state, deleted, manifest_id=state["manifestId"])
        # abc1 deleted: node-a/a-b contributions gone; node-c survives via ghi3.
        self.assertNotIn("node-a", state["readyByNode"])
        self.assertEqual(1, state["readyByNode"]["node-c"])
        view = te.build_view(state)
        self.assertEqual(["node-a", "node-b", "node-d"], view["removalCandidates"])

        state = te.apply_watch_record(state, gone, manifest_id=state["manifestId"])
        view = te.build_view(state)
        self.assertTrue(view["stale"])
        self.assertTrue(view["recommendationsPaused"])

        state = te.relist(state, load_manifest("traffic-manifest-relist.json"))
        view = te.build_view(state)
        self.assertFalse(view["stale"])
        self.assertEqual([], view["removalCandidates"])

    def test_state_is_json_serializable_across_round_trip(self):
        state = new_session()
        state = te.import_manifest(state, load_manifest())
        state = te.apply_watch_records(state, load_watch()[:2], manifest_id=state["manifestId"])
        restored = json.loads(json.dumps(state))
        view1 = te.build_view(state)
        view2 = te.build_view(restored)
        self.assertEqual(view1["removalCandidates"], view2["removalCandidates"])
        self.assertEqual(view1["stale"], view2["stale"])


class EdgeCaseTests(unittest.TestCase):
    def test_bare_endpoint_slice_object_is_not_mistaken_for_service(self):
        state = new_session(("node-a", "node-b"))
        bare = slice_obj("only", [ep("1.1.1.1", "node-a")])
        state = te.import_manifest(state, bare)
        view = te.build_view(state)
        self.assertFalse(view["service"]["policyVerified"])
        self.assertEqual(1, view["sliceCount"])

    def test_list_payload_and_wrapper_keys_are_accepted(self):
        state = new_session(("node-a",))
        state = te.import_manifest(state, [slice_obj("s1", [ep("1.1.1.1", "node-a")])])
        self.assertEqual(1, te.build_view(state)["sliceCount"])

        state2 = new_session(("node-a",))
        state2 = te.import_manifest(
            state2, {"slices": [slice_obj("s1", [ep("1.1.1.1", "node-a")])]}
        )
        self.assertEqual(1, te.build_view(state2)["sliceCount"])

    def test_shorthand_410_records_are_recognized(self):
        state = new_session()
        state = te.import_manifest(state, manifest([slice_obj("s1", [ep("1.1.1.1", "node-a")])]))
        state = te.apply_watch_record(
            state, {"type": "ERROR", "code": 410, "reason": "Expired"},
            manifest_id=state["manifestId"],
        )
        self.assertTrue(te.build_view(state)["stale"])

        state2 = new_session()
        state2 = te.import_manifest(state2, manifest([slice_obj("s1", [ep("1.1.1.1", "node-a")])]))
        state2 = te.apply_watch_record(
            state2, {"type": "ERROR", "object": {"kind": "Status", "reason": "Gone"}},
            manifest_id=state2["manifestId"],
        )
        self.assertTrue(te.build_view(state2)["stale"])

    def test_non_410_error_event_is_rejected(self):
        state = new_session()
        state = te.import_manifest(state, manifest([slice_obj("s1", [ep("1.1.1.1", "node-a")])]))
        with self.assertRaises(TrafficError):
            te.apply_watch_record(
                state,
                {"type": "ERROR", "object": {"kind": "Status", "code": 500, "message": "boom"}},
                manifest_id=state["manifestId"],
            )

    def test_watch_before_manifest_is_rejected(self):
        state = new_session()
        with self.assertRaises(TrafficError):
            te.apply_watch_record(
                state, {"type": "ADDED", "object": slice_obj("s1", [])},
                manifest_id="whatever",
            )

    def test_duplicate_slice_name_in_manifest_is_rejected(self):
        state = new_session()
        payload = manifest([slice_obj("dup", [ep("1.1.1.1", "node-a")]), slice_obj("dup", [ep("2.2.2.2", "node-b")])])
        with self.assertRaises(TrafficError):
            te.import_manifest(state, payload)

    def test_selecting_nodes_twice_keeps_snapshot_order_dedup(self):
        state = new_session()
        state = te.select_traffic_nodes(state, ["node-b", "node-b", "node-a"])
        self.assertEqual(["node-b", "node-a"], state["trafficNodes"])

    def test_modified_event_for_unknown_slice_is_treated_as_added(self):
        state = new_session()
        state = te.import_manifest(state, manifest([slice_obj("s1", [ep("1.1.1.1", "node-a")])]))
        state = te.apply_watch_record(
            state,
            {"type": "MODIFIED", "object": slice_obj("s2", [ep("2.2.2.2", "node-b")])},
            manifest_id=state["manifestId"],
        )
        self.assertEqual(2, te.build_view(state)["sliceCount"])
        self.assertEqual(1, state["readyByNode"]["node-b"])


class EndpointDetailsTests(unittest.TestCase):
    def test_view_exposes_per_endpoint_status(self):
        state = new_session(("node-a",))
        state = te.import_manifest(state, load_manifest())
        entry = te.build_view(state)["entries"][0]
        ids = {e["id"]: e for e in entry["endpoints"]}
        self.assertIn("checkout-0", ids)
        self.assertIn("checkout-1", ids)
        self.assertTrue(ids["checkout-0"]["countsAsReadyLocal"])
        self.assertFalse(ids["checkout-1"]["countsAsReadyLocal"])
        self.assertEqual(1, len(entry["readyEndpoints"]))
        self.assertEqual(1, len(entry["notReadyEndpoints"]))

    def test_endpoint_without_node_is_not_counted_for_any_entry(self):
        slices = [
            slice_obj(
                "s1",
                [
                    {"addresses": ["10.9.9.9"], "conditions": {"ready": True}},
                    ep("10.1.1.1", "node-a"),
                ],
            )
        ]
        state = new_session(("node-a",))
        state = te.import_manifest(state, manifest(slices))
        entry = te.build_view(state)["entries"][0]
        self.assertEqual(1, entry["readyLocalEndpointCount"])


if __name__ == "__main__":
    unittest.main()
