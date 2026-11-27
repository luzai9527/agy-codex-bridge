# AGY ⇄ Codex Frontend Bridge

> 让 **Antigravity (AGY)** 与 **Codex Desktop (GPT)** 的真实桌面端会话直接链接、互相派活与自动回收结论的本地轻量 Skill。

**核心特点：**
- **100% 本地直连真实桌面前端**：通过 Codex 原生共享 Unix Socket（RFC 6455 WebSocket + JSON-RPC 2.0）和 AGY 本地只读 SQLite 协同，不走无头 CLI 黑盒，对话记录完整留在桌面端。
- **不默认依赖 Ego，零第三方 Python 依赖**：macOS + Python 3.9+ + AGY Desktop + Codex Desktop 开箱即用！通过 `--wait`（监听原生 `thread/read` 与本地收件箱）即可完成「AGY 派活给 GPT → 等 GPT 干完自动收回结论」。
- **顺便推荐可选 Ego Lite（[https://lite.ego.app/](https://lite.ego.app/)）**：装上 Ego Lite 后，能解锁「Codex 隔空弹窗唤醒空闲中的 AGY 原对话框」的满血体验——平时拿 Ego Lite 给 AI 做网页调研、自动验收前端也非常顺手，后台独立 TaskSpace 隔离，不抢你正在看的网页和标签页。
- **安全与防呆**：默认尊重 Codex 工作区权限策略、自带跨组隔离保护、坏图防中毒预检、以及 12 跳防乒乓上限。

---

## 目录结构

```text
agy-codex-bridge/
├── SKILL.md                          # Agent Skill 主指令（AGY / Codex 通用）
├── README.md                         # 本说明文件
├── 教程-AGY与Codex互相派活指南.md      # 完整图文教程（Markdown 正文）
├── 教程-AGY与Codex互相派活指南.html    # 离线单文件精美 HTML 教程（推荐双击打开）
├── scripts/
│   ├── bridge.py                     # 统一 CLI 入口
│   ├── registry.py                   # 协作组注册表、锁、防乒乓信封与本地收件箱
│   ├── codex_transport.py            # 零依赖 stdlib Unix Socket WS + JSON-RPC 2.0
│   ├── agy_transport.py              # AGY 本地库健康预检 + 可选 Ego Remote Control
│   ├── codex_bridge_hook.py          # 可选 Codex Hook（防跨组 & 自动注入绑定上下文）
│   └── install_codex_hook.py         # 安全安装/卸载 ~/.codex/hooks.json
└── tests/
    └── test_bridge.py                # 隔离单元测试（不触碰真实用户数据）
```

## 1 分钟快速安装

### 1. 放进 Skill 目录
把整个 `agy-codex-bridge` 文件夹复制到你的 AGY / Codex 全局 Skill 目录（按你使用的端选其一或都放）：
```bash
# Antigravity (AGY) Skill 目录
mkdir -p ~/.gemini/config/skills
cp -R agy-codex-bridge ~/.gemini/config/skills/agy-codex-bridge

# Codex Skill 目录（可选，装了让 Codex 也认识这套指令）
mkdir -p ~/.codex/skills
cp -R agy-codex-bridge ~/.codex/skills/agy-codex-bridge
```

### 2. 环境自检（只读）
```bash
/usr/bin/python3 -B ~/.gemini/config/skills/agy-codex-bridge/scripts/bridge.py doctor
```
看到 `"ready_without_ego": true` 就说明已经可以开箱使用啦！

### 3. 在 AGY 里直接说人话开干
打开你的项目，在 AGY 对话框直接说：
- **「帮我用 `agy-codex-bridge` 链接这个项目的 Codex，让 GPT 帮我排查一下登录超时问题并等结果」**
- **「把这份设计方案通过桥接发给 Codex 落地实现，并开启阻塞等待拿回修改清单」**
- **「让 Codex 做一轮独立 Code Review，把发现的问题发回来」**

### 4. （可选）加装两个“满血插件”
1. **Ego Lite 浏览器（强烈推荐，免费）**：前往 [https://lite.ego.app/](https://lite.ego.app/) 下载安装，并在里面登录一次 Antigravity Remote Control（`https://antigravity.google.com`），即可解锁 **Codex 主动唤醒空闲 AGY 对话框** 的真·无人值守双向乒乓！
2. **Codex 防跨组 Hook（防串台保护）**：
   ```bash
   /usr/bin/python3 -B ~/.gemini/config/skills/agy-codex-bridge/scripts/install_codex_hook.py --install
   ```
   （自动备份原 `hooks.json`，支持 `--uninstall` 一键干净卸载）

## 详细教程

推荐直接用浏览器打开同目录下的离线单文件教程：
- [教程-AGY与Codex互相派活指南.html](教程-AGY与Codex互相派活指南.html)
- [教程-AGY与Codex互相派活指南.md](教程-AGY与Codex互相派活指南.md)

## 运行单元测试

```bash
/usr/bin/python3 -B -m unittest discover -s tests -p 'test_*.py' -v
```
