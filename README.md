# turing-feeder

**简体中文** | [English](README.en.md) | [Русский](README.ru.md)

基于 Docker + Wine64 的独立 `X-Device-Token`（`v3:...`）定时刷新服务，从 `workbuddy2api-pure`（原 `codebuddy-cli-proxy`）拆分而来。

本仓库**不包含**任何闭源 SDK、`node.exe` 或 Wine 运行时资产，也不会伪造假 token；运行时需自行挂载官方 `win32-x64` SDK。

## 目录结构

```text
turing-feeder/
├── Dockerfile                    # debian:bookworm-slim + wine64 + python3
├── gen-token.cjs                 # 调用官方 TuringShield SDK 生成 token（单行 v3:...）
├── refresh.sh                    # 主刷新循环（支持单路 / 多路 WINEPREFIX + 可选内置 HTTP 服务）
├── http_server.py                # 零依赖多路 HTTP 服务（/health, /tokens, /token, /token/<profile>）
├── docker-compose.yml            # 单路文件输出模式
├── docker-compose.http-multi.yml # 单容器多路 HTTP 输出模式
├── .env.example                  # 环境变量模板
├── multi/
│   ├── docker-compose.multi.yml  # 多容器隔离模式
│   ├── refresh-multi.sh          # 多容器刷新脚本
│   └── README.md                 # 多容器隔离说明与实测边界
└── scripts/
    └── generate.cjs              # 外部 Mac/Windows 直跑脚本（支持 --out / --push）
```

## 1. 准备闭源依赖

将以下文件放到 `./vendor/`（已在 `.gitignore` 中忽略，切勿提交到仓库）：

- `./vendor/node.exe`：Windows x64 版 Node.js `v22.21.1`
- `./vendor/turing-sdk/`：官方 `@tencent-ai/codebuddy-code` 中的 `vendor/turing/win32-x64/` 目录（含 `turing_sdk.node` 与 `TuringShieldSDK.dll`）

## 2. 运行模式

### 模式 A：单路文件输出

```bash
mkdir -p ./turing-token ./vendor
docker compose up -d --build
docker logs -f turing-feeder
```

每 **300 秒**原子写入 `./turing-token/device-token.txt`（通过临时文件 + `mv -f`，建议消费方挂载整个目录而不是单文件，避免 inode 脱钩）。

### 模式 B：单容器多路 HTTP 服务

```bash
cp .env.example .env
# 编辑 .env 设置 FEEDER_API_KEY
mkdir -p ./turing-token ./wine-profiles ./vendor
FEEDER_API_KEY=你的随机密钥 docker compose -f docker-compose.http-multi.yml up -d --build
```

默认监听 `127.0.0.1:18790`（公网建议前置 Nginx/OpenResty HTTPS 反代）：

- `GET /health`：健康检查与各路就绪状态（免鉴权，不含 token 原文）
- `GET /tokens`：各路状态列表（需鉴权，不含 token 原文）
- `GET /report`：硬件与 Wine 分区隔离性自检报告（需鉴权，支持 `?format=json|md`、`?probe_ip=1`，不含 token 原文）
- `GET /token`：默认或第一路 token（需鉴权）
- `GET /token/<profile>`：指定 profile 的 token（需鉴权，追加 `?format=text` 返回纯文本）

也可直接运行 CLI 生成或对比多份报告：

```bash
python3 hardware_report.py --format md --probe-ip
python3 hardware_report.py --compare report-a.json report-b.json --format md
```

鉴权支持以下任一请求头：

- `Authorization: Bearer <FEEDER_API_KEY>`
- `X-Feeder-Key: <FEEDER_API_KEY>`

### 模式 C：多容器隔离

参见 [multi/README.md](./multi/README.md)。

### 模式 D：外部 Mac / Windows 直跑或远程推送

```bash
node scripts/generate.cjs \
  --sdk /path/to/turing-sdk \
  --client cli \
  --out ./device-token.txt

# 或推送到网关管理接口
node scripts/generate.cjs \
  --sdk /path/to/turing-sdk \
  --push http://<host>:20600 \
  --api-key <key>
```

支持的 `--client` 预设：`cli`（默认，CN `109137`）、`workbuddy`（CN `109144`）、`vscode`（CN `109137`）。

## 3. 主要环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `REFRESH_INTERVAL_SECONDS` | `300` | 刷新间隔（秒） |
| `TURING_CHANNEL_ID` | `109137` | SDK 渠道号 |
| `VENDOR_DIR` | `/opt/turing-vendor` | `node.exe` 与 `turing-sdk/` 挂载目录 |
| `OUTPUT_DIR` | `/turing-token` | token 输出根目录 |
| `OUTPUT_FILE` | `$OUTPUT_DIR/device-token.txt` | 单路模式输出文件路径 |
| `WINE_PROFILES` | 空 | 逗号分隔的 profile 列表，设置后启用多路模式 |
| `WINE_PROFILES_DIR` | `/wine-profiles` | 多路模式下的 `WINEPREFIX` 根目录 |
| `FEEDER_AUTO_PROFILES` | `0` | 设为 `1` 后接受任意 profile 名（管理台下发的 `sim-…` 动态 profile），首次访问自动创建独立前缀；启动时还会扫描 `WINE_PROFILES_DIR` 下已有的 `sim-*` 前缀 |
| `FEEDER_HTTP_PORT` | 空 | 设置后启动内置 `http_server.py` |
| `FEEDER_HTTP_HOST` | `0.0.0.0` | HTTP 服务监听地址 |
| `FEEDER_API_KEY` | 空 | HTTP 接口鉴权密钥 |

## 4. 风险提醒

- 已经因无 token 或风控被吊销的账号，仅补填 token 不会自动恢复，需带真实 `X-Device-Token` 重新登录。
- 同一台机器跑同一 SDK 生成的仍是同一底层设备画像；大规模多号请按组隔离部署。
- 不要在日志或公共仓库中泄露 `device-token.txt` 原文、`FEEDER_API_KEY` 或闭源 `vendor/` 文件。

## 5. 延伸阅读

- [docs/workbuddy-protocol.md](docs/workbuddy-protocol.md)：CodeBuddy CLI `2.192.0`（WorkBuddy）协议、请求头白名单与 TuringShield 规范参考。
- [docs/ab-test-and-cli-notes.md](docs/ab-test-and-cli-notes.md)：CodeBuddy CLI `2.192.0` 源码核实、Wine 多路画像特征、A/B 锁路存活测试结论与运行红线（已脱敏）。
