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


@app.errorhandler(404)
def not_found(_):
    return jsonify({"error": "not found"}), 404


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
