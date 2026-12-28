# Turing Feeder 多实例（每实例独立容器 / Wine prefix / token 文件）

目标：让每个实例跑**自己的**官方 SDK 进程、自己的 Wine prefix 和自己的 `device-token.txt`，
而不是所有账号共用同一个单实例 token。每个进程只生成一个 token（`v3:...`），
输出目录互不共享。

## 目录

```
turing-feeder/
├── Dockerfile                 # 已把 multi/refresh-multi.sh 打进镜像
├── gen-token.cjs              # 调官方 SDK fetchDeviceToken（不变）
├── vendor/                    # node.exe + turing-sdk/（闭源依赖，已在 .gitignore）
└── multi/
    ├── refresh-multi.sh       # 多实例刷新脚本：按 INSTANCE_ID 写各自 OUTPUT_FILE
    ├── docker-compose.multi.yml
    └── tokens/<id>/device-token.txt   # 运行后生成，每实例一份
```

## 启动

```bash
cd turing-feeder
mkdir -p multi/tokens/{1,2,3}
docker compose -f multi/docker-compose.multi.yml up -d --build
docker compose -f multi/docker-compose.multi.yml logs -f
```

每个实例 180 秒刷新一次；容器内进程是 `/app/multi/refresh-multi.sh`，
`INSTANCE_ID` 1/2/3 各自输出到 `/turing-token/device-token.txt`（宿主机
`multi/tokens/<id>/device-token.txt`）。

## 验证隔离

```bash
# 三个容器名
docker ps --filter name=codebuddy-turing-feeder --format '{{.Names}} {{.Status}}'
# 每份 token 文件大小应在 1KB 量级且互不相同
for i in 1 2 3; do wc -c multi/tokens/$i/device-token.txt; done
# 三个进程各有一个独立 wineserver 运行（不是共享）
docker top codebuddy-turing-feeder-1 -eo args | grep -c wineserver || true
```

## 现实边界（实测结论，2026-12-28）

多容器隔离**能**做到：每容器独立 `/root/.wine`、独立 wineserver、独立 token 文件，
各容器 `MachineGuid` 可独立生成。但“模拟硬件信息/伪造设备指纹”这一半在 Wine 8.0 上受限：

- Wine 把 `HKLM\HARDWARE` 视为**易失注册表**，`system.reg` 里并不存该段；
  对该段的写入只在当前 wine 进程/会话内可见，进程退出后再查又回到内置模板值
  （实测 `SystemManufacturer` 写 `Apple Inc.` 后立刻查询仍是 `Alibaba Cloud`）。
- 同容器下 `MachineGuid`、`ProductId`、`ComputerName` 在 `reg add` 后能被另一进程读到，
  但这些字段是否真的进入 SDK 的设备画像，取决于闭源 `TuringShieldSDK.dll` 内部采集逻辑
  （它同时用 WMI 的 `Win32_ComputerSystemProduct` / `Win32_BaseBoard` / `Win32_DiskDrive` 等）。
- 盲目改注册表或伪造 token 字符串的风险比“每容器一个真实 token”高得多：上游会做
  多次一致性校验，单个字段不一致反而更容易被判异常。

所以这套东西的定位是：**每实例一个真实 SDK token + 独立运行时隔离**，
不是“骗过风控的黑产设备指纹”。如果平台按真实设备指纹封禁，这个方向拿不到你想要的效果。

## 回滚

```bash
docker compose -f multi/docker-compose.multi.yml down
```
单实例 `codebuddy-turing-feeder` 容器不受影响。Dockerfile 只是多拷贝了一个可执行脚本，
不改变原单实例行为。
