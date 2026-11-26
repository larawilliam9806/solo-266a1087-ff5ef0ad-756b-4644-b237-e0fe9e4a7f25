"""Service 入口排查页面与 JSON API 路由。

状态令牌（state token）保存在浏览器端，每次请求随 JSON 带回；路由层只做
JSON 解析、快照校验和引擎函数调度，因此多 gunicorn worker 下也保持无状态。
"""

from __future__ import annotations

import json
from typing import Any

from flask import Blueprint, jsonify, render_template, request

from .normalize import SnapshotError, normalize_snapshot
from .traffic_engine import TrafficError
from . import traffic_engine as engine

bp = Blueprint("traffic", __name__)


def _error(message: str, status: int = 400):
    return jsonify({"ok": False, "error": message}), status


def _json_body() -> Any:
    data = request.get_json(silent=True)
    if data is None:
        raw = request.get_data(as_text=True)
        if not raw.strip():
            raise TrafficError("请求体为空，请提交 JSON")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise TrafficError(f"请求体不是有效 JSON：{exc.msg}") from exc
    if not isinstance(data, dict):
        raise TrafficError("请求体必须是 JSON 对象")
    return data


def _coerce_state(data: dict[str, Any]) -> dict[str, Any]:
    state = data.get("state")
    if isinstance(state, str):
        try:
            state = json.loads(state)
        except json.JSONDecodeError as exc:
            raise TrafficError(f"状态令牌不是有效 JSON：{exc.msg}") from exc
    if not isinstance(state, dict) or "snapshotNodes" not in state:
        raise TrafficError("缺少有效的排查会话状态，请先在页面上校验快照并进入排查台")
    # 状态令牌来自浏览器，重新进入引擎前做一次结构防御。
    if not isinstance(state.get("slices"), dict) or not isinstance(state.get("readyByNode"), dict):
        raise TrafficError("状态令牌结构已损坏，请重新校验快照并导入清单")
    return state


def _payload_field(data: dict[str, Any]) -> Any:
    if "manifest" in data:
        field = data["manifest"]
    elif "payload" in data:
        field = data["payload"]
    else:
        field = data
    if isinstance(field, str):
        try:
            return json.loads(field)
        except json.JSONDecodeError as exc:
            raise TrafficError(f"清单不是有效 JSON：{exc.msg}") from exc
    return field


def _records_field(data: dict[str, Any]) -> list[dict[str, Any]]:
    raw = data.get("records")
    if raw is None:
        raw = data.get("events")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise TrafficError(f"watch 记录不是有效 JSON：{exc.msg}") from exc
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        raise TrafficError("watch 记录必须是单条对象或对象数组")
    return raw


def _respond(state: dict[str, Any]) -> tuple[Any, int]:
    return jsonify({"ok": True, "state": state, "view": engine.build_view(state)}), 200


@bp.get("/traffic")
def traffic_page():
    return render_template("traffic.html")


@bp.post("/api/traffic/session")
def create_session():
    try:
        data = _json_body()
        snapshot_payload = data.get("snapshot", data)
        snapshot = normalize_snapshot(snapshot_payload)
        traffic_nodes = data.get("trafficNodes") or data.get("traffic_nodes") or []
        if not isinstance(traffic_nodes, list):
            traffic_nodes = []
        state = engine.init_state(snapshot, [str(node) for node in traffic_nodes])
        return _respond(state)
    except (SnapshotError, TrafficError) as exc:
        return _error(str(exc))


@bp.post("/api/traffic/nodes")
def update_nodes():
    try:
        data = _json_body()
        state = _coerce_state(data)
        traffic_nodes = data.get("trafficNodes") or data.get("traffic_nodes") or []
        if not isinstance(traffic_nodes, list):
            raise TrafficError("trafficNodes 必须是节点名称数组")
        state = engine.select_traffic_nodes(state, [str(node) for node in traffic_nodes])
        return _respond(state)
    except TrafficError as exc:
        return _error(str(exc))


@bp.post("/api/traffic/manifest")
def import_manifest():
    try:
        data = _json_body()
        state = _coerce_state(data)
        payload = _payload_field(data)
        state = engine.import_manifest(state, payload)
        return _respond(state)
    except TrafficError as exc:
        return _error(str(exc))


@bp.post("/api/traffic/watch")
def replay_watch():
    try:
        data = _json_body()
        state = _coerce_state(data)
        records = _records_field(data)
        manifest_id = data.get("manifestId") or data.get("manifest_id")
        if not manifest_id:
            raise TrafficError("请选择该批 watch 记录所属的清单")
        state = engine.apply_watch_records(state, records, manifest_id=manifest_id)
        return _respond(state)
    except TrafficError as exc:
        return _error(str(exc))


@bp.post("/api/traffic/relist")
def relist():
    try:
        data = _json_body()
        state = _coerce_state(data)
        payload = _payload_field(data)
        state = engine.relist(state, payload)
        return _respond(state)
    except TrafficError as exc:
        return _error(str(exc))


@bp.post("/api/traffic/view")
def current_view():
    try:
        data = _json_body()
        state = _coerce_state(data)
        return jsonify({"ok": True, "view": engine.build_view(state)}), 200
    except TrafficError as exc:
        return _error(str(exc))
