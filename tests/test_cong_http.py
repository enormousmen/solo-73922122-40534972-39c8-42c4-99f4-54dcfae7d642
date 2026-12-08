# -*- coding: utf-8 -*-
"""
拥塞节拍演练 HTTP 端到端自测: 对运行中的 Flask 服务执行网页同款 API 流程。
用法: python3 -I tests/test_cong_http.py [BASE_URL]
默认 http://127.0.0.1:8080 (Docker Compose 启动后的端口)。

流程即交付说明中的"网页自测剧本":
  空状态 -> HA/HB 两端试发 -> 逐拍排队发送 -> 积压中切主 -> 两份免费 ARP
  -> 三拍公平争用 -> 请求三态核对 -> 收敛后应答帧排队获答 -> 剧本按钮 -> 重置。
"""
import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8080"
VMAC = "00:00:5E:00:01:01"
PASS, FAIL = 0, 0


def call(path, method="POST", body=None, raw=False):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        payload = r.read()
        return payload if raw else json.loads(payload)


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  ✔ %s" % name)
    else:
        FAIL += 1
        print("  ✘ %s  %s" % (name, detail))


def req_map(s):
    return {r["seq"]: r for r in s["requests"]}


def order_map(s):
    return {i["qid"]: i for i in s["send_order"]}


print("== 0. 拥塞页面可打开且包含核心视图 ==")
html = call("/congestion", method="GET", raw=True).decode("utf-8")
check("GET /congestion 200 且为中文演练页", "拥塞" in html and "推进一拍" in html)
for needle in ("发帧顺序与等待拍数", "请求编号台账", "三拍公平", "一键载入争用自测剧本",
               "重置并回到原演练", "SW2 → SW1"):
    check("页面含关键文案: %s" % needle, needle in html)
home = call("/", method="GET", raw=True).decode("utf-8")
check("原演练首页含拥塞入口", "进入拥塞节拍演练" in home and "/congestion" in home)

print("== 1. 重置到空状态 + 异常输入 ==")
s = call("/api/cong/reset")
check("重置后 beat=0", s["beat"] == 0)
check("重置后队列全空", s["queue_counts"] == {"normal": 0, "garp": 0, "total": 0})
check("重置后无请求/发帧记录", s["requests"] == [] and s["send_order"] == [])
try:
    call("/api/cong/request", body={"terminal": "XX"})
    check("非法终端返回 400", False)
except urllib.error.HTTPError as e:
    check("非法终端返回 400", e.code == 400)

print("== 2. 两端试发: HA#1 即时获答; HB#2 跨链路副本排队 ==")
s = call("/api/cong/request", body={"terminal": "HA"})
r = req_map(s)[1]
check("HA#1 状态=终端已收到应答", r["status"] == "answered", r)
check("HA#1 不产生排队帧", s["queue_counts"]["total"] == 0)
check("HA#1 后 SW1 学到 vMAC->GW1/old_master",
      s["mac_tables"]["SW1"][VMAC]["via"] == "GW1"
      and s["mac_tables"]["SW1"][VMAC]["origin"] == "old_master")

s = call("/api/cong/request", body={"terminal": "HB"})
r = req_map(s)[2]
check("HB#2 初始=仍在排队/在途", r["status"] == "queued", r)
check("HB#2 产生 1 个普通排队项 Q1",
      s["queue_counts"]["normal"] == 1 and s["queues"]["normal"][0]["qid"] == "Q1")
check("排队期间 SW1 尚未学到 HB 源 MAC(到达才学习)",
      "02:00:00:00:00:0B" not in s["mac_tables"]["SW1"])

print("== 3. 第 1 拍: Q1 发出, 等待 1 拍, GW1 应答回 HB ==")
s = call("/api/cong/step")
ls = s["last_step"]
check("第1拍发出 Q1/普通/#2", ls["qid"] == "Q1" and ls["cls"] == "normal"
      and ls["seq"] == 2 and ls["beat"] == 1)
check("Q1 等待拍数=1", ls["wait_beats"] == 1 and ls["enqueue_beat"] == 0)
r = req_map(s)[2]
check("HB#2 终态=已应答(answer_beat=1)",
      r["status"] == "answered" and r["answer_beat"] == 1, r)
check("发帧顺序表首行 Q1 order=1",
      s["send_order"][0]["qid"] == "Q1" and s["send_order"][0]["sent_order"] == 1)
check("SW2 从回程应答学到 vMAC 旧路 p3/SW1",
      s["mac_tables"]["SW2"][VMAC]["via"] == "SW1"
      and s["mac_tables"]["SW2"][VMAC]["origin"] == "old_master")

print("== 4. 连续三个 HB 普通请求入队(Q2-Q4), 然后积压中切主 ==")
for seq in (3, 4, 5):
    s = call("/api/cong/request", body={"terminal": "HB"})
    check("HB#%d 入队且状态 queued" % seq,
          req_map(s)[seq]["status"] == "queued"
          and any(i["seq"] == seq for i in s["queues"]["normal"]))
check("切主前普通积压=3", s["queue_counts"]["normal"] == 3)
tables_before = json.dumps(s["mac_tables"], sort_keys=True)
s = call("/api/cong/switchover")
check("切主后 active=GW2/switched", s["active"] == "GW2" and s["switched"] is True)
check("积压在切主后保持 3 普通", s["queue_counts"]["normal"] == 3
      and s["queue_counts"]["garp"] == 0)
check("切主不改 MAC 表", json.dumps(s["mac_tables"], sort_keys=True) == tables_before)
s2 = call("/api/cong/switchover")
check("重复切主被忽略", s2["active"] == "GW2")

print("== 5. 两份免费 ARP 入队(Q5/Q6), 形成两类争用 ==")
s = call("/api/cong/garp")
check("第一份 GARP 入队 Q5/garp",
      len(s["queues"]["garp"]) == 1 and s["queues"]["garp"][0]["qid"] == "Q5")
check("GARP 发出前 SW1 仍指向 GW1 旧路(延迟学习)",
      s["mac_tables"]["SW1"][VMAC]["via"] == "GW1")
s = call("/api/cong/garp")
check("第二份 GARP 入队 Q6", len(s["queues"]["garp"]) == 2
      and s["queues"]["garp"][1]["qid"] == "Q6")
check("拍初积压 普通3/ARP2", s["queue_counts"] ==
      {"normal": 3, "garp": 2, "total": 5})
check("SW2 已即时学到 vMAC->GW2/new_master",
      s["mac_tables"]["SW2"][VMAC]["via"] == "GW2"
      and s["mac_tables"]["SW2"][VMAC]["origin"] == "new_master")

print("== 6. 逐拍 5 次: 公平发帧次序与等待拍数 ==")
expected = [
    ("Q5", "garp", None, 2, 1),
    ("Q2", "normal", 3, 3, 2),
    ("Q6", "garp", None, 4, 3),
    ("Q3", "normal", 4, 5, 4),
    ("Q4", "normal", 5, 6, 5),
]
for qid, cls, seq, beat, wait in expected:
    s = call("/api/cong/step")
    ls = s["last_step"]
    check("第%d拍 -> %s(%s seq=%s) 等待%s拍" % (beat, qid, cls, seq, wait),
          (not ls.get("idle")) and ls["qid"] == qid and ls["cls"] == cls
          and ls["seq"] == seq and ls["beat"] == beat and ls["wait_beats"] == wait,
          json.dumps(ls, ensure_ascii=False)[:220])
check("5 拍后队列清空", s["queue_counts"]["total"] == 0)
check("公平违反次数=0", s["fairness_violations"] == 0)
win = [w for w in s["fairness_windows"] if w["beats"] == [2, 3, 4]]
check("记录 [2,3,4] 三拍双积压公平窗口且满足",
      len(win) == 1 and win[0]["ok"] and
      set(win[0]["sent_classes"]) == {"normal", "garp"}, json.dumps(win, ensure_ascii=False))
om = order_map(s)
check("发帧顺序共 6 帧且次序编号连续",
      [i["sent_order"] for i in s["send_order"]] == [1, 2, 3, 4, 5, 6])
check("等待拍数账: Q1..Q6 = 1,1,2,3,4,5",
      [om[q]["wait_beats"] for q in ("Q1", "Q5", "Q2", "Q6", "Q3", "Q4")] == [1, 1, 2, 3, 4, 5])

print("== 7. 请求三态落账 ==")
rm = req_map(s)
check("#1 HA 已应答(即时)", rm[1]["status"] == "answered" and rm[1]["answer_beat"] == 0)
check("#2 HB 已应答(排队1拍)", rm[2]["status"] == "answered" and rm[2]["answer_beat"] == 1)
for seq in (3, 4, 5):
    check("#%d 最终无应答且有原因" % seq,
          rm[seq]["status"] == "no_answer" and bool(rm[seq]["no_answer_reason"]),
          rm[seq].get("no_answer_reason"))
check("两交换机 vMAC 均指向新主",
      s["mac_tables"]["SW1"][VMAC]["origin"] == "new_master"
      and s["mac_tables"]["SW2"][VMAC]["origin"] == "new_master")

print("== 8. 收敛后 HA#6: 应答帧排队 Q7, 再一拍终端收到 ==")
s = call("/api/cong/request", body={"terminal": "HA"})
r6 = req_map(s)[6]
check("HA#6 发出后仍在排队(应答帧在队列)",
      r6["status"] == "queued" and "应答帧" in r6["stage"]
      and s["queue_counts"]["normal"] == 1, r6)
q7 = s["queues"]["normal"][0]
check("Q7 是 #6 的 response-cross", q7["qid"] == "Q7" and q7["role"] == "response-cross"
      and q7["seq"] == 6)
s = call("/api/cong/step")
r6 = req_map(s)[6]
check("第7拍 Q7 到达 HA -> #6 已应答",
      s["last_step"]["qid"] == "Q7" and r6["status"] == "answered"
      and r6["answer_beat"] == 7, r6)
s = call("/api/cong/step")
check("无积压时推进为空转拍", s["last_step"].get("idle") is True and s["beat"] == 8)

print("== 9. 一键剧本按钮: 从空状态重建并可逐拍核对 ==")
s = call("/api/cong/scenario")
check("scenario 重置并停在拍1, 积压 普通3/ARP2",
      s["beat"] == 1 and s["queue_counts"] == {"normal": 3, "garp": 2, "total": 5})
check("scenario 已含 Q1 发帧记录且 #1/#2 已应答",
      [i["qid"] for i in s["send_order"]] == ["Q1"]
      and req_map(s)[1]["status"] == "answered"
      and req_map(s)[2]["status"] == "answered")
tail = []
for _ in range(5):
    s = call("/api/cong/step")
    tail.append(s["last_step"]["qid"])
check("剧本后 5 拍次序 Q5,Q2,Q6,Q3,Q4", tail == ["Q5", "Q2", "Q6", "Q3", "Q4"], tail)
rm = req_map(s)
check("剧本终态 #1/#2 应答, #3-#5 无应答",
      rm[1]["status"] == "answered" and rm[2]["status"] == "answered"
      and all(rm[x]["status"] == "no_answer" for x in (3, 4, 5)))

print("== 10. 重置与原演练共存 ==")
s = call("/api/cong/reset")
check("cong reset 回空", s["beat"] == 0 and s["requests"] == [] and s["send_order"] == [])
orig = call("/api/state", method="GET")
check("原演练 /api/state 仍正常(含 recovery)", "recovery" in orig and "mac_tables" in orig)
page = call("/congestion", method="GET", raw=True).decode("utf-8")
check("拥塞页仍可访问", "节拍排队演练" in page and "推进一拍" in page)

print()
print("结果: %d 通过, %d 失败" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
