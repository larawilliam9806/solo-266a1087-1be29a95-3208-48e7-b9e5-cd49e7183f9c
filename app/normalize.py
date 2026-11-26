"""Snapshot normalization and validation for the CSI attach/detach drill.

A snapshot describes one CSI driver, the nodes (each with an attach limit)
and the exclusive volumes with their initial attach placement.  Volumes that
start detached simply omit the node field.
"""

from __future__ import annotations

from typing import Any, Iterable

MISSING = object()

DEFAULT_DRIVER = "csi.drill.local"
MAX_NODES = 16
MAX_VOLUMES = 64


class SnapshotError(ValueError):
    """Raised when an uploaded snapshot does not satisfy the schema."""


def _dig(data: Any, path: str) -> Any:
    current = data
    for part in path.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            return MISSING
    return current


def _first(data: dict[str, Any], keys: Iterable[str]) -> Any:
    for key in keys:
        value = _dig(data, key)
        if value is not MISSING and value is not None:
            if isinstance(value, str) and not value.strip():
                continue
            return value
    return MISSING


def _require(value: Any, message: str) -> Any:
    if value is MISSING or value is None or (isinstance(value, str) and not value.strip()):
        raise SnapshotError(message)
    return value


def _string(value: Any) -> str:
    return str(value).strip()


def _parse_limit(value: Any, *, field: str) -> int:
    if isinstance(value, bool):
        raise SnapshotError(f"{field} 必须是非负整数")
    if isinstance(value, int):
        limit = value
    elif isinstance(value, float) and value.is_integer():
        limit = int(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text.lstrip("+").isdigit():
            raise SnapshotError(f"{field} 必须是非负整数，当前为 {value!r}")
        limit = int(text)
    else:
        raise SnapshotError(f"{field} 必须是非负整数")
    if limit < 0:
        raise SnapshotError(f"{field} 不能为负数")
    if limit > 1024:
        raise SnapshotError(f"{field} 过大（{limit}），演练上限为 1024")
    return limit


def _extract_list(payload: dict[str, Any], keys: Iterable[str], label: str) -> Any:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            return list(value.values())
    raise SnapshotError(f"快照中未找到 {label} 列表")


def normalize_snapshot(payload: Any) -> dict[str, Any]:
    """Validate raw JSON and return the drill's canonical structure."""

    if not isinstance(payload, dict):
        raise SnapshotError("快照顶层必须是 JSON 对象")

    driver_value = _first(payload, ("driver", "driverName", "csiDriver", "csi_driver", "驱动", "驱动名称"))
    driver = _string(driver_value) if driver_value is not MISSING else DEFAULT_DRIVER

    raw_nodes = _extract_list(payload, ("nodes", "nodeList", "node_list", "节点", "节点列表"), "nodes 节点")
    if not raw_nodes:
        raise SnapshotError("快照至少需要 1 台节点")
    if len(raw_nodes) > MAX_NODES:
        raise SnapshotError(f"最多支持 {MAX_NODES} 台节点，当前快照包含 {len(raw_nodes)} 台")

    nodes: list[dict[str, Any]] = []
    seen_node_names: set[str] = set()
    for index, raw_node in enumerate(raw_nodes):
        if not isinstance(raw_node, dict):
            raise SnapshotError(f"nodes[{index}] 必须是 JSON 对象")

        name_value = _first(
            raw_node,
            ("name", "nodeName", "node_name", "id", "hostname", "node", "名称", "节点名称", "metadata.name"),
        )
        name = _string(_require(name_value, f"nodes[{index}] 缺少节点名称 name"))
        if name in seen_node_names:
            raise SnapshotError(f"节点名称重复：{name}")
        seen_node_names.add(name)

        limit_value = _first(
            raw_node,
            (
                "attachLimit",
                "attach_limit",
                "maxAttach",
                "maxAttachVolumes",
                "maxVolumes",
                "volumeLimit",
                "volume_limit",
                "limit",
                "attachableVolumes",
                "挂卷上限",
                "挂载上限",
                "挂卷限额",
            ),
        )
        limit_value = _require(limit_value, f"节点 {name} 缺少挂卷上限 attachLimit")
        attach_limit = _parse_limit(limit_value, field=f"节点 {name} 的挂卷上限")

        nodes.append({"name": name, "attachLimit": attach_limit})

    raw_volumes = _extract_list(
        payload, ("volumes", "volumeList", "volume_list", "卷", "卷列表", "磁盘"), "volumes 卷"
    )
    if not raw_volumes:
        raise SnapshotError("快照至少需要 1 个卷")
    if len(raw_volumes) > MAX_VOLUMES:
        raise SnapshotError(f"最多支持 {MAX_VOLUMES} 个卷，当前快照包含 {len(raw_volumes)} 个")

    volumes: list[dict[str, Any]] = []
    seen_volume_names: set[str] = set()
    for index, raw_volume in enumerate(raw_volumes):
        if not isinstance(raw_volume, dict):
            raise SnapshotError(f"volumes[{index}] 必须是 JSON 对象")

        name_value = _first(
            raw_volume,
            ("name", "volumeName", "volume_name", "volumeId", "volume_id", "id", "名称", "卷名称"),
        )
        name = _string(_require(name_value, f"volumes[{index}] 缺少卷名称 name"))
        if name in seen_volume_names:
            raise SnapshotError(f"卷名称重复：{name}")
        seen_volume_names.add(name)

        volume_driver_value = _first(raw_volume, ("driver", "driverName", "csiDriver", "驱动"))
        if volume_driver_value is not MISSING and _string(volume_driver_value) != driver:
            raise SnapshotError(
                f"卷 {name} 的驱动 {_string(volume_driver_value)!r} 与演练驱动 {driver!r} 不一致；"
                "本演练只模拟同一驱动的独占卷"
            )

        node_value = _first(
            raw_volume,
            (
                "node",
                "nodeName",
                "node_name",
                "attachedTo",
                "attached_to",
                "initialNode",
                "initial_node",
                "挂载节点",
                "初始挂载节点",
                "所在节点",
            ),
        )
        node_name = _string(node_value) if node_value is not MISSING else None
        if node_name and node_name not in seen_node_names:
            raise SnapshotError(f"卷 {name} 初始挂载在未知节点 {node_name!r}")

        volumes.append({"name": name, "node": node_name or None})

    # Initial placement must respect each node's attach limit.
    attached_per_node: dict[str, list[str]] = {}
    for volume in volumes:
        if volume["node"]:
            attached_per_node.setdefault(volume["node"], []).append(volume["name"])
    for node in nodes:
        attached = attached_per_node.get(node["name"], [])
        if len(attached) > node["attachLimit"]:
            raise SnapshotError(
                f"节点 {node['name']} 初始挂载 {len(attached)} 个卷（{', '.join(attached)}），"
                f"超过其挂卷上限 {node['attachLimit']}"
            )

    return {"driver": driver, "nodes": nodes, "volumes": volumes}
