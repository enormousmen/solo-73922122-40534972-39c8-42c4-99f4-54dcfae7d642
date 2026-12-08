# -*- coding: utf-8 -*-
"""引擎层断言测试: 不依赖 Flask, 直接 `python3 -I tests/test_engine.py` 运行。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

from engine import (  # noqa: E402
    HA_MAC, HB_MAC, VIRTUAL_MAC, SimEngine,
)


class EngineTests(unittest.TestCase):

    def setUp(self):
        self.e = SimEngine()

    # 1. 初始状态: 空表, GW1 为主, 未恢复 -----------------------------------

    def test_01_initial_state(self):
        s = self.e.snapshot()
        self.assertEqual(s["active"], "GW1")
        self.assertFalse(s["switched"])
        self.assertEqual(s["mac_tables"], {"SW1": {}, "SW2": {}})
        self.assertFalse(s["recovery"]["recovered"])

    # 2. 切换前两端都能经原主通行, 两交换机逐步学到 vMAC ---------------------

    def test_02_pre_switchover_traffic_from_both_ends(self):
        s = self.e.send_request("HA", hold_response=False)
        # HA 的请求与 GW1 的应答过后:
        # SW1 应学到 HA 与 vMAC; SW2 只在请求泛洪时学到 HA, 应答只走 SW1
        self.assertEqual(s["mac_tables"]["SW1"][VIRTUAL_MAC]["via"], "GW1")
        self.assertEqual(s["mac_tables"]["SW1"][HA_MAC]["via"], "HA")
        self.assertEqual(s["mac_tables"]["SW1"][VIRTUAL_MAC]["origin"], "old_master")
        self.assertNotIn(VIRTUAL_MAC, s["mac_tables"]["SW2"])

        s = self.e.send_request("HB", hold_response=False)
        # HB 请求: SW2 学 HB, 泛洪到 SW1; GW1 应答回程经两台交换机 -> 都学到 vMAC 旧路
        self.assertEqual(s["mac_tables"]["SW2"][VIRTUAL_MAC]["via"], "SW1")
        self.assertEqual(s["mac_tables"]["SW1"][VIRTUAL_MAC]["via"], "GW1")
        self.assertEqual(s["mac_tables"]["SW2"][HB_MAC]["via"], "HB")
        for sw in ("SW1", "SW2"):
            self.assertEqual(s["mac_tables"][sw][VIRTUAL_MAC]["origin"], "old_master")
        self.assertEqual(len(s["held"]), 0)

    # 3. 暂扣只对切换前的原主应答生效 ----------------------------------------

    def test_03_hold_captures_only_old_master_response(self):
        s = self.e.send_request("HB", hold_response=True)
        self.assertEqual(len(s["held"]), 1)
        held = s["held"][0]
        self.assertEqual(held["seq"], 1)
        self.assertEqual(held["src"], VIRTUAL_MAC)
        self.assertEqual(held["dst_name"], "HB")
        # 被暂扣的帧不进链路: SW2 不会因此学到 vMAC(只在请求泛洪时没学到)
        self.assertNotIn(VIRTUAL_MAC, s["mac_tables"]["SW2"])

        # 切换后再勾选暂扣也不会扣新主应答
        self.e.switchover()
        # 先清掉旧路(模拟老化), 让新请求能泛洪到 GW2
        self.e.age_tables()
        s = self.e.send_request("HA", hold_response=True)
        self.assertEqual(len(s["held"]), 1)  # 仍是原来那份
        self.assertEqual(s["mac_tables"]["SW1"][VIRTUAL_MAC]["origin"], "new_master")

    # 4. 切主后表项不变, 新请求沿旧路到达已降级的 GW1, 无应答 ----------------

    def test_04_stale_table_blackholes_after_switchover(self):
        self.e.send_request("HA", hold_response=False)
        self.e.send_request("HB", hold_response=False)
        s = self.e.switchover()
        self.assertEqual(s["active"], "GW2")
        # 表项原样保留
        self.assertEqual(s["mac_tables"]["SW1"][VIRTUAL_MAC]["via"], "GW1")
        self.assertEqual(s["mac_tables"]["SW2"][VIRTUAL_MAC]["via"], "SW1")

        s = self.e.send_request("HB", hold_response=False)
        # HB 请求按旧表项: SW2->SW1, SW1 的 vMAC 表项指向端口2(GW1),
        # 而帧正是从端口3(SW2 侧)进来 -> 单播往端口2 送到已降级的 GW1;
        # GW1 不应答。表项来源始终保持 old_master, 没有任何新主学习发生。
        self.assertEqual(s["mac_tables"]["SW1"][VIRTUAL_MAC]["origin"], "old_master")
        self.assertEqual(s["mac_tables"]["SW2"][VIRTUAL_MAC]["origin"], "old_master")
        self.assertFalse(s["recovery"]["recovered"])
        self.assertTrue(s["recovery"]["cond_switch"])
        self.assertFalse(s["recovery"]["cond_tables"])

    # 5. 迟发旧应答放行后把两台交换机的 vMAC 表项改回旧路 --------------------

    def test_05_late_old_response_repoisons_tables(self):
        # 先制造暂扣报文, 再让两台交换机都学到新主
        self.e.send_request("HB", hold_response=True)          # held #1 -> HB
        self.e.switchover()
        self.e.age_tables()
        s = self.e.send_garp()
        self.assertTrue(s["recovery"]["cond_tables"])
        self.assertEqual(s["mac_tables"]["SW1"][VIRTUAL_MAC]["via"], "SW2")
        self.assertEqual(s["mac_tables"]["SW2"][VIRTUAL_MAC]["via"], "GW2")
        # 暂扣未清空 -> 仍不算恢复
        self.assertFalse(s["recovery"]["recovered"])

        # 放行旧应答: 源 vMAC 从 GW1 侧重新进入, 两交换机被学回旧路。
        # 注意此前老化清掉了 HB 的终端表项, 旧应答目的未知 -> 泛洪, HB 会收到,
        # 但"送达成功"不影响中毒事实: 恢复判定仍为失败。
        s = self.e.release_held(1)
        self.assertEqual(len(s["held"]), 0)
        self.assertEqual(s["mac_tables"]["SW1"][VIRTUAL_MAC]["via"], "GW1")
        self.assertEqual(s["mac_tables"]["SW1"][VIRTUAL_MAC]["origin"], "old_master")
        self.assertEqual(s["mac_tables"]["SW2"][VIRTUAL_MAC]["via"], "SW1")
        self.assertEqual(s["mac_tables"]["SW2"][VIRTUAL_MAC]["origin"], "old_master")
        self.assertFalse(s["recovery"]["recovered"])
        # 两台交换机都出现"表项被改路"的告警跳
        flips = [h for h in s["last_trace"] if "改路" in h["detail"]]
        self.assertEqual(len(flips), 2)

    # 5b. 终端表项仍在时(仅 GARP 刷新 vMAC, 未老化), 旧应答送达但沿途中毒 --------

    def test_05b_late_old_response_delivers_but_repoisons(self):
        # 先正常通信一次: HB 的终端表项会被两台交换机都学到
        self.e.send_request("HB", hold_response=False)
        # 再暂扣一份目的 HB 的旧主应答
        self.e.send_request("HB", hold_response=True)
        self.e.switchover()
        s = self.e.send_garp()                       # 只刷新 vMAC -> 新主, 终端表项保留
        self.assertTrue(s["recovery"]["cond_tables"])
        self.assertIn(HB_MAC, s["mac_tables"]["SW1"])
        self.assertIn(HB_MAC, s["mac_tables"]["SW2"])
        s = self.e.release_held(1)
        # 目的 HB 表项有效: SW1->SW2->HB 单播送达, 但两台交换机的 vMAC 都被学回旧路
        sw2 = [h for h in s["last_trace"] if h["switch"] == "SW2"][0]
        self.assertIn(2, sw2["out_ports"])          # 端口2 即 HB
        self.assertEqual(s["mac_tables"]["SW1"][VIRTUAL_MAC]["origin"], "old_master")
        self.assertEqual(s["mac_tables"]["SW2"][VIRTUAL_MAC]["origin"], "old_master")
        self.assertEqual(s["mac_tables"]["SW1"][VIRTUAL_MAC]["via"], "GW1")
        self.assertFalse(s["recovery"]["recovered"])

    # 5c. 交换机标准防环: 表项回指入端口时, 该帧在入端口方向被丢弃 ----------------

    def test_05c_ingress_drop_when_entry_points_back(self):
        # 切换前正常通信, 两台交换机都学到 HB 终端表项与 vMAC 旧路
        self.e.send_request("HB", hold_response=False)
        self.e.send_request("HB", hold_response=True)
        self.e.switchover()
        self.e.send_garp()                          # vMAC 刷新为新主, HB 表项保留
        s = self.e.release_held(1)
        # 旧应答路径: SW1(GW1 入, 学 vMAC->p2 旧路) 目的 HB 命中 p3 发往 SW2;
        # SW2 学 vMAC->p3(SW1 方向), 目的 HB 命中 p2 送达;
        # 这里没有回流(目的明确), 但可以验证另一处标准行为:
        # 当一台交换机在"表项所指端口"上收到该 MAC 的帧时不产生额外跳数(无环)。
        switches_seen = [(h["switch"], h["in_port"]) for h in s["last_trace"]]
        self.assertEqual(switches_seen, [("SW1", 2), ("SW2", 3)])  # 严格两跳, 无循环
        # 补一个直接的引擎级检查: 构造入端口即命中端口的情形
        from engine import Frame
        eng = SimEngine()
        eng.mac_tables["SW1"][HB_MAC] = {
            "mac": HB_MAC, "port": 3, "via": "SW2", "origin": "terminal", "age": 0}
        hop = eng._switch_process(
            "SW1", 3, Frame(src=HA_MAC, dst=HB_MAC, kind="request", seq=99))
        self.assertTrue(hop.dropped)
        self.assertEqual(hop.out_ports, [])

    # 6. GARP 重新收敛后再放行旧应答(此时已无暂扣), 完整恢复 -----------------

    def test_06_garp_then_drain_recovers(self):
        self.e.send_request("HA", hold_response=True)
        self.e.switchover()
        self.e.age_tables()
        s = self.e.send_garp()
        self.assertTrue(s["recovery"]["cond_tables"])
        # 丢弃暂扣 -> 三条件齐备
        s = self.e.discard_held(1)
        self.assertEqual(len(s["held"]), 0)
        self.assertTrue(s["recovery"]["recovered"])

        # 恢复后新请求由 GW2 应答, 表项保持新主来源
        s = self.e.send_request("HB", hold_response=False)
        self.assertEqual(s["mac_tables"]["SW1"][VIRTUAL_MAC]["origin"], "new_master")
        self.assertEqual(s["mac_tables"]["SW2"][VIRTUAL_MAC]["origin"], "new_master")
        self.assertTrue(s["recovery"]["recovered"])

    # 7. 老化路径: 不靠 GARP, 老化后试发泛洪, 新主应答逐跳学习 ---------------

    def test_07_aging_then_flood_relearn(self):
        self.e.send_request("HA", hold_response=False)
        self.e.send_request("HB", hold_response=False)
        self.e.switchover()
        s = self.e.age_tables()
        self.assertEqual(s["mac_tables"], {"SW1": {}, "SW2": {}})

        # 老化后 HA 的请求被泛洪到 GW2(同时也到 GW1), 仅当前主 GW2 应答
        s = self.e.send_request("HA", hold_response=False)
        gw2_hit = any(h["switch"] == "SW2" and h["flooded"] for h in s["last_trace"])
        self.assertTrue(gw2_hit)
        self.assertEqual(s["mac_tables"]["SW1"][VIRTUAL_MAC]["via"], "SW2")
        self.assertEqual(s["mac_tables"]["SW2"][VIRTUAL_MAC]["via"], "GW2")
        for sw in ("SW1", "SW2"):
            self.assertEqual(s["mac_tables"][sw][VIRTUAL_MAC]["origin"], "new_master")

    # 8. 丢弃路径: 旧应答不发, 不会污染, GARP 后立即恢复 ----------------------

    def test_08_discard_shortens_wait(self):
        self.e.send_request("HB", hold_response=True)
        self.e.switchover()
        self.e.send_garp()
        s = self.e.discard_held(1)
        self.assertTrue(s["recovery"]["recovered"])
        # 没有任何旧帧进入链路: 表项来源全部为新主
        for sw in ("SW1", "SW2"):
            self.assertEqual(s["mac_tables"][sw][VIRTUAL_MAC]["origin"], "new_master")

    # 9. 旧应答目的为直连侧终端时可以送达, 但沿途仍改路 ----------------------

    def test_09_old_response_to_near_end_delivers_but_repoisons(self):
        # 暂扣一份目的 HA 的应答(HA 与 GW1 同在 SW1 侧)
        self.e.send_request("HA", hold_response=True)
        self.e.switchover()
        self.e.age_tables()
        self.e.send_garp()
        s = self.e.release_held(1)
        # SW1 从端口2(GW1)收到 vMAC 源帧 -> 改路; 目的 HA 命中端口1 -> 送达 HA
        self.assertEqual(s["mac_tables"]["SW1"][VIRTUAL_MAC]["via"], "GW1")
        self.assertEqual(s["mac_tables"]["SW2"][VIRTUAL_MAC]["via"], "SW1")
        delivered = [h for h in s["last_trace"] if not h.get("dropped")]
        self.assertTrue(any(1 in h["out_ports"] for h in delivered if h["switch"] == "SW1"))
        self.assertFalse(s["recovery"]["recovered"])

    # 10. 重复切换被忽略, reset 回到初始 -------------------------------------

    def test_10_switch_once_and_reset(self):
        self.e.switchover()
        s = self.e.switchover()
        self.assertEqual(s["active"], "GW2")
        s = self.e.reset()
        self.assertEqual(s["active"], "GW1")
        self.assertFalse(s["switched"])
        self.assertEqual(s["mac_tables"], {"SW1": {}, "SW2": {}})
        self.assertEqual(s["held"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
