# AGY ⇄ Codex ⇄ DSH 桌面端互通指南：怎么把各端真实窗口拉通并互相派活

> **一句话总结**：把 `agy-codex-bridge` 装进 Skill 目录后，你可以把本地真实打开的 **Antigravity (AGY)**、**Codex Desktop (GPT)** 以及可选 **DeepSeek Harness (DSH Desktop)** 直接串成协作组。**默认 AGY ⇄ Codex 零额外软件开箱即用；不干涉你怎么分工，只负责把连接和收发消息拉通；顺手装个免费的 Ego Lite（[https://lite.ego.app/](https://lite.ego.app/)）还能解锁隔空唤醒空闲 AGY，装上可选 `dsh-plugin` 也能让 DSH 一起三端联调。**

---

## 一、前置条件与三种组合模式（必看）

### 基础环境要求
- **操作系统**：macOS（Python 3.9+ 纯标准库实现，零第三方 Python 包）
- **桌面应用**：已打开 **Antigravity (AGY) Desktop** 与 **Codex Desktop**（如果还要连 DSH，则再打开 **DSH Desktop**）
- **本地数据边界**：所有协作组状态和本地收件箱只保存在 `~/.local/share/agy-codex-bridge/`，不经过任何外部中转服务。

### 三种运行模式对比

| 对比维度 | 免 Ego 开箱模式（默认，0 额外软件） | 加装 Ego Lite 唤醒模式（可选推荐） | 接入 DSH 三端联动模式（可选） |
|---|---|---|---|
| **前置软件** | macOS + AGY + Codex + Python 3.9+ | 在左侧基础上加装免费 **Ego Lite**（[https://lite.ego.app/](https://lite.ego.app/)） | 再接入 **DSH Desktop**（CLI 开箱可用；装 `dsh-plugin/` 支持界面按钮与本机直投） |
| **派活 / 传话直达** | AGY → Codex 毫秒直达（`turn/steer` / `turn/start` / `thread/resume`） | 同左 + 额外支持 **Codex / DSH 隔空唤醒空闲 AGY** | `bootstrap` 一次性绑定三端；三端任意方向可发消息 |
| **收回对方结果** | `--wait` 阻塞监听 `thread/read` 与本地收件箱，干完立刻带回原文 | 既支持 `--wait`，也支持完成后自动唤醒发起端 | DSH 插件就绪时经本机回环直投返回 DSH；未装插件自动写本地收件箱 |
| **故障 / 换会话接管** | 支持 AGY 坏图预检与 `takeover` 换绑定 | `takeover` 还能全自动拉起健康的替代 AGY 会话 | `--role dsh/agy/codex` 任意一端都能无缝换绑并通知同组 |

> **分工原则**：怎么分配任务、把什么活派给哪个端，完全由你自己的习惯决定！本桥接器不预设任何角色倾向，只提供稳定、防串台的消息与接管通道。

---

## 二、为什么不走无头 CLI，而要“全前端桥接”？

如果只图省事直接调无头 CLI，实际用起来通常会有三个痛点：
1. **黑盒不可见**：无头 CLI 跑完就结束，桌面窗口里看不到上下文、命令执行轨迹和完整历史，没法随时介入接手。
2. **不能中途插队（Steer）**：发现方向写偏时无头进程只能杀掉重开；全前端桥连着 Codex 原生 `app-server-control.sock`（以及可选 DSH 原生 `steer`），正在跑也能直接插队补充说明。
3. **上下文割裂**：同一项目把固定会话绑成一个 `group_id`，随时继续接着聊，不用每次重复交代背景。

---

## 三、顺手安利：配个 Ego Lite 浏览器有多爽？

本工具**绝不默认你有 Ego**——就算完全不装 Ego，AGY ⇄ Codex 配对、派活并 `--wait` 收回结论也已经 100% 跑通了。不过如果你愿意花 1 分钟装一个 **Ego Lite**，整套桌面协同会明显更丝滑：

- **官网下载地址**：[https://lite.ego.app/](https://lite.ego.app/)（免费安装，提供 macOS 版本）
- **为什么值得顺手装一个**：
  1. **专为人机与 Agent 协同设计**：它本身是一个好用的 Chromium 浏览器，能直接复用你自己的网站登录态。
  2. **TaskSpace 后台隔离，绝不打架**：AI 自动操作时都在专属隔离空间（`agy-codex:<组名>:<角色>`）里运行，**绝不触碰你平时自己看网页的 User Space**，也不抢你手上的鼠标键盘焦点。
  3. **解锁空闲 AGY 自动唤醒**：无论由 Codex 还是 DSH 发起消息，只要在 Ego 里登录一次 `https://antigravity.google.com`，桥接器就会把消息直接送进空闲中的 AGY 原对话框并提交。
  4. **日常网页调研/前端验收同样好用**：平时让 AI 查网页、抓页面渲染图、做 1280/390 响应式视觉巡检，直接上 Ego Lite 非常稳。

---

## 四、5 步零坑上手教程

### 第 1 步：安装 Skill 到本地
把解压后的 `agy-codex-bridge` 放进 AGY（以及推荐同时放进 Codex）的 Skill 目录：

```bash
mkdir -p ~/.gemini/config/skills
cp -R /你的下载路径/agy-codex-bridge ~/.gemini/config/skills/agy-codex-bridge

mkdir -p ~/.codex/skills
cp -R /你的下载路径/agy-codex-bridge ~/.codex/skills/agy-codex-bridge
```

### 第 2 步：跑一次只读体检 `doctor`
```bash
/usr/bin/python3 -B ~/.gemini/config/skills/agy-codex-bridge/scripts/bridge.py doctor
```
- `"ready_without_ego": true`：AGY ⇄ Codex 基础链路已就绪，现在就能开用！
- `"ready_with_ego_wakeup": true`：可选 Ego Lite 唤醒能力也已就绪！
- `"ready_with_dsh_relay": true`：可选 DSH Native Host 直投插件也已就绪！

### 第 3 步：直接用自然语言链接与派活
打开你的项目窗口，在任意已装好 Skill 的端里直接说人话（把任务换成任何你想派的内容即可）：

- **示例 1：在 AGY 里链接 Codex 并带等待拿结果**
  > 「帮我用 `agy-codex-bridge` 把当前项目和 Codex 桌面端配对链接起来，然后把 `./src/auth.py` 相关的排查任务发给 Codex，开启 `--wait` 等它回复结论后带回来。」

- **示例 2：给绑定好的 Codex 发一轮只读需求 / 检查**
  > 「通过桥接把这段变更说明发给同组 Codex，让它仅做检查不要改文件，把意见发回来。」

- **示例 3：在 Codex 窗口反向发消息给 AGY**
  > 「通过 `agy-codex-bridge` 给同组的 AGY 发一条消息，把刚才整理好的接口结构同步过去。」
  > *(未装 Ego 时会自动写入本地收件箱，你在 AGY 说一句“查一下收件箱”就能读取；装了 Ego Lite 会直接唤醒 AGY。)*

- **示例 4：从 DSH Desktop 拉起三端并相互通信**
  > 「帮我用 `agy-codex-bridge bootstrap` 把当前项目和 Codex、AGY 连成协作组，然后把这份需求摘要通过桥接发给 Codex 并等结果。」
  > *(未安装 Ego 且未手动打开同目录 AGY 时，`bootstrap` 会安全跳过 AGY 并先把 DSH + Codex 拉通，绝不卡死报错。)*

### 第 4 步：（可选）安装防跨组 Hook 与 DSH 插件
1. **Codex 防跨组 Hook（建议多项目并行用户安装）**：
   ```bash
   /usr/bin/python3 -B ~/.gemini/config/skills/agy-codex-bridge/scripts/install_codex_hook.py --install
   ```
   首次触发在 Codex Desktop 里点一次信任即可。它会自动备份原 `~/.codex/hooks.json`，防止模型把消息发串到别的项目组。
2. **DSH Desktop 插件（`dsh-plugin/`，仅 DSH 用户可选）**：
   参考 [dsh-plugin/README.md](dsh-plugin/README.md)，安装后可在 DSH 界面侧栏/右键一键建组，并在 `send --to dsh` 时开启毫秒级本机回环直投（支持运行中 `steer` 插队与休眠会话恢复）。

### 第 5 步：权限安全提醒
- **默认安全策略**：`pair` 和 `bootstrap` 默认**不会**强行开启 Codex `danger-full-access + never`，完全尊重你在 Codex Desktop 里选好的权限策略。
- 若确定在本地安全测试仓库想全程免确认，配对时显式加 `--codex-full-access`，或直接在 Codex 窗口左下角手动切换。

---

## 五、常见问题与救火对照表

| 现象 / 报错关键词 | 原因 | 精确处理方式 |
|---|---|---|
| `Codex Desktop app-server socket not found` | Codex Desktop 还没启动 | 打开 Codex Desktop 后重跑 `doctor` |
| `AGY conversation_summaries.db not found` | Antigravity Desktop 还没在本机初始化过 | 打开 AGY 并随便打开一个项目目录 |
| `poisoned=True` / `corrupted_media_files` | 旧 AGY 会话缓存了损坏图片（继续用会触发 `HTTP 400 INVALID_MEDIA`） | 新开一个干净的 AGY 会话，跑 `bridge.py takeover --role agy --new-session <新ID> --notify`，只读 `transcript.jsonl` 接续进度，绝不读坏图 |
| `ReceiptUnknown` | 发往 Codex 的 socket 在确认回执前断开 | **禁止盲目重发**，先去 Codex 窗口或跑 `bridge.py codex last <group_id>` 确认是否已送达 |
| `skipped_no_ego`（`bootstrap` 输出里） | 当前机器未装 Ego Lite 且同目录没有空闲可复用的 AGY 会话 | 属于**正常安全降级**：DSH ⇄ Codex 已拉通可用；想一起拉起 AGY 可先手动开个 AGY 对话再绑，或安装 Ego Lite |
| `DSH native host relay unreachable` / `fallback_from: dsh-native-host` | DSH 没运行或未装 `dsh-plugin/` | 消息已自动安稳写入本地 DSH 收件箱，在 DSH 运行 `bridge.py inbox <group_id> --for-role dsh --unread --mark-read` 即可读取 |
| 想清理用过的 Ego 隔离空间或归档旧组 | 项目结束想收尾 | 清理空间：`bridge.py spaces cleanup <group_id>`；归档组：`bridge.py group bind <group_id> --status archived` |

---

## 六、常用命令速查表

> `<BRIDGE>` 指 `~/.gemini/config/skills/agy-codex-bridge/scripts/bridge.py`

```bash
# 1. 只读体检
/usr/bin/python3 -B <BRIDGE> doctor

# 2. AGY ⇄ Codex 一键配对（可选 --reuse-existing 复用现有 Codex 线程）
/usr/bin/python3 -B <BRIDGE> pair --project /abs/path/to/project --agy-conversation <AGY_ID>

# 3. 从 DSH 一键初始化绑定 Codex（以及可选 AGY）
/usr/bin/python3 -B <BRIDGE> bootstrap --project /abs/path/to/project --dsh-session <DSH_ID> --reuse-existing

# 4. 发给 Codex 并阻塞等结果（AGY 或 DSH 发起均支持 --wait 闭环）
/usr/bin/python3 -B <BRIDGE> send auto --from agy --to codex --hop 1 --wait --timeout 600 --message "请看下 src/app.py"
/usr/bin/python3 -B <BRIDGE> send auto --from dsh --to codex --hop 1 --wait --timeout 600 --message "请看下 src/app.py"

# 5. 发给 Codex 纯单向指令（不要求对方回调）
/usr/bin/python3 -B <BRIDGE> send auto --from agy --to codex --hop 1 --one-way --message "把 README 版本号改成 1.1.0"

# 6. 发回给 AGY 或 DSH（auto 自动选直投/唤醒，缺失时自动写本地收件箱）
/usr/bin/python3 -B <BRIDGE> send auto --from codex --to agy --hop 2 --message-file /tmp/reply.md
/usr/bin/python3 -B <BRIDGE> send auto --from codex --to dsh --hop 2 --message-file /tmp/reply.md

# 7. 读取本地收件箱并标为已读 / 直接查看 Codex 最后一轮回复
/usr/bin/python3 -B <BRIDGE> inbox auto --for-role agy --unread --mark-read
/usr/bin/python3 -B <BRIDGE> inbox auto --for-role dsh --unread --mark-read
/usr/bin/python3 -B <BRIDGE> codex last auto

# 8. 查看全部协作组 / 体检指定组 / 任意一端接管换绑
/usr/bin/python3 -B <BRIDGE> group list
/usr/bin/python3 -B <BRIDGE> check auto
/usr/bin/python3 -B <BRIDGE> takeover --role agy --new-session <新AGY会话ID> --notify
/usr/bin/python3 -B <BRIDGE> takeover --role dsh --group <group_id> --new-session <新DSH会话ID> --notify
```

---

*本桥接工具 100% 运行于本地，零第三方 Python 依赖、零遥测上报，祝你在各桌面端之间丝滑协作！*
