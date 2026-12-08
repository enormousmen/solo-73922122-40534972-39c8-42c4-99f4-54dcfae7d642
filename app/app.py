# -*- coding: utf-8 -*-
"""Flask 演练页: VRRP 主备切换与交换机 MAC 学习。"""
from __future__ import annotations

import os
import sys

# 兼容两种运行方式:
#   1) Docker 镜像内依赖已安装, 直接 import flask;
#   2) 本地无 flask 时, 允许通过 VENDOR_PATH 指向 vendored 依赖目录。
_vendor = os.environ.get("VENDOR_PATH")
if _vendor and _vendor not in sys.path:
    sys.path.insert(0, _vendor)

from flask import Flask, jsonify, render_template, request  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from engine import (  # noqa: E402
    GATEWAYS, LINKS, TERMINALS, VIRTUAL_MAC, get_engine,
)
from congestion import (  # noqa: E402
    CLASS_LABEL, get_cong_engine,
)

app = Flask(__name__)


@app.get("/")
def index():
    engine = get_engine()
    return render_template(
        "index.html",
        snap=engine.snapshot(),
        links=LINKS,
        terminals=TERMINALS,
        gateways=GATEWAYS,
        vmac=VIRTUAL_MAC,
    )


@app.get("/congestion")
def congestion_page():
    """拥塞节拍演练页(独立模式: SW2→SW1 互联口排队, 逐拍推进)。"""
    engine = get_cong_engine()
    return render_template(
        "congestion.html",
        snap=engine.snapshot(),
        links=LINKS,
        terminals=TERMINALS,
        gateways=GATEWAYS,
        vmac=VIRTUAL_MAC,
        class_labels=CLASS_LABEL,
    )


@app.get("/api/state")
def api_state():
    return jsonify(get_engine().snapshot())


@app.post("/api/request")
def api_request():
    data = request.get_json(silent=True) or {}
    terminal = data.get("terminal", "")
    hold = bool(data.get("hold", False))
    if terminal not in TERMINALS:
        return jsonify({"error": "terminal 必须是 HA 或 HB"}), 400
    return jsonify(get_engine().send_request(terminal, hold))


@app.post("/api/switchover")
def api_switchover():
    return jsonify(get_engine().switchover())


@app.post("/api/release/<int:held_id>")
def api_release(held_id: int):
    return jsonify(get_engine().release_held(held_id))


@app.post("/api/discard/<int:held_id>")
def api_discard(held_id: int):
    return jsonify(get_engine().discard_held(held_id))


@app.post("/api/garp")
def api_garp():
    return jsonify(get_engine().send_garp())


@app.post("/api/age")
def api_age():
    return jsonify(get_engine().age_tables())


@app.post("/api/reset")
def api_reset():
    return jsonify(get_engine().reset())


# ---- 拥塞节拍演练 API(与原即时演练互不影响) ---------------------------------

@app.get("/api/cong/state")
def api_cong_state():
    return jsonify(get_cong_engine().snapshot())


@app.post("/api/cong/step")
def api_cong_step():
    return jsonify(get_cong_engine().step())


@app.post("/api/cong/request")
def api_cong_request():
    data = request.get_json(silent=True) or {}
    terminal = data.get("terminal", "")
    if terminal not in TERMINALS:
        return jsonify({"error": "terminal 必须是 HA 或 HB"}), 400
    return jsonify(get_cong_engine().send_request(terminal))


@app.post("/api/cong/switchover")
def api_cong_switchover():
    return jsonify(get_cong_engine().switchover())


@app.post("/api/cong/garp")
def api_cong_garp():
    return jsonify(get_cong_engine().send_garp())


@app.post("/api/cong/scenario")
def api_cong_scenario():
    """一键载入两类帧争用 + 积压中切主的自测剧本(从空状态重建)。"""
    return jsonify(get_cong_engine().load_scenario())


@app.post("/api/cong/reset")
def api_cong_reset():
    """拥塞演练重置回空状态(前端随后可回到原演练页 /)。"""
    return jsonify(get_cong_engine().reset())


@app.errorhandler(404)
def not_found(_):
    return jsonify({"error": "not found"}), 404


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
