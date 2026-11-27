---
name: agy-codex-bridge
description: >-
  Antigravity (AGY) Desktop ⇄ Codex Desktop (GPT) ⇄ DeepSeek Harness (DSH Desktop) 全前端直连与互相派活工作法。
  免命令行黑盒，直接链接本地真实运行的桌面端会话：默认 AGY ⇄ Codex 零额外软件、免 Ego 开箱即用；可选 Ego Lite 解锁空闲 AGY 后台唤醒；也支持搭配 DSH Desktop 一键拉起并三端互通。
  本技能只负责把桌面端连接和消息投递链路拉通，具体如何分工由用户决定。当用户要求“链接 Codex/GPT”“链接 AGY”“从 DSH 建组/派活”“发消息给对方”“查看协作组”“接管/替换坏掉的会话”时使用本 skill。
---

# AGY ⇄ Codex (⇄ DSH) Frontend Bridge（桌面端全前端互通桥）

本 Skill 让 **Antigravity (AGY)**、**Codex Desktop (GPT)** 与可选 **DeepSeek Harness (DSH Desktop)** 的**真实桌面端原会话**直接互通：
- **只负责拉通，不替用户定分工**：怎么拆分任务、把什么活派给哪个端，完全由用户自己决定；本工具只保证通道打通、上下文一致、回复可回收。
- **不走无头 CLI 黑盒**：通过本地 Codex 共享 `app-server` Unix Socket（JSON-RPC 2.0）、AGY 只读状态库与可选 DSH 回环插件协同，所有记录完整留在桌面端里。
- **AGY ⇄ Codex 默认零额外软件开箱即用**：仅靠 macOS + Python 3.9+ + AGY + Codex 即可完成配对、派活、`--wait` 阻塞回收结论与本地收件箱读写。
- **可选加装 Ego Lite（[https://lite.ego.app/](https://lite.ego.app/)）**：装上 Ego Lite 并登录 Antigravity Remote Control 后，Codex / DSH 完成任务可直接隔空唤醒空闲中的 AGY 原对话框。
- **可选接入 DSH Desktop**：支持用 `bootstrap` 从 DSH 一次性拉起并绑定 Codex（以及可选 AGY），并通过 `--from dsh` / `--to dsh` 互相发消息（装了 `dsh-plugin/` 支持本机直投热插队；未装自动降级到本地收件箱）。

## 脚本位置约定

先定位本 `SKILL.md` 所在目录下的 `scripts/bridge.py`（常见安装位置：`~/.gemini/config/skills/agy-codex-bridge/scripts/bridge.py` 或 `~/.codex/skills/agy-codex-bridge/scripts/bridge.py`）。以下简写为 `<BRIDGE>`。

状态注册表与本地收件箱保存在 `~/.local/share/agy-codex-bridge/`（可通过环境变量 `AGY_CODEX_BRIDGE_HOME` 覆盖）。

## 一、核心边界与原则

1. **只连真实桌面端原会话**：
   - 发往 Codex：走 `~/.codex/app-server-control/app-server-control.sock`（`active` 自动 `turn/steer` 插队，`idle` 自动 `turn/start`，`notLoaded` 自动 `thread/resume`）。
   - 发往 AGY：先只读校验本地 `~/.gemini/antigravity/conversation_summaries.db`（确认会话存在、未归档、未 `killed`、`cwd` 匹配且无损坏图片）；随后按 `--agy-transport auto`（默认）自动路由：
     - 本机未安装 `ego-browser` 时，自动写入本地收件箱（`local-inbox`，零报错），由 AGY 侧 `wait` 或 `inbox` 读取；
     - 本机已安装 `ego-browser` 时，经专属隔离 Space `agy-codex:<group>:<role>`（绝不触碰用户 `ownership === "user"` 的 Space）打开 Remote Control 原对话框投递。
   - 发往 DSH：按 `--dsh-transport auto`（默认）先尝试本机 `127.0.0.1:19387/api/tri-bridge-bootstrap/relay` 直投（需开启可选 `dsh-plugin/`）；插件未装或服务未启时自动降级写入本地收件箱 `local-inbox`，零报错。
2. **默认安全权限**：`pair` 与 `bootstrap` 默认尊重 Codex Desktop 当前工作区默认策略，**不强制**开启 `danger-full-access`；仅当用户明确信任当前目录并要求放行时，才传 `--codex-full-access`。
3. **防循环跳数保护**：单条自动往返链默认上限 `max_auto_hops = 12`（支持 `1..40`），带 `message_id` 去重和 `[AGY-CODEX-BRIDGE]` 协议头；用户在本窗口新发起一轮任务时一律从 `--hop 1` 起跳。

## 二、标准操作流程（AGY ⇄ Codex 主链路）

### 1. 首次使用先跑一次只读体检
```bash
/usr/bin/python3 -B <BRIDGE> doctor
```
确认 `ready_without_ego: true` 即可立刻使用 AGY ⇄ Codex；若 `ready_with_ego_wakeup: true` 说明已具备 Ego 自动唤醒 AGY 能力；若 `ready_with_dsh_relay: true` 说明 DSH 原生插件直投也已就绪。

### 2. 配对当前项目（一键链接 AGY ⇄ Codex）
在 AGY 当前项目目录下，把当前 AGY 会话与一个同目录真实 Codex Desktop 线程配对（若省略 `--agy-conversation`，脚本会自动取当前目录最新健康会话）：
```bash
/usr/bin/python3 -B <BRIDGE> pair \
  --project /abs/path/to/project \
  --agy-conversation <当前AGY会话ID>
```
- 想复用 Codex 里已打开的同目录线程：追加 `--reuse-existing`。
- 若用户不想让对方回传（纯单向指令）：追加 `--one-way`。

### 3. 直接发消息并收回结果

#### 方式 A：免 Ego 闭环模式（发完直接等结果，推荐默认）
```bash
/usr/bin/python3 -B <BRIDGE> send auto --from agy --to codex --hop 1 --wait --timeout 600 --message-file /tmp/task-to-codex.md
```
- `group_id` 可写 `auto`（当前目录唯一活跃组自动匹配，或根据 `--for-dsh-session` / `$DSH_SESSION_ID` / `$CODEX_THREAD_ID` 自动匹配）或显式 `<group_id>`。
- `--wait` 会同时监听本地收件箱和 Codex 原生 `thread/read(includeTurns=True)`，GPT 回合结束立刻带回完整 `reply_text`。

#### 方式 B：异步互发（配合 Ego / DSH 插件自动唤醒，或稍后手动拉取）
```bash
/usr/bin/python3 -B <BRIDGE> send <group_id> --from agy --to codex --hop 1 --message-file /tmp/task-to-codex.md
/usr/bin/python3 -B <BRIDGE> send <group_id> --from codex --to agy --hop 1 --message-file /tmp/task-to-agy.md
```
- 若本机没有 Ego 或 DSH 插件且未开 `--wait`，接收方随时可执行：
  - `/usr/bin/python3 -B <BRIDGE> codex last <group_id>`（读取 Codex 最后一轮回复）
  - `/usr/bin/python3 -B <BRIDGE> inbox <group_id> --for-role <agy|dsh|codex> --unread --mark-read`（读取本地收件箱）

## 三、可选接入 DSH Desktop（DSH → Codex / AGY 三端拉通）

如果你也在用 **DSH Desktop**，可以从 DSH 一次性拉起并绑定同一项目的 Codex 与可选 AGY：

1. **一键初始化三端协作组（DSH 侧调用）**：
   ```bash
   /usr/bin/python3 -B <BRIDGE> bootstrap \
     --project /abs/path/to/project \
     --dsh-session <当前DSH会话ID> \
     --reuse-existing
   ```
   - 仅想连 DSH + Codex：加 `--skip-agy`（或未安装 Ego 且未打开 AGY 会话时，也会安全跳过 AGY 并继续完成 DSH + Codex 绑定）。
   - 如果安装了仓库自带的 `dsh-plugin/`（`tri-bridge-bootstrap`），还可以在 DSH 侧栏/右键菜单直接一键建组，并自动启用本机回环直投和上下文绑定注入。

2. **DSH 与 Codex / AGY 互发消息**：
   ```bash
   # DSH 发给 Codex 并阻塞等结果（无 Ego 也能闭环）
   /usr/bin/python3 -B <BRIDGE> send auto --from dsh --to codex --hop 1 --wait --message-file /tmp/to-codex.md

   # DSH 发给 AGY
   /usr/bin/python3 -B <BRIDGE> send auto --from dsh --to agy --hop 1 --message-file /tmp/to-agy.md

   # Codex / AGY 回传或主动发给 DSH（自动优先插件直投，无插件自动落盘到本地收件箱）
   /usr/bin/python3 -B <BRIDGE> send <group_id> --from codex --to dsh --hop 2 --message-file /tmp/to-dsh.md
   ```

## 四、Codex 侧收到消息与防跨组 Hook

1. 收到带 `[AGY-CODEX-BRIDGE]` 的消息时，按正文要求执行后，若末尾附带 `[BRIDGE 回传指令｜必做]`，请务必把精简结论按该命令回传给发起端（`agy` 或 `dsh`）。
2. 可选安装防跨组保护 Hook：
   ```bash
   /usr/bin/python3 -B <SCRIPT_DIR>/install_codex_hook.py --install
   ```
   安装后需在 Codex Desktop 界面点一次信任；之后已绑定的 Codex 线程会自动注入 `<agy_codex_bridge_binding>` 并拦截跨组误操作。

## 五、会话损坏 / 切换新会话接管（Takeover）

当某个端会话损坏（如 AGY `HTTP 400 INVALID_MEDIA` 坏图中毒）或上下文过长需要换新会话接续时：
```bash
# AGY 换新会话并通知同组已绑定端
/usr/bin/python3 -B <BRIDGE> takeover --role agy --new-session <新AGY会话ID> --notify

# Codex 或 DSH 换新会话
/usr/bin/python3 -B <BRIDGE> takeover --role codex --new-session <新Codex线程ID> --notify
/usr/bin/python3 -B <BRIDGE> takeover --role dsh --group <group_id> --new-session <新DSH会话ID> --notify
```
- `takeover --role agy` 会返回旧会话 `transcript.jsonl` 路径和损坏媒体清单：**只读 `transcript.jsonl` 接续进度，严禁读取被标为损坏的图片文件**。

## 六、常用辅助命令

- 列出 Codex 桌面端当前加载的会话：`bridge.py codex list`
- 查看所有活跃协作组：`bridge.py group list`
- 体检指定协作组各端健康度：`bridge.py check <group_id>`
- 清理可选 Ego 隔离空间：`bridge.py spaces cleanup <group_id>`
- 归档已结束的协作组：`bridge.py group bind <group_id> --status archived`
