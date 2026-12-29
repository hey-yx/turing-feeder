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
- **多节点 × 多路并发实践**：生产环境已从早期单容器 2 路扩展为**多节点 × 每节点 5 路独立 Wine Profile**，为新节点配置桌面式 `ComputerName`，并在消费端按宿主机交错轮询分发（避免连续新号堆在同一宿主机或同一通道）。
- **严格锁路原则**：同一账号从登录创建到后续聊天与刷新，必须严格绑定到同一个 profile；**显式绑定的通道不可用时直接报错，严禁漂移到其他通道或默认通道**。

## 3. A/B 存活与锁路实测结论（脱敏）

测试条件：同批 `cli-clean-v4` 测试账号（CN 区域），全程采用 `windows` 平台画像配合 Wine Feeder 实时 `X-Device-Token`：

| 组别 | OAuth 登录阶段 | 对话阶段通道 | 第 1 轮 | 第 2 轮 | 追加验证 / 结果 |
| --- | --- | --- | --- | --- | --- |
| 对照组（无票据新号） | **否**（`linux` 画像） | `windows` + Feeder 票据 | `HTTP 200` | **~62s 后 `HTTP 401`**（`12153 refresh token revoked`） | ❌ 秒死 |
| 实验组（带票据新号） | **是**（`windows` + profile A） | 同一 profile A | `HTTP 200` | **~171s 后 `HTTP 200`** | ✅ >13 分钟换票 + 6k 字长文本 3 轮缓存对话（命中率 ~95%）+ 过夜复测（距首轮 ~15.9h / 静置 ~13.0h）短对话 `HTTP 200`，累计 **7/7 `HTTP 200`** |
| 跨宿主机换路组 | **是**（节点 1 / profile A） | **节点 2 / profile B**（不同宿主机与 IP） | `HTTP 200` | **~88s 后 `HTTP 401`**（`12153 refresh token revoked`） | ❌ 秒死 |
| 同容器换路组 | **是**（节点 2 / profile C） | **同容器 profile D**（不同 `MachineGuid`） | `HTTP 200` | **~92s 后 `HTTP 401`**（`12153 refresh token revoked`） | ❌ 秒死 |
| 异地新号 + 固定原通道 | **是**（异地扫码 / profile E） | **严格绑死原 profile E** | `HTTP 200` | **5min 后 `HTTP 200`** | ✅ 7.5 分钟内连续 **22 轮真实问答 22/22 `HTTP 200`**（随机间隔 15–25s，零 `401`/`12153`/`11140`/`429`），累计 **24/24 成功** |

核心结论：
- 仅在对话阶段补传 `X-Device-Token` 无法挽救创建时未带票据且已触发死态的新会话。
- 在 **OAuth 登录创建阶段**（`/auth/state` → `/auth/token`）携带真 `X-Device-Token` 并对齐平台画像（如 `windows` 版 CodeBuddy CLI `2.192.0`），后续对话、换票与长上下文 Prompt Cache 均可正常工作。
- **跨宿主机换路（88s）和同容器换 Profile（92s）都会快速触发 `12153` 秒死**。必须从登录到聊天刷新**全程严格绑死完全同一路 `X-Device-Token`（同一个 Profile / `MachineGuid`）**，并在通道不可用时直接报错，禁止漂移。
- 同一容器内的多个独立 Wine Profile 各自绑死各自账号时，可同时稳定存活；高频问答实测表明“1 小时内调用过 20 次必掉”并非普遍硬上限。

## 4. 后续测试与运行规范

> **运行红线：严禁同票据 / 同通道短时间内多号连续授权。**
> 已彻底废除“连续让 3～5 个新号走同一 profile 扫码”的压测项，禁止将多个新号集中打到同一 `X-Device-Token` 通道或同一宿主机节点，防止触发批量 `12153` / `11140` 连坐。

| 项目 | 当前状态 | 说明 / 观察点 |
| --- | --- | --- |
| **单号跨地域基线** | 保留 | 异地 IP 扫码登录 + 固定原通道调用，确认首句、60s、15min 及长上下文均正常。 |
| **双号串行** | 已取消人工单测 | 生产端已全面切为多节点跨宿主机交错轮询，不再人为锁单通道串行测试，改为生产流长期观察。 |
| **同票据多号连续授权** | **已废除 · 严禁执行** | 列为运行红线，严禁在同一通道连续授权多号摸阈值。 |
| **多节点 × 多路并发隔离观察** | 运行中 | 多节点 × 每节点 5 路独立 Profile + 按宿主机交错轮询 + 持久化游标；定期通过 `/report` 检查宿主机指纹碰撞与长期存活率。 |
| **24h 长周期复测** | 进行中（已过夜） | 实验组已确认过夜（~15.9h / 静置 ~13.0h）短对话 `HTTP 200` 存活；满 24h 可再补 1 轮短/长对话收口。 |
