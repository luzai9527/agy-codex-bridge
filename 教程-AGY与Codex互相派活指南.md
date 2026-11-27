# AGY ⇄ Codex 双端桥接指南：如何在 Antigravity 里直接派活给 GPT 并互相协作

> **一句话总结**：把 `agy-codex-bridge` 装进 Skill 目录后，你可以在 **Antigravity (AGY)** 里用自然语言直接把同目录任务派给 **Codex Desktop (GPT)** 真实窗口干活，再把 GPT 的结果自动抓回 AGY。**不默认依赖 Ego，零第三方 Python 包，macOS 开箱即用；顺手装个免费的 Ego Lite（[https://lite.ego.app/](https://lite.ego.app/)），还能解锁 Codex 隔空唤醒空闲 AGY 的满血双向自动联动。**

---

## 一、前置条件与两种模式对比（必看）

### 基础环境要求
- **操作系统**：macOS（已实测 Python 3.9.6+，纯 Python 标准库实现）
- **桌面应用**：已打开并登录 **Antigravity (AGY) Desktop** 与 **Codex Desktop**（或带 Codex CLI 的 ChatGPT Desktop）
- **本地数据边界**：所有桥接通讯录和收件箱只存在你本机的 `~/.local/share/agy-codex-bridge/`，不经过任何第三方中转服务器。

### 两种运行模式对比

| 对比维度 | 免 Ego 开箱模式（默认，0 额外软件） | 搭配 Ego Lite 满血模式（可选推荐） |
|---|---|---|
| **前置软件** | 仅 macOS + AGY + Codex + Python 3.9+ | 在上面基础上加装免费 **Ego Lite**（[https://lite.ego.app/](https://lite.ego.app/)） |
| **AGY → Codex 派活** | 支持！走 Codex 原生共享 Unix Socket，支持运行中 `turn/steer` 插队、空闲 `turn/start`、冷会话自动 `thread/resume` | 同左（完全一致，毫秒级直投） |
| **AGY 自动收回 GPT 结果** | 支持！使用 `send ... --wait` 阻塞监听 Codex 原生 `thread/read` 与本地收件箱，GPT 干完立刻带回完整正文 | 支持！既能 `--wait`，也能不等直接让 GPT 干完后主动唤醒 AGY |
| **Codex → AGY 主动派活/冷唤醒** | 写入本机收件箱 `local-inbox`（不报错），你在 AGY 说一句“收一下 Codex 消息”即刻读取处理 | **全自动冷唤醒！** Ego 在独立后台 TaskSpace 里打开 Remote Control，直接往空闲 AGY 原对话框输入并提交，不抢前台窗口焦点 |
| **故障与坏图防护** | 支持 AGY 本地 SQLite 预检、坏图防中毒检测与 `takeover` 换会话 | 支持，且 `takeover` 可全自动新建健康的替代 AGY 会话 |

---

## 二、为什么不走无头 CLI，而要“全前端桥接”？

很多群友一开始会想：直接让 AGY 调 `codex exec` 不就行了吗？实际用下来会有三个痛点：
1. **黑盒不可见**：无头 CLI 跑完一轮就结束，你在 Codex 桌面窗口里根本看不到上下文、工具调用轨迹和 diff，没法随时打开窗口接着聊或手动接管。
2. **不能中途插队（Steer）**：发现 GPT 写偏了，无头进程只能强杀重来；而通过 Codex 原生 `app-server-control.sock`，桥接器能对正在跑的线程直接发 `turn/steer` 插队纠偏，就像你在桌面框里亲自按回车一样。
3. **上下文割裂**：同一个项目反复起一次性 CLI 既费 Token 又丢线程记忆；双端桥把一个项目的一个 AGY 会话和一个 Codex 线程持久化绑成一组，随时继续接力。

---

## 三、顺手安利：配个 Ego Lite 浏览器有多爽？

本工具**绝对不默认你有 Ego**——就算完全不装 Ego，AGY 派活给 GPT 并回收结论也已经 100% 跑通了。不过如果你愿意花 1 分钟装一个 **Ego Lite**，整个协同体验会直接从“手动收件箱”升级成“真·全自动双向对话”。

- **官网下载地址**：[https://lite.ego.app/](https://lite.ego.app/)（免费安装，提供 macOS 版本）
- **为什么值得顺手装一个**：
  1. **专为人机与 Agent 协同设计**：它本身是一个完整好用的 Chromium 浏览器，直接保留你自己的网站登录态，不用每次让 AI 重新扫码登录。
  2. **TaskSpace 后台隔离，绝不打架**：AI 干活时会在独立命名的后台空间（本桥固定使用 `agy-codex:<组名>:<角色>`）里运行，**永远不会去碰你平时看网页的 User Space**，也不会突然抢走你当前的键盘鼠标焦点。
  3. **解锁 Codex 隔空唤醒空闲 AGY**：当你在 Codex 窗口里想起了什么新点子，或者让 GPT 跑完一个 10 分钟的慢任务后，Codex 可以直接通过 Ego 后台把结论打进原来的 AGY 对话框并自动回车提交，AGY 立即自动苏醒继续往下推进。
  4. **日常调研/前端验收同样顺手**：哪怕不用三端桥，平时让 AGY / Codex 帮你抓网页文档、查竞品页面、做页面响应式视觉检查，用 Ego Lite 也比传统无头浏览器稳得多。

> 装好 Ego Lite 后，只需要在里面打开一次 `https://antigravity.google.com` 并登录你的 Google 账号（确保能看到 Remote Control 页面），本桥接器就会自动探测到它并切换为满血自动唤醒模式。

---

## 四、5 步零坑上手教程

### 第 1 步：安装 Skill 到本地
把解压后的 `agy-codex-bridge` 目录放进 AGY（以及可选的 Codex）Skill 目录：

```bash
# 1. 放进 Antigravity (AGY) 的全局 Skill 目录
mkdir -p ~/.gemini/config/skills
cp -R /你的下载路径/agy-codex-bridge ~/.gemini/config/skills/agy-codex-bridge

# 2. （推荐）同时放进 Codex 的全局 Skill 目录，让 GPT 也熟知回传规则
mkdir -p ~/.codex/skills
cp -R /你的下载路径/agy-codex-bridge ~/.codex/skills/agy-codex-bridge
```

### 第 2 步：跑一次只读体检 `doctor`
打开终端（或直接在 AGY 里让它帮你运行）：

```bash
/usr/bin/python3 -B ~/.gemini/config/skills/agy-codex-bridge/scripts/bridge.py doctor
```

关键输出字段解读：
- `"ready_without_ego": true`：说明 Python 3.9+、Codex 桌面端 Unix Socket、AGY 本地数据库全部就绪，**现在就能派活！**
- `"ready_with_ego_wakeup": true`：说明你还装了 Ego Lite 且拿到了本地 `instance_id`，**满血双向唤醒就绪！**
- `"codex.loaded_threads"`：当前 Codex 桌面端已加载的对话数量。

### 第 3 步：在 AGY 里直接说人话“链接并派活”
你**不需要**自己记任何复杂参数！打开一个项目的 AGY 对话框，直接对 AGY 说：

- **示例 1：初次链接并让 GPT 做模块开发（带等待收回结果）**
  > 「用 `agy-codex-bridge` 把当前项目和 Codex 桌面端配对链接起来，然后给 Codex 派个活：帮我给 `src/auth.py` 加上刷新 Token 逻辑并补齐单测，派完用 `--wait` 等它干完把修改结果和单测通过情况拿回来。」

- **示例 2：让 GPT 做独立 Code Review**
  > 「通过桥接把刚才我们改的 `api/order.ts` 发给绑定的 Codex 线程，让 GPT 挑刺找边界 Bug，不要改文件，只要它把 Review 意见发回来。」

- **示例 3：在 Codex 窗口主动发活给 AGY（反向派活）**
  > 打开绑定后的 Codex 桌面窗口，直接对 GPT 说：
  > 「通过 `agy-codex-bridge` 给同组的 AGY 发条消息，请它按刚才定位的接口字段去把前端列表页写出来。」
  > *(未装 Ego 时，消息会自动放进本地收件箱；在 AGY 对话框说一句「查一下 Codex 收件箱」即可无缝接手！装了 Ego Lite 则会直接唤醒 AGY 开工。)*

### 第 4 步：（可选）给 Codex 装上防跨组 Hook
如果你经常同时开好几个项目，强烈建议顺手装上官方 Hook 保护（会自动先备份原 `~/.codex/hooks.json`，随时可卸载）：

```bash
/usr/bin/python3 -B ~/.gemini/config/skills/agy-codex-bridge/scripts/install_codex_hook.py --install
```
装完后在 Codex Desktop 界面弹出提示时点一次「信任」即可。效果：
- 每次 Codex 线程启动或提交消息，自动注入当前绑定的 `group_id` 和回传命令；
- 万一模型发昏试图往别的项目组发消息或乱改 `groups.json`，`PreToolUse` Hook 会当场拦截报错。

### 第 5 步：权限安全提醒
- **默认安全策略**：`pair` 默认**不会**把新建的 Codex 线程设成完全免审批（`danger-full-access + never`），完全尊重你在 Codex Desktop 里设置的默认沙箱和审批策略。
- 如果你在自己本机受信任的测试项目里确实希望 GPT 一路畅通跑命令免弹窗，可以在配对时显式加 `--codex-full-access`，或者在 Codex 桌面端窗口左下角手动切换该线程的权限档位。

---

## 五、常见问题与救火对照表

| 现象 / 报错关键词 | 原因 | 精确处理方式 |
|---|---|---|
| `Codex Desktop app-server socket not found` | Codex Desktop 没启动，或从未开过窗口 | 打开 Codex Desktop（或 ChatGPT App 里的 Codex 窗口）后重跑 `doctor` |
| `AGY conversation_summaries.db not found` | Antigravity Desktop 还没在当前用户目录下初始化过 | 打开 AGY 桌面端并随便打开一个项目目录 |
| `poisoned=True` / `corrupted_media_files` | 旧 AGY 会话缓存里混入了截断/损坏的图片，继续用会触发 `HTTP 400 INVALID_MEDIA` 死循环 | 新开一个干净的 AGY 会话，在里面执行：`bridge.py takeover --role agy --new-session <新ID> --notify`，只读 `transcript.jsonl` 接续，绝不读坏图 |
| `ReceiptUnknown` | 发往 Codex 的底层 socket 在确认回执前断开 | **禁止盲目重发**（防止重复提交任务），先去 Codex 窗口或跑 `bridge.py codex last <group_id>` 看一眼是否已经送达 |
| `REMOTE_CONTROL_LOGIN_REQUIRED` | 可选 Ego 模式里 `antigravity.google.com` 的 Google 登录过期 | 打开 Ego Lite 浏览器重新登录一下 Google 账号即可；或者临时加 `--agy-transport inbox` 切回本地收件箱 |
| 想清理掉以前用过的 Ego 后台空间或归档旧组 | 项目开发完了，想收尾干净 | 清理空间：`bridge.py spaces cleanup <group_id>`；归档组：`bridge.py group bind <group_id> --status archived` |

---

## 六、常用命令速查表

> 以下命令中的 `<BRIDGE>` 指 `~/.gemini/config/skills/agy-codex-bridge/scripts/bridge.py`

```bash
# 1. 只读体检
/usr/bin/python3 -B <BRIDGE> doctor

# 2. 一键配对当前目录的 AGY 会话与新 Codex 线程（可选 --reuse-existing 复用旧线程）
/usr/bin/python3 -B <BRIDGE> pair --project /abs/path/to/project --agy-conversation <AGY_ID>

# 3. AGY -> Codex 派活并阻塞等结论（免 Ego 闭环）
/usr/bin/python3 -B <BRIDGE> send auto --from agy --to codex --hop 1 --wait --timeout 600 --message "请审查 src/app.py 的异常处理"

# 4. AGY -> Codex 纯单向指令（不要求对方回调）
/usr/bin/python3 -B <BRIDGE> send auto --from agy --to codex --hop 1 --one-way --message "把 README 里的版本号改成 1.2.0"

# 5. Codex -> AGY 发活或回传（auto 自动选 Ego 唤醒或本地收件箱）
/usr/bin/python3 -B <BRIDGE> send auto --from codex --to agy --hop 1 --message-file /tmp/reply.md

# 6. 在 AGY 侧读取 Codex 写入本地收件箱的消息并标为已读
/usr/bin/python3 -B <BRIDGE> inbox auto --for-role agy --unread --mark-read

# 7. 直接读取绑定 Codex 线程最近一次回复原文
/usr/bin/python3 -B <BRIDGE> codex last auto

# 8. 查看所有协作组 / 体检指定组 / 接管替换坏会话
/usr/bin/python3 -B <BRIDGE> group list
/usr/bin/python3 -B <BRIDGE> check auto
/usr/bin/python3 -B <BRIDGE> takeover --role agy --new-session <新AGY会话ID> --notify
```

---

*本桥接工具 100% 运行于本地，零外部依赖、零遥测上报，祝你在 AGY 与 Codex 之间双倍快乐写代码！*
