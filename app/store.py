"""Thread-safe drill state machine with JSON-file persistence.

The store is the single source of truth for one CSI attach/detach drill:

* nodes have an attach limit; a node slot is occupied by every volume that is
  attached, attaching (reserved at accept time) or detaching;
* volumes are exclusive to one node of a single driver and move through the
  states detached -> attaching -> attached -> detaching -> attached/detached;
* requests are accepted (pending) or rejected with a reason; receipts settle
  pending requests exactly once — later receipts for a settled request are
  no-ops;
* every mutation is persisted atomically so a restart can resume pending
  requests by their original ids.
"""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

VOLUME_DETACHED = "detached"
VOLUME_ATTACHING = "attaching"
VOLUME_ATTACHED = "attached"
VOLUME_DETACHING = "detaching"
VOLUME_STATES = {VOLUME_DETACHED, VOLUME_ATTACHING, VOLUME_ATTACHED, VOLUME_DETACHING}

OP_ATTACH = "attach"
OP_DETACH = "detach"
OPS = {OP_ATTACH, OP_DETACH}

REQ_PENDING = "pending"
REQ_SUCCEEDED = "succeeded"
REQ_FAILED = "failed"

RESULT_SUCCESS = "success"
RESULT_FAILURE = "failure"
RESULTS = {RESULT_SUCCESS, RESULT_FAILURE}

STATE_VERSION = 1

_RESULT_ALIASES = {
    "success": RESULT_SUCCESS,
    "succeeded": RESULT_SUCCESS,
    "ok": RESULT_SUCCESS,
    "true": RESULT_SUCCESS,
    "成功": RESULT_SUCCESS,
    "failure": RESULT_FAILURE,
    "failed": RESULT_FAILURE,
    "fail": RESULT_FAILURE,
    "error": RESULT_FAILURE,
    "false": RESULT_FAILURE,
    "失败": RESULT_FAILURE,
}

_OP_ALIASES = {
    "attach": OP_ATTACH,
    "mount": OP_ATTACH,
    "挂载": OP_ATTACH,
    "挂卷": OP_ATTACH,
    "detach": OP_DETACH,
    "unmount": OP_DETACH,
    "umount": OP_DETACH,
    "卸载": OP_DETACH,
    "卸卷": OP_DETACH,
}


class DrillError(ValueError):
    """Raised for malformed input to drill operations (HTTP 400)."""


class RejectError(ValueError):
    """Raised when a request conflicts with the current state (HTTP 409)."""


class NotFoundError(ValueError):
    """Raised when a referenced object does not exist (HTTP 404)."""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_op(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    if text in _OP_ALIASES:
        return _OP_ALIASES[text]
    raise DrillError(f"未知操作类型 {raw!r}，只支持 attach（挂载）或 detach（卸载）")


def normalize_result(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    if text in _RESULT_ALIASES:
        return _RESULT_ALIASES[text]
    raise DrillError(f"未知回执结果 {raw!r}，只支持 success（成功）或 failure（失败）")


def normalize_request_id(raw: Any) -> str:
    """Accept 'R-0007', 'r-0007', '0007' or 7 and return the canonical id."""

    if isinstance(raw, bool) or raw is None:
        raise DrillError("请提供申请编号")
    text = str(raw).strip()
    if not text:
        raise DrillError("请提供申请编号")
    match = re.fullmatch(r"(?i)(?:r-?)?(\d{1,8})", text)
    if match:
        return f"R-{int(match.group(1)):04d}"
    return text.upper()


class DrillStore:
    """Guarded drill state.  All public methods take the same lock, so the
    accept-check-mutate sequence is atomic and concurrent requests cannot
    double-book a volume or push a node over its attach limit."""

    def __init__(self, state_file: str | os.PathLike[str]):
        self._path = Path(state_file)
        self._lock = threading.RLock()
        self._state: dict[str, Any] | None = None
        self._load()

    # ------------------------------------------------------------------
    # persistence
    # ------------------------------------------------------------------
    def _load(self) -> None:
        with self._lock:
            if not self._path.exists():
                self._state = None
                return
            try:
                data = json.loads(self._path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                backup = self._path.with_suffix(self._path.suffix + ".corrupt")
                try:
                    os.replace(self._path, backup)
                except OSError:
                    pass
                self._state = None
                print(f"[csi-drill] 状态文件损坏，已备份为 {backup} 并重新开始：{exc}")
                return
            if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
                self._state = None
                return
            self._state = data

    def _save_locked(self) -> None:
        """Persist the current state (caller must hold the lock)."""

        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._path.with_suffix(self._path.suffix + ".tmp")
        payload = json.dumps(self._state, ensure_ascii=False, indent=2)
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, self._path)

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _require_active_locked(self) -> dict[str, Any]:
        if not self._state:
            raise DrillError("当前没有进行中的演练，请先提交快照开始演练")
        return self._state

    @staticmethod
    def _node_of(state: dict[str, Any], name: str) -> dict[str, Any] | None:
        return next((n for n in state["nodes"] if n["name"] == name), None)

    @staticmethod
    def _volume_of(state: dict[str, Any], name: str) -> dict[str, Any] | None:
        return next((v for v in state["volumes"] if v["name"] == name), None)

    @staticmethod
    def _request_of(state: dict[str, Any], request_id: str) -> dict[str, Any] | None:
        return next((r for r in state["requests"] if r["id"] == request_id), None)

    @staticmethod
    def _pending_for_volume(state: dict[str, Any], volume_name: str) -> dict[str, Any] | None:
        for req in state["requests"]:
            if req["volume"] == volume_name and req["status"] == REQ_PENDING:
                return req
        return None

    @staticmethod
    def _node_used(state: dict[str, Any], node_name: str) -> int:
        return sum(1 for v in state["volumes"] if v.get("node") == node_name)

    # ------------------------------------------------------------------
    # drill lifecycle
    # ------------------------------------------------------------------
    def start_drill(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        """Begin a new drill from a validated snapshot (replaces any current one)."""

        with self._lock:
            self._state = {
                "version": STATE_VERSION,
                "driver": snapshot["driver"],
                "startedAt": _utcnow(),
                "nodes": [
                    {"name": node["name"], "attachLimit": node["attachLimit"]}
                    for node in snapshot["nodes"]
                ],
                "volumes": [
                    {
                        "name": volume["name"],
                        "state": VOLUME_ATTACHED if volume.get("node") else VOLUME_DETACHED,
                        "node": volume.get("node"),
                    }
                    for volume in snapshot["volumes"]
                ],
                "requests": [],
                "nextRequestSeq": 1,
            }
            self._save_locked()
            return self.snapshot_view()

    def reset(self) -> None:
        """End the drill and drop all persisted state."""

        with self._lock:
            self._state = None
            try:
                self._path.unlink()
            except FileNotFoundError:
                pass

    def is_active(self) -> bool:
        with self._lock:
            return self._state is not None

    # ------------------------------------------------------------------
    # operations
    # ------------------------------------------------------------------
    def submit_request(self, op: Any, volume_name: Any, node_name: Any = None) -> dict[str, Any]:
        """Accept an attach/detach request or raise RejectError with a reason."""

        op = normalize_op(op)
        volume_name = str(volume_name or "").strip()
        if not volume_name:
            raise DrillError("请选择要操作的卷")
        node_name = str(node_name or "").strip() or None

        with self._lock:
            state = self._require_active_locked()

            volume = self._volume_of(state, volume_name)
            if volume is None:
                raise RejectError(f"卷 {volume_name} 不在本次演练的快照中")

            pending = self._pending_for_volume(state, volume_name)
            if pending is not None:
                raise RejectError(
                    f"卷 {volume_name} 的申请 {pending['id']} 仍在等待回执，"
                    "同一卷在结算前不接受新申请"
                )

            if op == OP_ATTACH:
                if not node_name:
                    raise DrillError("挂载申请必须选择目标节点")
                node = self._node_of(state, node_name)
                if node is None:
                    raise RejectError(f"节点 {node_name} 不在本次演练的快照中")
                if volume["state"] == VOLUME_ATTACHED:
                    raise RejectError(
                        f"卷 {volume_name} 已挂载在节点 {volume['node']}，"
                        "独占卷不能同时挂载多台节点，请先卸载"
                    )
                if volume["state"] != VOLUME_DETACHED:
                    raise RejectError(f"卷 {volume_name} 当前状态不允许发起挂载")
                used = self._node_used(state, node_name)
                if used >= node["attachLimit"]:
                    raise RejectError(
                        f"节点 {node_name} 的挂卷名额已满（{used}/{node['attachLimit']}），"
                        "挂载申请无法受理"
                    )
                volume["state"] = VOLUME_ATTACHING
                volume["node"] = node_name
            else:
                if volume["state"] == VOLUME_DETACHED:
                    raise RejectError(f"卷 {volume_name} 当前未挂载，无需卸载")
                if volume["state"] != VOLUME_ATTACHED:
                    raise RejectError(f"卷 {volume_name} 当前状态不允许发起卸载")
                node_name = volume["node"]
                volume["state"] = VOLUME_DETACHING

            request = {
                "id": f"R-{state['nextRequestSeq']:04d}",
                "op": op,
                "volume": volume_name,
                "node": node_name,
                "status": REQ_PENDING,
                "createdAt": _utcnow(),
                "settledAt": None,
            }
            state["nextRequestSeq"] += 1
            state["requests"].append(request)
            self._save_locked()
            return dict(request)

    def register_receipt(self, request_id: Any, result: Any) -> dict[str, Any]:
        """Settle a pending request.  Receipts for settled requests are no-ops
        so the volume state and node occupancy stay exactly as they are."""

        canonical_id = normalize_request_id(request_id)
        result = normalize_result(result)

        with self._lock:
            state = self._require_active_locked()
            request = self._request_of(state, canonical_id)
            if request is None:
                raise NotFoundError(f"申请编号 {canonical_id} 不存在")

            if request["status"] != REQ_PENDING:
                return {
                    "noop": True,
                    "request": dict(request),
                    "message": (
                        f"申请 {canonical_id} 已结算（{request['status']}），"
                        "重复回执被忽略，卷状态与节点占用保持原样"
                    ),
                }

            volume = self._volume_of(state, request["volume"])
            if volume is None:  # defensive: volumes never leave the drill
                raise DrillError(f"申请 {canonical_id} 对应的卷已不存在")

            if request["op"] == OP_ATTACH:
                if result == RESULT_SUCCESS:
                    volume["state"] = VOLUME_ATTACHED  # 占用保留，转为已挂载
                else:
                    volume["state"] = VOLUME_DETACHED  # 失败：卷与节点名额一并释放
                    volume["node"] = None
            else:
                if result == RESULT_SUCCESS:
                    volume["state"] = VOLUME_DETACHED  # 卸载成功才释放卷和名额
                    volume["node"] = None
                else:
                    volume["state"] = VOLUME_ATTACHED  # 卸载失败仍算已挂载

            request["status"] = REQ_SUCCEEDED if result == RESULT_SUCCESS else REQ_FAILED
            request["settledAt"] = _utcnow()
            self._save_locked()
            return {
                "noop": False,
                "request": dict(request),
                "message": f"申请 {canonical_id} 已结算：{'成功' if result == RESULT_SUCCESS else '失败'}",
            }

    # ------------------------------------------------------------------
    # views
    # ------------------------------------------------------------------
    def snapshot_view(self) -> dict[str, Any]:
        """Consistent read model for pages and the JSON API."""

        with self._lock:
            if not self._state:
                return {"active": False}
            state = self._state
            requests = [dict(r) for r in state["requests"]]
            pending_by_volume = {
                r["volume"]: r["id"] for r in requests if r["status"] == REQ_PENDING
            }

            volumes = []
            for volume in state["volumes"]:
                volumes.append(
                    {
                        "name": volume["name"],
                        "state": volume["state"],
                        "node": volume["node"],
                        "pendingRequest": pending_by_volume.get(volume["name"]),
                    }
                )

            nodes = []
            for node in state["nodes"]:
                used = self._node_used(state, node["name"])
                nodes.append(
                    {
                        "name": node["name"],
                        "attachLimit": node["attachLimit"],
                        "used": used,
                        "free": max(0, node["attachLimit"] - used),
                        "volumes": [v["name"] for v in state["volumes"] if v.get("node") == node["name"]],
                    }
                )

            pending_ids = [r["id"] for r in requests if r["status"] == REQ_PENDING]
            return {
                "active": True,
                "driver": state["driver"],
                "startedAt": state["startedAt"],
                "nodes": nodes,
                "volumes": volumes,
                "requests": sorted(requests, key=lambda r: r["id"], reverse=True),
                "pendingRequestIds": pending_ids,
                "pendingCount": len(pending_ids),
                "nextRequestSeq": state["nextRequestSeq"],
            }
