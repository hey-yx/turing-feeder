# CodeBuddy CLI `2.192.0` 与 TuringShield 实测笔记（2026-12）

> 本文为脱敏后的技术验证记录，仅用于说明 `X-Device-Token` 在官方 CLI 中的实际行为、Wine Feeder 的画像特征与 A/B 存活测试结论。不包含任何账号标识、密钥、线上地址或闭源 SDK 文件。

## 1. 官方 CLI `2.192.0` 源码核实

基于 `@tencent-ai/codebuddy-code@2.192.0` 打包产物核对：

1. **Linux 下默认不发送图灵头**：
   - `vendor/turing/` 仅包含 `darwin-arm64`、`darwin-x64`、`win32-x64`，无 Linux 原生库。
   - `dist/codebuddy.js` 检测到 `unsupported-platform` 时直接跳过采集（`capture skipped`），不设置 `-100005` 错误码，`buildDeviceRiskHeaders` 返回空对象（**`X-Device-Token` 与 `X-Device-Token-Error` 均不发送**）。
   - 仅在 `win32`/`darwin` 上原生库加载失败时才会回落发送 `X-Device-Token-Error: -100005`。
2. **官方刷新周期为 5 分钟（300s）**：
   - `dist/turing-device-token-worker.js` 中 `DEFAULT_REFRESH_INTERVAL_MS = 5 * 60 * 1e3`。
   - `v3:` 令牌为密文，客户端侧无公开硬 TTL；建议配合 Feeder 默认 `REFRESH_INTERVAL_SECONDS=180` 刷新，上游消费端推送 `ttl_seconds` 设 `240`～`300` 即可。
3. **非 CLI 计费/签到接口**：
   - `get-user-resource-summary`、`get-user-resource-free-packages`、`daily-checkin`、`billing/meter` 在官方 `2.192.0` `dist/codebuddy.js` 中均为 **0 hits**。
   - 代理/中转端无需定时轮询余额接口，运行时依靠 `402/14018` 被动切号即可。

## 2. Wine 多路 Profile 画像特征对比

在同一容器内启用 `WINE_PROFILES=1,2` 时：

| 维度 | `profile 1` | `profile 2` | 是否同源 |
| --- | --- | --- | --- |
| **容器 `hostname`** | `<pod-name>` | `<pod-name>` | 相同 |
| **Windows `ComputerName`** | 派生自容器主机名 | 派生自容器主机名 | 相同 |
| **CPU / 内存** | 宿主机真实硬件 | 宿主机真实硬件 | 相同 |
| **Linux `/etc/machine-id`** | 若未生成则缺失 | 若未生成则缺失 | 相同 |
| **Wine `MachineGuid`** | 独立随机 UUID | 独立随机 UUID | **不同** |

要点：
- `WINE_PROFILES` 可以隔离每个 profile 的 Wine 注册表（包括 `MachineGuid`），但底层 CPU、内存、主机名依然共享宿主机。
- 实测容器环境下 Wine 产出的 CN `109137` 票据长度约 **1.0 KB**（明显小于原生 Windows 桌面端常见量级），多号场景建议控制单节点承载量，并避免在登录与对话之间切换平台画像（`windows` ↔ `macos`）。
- 建议将同一账号固定绑定到同一个 profile，避免跨 profile 漂移。

## 3. A/B 存活测试结论（脱敏）

测试条件：两个同批 `cli-clean-v4` 测试账号（CN 区域），对话阶段均通过同一 Wine Feeder profile 携带实时 `X-Device-Token`（`platform=windows`）：

| 组别 | OAuth 登录阶段是否带 `X-Device-Token` | 对话阶段 | 第 1 轮 | 第 2 轮 | 追加验证 |
| --- | --- | --- | --- | --- | --- |
| 对照组 | **否**（`linux` 画像） | `windows` + Feeder 票据 | `HTTP 200` | **~62s 后 `HTTP 401`**（`12153 refresh token revoked`） | — |
| 实验组 | **是**（`windows` + Feeder 票据） | `windows` + 同一 Feeder 票据 | `HTTP 200` | **~171s 后 `HTTP 200`** | >13 分钟跨多轮换票 + 6k 字长文本 3 轮缓存对话（命中率 ~95%），累计 **6/6 `HTTP 200`** |

结论：
- 仅在对话阶段补传 `X-Device-Token` 无法挽救创建时未带票据且已触发死态的新会话。
- 在 **OAuth 登录创建阶段**（`/auth/state` → `/auth/token`）携带真 `X-Device-Token` 并对齐平台画像（如 `windows` 版 CodeBuddy CLI `2.192.0`），后续对话、换票与长上下文 Prompt Cache 均可正常工作。

## 4. 建议的渐进式压测清单

1. **单号跨地域基线**：异地 IP 扫码登录 + 本地调用，确认首句、60s、15min 及长上下文均正常。
2. **双号串行**：同一 profile 下使用 2 个账号，错开调用（切换间隔 ≥60s），观察 24h 存活。
3. **连续授权阈值**：间隔数分钟连续让 3～5 个新号走同一 profile 扫码，出现批量 `12153` / `11140` 立即止损。
4. **双 profile 隔离对照**：按号固定分流到不同 `WINE_PROFILES`（并建议设置独立的桌面式 `ComputerName`），对比是否缓解关联。
5. **24h 长周期复测**：对存活账号在 6h / 24h 各执行短/长对话各一轮。
