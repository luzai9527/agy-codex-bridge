# AGY ⇄ Codex ⇄ DSH Frontend Bridge

> 让 **Antigravity (AGY)**、**Codex Desktop (GPT)** 与可选 **DeepSeek Harness (DSH Desktop)** 的真实桌面端会话直接拉通、互相传话并自动回收结论的本地轻量 Skill。

**核心特点：**
- **只负责把路拉通，不替你决定怎么分工**：你想让哪个端写代码、哪个端做 Review、哪个端做前端都可以自由安排；本工具只负责把桌面端原会话可靠连起来。
- **100% 本地直连真实桌面前端**：通过 Codex 原生共享 Unix Socket（RFC 6455 WebSocket + JSON-RPC 2.0）、AGY 本地只读 SQLite 和可选 DSH 回环插件协同，不走无头 CLI 黑盒，对话记录完整留在桌面端里。
- **AGY ⇄ Codex 默认零额外软件，开箱即用**：macOS + Python 3.9+ + AGY Desktop + Codex Desktop 直接能用！通过 `--wait`（监听原生 `thread/read` 与本地收件箱）即可完成「派活 → 等待对方干完 → 自动收回结果」。
- **顺便推荐可选 Ego Lite（[https://lite.ego.app/](https://lite.ego.app/)）**：装上 Ego Lite 后，能解锁「Codex / DSH 隔空弹窗唤醒空闲中的 AGY 原对话框」的满血体验——平时拿 Ego Lite 让 AI 做网页调研、页面视觉验收也非常顺手，独立 TaskSpace 后台隔离，不抢你正在看的网页和鼠标焦点。
- **兼容 DSH Desktop 三端联动**：已使用 DSH Desktop 的朋友可以直接通过 `bridge.py bootstrap` 和可选 `dsh-plugin/`，把 DSH 也接入同一协作组，直接给 Codex 或 AGY 派活并回收结果。
- **安全与防呆**：默认尊重 Codex 工作区权限策略、自带跨组隔离保护、坏图防中毒预检，以及 12 跳防乒乓上限。

---

## 目录结构

```text
agy-codex-bridge/
├── SKILL.md                          # Agent Skill 主指令（AGY / Codex / DSH 通用）
├── README.md                         # 本说明文件
├── assets/
│   └── luzai-chibi-watermark.png     # 鹿崽 Q 版水印图
├── dsh-plugin/                       # 可选：DSH Desktop 0.2.2+ 快捷建组与直投插件
│   ├── README.md
│   ├── package.json
│   ├── cordis.patch.yml
│   ├── host.mjs
│   ├── client.js
│   └── test_dsh_plugin.mjs
├── 教程-AGY与Codex互相派活指南.md      # 完整图文教程（Markdown 正文）
├── 教程-AGY与Codex互相派活指南.html    # 离线单文件精美 HTML 教程（推荐浏览器打开）
├── scripts/
│   ├── bridge.py                     # 统一 CLI 入口（含 pair / bootstrap / send / wait / inbox / takeover）
│   ├── registry.py                   # 协作组注册表、锁、防乒乓信封与本地收件箱
│   ├── codex_transport.py            # 零依赖 stdlib Unix Socket WS + JSON-RPC 2.0
│   ├── agy_transport.py              # AGY 本地库健康预检 + 可选 Ego Remote Control
│   ├── dsh_transport.py              # 可选 DSH 本机回环 HTTP 直投客户端（不可达自动降级收件箱）
│   ├── codex_bridge_hook.py          # 可选 Codex Hook（防跨组 & 自动注入绑定上下文）
│   └── install_codex_hook.py         # 安全安装/卸载 ~/.codex/hooks.json
└── tests/
    └── test_bridge.py                # 隔离单元测试（不触碰真实用户数据）
```

---

## 运行模式一览

| 组合方式 | 需要安装什么 | 连通能力 |
|---|---|---|
| **免 Ego 开箱模式（默认推荐）** | macOS + Python 3.9+ + AGY + Codex | AGY → Codex 毫秒直连 + `--wait` 闭环拿结果；Codex → AGY 自动写本地收件箱 |
| **加装 Ego Lite（强烈推荐）** | 上述 + 免费 [Ego Lite](https://lite.ego.app/) | 额外解锁 **Codex / DSH 自动唤醒空闲中的 AGY 原窗口**，以及 `takeover` 自动新建 AGY 会话 |
| **加装 DSH 三端联动（可选）** | 上述 + DSH Desktop（可选装 `dsh-plugin/`） | 支持从 DSH 执行 `bootstrap` 一次性绑定 Codex/AGY，三端互发消息自由协作 |

---

## 1 分钟快速上手

### 1. 放进 Skill 目录
把整个 `agy-codex-bridge` 文件夹复制到你的 AGY / Codex 全局 Skill 目录：
```bash
# Antigravity (AGY) Skill 目录
mkdir -p ~/.gemini/config/skills
cp -R agy-codex-bridge ~/.gemini/config/skills/agy-codex-bridge

# Codex Skill 目录（推荐，装了让 GPT 也熟知回传指令）
mkdir -p ~/.codex/skills
cp -R agy-codex-bridge ~/.codex/skills/agy-codex-bridge
```

### 2. 环境自检（只读）
```bash
/usr/bin/python3 -B ~/.gemini/config/skills/agy-codex-bridge/scripts/bridge.py doctor
```
看到 `"ready_without_ego": true` 就说明 **AGY ⇄ Codex** 已经可以开箱使用啦！

### 3. 直接用自然语言把会话连起来
打开你的项目，在 AGY 对话框直接说：
- **「帮我用 `agy-codex-bridge` 把当前项目和 Codex 链接起来，给它派一个测试排查任务并用 `--wait` 等结果」**
- **「通过桥接把这段改动发给绑定的 Codex 线程，让它做一轮检查并把结论带回来」**

如果同时想从 **DSH Desktop** 接入三端：
```bash
# 从 DSH 一次性建组并拉通 Codex（以及同目录已有 AGY 会话或 Ego 自动新建）
/usr/bin/python3 -B ~/.gemini/config/skills/agy-codex-bridge/scripts/bridge.py bootstrap \
  --project /abs/path/to/project \
  --dsh-session <当前DSH会话ID> \
  --reuse-existing
```
想要 DSH 侧栏快捷按钮和原生直投热插队，可继续查看 [dsh-plugin/README.md](dsh-plugin/README.md)。

### 4. （可选）加装“满血插件”
1. **Ego Lite 浏览器（免费推荐）**：前往 [https://lite.ego.app/](https://lite.ego.app/) 下载安装，并在里面登录一次 Antigravity Remote Control（`https://antigravity.google.com`），即可解锁 **Codex / DSH 隔空唤醒空闲 AGY 对话框** 的真·无人值守双向乒乓！
2. **Codex 防跨组 Hook（防串台保护）**：
   ```bash
   /usr/bin/python3 -B ~/.gemini/config/skills/agy-codex-bridge/scripts/install_codex_hook.py --install
   ```
   （自动备份原 `hooks.json`，支持 `--uninstall` 一键干净卸载）

---

## 详细图文教程与单元测试

推荐用浏览器打开离线单文件教程：
- [教程-AGY与Codex互相派活指南.html](教程-AGY与Codex互相派活指南.html)
- [教程-AGY与Codex互相派活指南.md](教程-AGY与Codex互相派活指南.md)

运行全部单元测试（零副作用，不会修改你的真实目录与配置文件）：
```bash
/usr/bin/python3 -B -m unittest discover -s tests -p 'test_*.py' -v
node --test dsh-plugin/test_dsh_plugin.mjs
```

---

<div align="center">
  <img src="assets/luzai-chibi-watermark.png" width="160" alt="鹿崽 Q 版小水印" />
  <br />
  <sub>
    <strong>♡ 鹿崽手作 · 桌面端全前端互通小作坊 ♡</strong><br />
    「小鹿摇摇尾巴把 AGY、Codex 和 DSH 的电线拧在一起啦~ 至于谁干什么活，完全听你的指挥哟✨」<br />
    好用记得给个 ⭐ Star，有问题欢迎随时提 Issue 投喂~
  </sub>
</div>
