"""Tests for the drill state machine, persistence and concurrency rules."""

from __future__ import annotations

import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from app.normalize import SnapshotError, normalize_snapshot
from app.store import (
    DrillError,
    DrillStore,
    NotFoundError,
    RejectError,
    normalize_request_id,
)

SNAPSHOT = {
    "driver": "csi.drill.local",
    "nodes": [
        {"name": "node-a", "attachLimit": 2},
        {"name": "node-b", "attachLimit": 1},
    ],
    "volumes": [
        {"name": "vol-1", "node": "node-a"},
        {"name": "vol-2"},
        {"name": "vol-3"},
    ],
}


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_file = Path(self._tmp.name) / "state.json"
        self.store = DrillStore(self.state_file)
        self.store.start_drill(normalize_snapshot(SNAPSHOT))

    def node_view(self, name):
        return next(n for n in self.store.snapshot_view()["nodes"] if n["name"] == name)

    def volume_view(self, name):
        return next(v for v in self.store.snapshot_view()["volumes"] if v["name"] == name)


class TestNormalize(unittest.TestCase):
    def test_valid_snapshot(self):
        snap = normalize_snapshot(SNAPSHOT)
        self.assertEqual(snap["driver"], "csi.drill.local")
        self.assertEqual(len(snap["nodes"]), 2)
        self.assertEqual(snap["volumes"][0], {"name": "vol-1", "node": "node-a"})
        self.assertIsNone(snap["volumes"][1]["node"])

    def test_default_driver_and_aliases(self):
        snap = normalize_snapshot(
            {
                "节点": [{"名称": "n1", "挂卷上限": "3"}],
                "卷列表": [{"卷名称": "v1", "挂载节点": "n1"}],
            }
        )
        self.assertEqual(snap["driver"], "csi.drill.local")
        self.assertEqual(snap["nodes"][0]["attachLimit"], 3)
        self.assertEqual(snap["volumes"][0]["node"], "n1")

    def test_missing_attach_limit_rejected(self):
        with self.assertRaisesRegex(SnapshotError, "挂卷上限"):
            normalize_snapshot({"nodes": [{"name": "n1"}], "volumes": [{"name": "v1"}]})

    def test_duplicate_names_rejected(self):
        with self.assertRaisesRegex(SnapshotError, "节点名称重复"):
            normalize_snapshot(
                {
                    "nodes": [
                        {"name": "n1", "attachLimit": 1},
                        {"name": "n1", "attachLimit": 1},
                    ],
                    "volumes": [{"name": "v1"}],
                }
            )
        with self.assertRaisesRegex(SnapshotError, "卷名称重复"):
            normalize_snapshot(
                {
                    "nodes": [{"name": "n1", "attachLimit": 1}],
                    "volumes": [{"name": "v1"}, {"name": "v1"}],
                }
            )

    def test_unknown_initial_node_rejected(self):
        with self.assertRaisesRegex(SnapshotError, "未知节点"):
            normalize_snapshot(
                {
                    "nodes": [{"name": "n1", "attachLimit": 1}],
                    "volumes": [{"name": "v1", "node": "ghost"}],
                }
            )

    def test_initial_over_limit_rejected(self):
        with self.assertRaisesRegex(SnapshotError, "超过其挂卷上限"):
            normalize_snapshot(
                {
                    "nodes": [{"name": "n1", "attachLimit": 1}],
                    "volumes": [
                        {"name": "v1", "node": "n1"},
                        {"name": "v2", "node": "n1"},
                    ],
                }
            )

    def test_foreign_driver_volume_rejected(self):
        with self.assertRaisesRegex(SnapshotError, "同一驱动"):
            normalize_snapshot(
                {
                    "driver": "csi.a",
                    "nodes": [{"name": "n1", "attachLimit": 1}],
                    "volumes": [{"name": "v1", "driver": "csi.b"}],
                }
            )

    def test_bad_limit_rejected(self):
        for bad in (-1, "many", 1.5, True):
            with self.assertRaises(SnapshotError, msg=f"limit={bad!r}"):
                normalize_snapshot(
                    {
                        "nodes": [{"name": "n1", "attachLimit": bad}],
                        "volumes": [{"name": "v1"}],
                    }
                )


class TestAttachFlow(StoreTestCase):
    def test_attach_accept_reserves_volume_and_node_slot(self):
        req = self.store.submit_request("attach", "vol-2", "node-b")
        self.assertEqual(req["id"], "R-0001")
        self.assertEqual(req["status"], "pending")
        # 受理即占用：卷进入挂载中，节点名额被占满
        self.assertEqual(self.volume_view("vol-2")["state"], "attaching")
        self.assertEqual(self.node_view("node-b")["used"], 1)
        self.assertEqual(self.node_view("node-b")["free"], 0)
        self.assertEqual(self.store.snapshot_view()["pendingRequestIds"], ["R-0001"])

    def test_attach_success_turns_attached_and_keeps_slot(self):
        req = self.store.submit_request("attach", "vol-2", "node-b")
        outcome = self.store.register_receipt(req["id"], "success")
        self.assertFalse(outcome["noop"])
        self.assertEqual(self.volume_view("vol-2")["state"], "attached")
        self.assertEqual(self.volume_view("vol-2")["node"], "node-b")
        self.assertEqual(self.node_view("node-b")["used"], 1)

    def test_attach_failure_releases_volume_and_slot(self):
        req = self.store.submit_request("attach", "vol-2", "node-b")
        self.store.register_receipt(req["id"], "failure")
        self.assertEqual(self.volume_view("vol-2")["state"], "detached")
        self.assertIsNone(self.volume_view("vol-2")["node"])
        self.assertEqual(self.node_view("node-b")["used"], 0)
        # 名额释放后可以再次申请
        req2 = self.store.submit_request("attach", "vol-2", "node-b")
        self.assertEqual(req2["id"], "R-0002")

    def test_attach_to_occupied_volume_rejected(self):
        with self.assertRaisesRegex(RejectError, "独占卷不能同时挂载多台节点"):
            self.store.submit_request("attach", "vol-1", "node-b")

    def test_attach_to_full_node_rejected(self):
        self.store.submit_request("attach", "vol-2", "node-b")
        with self.assertRaisesRegex(RejectError, "挂卷名额已满"):
            self.store.submit_request("attach", "vol-3", "node-b")

    def test_attach_unknown_objects_rejected(self):
        with self.assertRaisesRegex(RejectError, "不在本次演练的快照中"):
            self.store.submit_request("attach", "ghost", "node-a")
        with self.assertRaisesRegex(RejectError, "不在本次演练的快照中"):
            self.store.submit_request("attach", "vol-2", "ghost")
        with self.assertRaisesRegex(DrillError, "目标节点"):
            self.store.submit_request("attach", "vol-2", None)


class TestDetachFlow(StoreTestCase):
    def test_detach_success_releases_volume_and_slot(self):
        before = self.node_view("node-a")["used"]
        req = self.store.submit_request("detach", "vol-1")
        self.assertEqual(req["node"], "node-a")
        # 等待回执期间名额仍被占用
        self.assertEqual(self.node_view("node-a")["used"], before)
        self.store.register_receipt(req["id"], "success")
        self.assertEqual(self.volume_view("vol-1")["state"], "detached")
        self.assertIsNone(self.volume_view("vol-1")["node"])
        self.assertEqual(self.node_view("node-a")["used"], before - 1)

    def test_detach_failure_keeps_attached(self):
        req = self.store.submit_request("detach", "vol-1")
        self.store.register_receipt(req["id"], "failure")
        self.assertEqual(self.volume_view("vol-1")["state"], "attached")
        self.assertEqual(self.volume_view("vol-1")["node"], "node-a")
        self.assertEqual(self.node_view("node-a")["used"], 1)

    def test_detach_unattached_volume_rejected(self):
        with self.assertRaisesRegex(RejectError, "未挂载"):
            self.store.submit_request("detach", "vol-2")


class TestPendingExclusion(StoreTestCase):
    def test_same_volume_rejected_while_pending(self):
        self.store.submit_request("attach", "vol-2", "node-a")
        with self.assertRaisesRegex(RejectError, "等待回执"):
            self.store.submit_request("detach", "vol-2")
        with self.assertRaisesRegex(RejectError, "等待回执"):
            self.store.submit_request("attach", "vol-2", "node-b")

    def test_unrelated_request_accepted_while_pending(self):
        self.store.submit_request("attach", "vol-2", "node-a")
        req = self.store.submit_request("detach", "vol-1")
        self.assertEqual(req["status"], "pending")

    def test_new_request_allowed_after_settlement(self):
        req = self.store.submit_request("attach", "vol-2", "node-a")
        self.store.register_receipt(req["id"], "failure")
        req2 = self.store.submit_request("attach", "vol-2", "node-a")
        self.assertNotEqual(req["id"], req2["id"])


class TestReceiptIdempotency(StoreTestCase):
    def test_receipt_for_settled_request_is_noop(self):
        req = self.store.submit_request("attach", "vol-2", "node-b")
        self.store.register_receipt(req["id"], "failure")
        before = self.store.snapshot_view()
        outcome = self.store.register_receipt(req["id"], "success")  # 重复且结果相反
        self.assertTrue(outcome["noop"])
        after = self.store.snapshot_view()
        # 卷状态与节点占用保持原样
        self.assertEqual(before["volumes"], after["volumes"])
        self.assertEqual(before["nodes"], after["nodes"])
        self.assertEqual(self.volume_view("vol-2")["state"], "detached")
        self.assertEqual(self.node_view("node-b")["used"], 0)

    def test_unknown_request_id(self):
        with self.assertRaises(NotFoundError):
            self.store.register_receipt("R-9999", "success")

    def test_request_id_normalization(self):
        self.assertEqual(normalize_request_id("r-0007"), "R-0007")
        self.assertEqual(normalize_request_id("7"), "R-0007")
        self.assertEqual(normalize_request_id(12), "R-0012")
        self.assertEqual(normalize_request_id(" R-0003 "), "R-0003")
        req = self.store.submit_request("attach", "vol-2", "node-b")
        outcome = self.store.register_receipt("1", "success")
        self.assertEqual(outcome["request"]["id"], req["id"])

    def test_bad_result_rejected(self):
        req = self.store.submit_request("attach", "vol-2", "node-b")
        with self.assertRaises(DrillError):
            self.store.register_receipt(req["id"], "maybe")
        # 申请仍处于待回执
        self.assertEqual(self.store.snapshot_view()["pendingRequestIds"], [req["id"]])


class TestPersistence(StoreTestCase):
    def test_pending_requests_survive_restart(self):
        req = self.store.submit_request("attach", "vol-2", "node-b")
        self.store.submit_request("detach", "vol-1")

        # 模拟服务重启：用同一状态文件新建 Store
        reopened = DrillStore(self.state_file)
        view = reopened.snapshot_view()
        self.assertEqual(view["pendingRequestIds"], [req["id"], "R-0002"])
        self.assertEqual(view["nextRequestSeq"], 3)

        # 按原编号结算
        reopened.register_receipt(req["id"], "success")
        self.assertEqual(
            next(v for v in reopened.snapshot_view()["volumes"] if v["name"] == "vol-2")["state"],
            "attached",
        )
        # 编号继续递增，不复用（node-b 已满，改挂 node-a）
        req3 = reopened.submit_request("attach", "vol-3", "node-a")
        self.assertEqual(req3["id"], "R-0003")

    def test_state_file_is_atomic_and_valid_json(self):
        import json

        self.store.submit_request("attach", "vol-2", "node-b")
        data = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)
        self.assertFalse((self.state_file.parent / "state.json.tmp").exists())

    def test_reset_clears_state(self):
        self.store.submit_request("attach", "vol-2", "node-b")
        self.store.reset()
        self.assertFalse(self.store.is_active())
        self.assertFalse(self.state_file.exists())
        with self.assertRaisesRegex(DrillError, "没有进行中的演练"):
            self.store.submit_request("attach", "vol-2", "node-b")

    def test_corrupt_state_file_starts_fresh(self):
        self.store.submit_request("attach", "vol-2", "node-b")
        self.state_file.write_text("{not json", encoding="utf-8")
        reopened = DrillStore(self.state_file)
        self.assertFalse(reopened.is_active())
        self.assertTrue((self.state_file.parent / "state.json.corrupt").exists())


class TestConcurrency(StoreTestCase):
    def test_concurrent_attach_same_volume_single_winner(self):
        results = {"accepted": 0, "rejected": 0}
        lock = threading.Lock()

        def attempt():
            try:
                self.store.submit_request("attach", "vol-2", "node-a")
                with lock:
                    results["accepted"] += 1
            except RejectError:
                with lock:
                    results["rejected"] += 1

        threads = [threading.Thread(target=attempt) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(results["accepted"], 1)
        self.assertEqual(results["rejected"], 15)
        self.assertEqual(self.volume_view("vol-2")["state"], "attaching")

    def test_concurrent_attach_never_exceeds_node_limit(self):
        store = DrillStore(Path(self._tmp.name) / "race.json")
        store.start_drill(
            normalize_snapshot(
                {
                    "nodes": [{"name": "n1", "attachLimit": 2}],
                    "volumes": [{"name": f"v{i}"} for i in range(10)],
                }
            )
        )
        accepted = []
        lock = threading.Lock()

        def attempt(volume):
            try:
                req = store.submit_request("attach", volume, "n1")
                with lock:
                    accepted.append(req["id"])
            except RejectError:
                pass

        threads = [threading.Thread(target=attempt, args=(f"v{i}",)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(accepted), 2)
        node = store.snapshot_view()["nodes"][0]
        self.assertEqual(node["used"], 2)
        self.assertEqual(node["free"], 0)

    def test_concurrent_receipts_settle_exactly_once(self):
        req = self.store.submit_request("attach", "vol-2", "node-b")
        outcomes = []
        lock = threading.Lock()

        def settle(result):
            try:
                outcome = self.store.register_receipt(req["id"], result)
                with lock:
                    outcomes.append(outcome["noop"])
            except (DrillError, NotFoundError):
                pass

        threads = [
            threading.Thread(target=settle, args=(r,))
            for r in ("success", "failure") * 8
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(outcomes), 16)
        self.assertEqual(outcomes.count(False), 1)  # 只有一笔真正结算
        self.assertEqual(outcomes.count(True), 15)


if __name__ == "__main__":
    unittest.main()
