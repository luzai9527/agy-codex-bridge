# Optional DSH Desktop Plugin (`tri-bridge-bootstrap`)

如果你想把 **DeepSeek Harness (DSH Desktop 0.2.2+)** 也接入同一套前端协作链，让 DSH 一键拉起并直连 **Codex Desktop** 与 **Antigravity (AGY)**，可以选装本插件。

> **说明：** 如果你只用 **AGY ⇄ Codex** 双端互派，完全不需要安装本插件；`bridge.py` 主技能开箱即用。本插件只负责打通 **DSH ⇄ Codex / AGY** 的通道与快捷按钮，怎么分工派活完全由你自己决定。

---

## 提供什么能力

1. **DSH 界面快捷入口**：在工作区/会话菜单与侧栏提供「新增三端项目」「新建三端联调会话」「补齐并绑定 Codex + AGY」入口（底层调用 `scripts/bridge.py bootstrap`）。
2. **上下文绑定注入**：已绑定的 DSH 会话（及其子代理）自动获知当前 `group_id` 与直发命令，避免错发到其他项目组。
3. **本机回环直连投递（Native Host Relay）**：Codex / AGY 执行 `bridge.py send <group_id> --to dsh` 时，经本机回环 HTTP（`127.0.0.1:19387/api/tri-bridge-bootstrap/relay`）直接投递给正在运行或休眠的 DSH 原会话；若插件未装或 DSH 未启动，`bridge.py` 也会自动降级到本地收件箱，不会报错中断。

---

## 安装方法（DSH Desktop 0.2.2+）

1. 先确保 `agy-codex-bridge` 已经安装（建议放在 `~/.gemini/config/skills/agy-codex-bridge`）。
2. 如果你通过环境变量自定义了脚本路径或数据目录，可按需设置：
   - `TRI_BRIDGE_SCRIPT`：指向 `.../agy-codex-bridge/scripts/bridge.py`（未设置时默认先找插件上级目录 `../scripts/bridge.py`，再找 `~/.gemini/config/skills/agy-codex-bridge/scripts/bridge.py`）
   - `AGY_CODEX_BRIDGE_HOME`：状态注册表目录，默认 `~/.local/share/agy-codex-bridge`
3. 将 `dsh-plugin/` 作为 DSH 本地 Cordis 插件加载（或在你的 DSH 扩展配置中引入 `tri-bridge-bootstrap`）。
4. 重启 DSH Desktop 后，执行自检确认 `ready_with_dsh_relay`：
   ```bash
   /usr/bin/python3 -B ~/.gemini/config/skills/agy-codex-bridge/scripts/bridge.py doctor
   ```

---

## 无插件也能用吗？

可以！即使不装本插件，在任意终端或 DSH 里直接调用 CLI 也一样能拉通：

```bash
# 从 DSH 命令行一键建组并绑定 Codex（以及可选 AGY）
/usr/bin/python3 -B scripts/bridge.py bootstrap \
  --project /abs/path/to/project \
  --dsh-session <当前DSH会话ID> \
  --reuse-existing

# DSH 直接给 Codex 派活并阻塞等结果
/usr/bin/python3 -B scripts/bridge.py send auto --from dsh --to codex --hop 1 --wait --message "请帮忙做一次 Review"
```

当插件未启用时，`--to dsh` 的回传消息会自动写入 `~/.local/share/agy-codex-bridge/inbox/<group_id>/`，可用 `bridge.py inbox <group_id> --for-role dsh --unread --mark-read` 读取。

---

## 运行插件单元测试

```bash
node --test dsh-plugin/test_dsh_plugin.mjs
```
