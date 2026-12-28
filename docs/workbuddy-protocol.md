# CodeBuddy CLI `2.192.0`（WorkBuddy）协议与指纹对齐参考

> 本文基于官方 `@tencent-ai/codebuddy-code` **`2.192.0`** 源码核对整理，仅聚焦协议请求头、端点矩阵、TuringShield 行为与升版检查清单，不包含任何私有业务实现或凭据。

## 1. 唯一出站身份：`CodeBuddy CLI`

| 维度 | 官方值 (`cli`) |
| --- | --- |
| **参考来源** | `@tencent-ai/codebuddy-code` `2.192.0` |
| **产品版本** | `2.192.0` |
| **`X-IDE-Type` / `X-IDE-Name`** | `CLI` |
| **`X-IDE-Version`** | `2.192.0` |
| **`X-Client-Product`** | `CodeBuddy`（全局一方请求统一携带） |
| **`X-Client-Platform`** | `linux` / `windows` / `macos`（全局一方请求统一携带，**含刷新接口，不再填 `cli`**） |
| **`X-Feature-Module`** | `cli_local`（Chat 必发） |
| **`X-Auth-Refresh-Source`** | `plugin` |
| **`TuringShieldSDK`（CN `109137` / Intl `400101`）** | 官方仅内置 `darwin`/`win32` 原生二进制（**无 Linux 版本**）；Linux 画像下不发 `X-Device-Token` 与 `X-Device-Token-Error`；注入实时真实 token 时须将平台画像对齐为 `windows`/`macos`；Win/Mac 加载失败时补 `X-Device-Token-Error: -100005` |
| **对话 `User-Agent`** | `CLI/2.192.0 CodeBuddy/2.192.0` |
| **认证 / 刷新 / 探测 `User-Agent`** | `CLI/2.192.0` |
| **禁止携带的 Web 污染头** | `Origin`、`Referer`、`X-Requested-With`、`sec-ch-ua*`、`Sec-Fetch-*`、`Upgrade-Insecure-Requests` |
| **请求体压缩 / 缓存** | `gzip` + `cache_retention: "long"` |
| **Node SDK 指纹头** | `x-stainless-*`（SDK `7.39.0`, Node `v22.21.1`） |

## 2. 端点矩阵

| 区域 | 默认上游 Base | `X-Domain` | 渠道号（CLI / WorkBuddy） |
| --- | --- | --- | --- |
| **CN（国内版）** | `https://copilot.tencent.com` | `copilot.tencent.com` | `109137` / `109144` |
| **Intl（国际版）** | `https://www.workbuddy.ai` | `www.workbuddy.ai` | `400101` / `400111` |

## 3. OAuth 与刷新全链路请求头

公共头：
- `Accept: application/json, text/plain, */*`
- `Accept-Language: zh-CN`
- `User-Agent: CLI/2.192.0`（认证/刷新均不带 `CodeBuddy/...` 后缀）
- 链路追踪头：`X-Trace-ID`、`traceparent`、`X-B3-TraceId`、`X-B3-SpanId`、`X-B3-Sampled: 1`、`b3`

| 阶段 | 方法与路径 | 关键请求头 |
| --- | --- | --- |
| 创建状态 | `POST /v2/plugin/auth/state?platform=CLI` | `Content-Type: application/json`、`X-Client-Version: 2.192.0`、`X-Client-Platform: linux\|windows\|macos`、`X-Client-Product: CodeBuddy`、**仅本白名单路径**发 `X-Device-Id`、`X-Channel-Device-Id`、`X-Device-Name`（URL 编码）、Win/Mac 图灵头（Linux 不发）、`X-No-Authorization/User-Id/Enterprise-Id/Department-Info/Tenant-Id: true` |
| 轮询换票 | `GET /v2/plugin/auth/token?state=<state>` | `X-Client-Version/Platform/Product`、Win/Mac 图灵头（Linux 不发）、**不发** `X-Device-Id`/`X-Channel-Device-Id`/`X-Device-Name`、`X-No-Authorization/User-Id/Enterprise-Id/Department-Info/Tenant-Id: true` |
| 拉取账号 | `GET /v2/plugin/login/account?state=<state>` | `Authorization: Bearer <accessToken>`、`X-Client-Version/Platform/Product`、**不发** `X-Device-Id`/`X-Channel-Device-Id`/`X-Device-Name` |
| 刷新令牌 | `POST /v2/plugin/auth/token/refresh` | `X-Refresh-Token`、`X-Auth-Refresh-Source: plugin`、`X-Client-Platform: linux\|windows\|macos`、`X-Client-Product: CodeBuddy`、`X-Client-Version: 2.192.0`、`X-IDE-Type/Name/Version: CLI/2.192.0`、Win/Mac 图灵头（Linux 不发）、**不发** `X-Device-Id`/`X-Channel-Device-Id`/`X-Device-Name` |

> **注**：`/billing/meter/get-user-resource-summary`、`/billing/meter/get-user-resource-free-packages`、`/v2/billing/meter/daily-checkin` 均**不在**官方 `2.192.0` CLI 真源码中；中转/反代端请勿定时轮询余额（运行时靠 `402/14018` 被动切号）。

## 4. 对话请求头与请求体特征

- 必备会话头族：`X-Conversation-ID`（带连字符 UUID）、`X-Conversation-Request-ID`（32 hex）、`X-Conversation-Message-ID`（32 hex）、`X-Root-Request-ID`（与 `X-Conversation-Request-ID` 相同）。
- 公共业务头：`X-Agent-Intent: craft`、`X-Agent-Purpose: conversation`、`X-Agent-Runtime: other`、`X-Agent-Core: agent-cli`、`X-Agent-Type: main`、`X-Feature-Module: cli_local`、`X-Client-Version: 2.192.0`、`X-Client-Platform: linux|windows|macos`、`X-Client-Product: CodeBuddy`、`X-Product: SaaS`、`X-Private-Data: false`（企业号为 `true`）。
- 图灵盾风险头：`Linux` 画像下官方无二进制，两头都不发；`Windows`/`macOS` 有独立 token 发 `X-Device-Token`，无 token 发 `X-Device-Token-Error: -100005`（**多账号慎用同一宿主机图灵 Token**）。
- Stainless SDK 头（wire 小写）：`x-stainless-lang: js`、`x-stainless-package-version: 7.39.0`、`x-stainless-os: Linux|Windows|MacOS`（与 `X-Client-Platform` 严格一致）、`x-stainless-arch: x64|arm64`、`x-stainless-runtime: node`、`x-stainless-runtime-version: v22.21.1`、`x-stainless-retry-count: 0`、`x-stainless-timeout: 1200`。
- 请求体：`JSON.stringify` 紧凑序列化 + `Content-Encoding: gzip`（同步带 `Accept-Encoding: gzip`）；缺失时补 `cache_retention: "long"`；`extra_vars.harnessMetadata` 为 `JSON.stringify` 后的字符串；剔除 `metadata`、`conversation_id`、`previous_response_id`。

## 5. 传输层与风控要点

- **禁止浏览器头注入与跨账号 Cookie 串联**：HTTP 客户端不要注入默认浏览器头，且跨账号请求必须丢弃 Cookie。
- **无代理直连推荐策略**：若没有独立代理池，建议启用**单号独占（同一时间仅活跃 1 个号）+ 切号冷却（建议 ≥60s）+ 会话粘性**。
- **退避与熔断**：`HTTP 429` 按 `Retry-After` 退避冷却；同一代理连续 2 次 `HTTP 403` 触发熔断隔离。
- **避免并发刷新**：同一个账号若在多处同时刷新 `refresh_token`，容易触发 `401 / 12153 refresh token revoked`。

## 6. TuringShield 实时供给与社区实测要点（2026-12）

- **容量与接口上限**：原生 Windows 桌面端产出的真实 `v3:` 令牌可达 **28–38 KB**；干净 macOS arm64 原生约 **1.2 KB**；Wine 容器约 **1.0–5.5 KB**（受容器内可采集字段影响）。建议消费端令牌上限至少留到 **128 KiB**（`131072 B`），推送接口 body 上限 **256 KiB**（`262144 B`）。
- **CN 新会话要求**：
  - 未携带真 `X-Device-Token` 的 CN 新 OAuth 会话，通常在首次对话后秒级～数分钟触发 `401 session_dead` / `12153 refresh token revoked`；事后补推令牌无法救活创建时无令牌且已触发死态的旧会话。
  - **未配置真令牌时，不要重登仍然健康的 CN 老会话。**
- **多账号隔离与同源边界**：
  - 优先使用按号目录（缺号不回退全局）或按 UID 推送，并确保变体与渠道号匹配（CN CLI `109137` / WorkBuddy `109144`，Intl `400101` / `400111`）。
  - 即使按号隔离且密文每次不同，同一物理机 / 同一 Wine 容器采集的硬件画像仍同源，单机承载的 CN 号数量须控制。
- **macOS 原生无 Wine 路线**（参考社区 `workbuddy2api-panel#447` / PR `#455`）：
  - 启动官方 `WorkBuddy.app`，向主进程发送 `SIGUSR1` 开启 `127.0.0.1:9229` Node Inspector，经 `Runtime.evaluate` 调用 `require.cache` 中已加载的 `/app.asar/main/turing-sdk.js` → `mod.i().fetchDeviceToken(...)`（仅内存推送，不落盘不入日志）。

## 7. 升版检查清单

1. 解包最新版 `@tencent-ai/codebuddy-code` npm 包，同步 `DEFAULT_IDE_VERSION`、`sdk`（`x-stainless-package-version`）、`node` 版本与 `X-Agent-*` / `gzip` 开关。
2. 核对 `/auth/state`、`/auth/token`、`/login/account`、`/refresh` 请求头变化，并复查 `vendor/turing/` 支持平台与 `DEFAULT_REFRESH_INTERVAL_MS`。
