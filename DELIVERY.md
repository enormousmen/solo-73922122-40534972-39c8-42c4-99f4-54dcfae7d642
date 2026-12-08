# 交付说明: 互联口拥塞节拍演练(免费 ARP vs 普通试发等待拍数)

- 交付日期: 2026-12-08
- 分支: `main`(在平台归档基线 `afd6f79` 之上增量开发, 未提交 git commit)
- 启动方式(交付目标): `docker compose up --build` → http://localhost:8080
- 本次新增第二套演练模式 **拥塞节拍演练**(`/congestion`), 原演练(`/`)全部功能与测试保持可用。

---

## 一、做成的功能(对照需求逐条)

| # | 需求(值班员口径) | 实现位置 | 状态 |
|---|---|---|---|
| 1 | 看清互联口排队时免费 ARP 与普通试发各等几拍 | 拥塞页"发帧顺序与等待拍数"表 + "等待拍数速览"; 每帧显示入队拍/发出拍/等待拍 | ✅ |
| 2 | 网页可从空状态进入拥塞演练 | 首页两个入口按钮先 `POST /api/cong/reset` 再跳 `/congestion`; 拥塞引擎单例初始即空; 另有"一键载入剧本"从空状态重建 | ✅ |
| 3 | 沿用两端试发、切主、免费 ARP | HA/HB 编号试发、GW1→GW2 单向切主、GW2 免费 ARP, 拓扑/MAC 学习/主网关应答语义与原演练一致 | ✅ |
| 4 | 重置后回到原演练 | 拥塞页"重置并回到原演练"按钮: 调 `/api/cong/reset` 后跳转 `/`; 页头另有"← 返回原演练"链接 | ✅ |
| 5 | SW2→SW1 帧先排队, 反向即时转发 | `CongestionEngine._run_immediate` 在 SW2 p3→SW1 p3 有向边上拦截入队; SW1→SW2 走 BFS 即时处理; 有专门测试 | ✅ |
| 6 | 每点一次推进一拍, 有积压送一帧, 同类按入队顺序 | `step()` 拍号 +1, 每拍至多弹出一个类队首; 两类各自 FIFO(`q_normal`/`q_garp` 列表) | ✅ |
| 7 | 连续三拍拍初两类都积压时, 三拍内每类至少发一帧 | 类间 LRU(最久未服务优先)调度保证任意类至多被连续跳过一拍; 每拍记录滚动三拍窗口并校验; 引擎 `fairness_violations` 计数; 300 组随机注入不变量测试 | ✅ |
| 8 | 跨链路帧实际到达后对端才学习源 MAC 并决定转发 | 排队项仅在 `step()` 拍出后调用 `_arrive_at_sw1` → `_switch_process("SW1",3,...)`; 排队期间 SW1 表不变(测试断言) | ✅ |
| 9 | 请求到网关, 只有当时主网关能应答 | 即时路径与到达路径都按 `self.active` 判定; 切主后到达 GW1 的排队请求落 `no_answer`; 切主前拍出由 GW1 应答 | ✅ |
| 10 | 列出发帧顺序和等待拍数, 按请求编号区分三态 | `send_order` 全量表(次序/拍/类/帧/编号/入队拍/等待拍/调度依据/到达效果); 请求台账按 `queued/answered/no_answer` 三态 + 原因 + 时间线 + 汇总计数 | ✅ |
| 11 | Docker Compose 启动, 交付前核对改动 | `docker-compose.yml`/`Dockerfile` 沿用且无需改动(新文件在 `app/` 内被 `COPY app /app/app` 打包); 用容器同款命令 `python -m flask --app app.app run` 实测启动成功; 全量测试通过 | ✅(本沙箱无 docker 守护进程, 见"待完成") |
| 12 | 网页自测两类帧争用和积压中切主 | "🎬 一键载入争用自测剧本"精确构造 普通×3+ARP×2 积压并在积压中切主; jsdom 真实点击 49 项断言 + HTTP 63 项 + 引擎 13 组测试 | ✅ |
| 13 | 写明功能、实测结果、待完成事项 | 本文件 + README 新增"拥塞节拍演练"章节 | ✅ |

### 关键交互与可见信息

- 拥塞页顶部: 当前拍号、当前主徽标、推进一拍 / 自动推进(Space 快捷键) / 一键剧本 / 清空重开 / 重置回原演练。
- 拓扑图把 **SW2→SW1 互联口**画成带红色脉冲和流动条纹的排队轨道, 实时显示每类队列芯片(`Q号 #请求 已等 N 拍`)与积压总数; 反向链路标注"即时转发"。
- 发帧顺序表的等待拍数按数值分级着色; 上方速览直接回答"ARP 等几拍、普通帧等几拍"。
- 请求台账每张卡片有状态色条、状态标签、当前阶段、应答落点拍或无应答原因、关联队列项与最近时间线。
- 调度面板展示每拍的拍初积压、选帧理由和三拍公平窗口判定; 事件时间线区分 `beat-send / answered / no-answer / switchover / garp / scenario / beat-idle / warn`。
- 原演练首页新增橙色入口面板与页头按钮; 原演练全部既有功能(暂扣、放行、丢弃、GARP、老化、恢复三条件)与 33 项 HTTP 断言保持通过。

### 自测剧本的实测精确结果(页面与 API 一致)

一键剧本后逐拍 5 次(外加剧本内预热的第 1 拍 Q1), 实测发帧顺序:

| 次序 | 队列项 | 类别 | 请求 | 入队拍 | 发出拍 | 等待拍 | 终态/效果 |
|---|---|---|---|---|---|---|---|
| 1 | Q1 | 普通 | #2 | 0 | 1 | **1** | #2 由当时主 GW1 应答, HB 收到(answered, 拍1) |
| 2 | Q5 | 免费 ARP | — | 1 | 2 | **1** | SW1 vMAC 改路 GW1(p2,旧)→SW2(p3,新) |
| 3 | Q2 | 普通 | #3 | 1 | 3 | **2** | SW1 查 vMAC 命中入端口 p3 → 防环丢弃 → #3 最终无应答 |
| 4 | Q6 | 免费 ARP | — | 1 | 4 | **3** | SW1 刷新新主并泛洪 HA/GW1 |
| 5 | Q3 | 普通 | #4 | 1 | 5 | **4** | 防环丢弃 → #4 最终无应答 |
| 6 | Q4 | 普通 | #5 | 1 | 6 | **5** | 防环丢弃 → #5 最终无应答 |

- 第 2/3/4 拍拍初积压均为两类同时存在(`普通 3/ARP 2 → 2/1 → 2/1`),
  窗口发送序列 `ARP、普通、ARP`, 公平校验 **满足**, `fairness_violations=0`。
- 剧本外续测: 收敛后 HA 发 #6, GW2 应答帧作为 Q7(`response-cross`)入队,
  第 7 拍到达 HA, #6 由 `queued(应答帧排队中)` 转为 `answered(落点拍 7, 等待 1 拍)`。
- 剧本中 #1(HA)在动作当拍由 GW1 即时应答(不排队)。于是同一流程覆盖
  **仍在排队(点击过程中 #3-#5)、终端已收到应答(#1/#2/#6)、最终无应答(#3/#4/#5)** 三态。

---

## 二、改动文件清单

新增:

- `app/congestion.py` —— 拥塞节拍引擎(无 Flask 依赖): `QItem/ReqState/BeatRecord/CEvent`,
  `CongestionEngine`(reset/snapshot/send_request/switchover/send_garp/load_scenario/step/
  调度/公平校验/即时传送/到达 SW1/终态落账/MAC 学习), 全局单例 `get_cong_engine()`。
- `app/templates/congestion.html` —— 拥塞演练单页(原生 JS/CSS, 无外部依赖)。
- `tests/test_cong_engine.py` —— 13 个 unittest 用例(含 300 组随机序列公平不变量)。
- `tests/test_cong_http.py` —— 63 项 HTTP 端到端断言。
- `tests/web_dom_selftest.js` —— jsdom 网页点击自测(49 项), 可重复执行(开头重置两套引擎)。
- `DELIVERY.md` —— 本交付说明。

修改:

- `app/app.py` —— 新增 `GET /congestion` 与 8 个 `/api/cong/*` 路由; 导入拥塞引擎。
- `app/templates/index.html` —— 页头按钮 + 左栏入口面板 + `enterCong()`(重置拥塞引擎后跳转)。
- `README.md` —— 双模式说明、拥塞章节(模型/剧本/API)、目录结构与自测命令更新。

未改: `app/engine.py`(原引擎逐字保留)、`tests/test_engine.py`、`tests/test_http.py`、
`Dockerfile`、`docker-compose.yml`、`requirements.txt`、`run_local.sh`、`.dockerignore`、`.gitignore`。
新模块随 `COPY app /app/app` 自动进入镜像, 无需新增依赖(仅 Flask)。

---

## 三、实测结果(2026-12-08, 本工作沙箱)

环境: Debian 12 容器(uid 1000, 无 sudo), Python 3.11.2; 沙箱 initially 无 Flask/pip/Docker,
已用 get-pip 引导 pip 并 `pip install --user Flask==3.1.3`(与 requirements 一致)。
因沙箱内没有 `docker` 二进制与 `/var/run/docker.sock`(也无 dockerd 权限),
**未能在本沙箱实际执行 `docker compose up --build`**; 改为:

1. 用容器 Dockerfile 的**同款启动命令** `python3 -m flask --app app.app run --host 127.0.0.1 --port 8084`
   启动成功, `GET /congestion` 200, `POST /api/cong/scenario` 返回 `beat=1, {normal:3,garp:2}`。
2. 用 `python3 app/app.py`(与 `run_local.sh` 等价)在 8081/8082/8083/8085 多端口启动最终代码做测试。

测试结果(全部为本次实际运行输出):

| 命令 | 结果 |
|---|---|
| `python3 -I tests/test_engine.py` | **Ran 12 tests … OK**(原引擎无回归) |
| `python3 -I tests/test_cong_engine.py` | **Ran 13 tests … OK**; 其中 test_12 对 300 组随机注入+推进序列独立复核三拍公平条款、每拍一帧、等待公式、同类 FIFO |
| `python3 -I tests/test_http.py http://127.0.0.1:8085` | **结果: 33 通过, 0 失败**(原 HTTP 套件对最终代码) |
| `python3 -I tests/test_cong_http.py http://127.0.0.1:8085` | **结果: 63 通过, 0 失败**(页面文案/路由/精确次序/等待/三态/公平窗口/重置共存) |
| `node tests/web_dom_selftest.js http://127.0.0.1:8085`(jsdom 24) | **结果(网页 DOM 自测): 49 通过, 0 失败**, 页面全程无 JS 错误; 真实执行内联 JS 并模拟点击全部规定操作 |
| `python3 -m py_compile app/*.py tests/test_cong_*.py` | 通过 |

网页 DOM 自测覆盖的点击路径: 首屏空状态 10 项 → 一键剧本 9 项(拍号/徽标/5 芯片/汇总 3-2-0/切主禁用)
→ 连点 5 次推进逐拍核对本拍框与整表(次序 `#1..#6`、等待列 `1,1,2,3,4,5`、公平 ok、终态 0/2/3)
→ HA#6 应答排队与第 7 拍获答 → 清空重开回空 → 自动推进开关(空队列一拍后自动停)
→ 原演练首页恢复框与 `enterCong()` 先调 `/api/cong/reset` 再跳转。

过程中 DOM 自测曾抓到一个**真实前端缺陷**: 拥塞页 `api(url)` 对无 body 调用默认发 GET,
而 step/scenario/switch/garp/reset 都是 POST 路由(直接调 API 的 Python 测试未覆盖此接线),
已修复为始终 POST, 修复后 49/49 通过。这也是保留网页点击自测的原因。

复现(交付机上, 推荐 Docker):

```bash
docker compose up --build        # 浏览器开 http://localhost:8080
# 另开终端:
python3 -I tests/test_engine.py
python3 -I tests/test_cong_engine.py
python3 -I tests/test_http.py
python3 -I tests/test_cong_http.py
# 可选网页 DOM 自测:
mkdir -p /tmp/web-dom && cd /tmp/web-dom && npm install jsdom
NODE_PATH=/tmp/web-dom/node_modules node /workspace/tests/web_dom_selftest.js http://127.0.0.1:8080
```

---

## 四、待完成事项 / 已知限制(如实说明)

1. **未在本沙箱跑 Docker Compose**(环境无 docker CLI/守护进程且无 root; Playwright Chromium
   下载因 CDN 过慢被超时回收)。Compose/Dockerfile 未改动且与新代码兼容, 容器同款 flask CLI
   启动已验证; 交付机上需按上面命令实际 `docker compose up --build` 做一次冒烟
   (`docker ps` 可见 healthcheck healthy, 浏览器开 8080)。
2. **未做像素级浏览器截图/视觉走查**: 网页行为经 jsdom 真实 JS 执行 + 点击断言验证,
   但没有 Chromium 渲染截图; 已按检查修正队列芯片换行与窄屏拓扑横向滚动两处 CSS 健壮性问题,
   建议在真实浏览器(Chrome/Edge)打开 `/congestion` 点一遍剧本确认视觉效果。
3. **调度策略是题目条款下的一种确定性实现**(类间 LRU + 同类 FIFO), 不是唯一解;
   它严格满足"连续三拍拍初双积压则窗口内两类各至少一帧"并在页面明示规则。
   若评审方期望更简单的严格轮流或全局时间戳加权, 只需替换 `CongestionEngine._schedule`,
   快照字段与前端表结构无需改动; 公平不变量测试会继续约束该方法。
4. **节拍语义约定**: 等待拍数定义为 `发出拍号 − 入队时已完成拍数`(拍号从 1 起计推进;
   动作发生在两拍之间)。页面同时展示入队拍与发出拍, 口径可核对; 若现场希望"队首当拍发出记 0 拍",
   调整 `step()` 中 `wait_beats` 一处即可(测试期望值需同步)。
5. 拥塞模式为**独立单例状态**, 与原演练引擎互不影响; 服务重启后两者都回到初始空状态
   (与原应用一致, 无持久化)。拥塞模式未移植原演练的"暂扣旧应答/迟发放行"剧情
   (题目只要求沿用两端试发、切主、免费 ARP); 该剧情仍在原演练 `/` 完整保留。
6. 按指引**未执行 git commit**; 所有改动在工作区(新增文件未跟踪、修改文件已落盘),
   需要提交时可按仓库约定提交, 提交信息建议包含 "feat: 新增 SW2->SW1 节拍拥塞演练与三拍公平调度"。
