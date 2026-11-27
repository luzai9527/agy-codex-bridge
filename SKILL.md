---
name: agy-codex-bridge
description: >-
  Antigravity (AGY) Desktop ⇄ Codex Desktop (GPT) 双端全前端直连与互相派活工作法。
  免命令行黑盒，直接链接本地真实运行的 AGY 与 Codex 桌面端既有会话：支持 AGY 一键给 Codex 派活并自动回收结论（零额外软件、免 Ego 开箱即用），也支持安装可选 Ego Lite 浏览器后实现 Codex 隔空唤醒空闲 AGY 原对话框。
  当用户在 AGY 或 Codex 中要求“链接 Codex/GPT”“派活给 GPT/Codex”“让 Codex 写代码/做 Review”“发回给 AGY”“查看协作组”“接管/替换坏掉的会话”时使用本 skill。
---

# AGY ⇄ Codex Frontend Bridge（双端互相派活桥）

本 Skill 让 **Antigravity (AGY)** 与 **Codex Desktop (GPT)** 的**真实桌面端原会话**直接互通：
- **不走无头 CLI 黑盒**：直接通过本地 Codex 共享 `app-server` Unix Socket（JSON-RPC 2.0）与本地状态库协同，所有对话记录完整留在你的桌面端里。
- **不默认依赖 Ego**：仅靠 macOS + Python 3.9+ + AGY + Codex 即可完成配对、派活、`--wait` 阻塞回收结论与本地收件箱读写。
- **可选 Ego Lite 加持（[https://lite.ego.app/](https://lite.ego.app/)）**：如果你装了 Ego Lite 并登录 Antigravity Remote Control，Codex 完成任务后还能直接唤醒空闲中的 AGY 原对话框并自动提交结果。

## 脚本位置约定

先定位本 `SKILL.md` 所在目录下的 `scripts/bridge.py`（常见安装位置：`~/.gemini/config/skills/agy-codex-bridge/scripts/bridge.py` 或 `~/.codex/skills/agy-codex-bridge/scripts/bridge.py`）。以下简写为 `<BRIDGE>`。

状态注册表与本地收件箱保存在 `~/.local/share/agy-codex-bridge/`（可通过环境变量 `AGY_CODEX_BRIDGE_HOME` 覆盖）。

## 一、核心边界与原则

1. **只连真实桌面端原会话**：
   - 发往 Codex：走 `~/.codex/app-server-control/app-server-control.sock`（`active` 自动 `turn/steer` 插队，`idle` 自动 `turn/start`，`notLoaded` 自动 `thread/resume`）。
   - 发往 AGY：先只读校验本地 `~/.gemini/antigravity/conversation_summaries.db`（确认会话存在、未归档、未 `killed`、`cwd` 匹配且无损坏图片）；随后按 `--agy-transport auto`（默认）自动路由：
     - 本机未安装 `ego-browser` 时，自动写入本地收件箱（`local-inbox`，零报错），由 AGY 侧 `wait` 或 `inbox` 读取；
     - 本机已安装 `ego-browser` 时，经专属隔离 Space `agy-codex:<group>:<role>`（绝不触碰用户 `ownership === "user"` 的 Space）打开 Remote Control 原对话框投递。
2. **默认安全权限**：`pair` 默认尊重 Codex Desktop 当前工作区默认策略，**不强制**开启 `danger-full-access`；仅当用户明确信任当前目录并要求放行时，才传 `--codex-full-access`。
3. **防循环跳数保护**：单条自动往返链默认上限 `max_auto_hops = 12`（支持 `1..40`），带 `message_id` 去重和 `[AGY-CODEX-BRIDGE]` 协议头；用户在本窗口新发起一轮任务时一律从 `--hop 1` 起跳。

## 二、标准操作流程（AGY 侧主视角）

### 1. 首次使用先跑一次只读体检
```bash
/usr/bin/python3 -B <BRIDGE> doctor
```
确认 `ready_without_ego: true` 即可立刻使用；若 `ready_with_ego_wakeup: true` 说明已具备 Ego 自动唤醒 AGY 能力。

### 2. 配对当前项目（一键链接 AGY ⇄ Codex）
在 AGY 当前项目目录下，把当前 AGY 会话与一个同目录真实 Codex Desktop 线程配对（若不确定当前 AGY 会话 ID，可省略 `--agy-conversation`，脚本会自动取当前目录最新健康会话）：
```bash
/usr/bin/python3 -B <BRIDGE> pair \
  --project /abs/path/to/project \
  --agy-conversation <当前AGY会话ID>
```
- 想复用 Codex 里已打开的同目录线程：追加 `--reuse-existing`。
- 若用户不想让 Codex 自动回传：追加 `--one-way`。

### 3. AGY 直接派活给 GPT（Codex Desktop）

#### 方式 A：免 Ego 闭环模式（派完直接等结果，推荐默认）
适合大多数未安装 Ego Lite 的环境，或需要立刻拿到 GPT 结论再往下走的场景：
```bash
/usr/bin/python3 -B <BRIDGE> send auto --from agy --to codex --hop 1 --wait --timeout 600 --message-file /tmp/task-to-codex.md
```
- `group_id` 可写 `auto`（当前目录唯一活跃组自动匹配）或显式 `<group_id>`。
- `--wait` 会同时监听本地收件箱和 Codex 原生 `thread/read(includeTurns=True)`，GPT 回合结束立刻带回完整 `reply_text`。

#### 方式 B：异步派活（配合 Ego 自动回传，或稍后手动拉取）
```bash
/usr/bin/python3 -B <BRIDGE> send <group_id> --from agy --to codex --hop 1 --message-file /tmp/task-to-codex.md
```
- 若不想要求 Codex 回传（纯单向指令），追加 `--one-way`。
- 若本机没有 Ego 且派活时没加 `--wait`，稍后可在 AGY 执行以下任一命令取回 Codex 的结果：
  - `/usr/bin/python3 -B <BRIDGE> codex last <group_id>`（直接读 Codex 最后一轮回复）
  - `/usr/bin/python3 -B <BRIDGE> inbox <group_id> --for-role agy --unread --mark-read`（读取本地收件箱）

## 三、Codex 侧收到消息与主动派活给 AGY

1. **Codex 收到带 `[AGY-CODEX-BRIDGE]` 的消息时**：
   - 直接按要求分析、改代码、跑测试或做 Review；
   - 完成后（或阻塞停步时），**必须执行消息末尾 `[BRIDGE 回传指令｜必做]` 给出的命令**，把精简结论写进临时文件回传给 AGY（在有 Ego 的机器上会直接唤醒 AGY 对话框；在无 Ego 的机器上会安全写入本地收件箱并被 `wait`/`inbox` 读取）。
2. **Codex 主动向 AGY 派活**：
   ```bash
   /usr/bin/python3 -B <BRIDGE> send auto --from codex --to agy --hop 1 --message-file /tmp/task-to-agy.md
   ```
   - 缺省 `--agy-transport auto` 会自动判断是否安装了 Ego Lite：装了就直接唤醒 AGY；没装就写入本地收件箱并提示用户在 AGY 说一句“收一下 Codex 消息”。
3. **可选安装防跨组保护 Hook**：
   ```bash
   /usr/bin/python3 -B <SCRIPT_DIR>/install_codex_hook.py --install
   ```
   安装后需在 Codex Desktop 界面点一次信任；之后已绑定的 Codex 线程会自动注入 `<agy_codex_bridge_binding>` 并拦截跨组误操作。

## 四、会话损坏 / 切换新会话接管（Takeover）

当 AGY 会话因损坏图片（`HTTP 400 INVALID_MEDIA`）或上下文过长需要换新会话接续时，直接在新会话执行：
```bash
/usr/bin/python3 -B <BRIDGE> takeover --role agy --new-session <新AGY会话ID> --notify
```
- `takeover` 会返回旧会话 `transcript.jsonl` 路径和损坏媒体清单：**只读 `transcript.jsonl` 接续进度，严禁读取被标为损坏的图片文件**。
- 如果是 Codex 换了新线程，执行：`bridge.py takeover --role codex --new-session <新Codex线程ID>`。

## 五、常用辅助命令

- 列出 Codex 桌面端当前加载的会话：`bridge.py codex list`
- 查看所有活跃协作组：`bridge.py group list`
- 体检指定协作组双端健康度：`bridge.py check <group_id>`
- 清理可选 Ego 隔离空间：`bridge.py spaces cleanup <group_id>`
- 归档已结束的协作组：`bridge.py group bind <group_id> --status archived`
