# -*- coding: utf-8 -*-
"""
HTTP 端到端自测: 通过运行中的 Flask 容器/进程的 REST API 演练完整剧情。
用法: python3 -I tests/test_http.py [BASE_URL]
默认 http://127.0.0.1:8080
"""
import json
import sys
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8080"
VMAC = "00:00:5E:00:01:01"
PASS, FAIL = 0, 0


def call(path, method="POST", body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read())


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  ✔ %s" % name)
    else:
        FAIL += 1
        print("  ✘ %s  %s" % (name, detail))


def via(sw, s):
    e = s["mac_tables"][sw].get(VMAC)
    return None if e is None else (e["via"], e["origin"])


print("== 0. 健康检查与重置(先重置保证可重复执行) ==")
s = call("/api/state", "GET")
check("API 可访问且含恢复状态字段", "recovery" in s and "mac_tables" in s)
s = call("/api/reset")
check("重置后 active=GW1", s["active"] == "GW1")
check("重置后 MAC 表为空", s["mac_tables"] == {"SW1": {}, "SW2": {}})
check("重置后暂扣队列为空", s["held"] == [])

print("== 1. 切换前两端经原主通行 ==")
s = call("/api/request", body={"terminal": "HA", "hold": False})
check("HA#1 后 SW1 学到 vMAC->GW1(old_master)", via("SW1", s) == ("GW1", "old_master"))
s = call("/api/request", body={"terminal": "HB", "hold": False})
check("HB#2 后 SW2 学到 vMAC 经 SW1(old_master)", via("SW2", s) == ("SW1", "old_master"))
check("SW1 仍指向 GW1", via("SW1", s) == ("GW1", "old_master"))

print("== 2. 暂扣一份原主应答 ==")
s = call("/api/request", body={"terminal": "HB", "hold": True})
check("暂扣队列出现 1 份(#3 -> HB)",
      len(s["held"]) == 1 and s["held"][0]["seq"] == 3 and s["held"][0]["dst_name"] == "HB")
check("被暂扣帧未进链路: SW2 无新增 vMAC 学习",
      s["mac_tables"]["SW2"][VMAC]["origin"] == "old_master")

print("== 3. 切主: 表项不变, 当前主=GW2 ==")
s = call("/api/switchover")
check("active=GW2", s["active"] == "GW2" and s["switched"] is True)
check("SW1 旧路保留", via("SW1", s) == ("GW1", "old_master"))
check("SW2 旧路保留", via("SW2", s) == ("SW1", "old_master"))
check("恢复状态=false(表项旧路)", s["recovery"]["recovered"] is False)

print("== 4. 切后仍可试发, 但旧路导致无新应答 ==")
s = call("/api/request", body={"terminal": "HB", "hold": False})
check("摘要提示无应答", "无应答" in s["last_action_summary"])
check("两交换机 vMAC 来源仍为 old_master",
      via("SW1", s)[1] == "old_master" and via("SW2", s)[1] == "old_master")

print("== 5. GARP 收敛: 两台交换机学到新主 ==")
s = call("/api/garp")
check("SW1 vMAC 改指 SW2(new_master)", via("SW1", s) == ("SW2", "new_master"))
check("SW2 vMAC 改指 GW2(new_master)", via("SW2", s) == ("GW2", "new_master"))
check("表项条件满足但暂扣未清 -> 未恢复",
      s["recovery"]["cond_tables"] and not s["recovery"]["recovered"])

print("== 6. 恢复后新请求由 GW2 应答 ==")
s = call("/api/request", body={"terminal": "HA", "hold": False})
check("HA 新请求得到新主应答", "新主应答" in s["last_action_summary"])
check("表项保持 new_master", via("SW1", s)[1] == "new_master")

print("== 7. 放行迟发旧应答: 表项被改回旧路 ==")
held_id = s["held"][0]["held_id"]
s = call("/api/release/%d" % held_id)
check("暂扣队列清空", s["held"] == [])
check("SW1 被毒化回 GW1/old_master", via("SW1", s) == ("GW1", "old_master"))
check("SW2 被毒化回 SW1/old_master", via("SW2", s) == ("SW1", "old_master"))
check("trace 含两处改路告警",
      sum("改路" in h["detail"] for h in s["last_trace"] if h.get("detail")) == 2)
check("恢复状态回到 false", s["recovery"]["recovered"] is False)

print("== 8. 再次 GARP + 无暂扣 -> 真正恢复 ==")
s = call("/api/garp")
check("重新指向新主", via("SW1", s) == ("SW2", "new_master")
      and via("SW2", s) == ("GW2", "new_master"))
check("三条件齐备 -> recovered=true", s["recovery"]["recovered"] is True)

print("== 9. 丢弃路径: 立即消除风险 ==")
call("/api/reset")
call("/api/request", body={"terminal": "HA", "hold": True})
call("/api/switchover")
s = call("/api/garp")
hid = s["held"][0]["held_id"]
s = call("/api/discard/%d" % hid)
check("丢弃即恢复", s["recovery"]["recovered"] is True and s["held"] == [])

print("== 10. 老化路径: 泛洪重建 ==")
call("/api/reset")
call("/api/request", body={"terminal": "HA", "hold": False})
call("/api/request", body={"terminal": "HB", "hold": False})
call("/api/switchover")
s = call("/api/age")
check("老化清空两表", s["mac_tables"] == {"SW1": {}, "SW2": {}})
s = call("/api/request", body={"terminal": "HA", "hold": False})
check("泛洪后 GW2 应答, 两表学到 new_master",
      via("SW1", s) == ("SW2", "new_master") and via("SW2", s) == ("GW2", "new_master"))

print("== 11. 异常输入与重复操作 ==")
try:
    call("/api/request", body={"terminal": "XX", "hold": False})
    check("非法终端返回 400", False)
except urllib.error.HTTPError as e:
    check("非法终端返回 400", e.code == 400)
s1 = call("/api/switchover")
s2 = call("/api/switchover")
check("重复切换被忽略", s1["active"] == s2["active"] == "GW2")
r = urllib.request.urlopen(BASE + "/no-such-path", timeout=5) if False else None
try:
    urllib.request.urlopen(BASE + "/no-such-path", timeout=5)
except urllib.error.HTTPError as e:
    check("未知路径 404 JSON", e.code == 404)

print()
print("结果: %d 通过, %d 失败" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
