"""Service 入口排查引擎（externalTrafficPolicy: Local）。

本模块是纯 Python、无 Flask 依赖的状态机，负责：

1. 从已校验快照的节点中选出外部负载均衡器正在转发流量的节点；
2. 导入单个 Service 的 EndpointSlice 全量 JSON 清单（一个或多个切片）；
3. 回放 watch JSON 记录，并按“记录所属清单”做版本校验；
4. 逐个入口（节点）报告是否存在 *已就绪且未进入终止状态* 的本地端点，
   并把缺端点的节点列为建议从负载均衡器摘除的入口；
5. 处理 watch 410（Gone）：暂停建议、视图标为过期，直到成功换入完整新清单；
6. 保证旧 watch 的迟到记录无法改动新视图。

性能约束：单条切片变更（ADDED / MODIFIED / DELETED）只重算该切片自身的
就绪端点摘要，并按节点增量维护计数器，**不重扫全部切片**。因此单条事件
的复杂度只与该切片的端点数有关，与切片总数无关。

状态全部放在可 JSON 序列化的 dict 中，由调用方（路由层）封装成状态令牌
在浏览器与服务端之间往返，从而天然兼容 gunicorn 多 worker 部署。
"""

from __future__ import annotations

import copy
import uuid
from typing import Any

LOCAL_TRAFFIC_POLICY = "Local"
# Kubernetes 终结器：存在时切片正被删除，但 watch 仍可能推送其最后状态。
EPS_DELETION_FINALIZER = "networking.kubernetes.io/endpointslice-mitigation"
SERVICE_NAME_LABEL = "kubernetes.io/service-name"

# 审计日志最多保留多少条，避免长时间回放后状态令牌无限膨胀。
_MAX_AUDIT = 200


class TrafficError(ValueError):
    """入口排查请求本身不合法（清单/记录/状态令牌错误）。"""


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _deepcopy_state(state: dict[str, Any]) -> dict[str, Any]:
    # 状态需要随每次操作整体返回；显式拷贝避免调用方持有的旧状态被就地改写。
    return copy.deepcopy(state)


def _is_mapping(value: Any) -> bool:
    return isinstance(value, dict)


def _metadata(obj: dict[str, Any]) -> dict[str, Any]:
    metadata = obj.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def _slice_key(obj: dict[str, Any]) -> str:
    """切片身份：优先 metadata.name；缺失时退化为 uid。"""

    metadata = _metadata(obj)
    name = metadata.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    uid = metadata.get("uid")
    if isinstance(uid, str) and uid.strip():
        return f"uid:{uid.strip()}"
    raise TrafficError("EndpointSlice 缺少 metadata.name，无法识别切片身份")


def _slice_uid(obj: dict[str, Any]) -> str | None:
    uid = _metadata(obj).get("uid")
    return uid.strip() if isinstance(uid, str) and uid.strip() else None


def _slice_resource_version(obj: dict[str, Any]) -> str | None:
    rv = _metadata(obj).get("resourceVersion")
    return str(rv) if rv is not None and str(rv) != "" else None


def _slice_service_ref(obj: dict[str, Any]) -> tuple[str | None, str | None]:
    """返回 (namespace, service-name)。"""

    metadata = _metadata(obj)
    labels = metadata.get("labels")
    name: str | None = None
    if isinstance(labels, dict):
        raw = labels.get(SERVICE_NAME_LABEL)
        if isinstance(raw, str) and raw.strip():
            name = raw.strip()
    spec = obj.get("spec")
    if isinstance(spec, dict):
        ref = spec.get("service")
        if isinstance(ref, dict) and isinstance(ref.get("name"), str) and ref["name"].strip():
            name = name or ref["name"].strip()
    namespace = metadata.get("namespace")
    namespace = namespace.strip() if isinstance(namespace, str) and namespace.strip() else None
    return namespace, name


def _is_slice_terminating(obj: dict[str, Any]) -> bool:
    metadata = _metadata(obj)
    if metadata.get("deletionTimestamp"):
        return True
    finalizers = metadata.get("finalizers")
    return isinstance(finalizers, list) and EPS_DELETION_FINALIZER in finalizers


def _endpoint_terminating(endpoint: dict[str, Any]) -> bool:
    # EndpointSlice v1：terminating 是条件；老版本可能只有 deprecatedTopology。
    conditions = endpoint.get("conditions")
    if isinstance(conditions, dict) and conditions.get("terminating") is True:
        return True
    return False


def _endpoint_ready(endpoint: dict[str, Any]) -> bool:
    """就绪 = conditions.ready 显式为 True。

    ready 为 False 表示未就绪；为 None（未知，常见于 terminating 端点）也
    不计入。serving 为 True 但 ready 缺失的终止中端点同样排除。
    """

    conditions = endpoint.get("conditions")
    if not isinstance(conditions, dict):
        return False
    return conditions.get("ready") is True


def _endpoint_node(endpoint: dict[str, Any]) -> str | None:
    node_name = endpoint.get("nodeName")
    if isinstance(node_name, str) and node_name.strip():
        return node_name.strip()
    # 兼容旧字段。
    deprecated = endpoint.get("deprecatedTopology")
    if isinstance(deprecated, dict):
        node = deprecated.get("kubernetes.io/hostname")
        if isinstance(node, str) and node.strip():
            return node.strip()
    return None


def _endpoint_id(endpoint: dict[str, Any], index: int) -> str:
    target_ref = endpoint.get("targetRef")
    if isinstance(target_ref, dict):
        ref_name = target_ref.get("name")
        if isinstance(ref_name, str) and ref_name.strip():
            return ref_name.strip()
    addresses = endpoint.get("addresses")
    if isinstance(addresses, list) and addresses:
        first = addresses[0]
        if isinstance(first, str) and first.strip():
            return first.strip()
    return f"endpoint-{index}"


def _endpoint_addresses(endpoint: dict[str, Any]) -> list[str]:
    addresses = endpoint.get("addresses")
    if not isinstance(addresses, list):
        return []
    return [str(addr) for addr in addresses if isinstance(addr, str) and addr]


def summarize_slice(obj: dict[str, Any]) -> dict[str, Any]:
    """计算单个切片的端点摘要。

    返回的 ``readyByNode`` 只统计 *已就绪、未终止、已落到具体节点* 的本地
    端点；``endpoints`` 保留全量端点视图（含未就绪/终止中的端点）。
    本函数只读取传入的这一个切片，不接触任何其他切片。
    """

    if not _is_mapping(obj):
        raise TrafficError("EndpointSlice 必须是 JSON 对象")
    if obj.get("kind") not in (None, "EndpointSlice"):
        raise TrafficError(
            f"期望 kind=EndpointSlice，收到 {obj.get('kind')!r}；本页面只接受 EndpointSlice 清单"
        )

    ready_by_node: dict[str, int] = {}
    endpoint_views: list[dict[str, Any]] = []

    raw_endpoints = obj.get("endpoints")
    if raw_endpoints is None:
        raw_endpoints = []
    if not isinstance(raw_endpoints, list):
        raise TrafficError(f"切片 {_slice_key(obj)!r} 的 endpoints 必须是数组")

    slice_terminating = _is_slice_terminating(obj)

    for index, endpoint in enumerate(raw_endpoints):
        if not isinstance(endpoint, dict):
            raise TrafficError(f"切片 {_slice_key(obj)!r} 的 endpoints[{index}] 必须是对象")
        node_name = _endpoint_node(endpoint)
        terminating = slice_terminating or _endpoint_terminating(endpoint)
        ready = _endpoint_ready(endpoint) and not terminating
        ep_view = {
            "id": _endpoint_id(endpoint, index),
            "addresses": _endpoint_addresses(endpoint),
            "node": node_name,
            "ready": bool(_endpoint_ready(endpoint)),
            "terminating": bool(terminating),
            "countsAsReadyLocal": bool(ready and node_name is not None),
            "zone": endpoint.get("zone") if isinstance(endpoint.get("zone"), str) else None,
            "hints": endpoint.get("hints") if isinstance(endpoint.get("hints"), dict) else None,
        }
        endpoint_views.append(ep_view)
        if ready and node_name is not None:
            ready_by_node[node_name] = ready_by_node.get(node_name, 0) + 1

    return {
        "key": _slice_key(obj),
        "uid": _slice_uid(obj),
        "resourceVersion": _slice_resource_version(obj),
        "namespace": _slice_service_ref(obj)[0],
        "readyByNode": ready_by_node,
        "terminating": slice_terminating,
        "endpoints": endpoint_views,
    }


# ---------------------------------------------------------------------------
# 状态初始化
# ---------------------------------------------------------------------------


def init_state(snapshot: dict[str, Any], traffic_nodes: list[str] | None = None) -> dict[str, Any]:
    """基于已校验快照创建入口排查会话。

    ``snapshot`` 必须是 normalize_snapshot 的产物（含 nodes/pods）。
    """

    if not isinstance(snapshot, dict) or "nodes" not in snapshot:
        raise TrafficError("请先提供并校验快照，再进入入口排查")
    node_names = [node["name"] for node in snapshot.get("nodes", []) if isinstance(node, dict)]
    if not node_names:
        raise TrafficError("快照中没有任何节点，无法选择负载均衡器入口")

    selected: list[str] = []
    for name in traffic_nodes or []:
        name = str(name).strip()
        if name and name not in node_names:
            raise TrafficError(f"节点 {name!r} 不在已校验快照中")
        if name and name not in selected:
            selected.append(name)

    return {
        "sessionId": _new_id("sess"),
        "snapshotNodes": node_names,
        "trafficNodes": selected,
        "service": None,
        "manifestId": None,
        "manifestResourceVersion": None,
        "importedAtRevision": None,
        "slices": {},          # sliceKey -> 切片摘要（含 endpoints 视图）
        "readyByNode": {},     # 跨切片的节点就绪本地端点计数（增量维护）
        "watchRevision": None,
        "watchActive": False,
        "stale": False,
        "staleReason": None,
        "expiredAt": None,
        "lastEventRevision": None,
        "audit": [],
    }


def select_traffic_nodes(state: dict[str, Any], traffic_nodes: list[str]) -> dict[str, Any]:
    node_names = set(state.get("snapshotNodes", []))
    selected: list[str] = []
    for raw in traffic_nodes or []:
        name = str(raw).strip()
        if not name:
            continue
        if name not in node_names:
            raise TrafficError(f"节点 {name!r} 不在已校验快照中")
        if name not in selected:
            selected.append(name)
    next_state = _deepcopy_state(state)
    next_state["trafficNodes"] = selected
    next_state["audit"].append(
        {"kind": "select", "message": f"负载均衡器转发入口已更新为 {len(selected)} 个节点"}
    )
    next_state["audit"] = next_state["audit"][-_MAX_AUDIT:]
    return next_state


# ---------------------------------------------------------------------------
# 清单导入
# ---------------------------------------------------------------------------


def _extract_service_object(payload: Any) -> dict[str, Any] | None:
    if not _is_mapping(payload):
        return None
    # A bare EndpointSlice object must not be mistaken for a Service.
    if payload.get("kind") == "Service":
        return payload
    service = payload.get("service")
    if _is_mapping(service) and service.get("kind") in (None, "Service"):
        return service
    items = payload.get("items")
    if isinstance(items, list):
        for item in items:
            if _is_mapping(item) and item.get("kind") == "Service":
                return item
    return None


def _extract_slice_objects(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        objects = [item for item in payload if _is_mapping(item)]
    elif _is_mapping(payload):
        kind = payload.get("kind")
        if kind == "EndpointSlice":
            objects = [payload]
        elif isinstance(payload.get("items"), list):
            objects = [item for item in payload["items"] if _is_mapping(item)]
        else:
            # 允许 {"slices": [...]} / {"endpointSlices": [...]} 包装。
            for key in ("slices", "endpointSlices", "endpointSliceList"):
                value = payload.get(key)
                if isinstance(value, list):
                    objects = [item for item in value if _is_mapping(item)]
                    break
            else:
                objects = []
    else:
        objects = []

    slices = [obj for obj in objects if obj.get("kind") in (None, "EndpointSlice")]
    if not slices:
        raise TrafficError(
            "清单中未找到任何 EndpointSlice；请导入该 Service 的 EndpointSlice 全量 JSON 清单"
        )
    return slices


def _validate_service_policy(service: dict[str, Any] | None) -> dict[str, Any]:
    if service is None:
        # 未提供 Service 对象时按题设信任调用方，但在响应里标明未校验。
        return {"policyVerified": False, "externalTrafficPolicy": None}
    spec = service.get("spec")
    if not isinstance(spec, dict):
        raise TrafficError("Service 对象缺少 spec，无法确认 externalTrafficPolicy")
    policy = spec.get("externalTrafficPolicy")
    if policy != LOCAL_TRAFFIC_POLICY:
        raise TrafficError(
            "该 Service 的 externalTrafficPolicy 为 "
            f"{policy!r}，本页面只处理 externalTrafficPolicy: Local 的 Service"
        )
    return {"policyVerified": True, "externalTrafficPolicy": LOCAL_TRAFFIC_POLICY}


def _common_service_ref(slices: list[dict[str, Any]]) -> tuple[str | None, str]:
    refs = {_slice_service_ref(obj) for obj in slices}
    refs.discard((None, None))
    if not refs:
        raise TrafficError("EndpointSlice 缺少 kubernetes.io/service-name 标签，无法归属到 Service")
    names = {name for _ns, name in refs if name}
    if len(names) != 1:
        raise TrafficError(
            "清单中的 EndpointSlice 分属不同 Service（"
            + ", ".join(sorted(n for n in names if n))
            + "）；一次只能导入单个 Service 的清单"
        )
    namespaces = {ns for ns, _name in refs if ns}
    namespace = next(iter(namespaces)) if len(namespaces) == 1 else None
    return namespace, next(iter(names))


def import_manifest(
    state: dict[str, Any],
    payload: Any,
    *,
    manifest_id: str | None = None,
) -> dict[str, Any]:
    """导入 EndpointSlice 全量清单，建立基线视图。"""

    slices = _extract_slice_objects(payload)
    service_obj = _extract_service_object(payload)
    policy = _validate_service_policy(service_obj)
    namespace, service_name = _common_service_ref(slices)

    existing_service = state.get("service")
    if existing_service:
        if existing_service.get("name") != service_name or (
            existing_service.get("namespace") and namespace and existing_service["namespace"] != namespace
        ):
            raise TrafficError(
                f"新清单属于 Service {namespace or 'default'}/{service_name}，"
                f"与会话中的 {existing_service.get('namespace') or 'default'}/"
                f"{existing_service.get('name')} 不一致"
            )

    next_state = _deepcopy_state(state)
    next_state["slices"] = {}
    next_state["readyByNode"] = {}

    seen_keys: set[str] = set()
    for obj in slices:
        summary = summarize_slice(obj)
        if summary["key"] in seen_keys:
            raise TrafficError(f"清单中切片名称重复：{summary['key']}")
        seen_keys.add(summary["key"])
        next_state["slices"][summary["key"]] = summary
        for node_name, count in summary["readyByNode"].items():
            next_state["readyByNode"][node_name] = (
                next_state["readyByNode"].get(node_name, 0) + count
            )

    manifest_id = manifest_id or _new_id("manifest")
    rv_values = [
        s["resourceVersion"] for s in next_state["slices"].values() if s.get("resourceVersion")
    ]
    next_state["service"] = {
        "name": service_name,
        "namespace": namespace,
        "externalTrafficPolicy": policy["externalTrafficPolicy"],
        "policyVerified": policy["policyVerified"],
    }
    next_state["manifestId"] = manifest_id
    next_state["manifestResourceVersion"] = max(rv_values) if rv_values else None
    next_state["importedAtRevision"] = next_state["manifestResourceVersion"]
    next_state["watchRevision"] = next_state["manifestResourceVersion"]
    next_state["watchActive"] = True
    next_state["stale"] = False
    next_state["staleReason"] = None
    next_state["expiredAt"] = None
    next_state["lastEventRevision"] = None
    next_state["audit"].append(
        {
            "kind": "import",
            "manifestId": manifest_id,
            "message": f"已导入完整清单：{len(slices)} 个切片，Service {namespace or 'default'}/{service_name}",
        }
    )
    next_state["audit"] = next_state["audit"][-_MAX_AUDIT:]
    return next_state


# ---------------------------------------------------------------------------
# 切片增量变更（核心：不重扫全部切片）
# ---------------------------------------------------------------------------


def _apply_delta(ready_by_node: dict[str, int], old: dict[str, int], new: dict[str, int]) -> None:
    for node_name, count in old.items():
        ready_by_node[node_name] = ready_by_node.get(node_name, 0) - count
        if ready_by_node[node_name] <= 0:
            ready_by_node.pop(node_name, None)
    for node_name, count in new.items():
        ready_by_node[node_name] = ready_by_node.get(node_name, 0) + count


def upsert_slice(state: dict[str, Any], obj: dict[str, Any]) -> dict[str, Any]:
    """新增或更新单个切片，只重算这一个切片的摘要。"""

    if not state.get("manifestId"):
        raise TrafficError("请先导入 EndpointSlice 全量清单，再回放 watch 记录")
    summary = summarize_slice(obj)
    _ns, name = _slice_service_ref(obj)
    service = state.get("service") or {}
    if name and service.get("name") and name != service["name"]:
        raise TrafficError(
            f"watch 记录属于其他 Service {name!r}，本会话只跟踪 {service['name']!r}"
        )

    next_state = _deepcopy_state(state)
    old_summary = next_state["slices"].get(summary["key"])
    # 关键：只对该切片做 old -> new 的增量差额，不遍历其他切片。
    _apply_delta(
        next_state["readyByNode"],
        old_summary["readyByNode"] if old_summary else {},
        summary["readyByNode"],
    )
    verb = "MODIFIED" if old_summary else "ADDED"
    next_state["slices"][summary["key"]] = summary
    next_state["audit"].append(
        {
            "kind": verb.lower(),
            "slice": summary["key"],
            "resourceVersion": summary["resourceVersion"],
            "message": f"切片 {summary['key']} {verb}，仅重算该切片的本地就绪端点",
        }
    )
    next_state["audit"] = next_state["audit"][-_MAX_AUDIT:]
    return next_state


def delete_slice(state: dict[str, Any], obj: dict[str, Any]) -> dict[str, Any]:
    """删除单个切片；其他切片仍报告的就绪端点继续计入。"""

    if not state.get("manifestId"):
        raise TrafficError("请先导入 EndpointSlice 全量清单，再回放 watch 记录")
    key = _slice_key(obj)
    next_state = _deepcopy_state(state)
    old_summary = next_state["slices"].pop(key, None)
    if old_summary is None:
        next_state["audit"].append(
            {"kind": "delete-miss", "slice": key, "message": f"切片 {key} 已不存在，删除事件记为幂等空操作"}
        )
        next_state["audit"] = next_state["audit"][-_MAX_AUDIT:]
        return next_state
    # 只扣减被删切片贡献的计数，其余切片的端点原样保留。
    _apply_delta(next_state["readyByNode"], old_summary["readyByNode"], {})
    next_state["audit"].append(
        {
            "kind": "deleted",
            "slice": key,
            "resourceVersion": old_summary.get("resourceVersion"),
            "message": f"切片 {key} DELETED；其他切片报告的就绪端点继续计入",
        }
    )
    next_state["audit"] = next_state["audit"][-_MAX_AUDIT:]
    return next_state


# ---------------------------------------------------------------------------
# watch 记录回放
# ---------------------------------------------------------------------------


def _event_type(record: dict[str, Any]) -> str:
    value = record.get("type")
    return str(value).upper() if isinstance(value, str) and value.strip() else ""


def _is_gone(record: dict[str, Any]) -> bool:
    obj = record.get("object")
    if _is_mapping(obj) and obj.get("kind") == "Status":
        if obj.get("code") == 410:
            return True
        reason = str(obj.get("reason") or "")
        if reason in {"Expired", "Gone"}:
            return True
    if _event_type(record) == "ERROR":
        if record.get("code") == 410 or record.get("statusCode") == 410:
            return True
        if str(record.get("reason") or "") in {"Expired", "Gone"}:
            return True
    return False


def _mark_stale(state: dict[str, Any], record: dict[str, Any], reason: str) -> dict[str, Any]:
    next_state = _deepcopy_state(state)
    next_state["stale"] = True
    next_state["watchActive"] = False
    next_state["staleReason"] = reason
    next_state["expiredAt"] = record.get("resourceVersion") or _event_type(record) or "410"
    next_state["audit"].append(
        {"kind": "expired", "message": reason, "detail": record.get("object") if _is_mapping(record.get("object")) else None}
    )
    next_state["audit"] = next_state["audit"][-_MAX_AUDIT:]
    return next_state


def apply_watch_record(
    state: dict[str, Any],
    record: dict[str, Any],
    *,
    manifest_id: str | None = None,
) -> dict[str, Any]:
    """回放一条 watch JSON 记录。

    ``manifest_id`` 是值班员在页面上选择的“该记录所属的那次清单”。
    旧 watch 的迟到记录（清单已换入新版本）在这里被直接拒绝，不能改动新视图。
    """

    if not _is_mapping(record):
        raise TrafficError("watch 记录必须是 JSON 对象")
    if not state.get("manifestId"):
        raise TrafficError("请先导入 EndpointSlice 全量清单，再回放 watch 记录")

    selected_manifest = (manifest_id or record.get("manifestId") or "").strip()
    if not selected_manifest:
        raise TrafficError("请选择该 watch 记录所属的清单（manifest）")
    if selected_manifest != state["manifestId"]:
        raise TrafficError(
            f"记录属于旧清单 {selected_manifest!r}，当前视图已换入新清单 "
            f"{state['manifestId']!r}；旧 watch 的迟到记录不能改动新视图"
        )

    if state.get("stale"):
        raise TrafficError(
            "watch 已因 410 Gone 过期，端点视图为过期状态；"
            "请先导入完整的新清单（relist）后再回放新 watch 的记录"
        )

    event_type = _event_type(record)
    obj = record.get("object")

    if _is_gone(record):
        reason = "watch 返回 410 Gone，已暂停摘除建议并冻结端点视图，直到成功换入完整新清单"
        return _mark_stale(state, record, reason)

    if event_type == "ERROR":
        # 非 410 的 watch 错误不静默吞掉。
        detail = obj.get("message") if _is_mapping(obj) else record.get("message")
        raise TrafficError(f"watch 记录为 ERROR：{detail or '未提供错误详情'}")

    if not _is_mapping(obj):
        raise TrafficError("watch 记录缺少 object 字段")
    if obj.get("kind") not in (None, "EndpointSlice"):
        raise TrafficError(f"watch object 的 kind 为 {obj.get('kind')!r}，只支持 EndpointSlice")

    if event_type in {"ADDED", "MODIFIED", "UPSERT"}:
        next_state = upsert_slice(state, obj)
    elif event_type == "DELETED":
        next_state = delete_slice(state, obj)
    else:
        raise TrafficError(f"不支持的 watch 事件类型 {event_type!r}（支持 ADDED/MODIFIED/DELETED/ERROR）")

    next_state["lastEventRevision"] = record.get("resourceVersion") or _slice_resource_version(obj)
    next_state["watchRevision"] = next_state["lastEventRevision"] or next_state.get("watchRevision")
    return next_state


def apply_watch_records(
    state: dict[str, Any],
    records: list[dict[str, Any]],
    *,
    manifest_id: str | None = None,
) -> dict[str, Any]:
    """顺序回放一批 watch 记录；任一记录非法则整体不动（事务语义）。"""

    if not isinstance(records, list) or not records:
        raise TrafficError("请提供至少一条 watch JSON 记录")
    current = state
    applied = 0
    for index, record in enumerate(records):
        try:
            current = apply_watch_record(current, record, manifest_id=manifest_id)
            applied += 1
        except TrafficError as exc:
            raise TrafficError(f"第 {index + 1} 条记录回放失败：{exc}") from exc
    next_state = _deepcopy_state(current)
    next_state["audit"].append(
        {"kind": "replay", "message": f"批次回放完成，共应用 {applied} 条记录"}
    )
    next_state["audit"] = next_state["audit"][-_MAX_AUDIT:]
    return next_state


def relist(state: dict[str, Any], payload: Any, *, manifest_id: str | None = None) -> dict[str, Any]:
    """410 之后换入完整的新清单，恢复新鲜视图。"""

    if not _is_mapping(payload) and not isinstance(payload, list):
        raise TrafficError("新清单必须是 EndpointSlice/EndpointSliceList JSON")
    # import_manifest 内部完成切片归属、Service 一致性与全量重建校验。
    next_state = import_manifest(state, payload, manifest_id=manifest_id)
    next_state["audit"].append(
        {
            "kind": "relist",
            "manifestId": next_state["manifestId"],
            "message": "已成功换入完整新清单，端点视图恢复新鲜，可继续回放新 watch 记录",
        }
    )
    next_state["audit"] = next_state["audit"][-_MAX_AUDIT:]
    return next_state


# ---------------------------------------------------------------------------
# 视图：逐入口判定
# ---------------------------------------------------------------------------


def _node_endpoint_views(state: dict[str, Any], node_name: str) -> list[dict[str, Any]]:
    views: list[dict[str, Any]] = []
    for slice_key, summary in sorted(state["slices"].items()):
        for endpoint in summary["endpoints"]:
            if endpoint.get("node") == node_name:
                views.append({**endpoint, "slice": slice_key})
    return views


def build_view(state: dict[str, Any]) -> dict[str, Any]:
    """构造页面视图：逐入口（节点）给出本地就绪端点判定与摘除建议。"""

    traffic_nodes = state.get("trafficNodes", [])
    ready_by_node = state.get("readyByNode", {})
    stale = bool(state.get("stale"))

    entries: list[dict[str, Any]] = []
    for node_name in traffic_nodes:
        ready_count = ready_by_node.get(node_name, 0)
        endpoint_views = _node_endpoint_views(state, node_name)
        ready_endpoints = [ep for ep in endpoint_views if ep["countsAsReadyLocal"]]
        not_ready_endpoints = [ep for ep in endpoint_views if not ep["countsAsReadyLocal"]]
        has_local_ready = ready_count > 0
        entries.append(
            {
                "node": node_name,
                "readyLocalEndpointCount": ready_count,
                "hasReadyLocalEndpoint": has_local_ready,
                "status": "healthy" if has_local_ready else "missing-endpoint",
                "recommendRemove": not has_local_ready,
                "recommendRemoveFrozen": (not has_local_ready) and stale,
                "endpoints": endpoint_views,
                "readyEndpoints": ready_endpoints,
                "notReadyEndpoints": not_ready_endpoints,
            }
        )

    # 未被选为 LB 入口、但切片里仍出现的节点，只做提示，不产生摘除建议。
    traffic_set = set(traffic_nodes)
    other_nodes = sorted(node for node in ready_by_node if node not in traffic_set)
    unknown_nodes = sorted(
        node
        for node in {ep["node"] for s in state["slices"].values() for ep in s["endpoints"] if ep.get("node")}
        if node not in traffic_set and node not in set(state.get("snapshotNodes", []))
    )

    removals = [entry["node"] for entry in entries if entry["recommendRemove"]]
    return {
        "sessionId": state.get("sessionId"),
        "service": state.get("service"),
        "manifestId": state.get("manifestId"),
        "manifestResourceVersion": state.get("manifestResourceVersion"),
        "watchRevision": state.get("watchRevision"),
        "watchActive": state.get("watchActive", False),
        "stale": stale,
        "staleReason": state.get("staleReason"),
        "expiredAt": state.get("expiredAt"),
        "snapshotNodes": state.get("snapshotNodes", []),
        "trafficNodes": traffic_nodes,
        "sliceCount": len(state.get("slices", {})),
        "entries": entries,
        "removalCandidates": removals,
        # 过期后建议“暂停”：仍展示最后一次判定，但明确标记为冻结/不可直接执行。
        "recommendationsPaused": stale,
        "otherNodesWithReadyEndpoints": [
            {"node": node, "readyLocalEndpointCount": ready_by_node[node]} for node in other_nodes
        ],
        "unknownNodesInSlices": unknown_nodes,
        "audit": state.get("audit", []),
    }
