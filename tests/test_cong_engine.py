# -*- coding: utf-8 -*-
"""
拥塞节拍演练引擎断言测试: 直接 `python3 -I tests/test_cong_engine.py` 运行。

覆盖:
- 空状态初始化 / 方向不对称排队(SW2->SW1 排队, 反向即时)
- 每拍一帧、同类 FIFO、等待拍数定义
- 三拍公平约束的精确剧本与随机注入不变量
- 一键自测剧本的发帧次序/等待拍数/请求三态
- 积压中切主不改变队列与 MAC 表; 只有当时主网关应答
- 跨链路帧到达后 SW1 才学习(GARP 延迟学习)
- 应答帧排队 -> 终端最终收到应答
- GARP 切主前忽略 / reset 回空
"""
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

from congestion import (  # noqa: E402
    CLS_GARP, CLS_NORMAL, CongestionEngine,
)
from engine import VIRTUAL_MAC, Frame  # noqa: E402


def drive_scenario_to_ready(e: CongestionEngine) -> None:
    """手工搭建与 load_scenario 等价的剧本, 但保留逐步控制权。"""
    e.reset()
    e.send_request("HA")          # #1 即时获答
    e.send_request("HB")          # #2 -> Q1 入队
    e.step()                      # 第1拍 Q1 发出并获答
    e.send_request("HB")          # #3 -> Q2
    e.send_request("HB")          # #4 -> Q3
    e.send_request("HB")          # #5 -> Q4
    e.switchover()                # 积压中切主
    e.send_garp()                # Q5
    e.send_garp()                # Q6


class CongestionEngineTests(unittest.TestCase):

    def setUp(self):
        self.e = CongestionEngine()

    # 1. 初始空状态 -----------------------------------------------------------

    def test_01_initial_empty(self):
        s = self.e.snapshot()
        self.assertEqual(s["beat"], 0)
        self.assertEqual(s["active"], "GW1")
        self.assertFalse(s["switched"])
        self.assertEqual(s["queue_counts"],
                         {"normal": 0, "garp": 0, "total": 0})
        self.assertEqual(s["mac_tables"], {"SW1": {}, "SW2": {}})
        self.assertEqual(s["requests"], [])
        self.assertEqual(s["send_order"], [])

    # 2. 方向不对称: HB 请求的跨链路副本排队; HA 请求不产生拥塞队列 ----------

    def test_02_directional_queue(self):
        # HA( SW1 侧) 请求: 泛洪副本走 SW1->SW2 反向即时, 不进 SW2->SW1 队列
        s = self.e.send_request("HA")
        self.assertEqual(s["queue_counts"]["total"], 0)
        self.assertEqual(len(s["requests"]), 1)
        # HA#1 由 GW1 当场应答, 终端已收到
        self.assertEqual(s["requests"][0]["status"], "answered")

        # HB(SW2 侧) 请求: SW2 未知 vMAC 泛洪, p3 副本入队
        s = self.e.send_request("HB")
        self.assertEqual(s["queue_counts"]["normal"], 1)
        item = s["queues"]["normal"][0]
        self.assertEqual(item["qid"], "Q1")
        self.assertEqual(item["seq"], 2)
        self.assertEqual(item["enqueue_beat"], 0)
        self.assertEqual(item["status"], "queued")
        # 排队期间 SW1 尚未从该 HB 请求学到 HB_MAC / vMAC 之外的新端口效果:
        # SW1 表此刻只有 HA#1 建立的表项, 没有 HB 表项
        self.assertNotIn("02:00:00:00:00:0B", s["mac_tables"]["SW1"])

    # 3. 每拍一帧 + 等待拍数 + 同类 FIFO --------------------------------------

    def test_03_one_frame_per_beat_fifo_and_wait(self):
        self.e.send_request("HB")   # #1 -> Q1 (beat0)
        self.e.send_request("HB")   # #2 -> Q2 (beat0)
        s = self.e.step()           # beat1: 发 Q1
        self.assertEqual(s["beat"], 1)
        self.assertEqual(s["last_step"]["qid"], "Q1")
        self.assertEqual(s["send_order"][0]["wait_beats"], 1)
        self.assertEqual(s["queues"]["normal"][0]["qid"], "Q2")
        s = self.e.step()           # beat2: 发 Q2
        self.assertEqual(s["last_step"]["qid"], "Q2")
        self.assertEqual(s["send_order"][1]["wait_beats"], 2)
        # 队列清空后再点 -> 空转拍
        s = self.e.step()
        self.assertTrue(s["last_step"]["idle"])
        self.assertEqual(s["beat"], 3)

    # 4. 经典剧本的精确发帧次序 / 等待拍数 / 三态 -----------------------------

    def test_04_canonical_script_exact_order_and_status(self):
        drive_scenario_to_ready(self.e)
        s = self.e.snapshot()
        self.assertEqual(s["beat"], 1)
        self.assertEqual(s["queue_counts"], {"normal": 3, "garp": 2, "total": 5})
        self.assertTrue(s["switched"])
        self.assertEqual(s["active"], "GW2")
        # 预热的 Q1 已在第 1 拍发出且 #2 已获答
        self.assertEqual([i["qid"] for i in s["send_order"]], ["Q1"])
        reqs = {r["seq"]: r for r in s["requests"]}
        self.assertEqual(reqs[1]["status"], "answered")
        self.assertEqual(reqs[2]["status"], "answered")
        self.assertEqual(reqs[2]["answer_beat"], 1)
        for seq in (3, 4, 5):
            self.assertEqual(reqs[seq]["status"], "queued")

        expected = [
            ("Q5", CLS_GARP, None, 2, 1),   # 次序2: GARP 先于积压普通帧(类 LRU)
            ("Q2", CLS_NORMAL, 3, 3, 2),
            ("Q6", CLS_GARP, None, 4, 3),
            ("Q3", CLS_NORMAL, 4, 5, 4),
            ("Q4", CLS_NORMAL, 5, 6, 5),
        ]
        for qid, cls, seq, beat, wait in expected:
            s = self.e.step()
            ls = s["last_step"]
            self.assertFalse(ls.get("idle"), "第 %d 拍不应空转" % beat)
            self.assertEqual(ls["qid"], qid)
            self.assertEqual(ls["cls"], cls)
            self.assertEqual(ls["seq"], seq)
            self.assertEqual(ls["beat"], beat)
            self.assertEqual(ls["wait_beats"], wait,
                             "%s 等待拍数应为 %d" % (qid, wait))

        s = self.e.snapshot()
        self.assertEqual(s["queue_counts"]["total"], 0)
        order = [(i["qid"], i["sent_order"], i["send_beat"], i["wait_beats"])
                 for i in s["send_order"]]
        self.assertEqual(order, [
            ("Q1", 1, 1, 1), ("Q5", 2, 2, 1), ("Q2", 3, 3, 2),
            ("Q6", 4, 4, 3), ("Q3", 5, 5, 4), ("Q4", 6, 6, 5),
        ])
        reqs = {r["seq"]: r for r in s["requests"]}
        self.assertEqual(reqs[1]["status"], "answered")
        self.assertEqual(reqs[2]["status"], "answered")
        for seq in (3, 4, 5):
            self.assertEqual(reqs[seq]["status"], "no_answer",
                             "#%d 应最终无应答: %s" % (seq, reqs[seq]["no_answer_reason"]))
            self.assertTrue(reqs[seq]["no_answer_reason"])
        # 三拍公平窗口 [2,3,4] 被记录且满足, 无违反
        self.assertEqual(s["fairness_violations"], 0)
        win = [w for w in s["fairness_windows"] if w["beats"] == [2, 3, 4]]
        self.assertEqual(len(win), 1)
        self.assertTrue(win[0]["ok"])
        self.assertEqual(set(win[0]["sent_classes"]), {CLS_NORMAL, CLS_GARP})
        # 两交换机最终都学到新主
        self.assertEqual(s["mac_tables"]["SW1"][VIRTUAL_MAC]["via"], "SW2")
        self.assertEqual(s["mac_tables"]["SW1"][VIRTUAL_MAC]["origin"], "new_master")
        self.assertEqual(s["mac_tables"]["SW2"][VIRTUAL_MAC]["via"], "GW2")
        self.assertEqual(s["mac_tables"]["SW2"][VIRTUAL_MAC]["origin"], "new_master")

    # 5. 一键 scenario 端点等价剧本 -------------------------------------------

    def test_05_load_scenario_button(self):
        s = self.e.load_scenario()
        self.assertEqual(s["beat"], 1)
        self.assertEqual(s["queue_counts"], {"normal": 3, "garp": 2, "total": 5})
        for _ in range(5):
            s = self.e.step()
        qids = [i["qid"] for i in s["send_order"]]
        self.assertEqual(qids, ["Q1", "Q5", "Q2", "Q6", "Q3", "Q4"])
        statuses = {r["seq"]: r["status"] for r in s["requests"]}
        self.assertEqual(statuses, {1: "answered", 2: "answered",
                                    3: "no_answer", 4: "no_answer", 5: "no_answer"})

    # 6. 积压中切主: 队列/表不变, 切后到达的旧请求无应答 ----------------------

    def test_06_switch_during_backlog(self):
        self.e.send_request("HB")   # Q1 普通排队(beat0, active=GW1)
        before = self.e.snapshot()
        q_before = [i["qid"] for i in before["queues"]["normal"]]
        tables_before = copy_tables(before["mac_tables"])
        s = self.e.switchover()
        self.assertEqual(s["active"], "GW2")
        self.assertTrue(s["switched"])
        self.assertEqual([i["qid"] for i in s["queues"]["normal"]], q_before)
        self.assertEqual(s["mac_tables"], tables_before)
        # 重复切主被忽略
        s2 = self.e.switchover()
        self.assertEqual(s2["active"], "GW2")
        # Q1 在切主后才拍出: 到达 SW1 -> GW1(已降级) 不应答 -> #1 最终无应答
        s = self.e.step()
        req = s["requests"][0]
        self.assertEqual(req["status"], "no_answer")
        self.assertIn("GW1", req["no_answer_reason"])

    # 7. 只有当时主网关应答: 切主前排队的请求在切主前拍出可获答 ---------------

    def test_07_pre_switch_queued_request_answered_by_gw1(self):
        self.e.send_request("HB")
        s = self.e.step()
        self.assertEqual(s["requests"][0]["status"], "answered")
        self.assertEqual(s["requests"][0]["answer_beat"], 1)
        # SW2 从回程应答学到 vMAC 旧路
        self.assertEqual(s["mac_tables"]["SW2"][VIRTUAL_MAC]["origin"], "old_master")

    # 8. GARP 延迟学习: 排队期间 SW1 不改 vMAC; 拍出到达后才改路 --------------

    def test_08_garp_learning_happens_on_arrival(self):
        # 先让 SW1 学到旧主(GW1)
        self.e.send_request("HA")
        self.e.send_request("HB")
        self.e.step()  # HB#2 的 Q1 到达并获答, SW1 vMAC=GW1
        self.assertEqual(self.e.mac_tables["SW1"][VIRTUAL_MAC]["port"], 2)
        # 切主 + GARP 入队, 但尚未 step: SW1 表项仍是 GW1(p2)
        self.e.switchover()
        s = self.e.send_garp()
        garp_item = [i for i in s["queues"]["garp"] if i["cls"] == "garp"][0]
        # Q1 是 HB#2 的请求; 本次 GARP 跨链路副本编号为 Q2
        self.assertEqual(garp_item["qid"], "Q2")
        self.assertEqual(s["mac_tables"]["SW1"][VIRTUAL_MAC]["port"], 2)
        self.assertEqual(s["mac_tables"]["SW1"][VIRTUAL_MAC]["via"], "GW1")
        # 拍出 GARP -> 实际到达 SW1 -> 改路 p3/SW2/new_master
        s = self.e.step()
        self.assertEqual(s["last_step"]["qid"], garp_item["qid"])
        e = s["mac_tables"]["SW1"][VIRTUAL_MAC]
        self.assertEqual((e["port"], e["via"], e["origin"]), (3, "SW2", "new_master"))
        self.assertIn("改路", s["last_step"]["effect"])

    # 9. 收敛后 HA 请求的应答帧本身排队, 下一拍到达终端 -> answered ------------

    def test_09_response_frame_queued_then_delivered(self):
        drive_scenario_to_ready(self.e)
        for _ in range(5):
            self.e.step()  # 清空 Q2-Q6
        s = self.e.send_request("HA")   # #6
        r6 = [r for r in s["requests"] if r["seq"] == 6][0]
        self.assertEqual(r6["status"], "queued")
        self.assertIn("应答帧", r6["stage"])
        self.assertEqual(s["queue_counts"]["normal"], 1)
        q = s["queues"]["normal"][0]
        self.assertEqual(q["role"], "response-cross")
        self.assertEqual(q["seq"], 6)
        s = self.e.step()
        r6 = [r for r in s["requests"] if r["seq"] == 6][0]
        self.assertEqual(r6["status"], "answered")
        self.assertEqual(r6["answer_beat"], s["beat"])
        self.assertEqual(s["send_order"][-1]["wait_beats"], 1)

    # 10. 切主前 GARP 被忽略 ---------------------------------------------------

    def test_10_garp_before_switch_ignored(self):
        s = self.e.send_garp()
        self.assertEqual(s["queue_counts"]["total"], 0)
        self.assertTrue(any(e["kind"] == "warn" for e in s["events"]))

    # 11. reset 完全回空 --------------------------------------------------------

    def test_11_reset_clears_everything(self):
        drive_scenario_to_ready(self.e)
        for _ in range(5):
            self.e.step()
        s = self.e.reset()
        self.assertEqual(s["beat"], 0)
        self.assertEqual(s["active"], "GW1")
        self.assertFalse(s["switched"])
        self.assertEqual(s["queue_counts"]["total"], 0)
        self.assertEqual(s["requests"], [])
        self.assertEqual(s["send_order"], [])
        self.assertEqual(s["beats"], [])
        self.assertEqual(s["fairness_windows"], [])

    # 12. 随机注入不变量: 任意入队/推进序列都满足三拍公平条款 ------------------

    def test_12_randomized_fairness_invariant(self):
        rng = random.Random(20261208)
        for trial in range(300):
            e = CongestionEngine()
            # 随机制造两类积压(直接构造跨链路帧; step 的到达处理对无台账帧安全)
            for _ in range(rng.randint(0, 12)):
                if rng.random() < 0.45:
                    e._enqueue(Frame(src=VIRTUAL_MAC, dst="FF:FF:FF:FF:FF:FF",
                                     kind="garp"))
                else:
                    e._enqueue(Frame(src="02:00:00:00:00:0B", dst=VIRTUAL_MAC,
                                     kind="request", seq=None))
                # 注入期间偶尔推进
                if rng.random() < 0.3:
                    e.step()
                # 再补帧, 制造动态到达
                if rng.random() < 0.5:
                    e._enqueue(Frame(src="02:00:00:00:00:0B", dst=VIRTUAL_MAC,
                                     kind="request", seq=None))
            for _ in range(rng.randint(1, 14)):
                e.step()
            s = e.snapshot()
            # 引擎自报零违反
            self.assertEqual(s["fairness_violations"], 0,
                             "trial %d 出现公平违反" % trial)
            # 独立从 beat 记录复核条款
            beats = s["beats"]
            for i in range(len(beats) - 2):
                win = beats[i:i + 3]
                if all(b["start_backlog"]["normal"] > 0 and
                       b["start_backlog"]["garp"] > 0 for b in win):
                    sent = {b["sent_cls"] for b in win if b["sent_cls"]}
                    self.assertIn(CLS_NORMAL, sent,
                                  "trial %d 窗口 %s 普通帧未发" % (trial, [b["beat"] for b in win]))
                    self.assertIn(CLS_GARP, sent,
                                  "trial %d 窗口 %s ARP 未发" % (trial, [b["beat"] for b in win]))
            # 每拍至多发出一帧; 发出项 wait = send - enqueue
            for it in s["send_order"]:
                self.assertEqual(it["wait_beats"], it["send_beat"] - it["enqueue_beat"])
            # 同类 FIFO: 同类别发送次序与 enqueue_order 一致
            for cls in (CLS_NORMAL, CLS_GARP):
                sent_cls = [i for i in s["send_order"] if i["cls"] == cls]
                orders = [i["enqueue_order"] for i in sent_cls]
                self.assertEqual(orders, sorted(orders),
                                 "trial %d 类别 %s 未按入队顺序" % (trial, cls))

    # 13. 非法终端 -------------------------------------------------------------

    def test_13_invalid_terminal(self):
        with self.assertRaises(ValueError):
            self.e.send_request("XX")


def copy_tables(t):
    return {sw: dict(tb) for sw, tb in t.items()}


if __name__ == "__main__":
    unittest.main(verbosity=2)
