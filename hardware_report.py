#!/usr/bin/env python3
"""Zero-dependency hardware & Wine profile diagnostic report for turing-feeder.

Collects container/host hardware attributes and per-WINEPREFIX registry values
(never exposing raw X-Device-Token or FEEDER_API_KEY), computes SHA-256
fingerprint hashes, and generates structured JSON or Markdown isolation reports.

CLI examples:
  python3 hardware_report.py --format md
  python3 hardware_report.py --format json --probe-ip
  python3 hardware_report.py --format md --probe-wmic
  python3 hardware_report.py --compare report-a.json report-b.json --format md
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request

MAX_TOKEN_BYTES = 131072
PROFILE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
REG_SECTION_RE = re.compile(r"^\[([^\]]+)\]")
REG_KV_RE = re.compile(r'^"([^"]+)"="((?:\\.|[^"\\])*)"')


def _read_text(path: str, limit: int = 8192) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read(limit).strip()
    except OSError:
        return ""


def _unescape_reg(val: str) -> str:
    return val.replace("\\\\", "\\").replace('\\"', '"').strip()


def _parse_reg_values(path: str, wanted: dict[str, list[str]]) -> dict[str, str]:
    """Extract specific key-value pairs from a Wine .reg file safely.

    wanted maps lowercase section suffix (e.g. 'microsoft\\\\cryptography')
    to a list of value names (case-insensitive match).
    """
    out: dict[str, str] = {}
    if not os.path.isfile(path):
        return out
    wanted_norm = {
        sec.lower(): {k.lower(): k for k in keys}
        for sec, keys in wanted.items()
    }
    current_sec = ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line_s = line.strip()
                if not line_s:
                    continue
                if line_s.startswith("["):
                    m = REG_SECTION_RE.match(line_s)
                    if m:
                        sec_raw = m.group(1).strip().lower()
                        # Wine sections look like [Software\\Microsoft\\Cryptography] 123456
                        current_sec = sec_raw.split("]")[0].strip()
                    else:
                        current_sec = ""
                    continue
                if not current_sec or not line_s.startswith('"'):
                    continue
                matched_keys = wanted_norm.get(current_sec)
                if not matched_keys:
                    continue
                kv = REG_KV_RE.match(line_s)
                if not kv:
                    continue
                key_low = kv.group(1).lower()
                if key_low in matched_keys:
                    out[f"{current_sec}:{matched_keys[key_low]}"] = _unescape_reg(kv.group(2))
    except OSError:
        pass
    return out


def _probe_public_ip(timeout: float = 4.0) -> str:
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip"):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "turing-feeder-report/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                ip = resp.read(128).decode("utf-8", errors="replace").strip()
                if ip and len(ip) <= 64 and "\n" not in ip:
                    return ip
        except Exception:
            continue
    return ""


def _parse_cpuinfo() -> dict:
    txt = _read_text("/proc/cpuinfo", limit=262144)
    model = ""
    cores = 0
    if txt:
        for line in txt.splitlines():
            if line.startswith("processor"):
                cores += 1
            elif not model and (line.startswith("model name") or line.startswith("Hardware")):
                parts = line.split(":", 1)
                if len(parts) == 2:
                    model = parts[1].strip()
    if cores == 0:
        cores = os.cpu_count() or 0
    if not model:
        model = platform.processor() or platform.machine()
    return {
        "model": model,
        "logicalCores": cores,
    }


def _parse_meminfo() -> dict:
    txt = _read_text("/proc/meminfo", limit=16384)
    total_kb = 0
    if txt:
        for line in txt.splitlines():
            if line.startswith("MemTotal:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    total_kb = int(parts[1])
                break
    return {
        "totalKb": total_kb,
        "totalGb": round(total_kb / (1024 * 1024), 2) if total_kb else 0.0,
    }


def _parse_dmi() -> dict:
    dmi_dir = "/sys/class/dmi/id"
    fields = {
        "sysVendor": "sys_vendor",
        "productName": "product_name",
        "productUuid": "product_uuid",
        "boardVendor": "board_vendor",
        "boardName": "board_name",
    }
    out = {}
    for out_k, fname in fields.items():
        val = _read_text(os.path.join(dmi_dir, fname), limit=256)
        if val:
            out[out_k] = val
    return out


def _parse_container_info() -> dict:
    is_docker = os.path.exists("/.dockerenv")
    is_podman = os.path.exists("/run/.containerenv")
    cgroup_max_cpu = _read_text("/sys/fs/cgroup/cpu.max", limit=128)
    cgroup_max_mem = _read_text("/sys/fs/cgroup/memory.max", limit=128)
    if not cgroup_max_cpu:
        quota = _read_text("/sys/fs/cgroup/cpu/cpu.cfs_quota_us", limit=64)
        period = _read_text("/sys/fs/cgroup/cpu/cpu.cfs_period_us", limit=64)
        if quota and period and quota != "-1":
            cgroup_max_cpu = f"{quota} {period}"
    if not cgroup_max_mem:
        mem_lim = _read_text("/sys/fs/cgroup/memory/memory.limit_in_bytes", limit=64)
        if mem_lim:
            cgroup_max_mem = mem_lim
    return {
        "inContainer": bool(is_docker or is_podman or os.environ.get("KUBERNETES_SERVICE_HOST")),
        "kubernetes": bool(os.environ.get("KUBERNETES_SERVICE_HOST")),
        "cpuLimitRaw": cgroup_max_cpu,
        "memoryLimitRaw": cgroup_max_mem,
    }


def _short_hash(payload: dict) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _mask_token(tok: str) -> str:
    if not tok:
        return ""
    if len(tok) <= 12:
        return tok[:3] + "…"
    return f"{tok[:6]}…{tok[-4:]}"


def _token_status(path: str) -> dict:
    try:
        st = os.stat(path)
    except OSError as exc:
        return {"ready": False, "length": 0, "updatedAt": 0, "masked": "", "error": str(exc)[:80]}
    if st.st_size == 0:
        return {"ready": False, "length": 0, "updatedAt": int(st.st_mtime), "masked": "", "error": "empty"}
    if st.st_size > MAX_TOKEN_BYTES + 64:
        return {"ready": False, "length": st.st_size, "updatedAt": int(st.st_mtime), "masked": "", "error": "too_large"}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            tok = fh.read().strip()
    except OSError as exc:
        return {"ready": False, "length": 0, "updatedAt": int(st.st_mtime), "masked": "", "error": str(exc)[:80]}
    return {
        "ready": bool(tok),
        "length": len(tok),
        "updatedAt": int(st.st_mtime),
        "masked": _mask_token(tok),
        "error": "" if tok else "empty",
    }


def collect_host_info(probe_ip: bool = False) -> dict:
    uname = platform.uname()
    cpu = _parse_cpuinfo()
    mem = _parse_meminfo()
    machine_id = _read_text("/etc/machine-id", limit=128) or _read_text("/var/lib/dbus/machine-id", limit=128)
    dmi = _parse_dmi()
    container = _parse_container_info()
    pub_ip = _probe_public_ip() if probe_ip else ""

    host_fp_input = {
        "hostname": socket.gethostname(),
        "machine": uname.machine,
        "cpuModel": cpu["model"],
        "cpuCores": cpu["logicalCores"],
        "memTotalKb": mem["totalKb"],
        "machineId": machine_id,
        "dmi": dmi,
        "publicIp": pub_ip,
    }
    return {
        "hostname": socket.gethostname(),
        "os": uname.system,
        "kernel": uname.release,
        "arch": uname.machine,
        "cpu": cpu,
        "memory": mem,
        "machineId": machine_id,
        "machineIdPresent": bool(machine_id),
        "dmi": dmi,
        "container": container,
        "publicIp": pub_ip,
        "hostFingerprintHash": _short_hash(host_fp_input),
    }


WMIC_QUERIES = (
    ("Win32_ComputerSystemProduct", ("Vendor", "Name", "IdentifyingNumber", "UUID")),
    ("Win32_BIOS", ("Manufacturer", "SMBIOSBIOSVersion", "SerialNumber")),
    ("Win32_BaseBoard", ("Manufacturer", "Product", "SerialNumber")),
    ("Win32_DiskDrive", ("Model", "SerialNumber", "InterfaceType")),
)


def _find_wine_bin() -> str:
    env_bin = os.environ.get("WINE_BIN", "").strip()
    if env_bin:
        return env_bin
    for cand in ("wine64", "wine"):
        found = shutil.which(cand)
        if found:
            return found
    return "/usr/lib/wine/wine64" if os.path.exists("/usr/lib/wine/wine64") else ""


def _parse_wmic_list(stdout: str) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    cur: dict[str, str] = {}
    for raw_line in stdout.splitlines():
        line = raw_line.replace("\r", "").strip()
        if not line:
            if cur:
                items.append(cur)
                cur = {}
            continue
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k:
            cur[k] = v
    if cur:
        items.append(cur)
    return items


def _probe_wmic(prefix_dir: str, timeout: float = 12.0) -> dict:
    wine_bin = _find_wine_bin()
    if not wine_bin:
        return {"ok": False, "error": "wine binary not found", "classes": {}}
    if not os.path.isdir(prefix_dir):
        return {"ok": False, "error": "wine prefix not found", "classes": {}}
    env = dict(os.environ)
    env["WINEPREFIX"] = prefix_dir
    env["WINEDEBUG"] = "-all"
    classes: dict[str, list[dict[str, str]] | dict] = {}
    errors: list[str] = []
    for cls_name, fields in WMIC_QUERIES:
        cmd = [wine_bin, "wmic", "path", cls_name, "get", ",".join(fields), "/format:list"]
        try:
            proc = subprocess.run(
                cmd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
            )
            txt = proc.stdout.decode("utf-8", errors="replace")
            rows = _parse_wmic_list(txt)
            classes[cls_name] = rows
            if proc.returncode != 0 and not rows:
                errors.append(f"{cls_name}: rc={proc.returncode}")
        except subprocess.TimeoutExpired:
            classes[cls_name] = []
            errors.append(f"{cls_name}: timeout")
        except Exception as exc:
            classes[cls_name] = []
            errors.append(f"{cls_name}: {str(exc)[:60]}")
    return {
        "ok": any(bool(v) for v in classes.values()),
        "error": "; ".join(errors)[:200],
        "classes": classes,
    }


def collect_wine_profile(
    name: str,
    prefix_dir: str,
    token_file: str,
    host_hash: str,
    probe_wmic: bool = False,
) -> dict:
    sys_reg = os.path.join(prefix_dir, "system.reg")
    user_reg = os.path.join(prefix_dir, "user.reg")
    kernel32 = os.path.join(prefix_dir, "drive_c", "windows", "system32", "kernel32.dll")

    sys_vals = _parse_reg_values(
        sys_reg,
        {
            r"software\\microsoft\\cryptography": ["MachineGuid"],
            r"software\\microsoft\\windows nt\\currentversion": ["ProductId", "ProductName", "RegisteredOwner"],
            r"system\\currentcontrolset\\control\\computername\\activecomputername": ["ComputerName"],
            r"system\\currentcontrolset\\control\\computername\\computername": ["ComputerName"],
        },
    )
    user_vals = _parse_reg_values(
        user_reg,
        {
            r"software\\wine": ["Version"],
        },
    )

    machine_guid = sys_vals.get(r"software\\microsoft\\cryptography:MachineGuid", "")
    product_id = sys_vals.get(r"software\\microsoft\\windows nt\\currentversion:ProductId", "")
    product_name = sys_vals.get(r"software\\microsoft\\windows nt\\currentversion:ProductName", "")
    registered_owner = sys_vals.get(r"software\\microsoft\\windows nt\\currentversion:RegisteredOwner", "")
    computer_name = (
        sys_vals.get(r"system\\currentcontrolset\\control\\computername\\activecomputername:ComputerName", "")
        or sys_vals.get(r"system\\currentcontrolset\\control\\computername\\computername:ComputerName", "")
    )
    wine_version = user_vals.get(r"software\\wine:Version", "")
    tok_info = _token_status(token_file)

    fp_hash = _short_hash(
        {
            "hostFingerprintHash": host_hash,
            "machineGuid": machine_guid,
            "productId": product_id,
            "computerName": computer_name,
            "wineVersion": wine_version,
        }
    )

    wmic_info = _probe_wmic(prefix_dir) if (probe_wmic and os.path.isfile(sys_reg)) else None

    out = {
        "name": name,
        "prefixDir": prefix_dir,
        "initialized": bool(os.path.isfile(kernel32) or os.path.isfile(sys_reg)),
        "machineGuid": machine_guid,
        "productId": product_id,
        "productName": product_name,
        "registeredOwner": registered_owner,
        "computerName": computer_name,
        "wineVersion": wine_version,
        "token": tok_info,
        "fingerprintHash": fp_hash,
    }
    if wmic_info is not None:
        out["wmic"] = wmic_info
    return out


def _distinct_summary(values: list[str]) -> dict:
    clean = [v for v in values if v]
    uniq = sorted(set(clean))
    return {
        "populated": len(clean),
        "total": len(values),
        "uniqueCount": len(uniq),
        "allIdentical": len(clean) >= 2 and len(uniq) == 1,
        "allUnique": len(clean) >= 2 and len(uniq) == len(clean),
    }


def analyze_isolation(host: dict, profiles: list[dict]) -> dict:
    shared_fields = ["hostname", "cpuModel", "memTotalKb", "machineId"]
    if host.get("dmi"):
        shared_fields.append("dmi")
    if host.get("publicIp"):
        shared_fields.append("publicIp")

    if len(profiles) <= 1:
        return {
            "profileCount": len(profiles),
            "sharedHostFields": shared_fields,
            "machineGuid": _distinct_summary([p.get("machineGuid", "") for p in profiles]),
            "productId": _distinct_summary([p.get("productId", "") for p in profiles]),
            "computerName": _distinct_summary([p.get("computerName", "") for p in profiles]),
            "fingerprintHash": _distinct_summary([p.get("fingerprintHash", "") for p in profiles]),
            "isolationLevel": "single",
            "summary": "当前为单路模式；如需降低多账号关联风险，建议拆分为多实例或跨云/跨地区部署。",
            "recommendations": [
                "配置多个独立实例或不同云厂商/地区节点，分散出口 IP 与 hostname。",
                "定期拉取 /report 对比跨实例的 hostFingerprintHash 与 CPU/内存/MachineGuid 差异。",
            ],
        }

    mg = _distinct_summary([p.get("machineGuid", "") for p in profiles])
    pid = _distinct_summary([p.get("productId", "") for p in profiles])
    cn = _distinct_summary([p.get("computerName", "") for p in profiles])
    fp = _distinct_summary([p.get("fingerprintHash", "") for p in profiles])

    recs = []
    if cn["allIdentical"]:
        recs.append("各分区 ComputerName 完全相同（通常直接继承容器 hostname），建议按实例隔离或避免暴露容器前缀。")
    if mg["allIdentical"]:
        recs.append("检测到多个分区 MachineGuid 相同！请检查是否误共用了同一个 WINEPREFIX。")
    elif not mg["allUnique"] and mg["populated"] >= 2:
        recs.append("部分分区 MachineGuid 重复，建议重新初始化冲突分区的 WINEPREFIX。")
    recs.append("同容器多 Wine 分区必然共享宿主 CPU/内存/hostname/出口 IP；高敏感场景请叠加多实例或跨区域部署。")

    if mg["allIdentical"]:
        level = "high-overlap"
        summary = "严重重叠：多个分区共享相同的 MachineGuid 与宿主硬件特征。"
    elif mg["allUnique"] and cn["allUnique"]:
        level = "wine-isolated-same-host"
        summary = "Wine 层已隔离（MachineGuid 与 ComputerName 均独立），但仍共享当前容器/宿主硬件特征与出口 IP。"
    elif mg["allUnique"]:
        level = "machine-guid-only"
        summary = "仅 MachineGuid 各自独立；ComputerName 与当前宿主 CPU/内存/hostname/IP 仍然相同。"
    else:
        level = "partial"
        summary = "部分字段尚未初始化或存在重复，请结合下方明细表排查。"

    return {
        "profileCount": len(profiles),
        "sharedHostFields": shared_fields,
        "machineGuid": mg,
        "productId": pid,
        "computerName": cn,
        "fingerprintHash": fp,
        "isolationLevel": level,
        "summary": summary,
        "recommendations": recs,
    }


def build_report(
    profiles: list[str] | None = None,
    profiles_dir: str | None = None,
    output_dir: str | None = None,
    single_token_file: str | None = None,
    base_wine_prefix: str | None = None,
    probe_ip: bool = False,
    probe_wmic: bool = False,
) -> dict:
    output_dir = output_dir or os.environ.get("OUTPUT_DIR", "/turing-token")
    profiles_dir = profiles_dir or os.environ.get("WINE_PROFILES_DIR", "/wine-profiles")
    base_wine_prefix = base_wine_prefix or os.environ.get("WINEPREFIX", "/root/.wine")
    single_token_file = single_token_file or os.environ.get("OUTPUT_FILE") or os.path.join(output_dir, "device-token.txt")

    if profiles is None:
        raw = os.environ.get("WINE_PROFILES", "").strip()
        profiles = [p.strip() for p in raw.split(",") if p.strip() and PROFILE_RE.match(p.strip())]

    host = collect_host_info(probe_ip=probe_ip)
    items: list[dict] = []
    wmic_done = False
    if profiles:
        for nm in profiles:
            p_dir = os.path.join(profiles_dir, nm)
            do_wmic = bool(probe_wmic and not wmic_done and os.path.isfile(os.path.join(p_dir, "system.reg")))
            item = collect_wine_profile(
                name=nm,
                prefix_dir=p_dir,
                token_file=os.path.join(output_dir, nm, "device-token.txt"),
                host_hash=host["hostFingerprintHash"],
                probe_wmic=do_wmic,
            )
            if do_wmic:
                wmic_done = True
            items.append(item)
    else:
        items.append(
            collect_wine_profile(
                name="default",
                prefix_dir=base_wine_prefix,
                token_file=single_token_file,
                host_hash=host["hostFingerprintHash"],
                probe_wmic=probe_wmic,
            )
        )

    analysis = analyze_isolation(host, items)
    return {
        "ok": True,
        "schemaVersion": "1.0",
        "generatedAt": int(time.time()),
        "mode": "multi" if profiles else "single",
        "host": host,
        "profiles": items,
        "analysis": analysis,
    }


def compare_reports(reports: list[dict]) -> dict:
    rows = []
    for idx, r in enumerate(reports):
        h = r.get("host") or {}
        cpu = h.get("cpu") or {}
        mem = h.get("memory") or {}
        rows.append(
            {
                "label": r.get("label") or h.get("hostname") or f"instance-{idx + 1}",
                "hostname": h.get("hostname", ""),
                "hostFingerprintHash": h.get("hostFingerprintHash", ""),
                "cpuModel": cpu.get("model", ""),
                "logicalCores": cpu.get("logicalCores", 0),
                "memTotalGb": mem.get("totalGb", 0),
                "machineIdPresent": bool(h.get("machineIdPresent")),
                "publicIp": h.get("publicIp", ""),
                "profileCount": len(r.get("profiles") or []),
            }
        )
    host_hashes = _distinct_summary([x["hostFingerprintHash"] for x in rows])
    cpu_models = _distinct_summary([x["cpuModel"] for x in rows])
    mem_sizes = _distinct_summary([str(x["memTotalGb"]) for x in rows])
    ips = _distinct_summary([x["publicIp"] for x in rows])
    return {
        "ok": True,
        "instanceCount": len(rows),
        "instances": rows,
        "hostFingerprintHash": host_hashes,
        "cpuModel": cpu_models,
        "memTotalGb": mem_sizes,
        "publicIp": ips,
        "sameHardwareLikelihood": (
            "high" if (host_hashes["allIdentical"] or (cpu_models["allIdentical"] and mem_sizes["allIdentical"]))
            else "low"
        ),
    }


def format_markdown(report: dict) -> str:
    h = report["host"]
    cpu = h["cpu"]
    mem = h["memory"]
    c = h["container"]
    a = report["analysis"]
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(report["generatedAt"]))

    lines = [
        "# Turing Feeder 硬件与设备画像自检报告",
        "",
        f"- **生成时间**: {ts}",
        f"- **运行模式**: `{report['mode']}`（共 {a['profileCount']} 路分区）",
        f"- **宿主指纹哈希**: `{h['hostFingerprintHash']}`",
        f"- **隔离评估**: `{a['isolationLevel']}` — {a['summary']}",
        "",
        "## 1. 宿主 / 容器硬件信息",
        "",
        "| 维度 | 值 |",
        "| --- | --- |",
        f"| Hostname | `{h['hostname']}` |",
        f"| 系统 / 内核 / 架构 | `{h['os']} {h['kernel']} ({h['arch']})` |",
        f"| CPU | `{cpu['model']}`（{cpu['logicalCores']} 核） |",
        f"| 内存 (MemTotal) | `{mem['totalGb']} GB`（`{mem['totalKb']} kB`） |",
        f"| `/etc/machine-id` | `{h['machineId'] or '不存在'}` |",
        f"| 公网出口 IP | `{h['publicIp'] or '未探测（传 ?probe_ip=1 开启）'}` |",
        f"| 容器 / K8s | `inContainer={c['inContainer']}`, `k8s={c['kubernetes']}` |",
        f"| Cgroup 限额 | `cpu={c['cpuLimitRaw'] or '-'}`, `mem={c['memoryLimitRaw'] or '-'}` |",
        "",
    ]

    if h.get("dmi"):
        lines.extend(["### DMI / 硬件序列信息", ""])
        for k, v in h["dmi"].items():
            lines.append(f"- **{k}**: `{v}`")
        lines.append("")

    lines.extend(
        [
            "## 2. Wine 分区画像明细",
            "",
            "| 分区 | 状态 | `MachineGuid` | `ComputerName` | `ProductId` | Wine | 票据 | 指纹哈希 |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for p in report["profiles"]:
        tk = p["token"]
        tk_txt = f"`{tk['masked']}` ({tk['length']}B)" if tk["ready"] else f"未就绪 ({tk['error']})"
        lines.append(
            f"| `{p['name']}` | {'已初始化' if p['initialized'] else '未初始化'} "
            f"| `{p['machineGuid'] or '-'}` | `{p['computerName'] or '-'}` "
            f"| `{p['productId'] or '-'}` | `{p['wineVersion'] or '-'}` "
            f"| {tk_txt} | `{p['fingerprintHash']}` |"
        )

    wmic_profiles = [p for p in report["profiles"] if p.get("wmic")]
    if wmic_profiles:
        lines.extend(["", "## 3. Wine WMI 探测结果（SDK 视角）", ""])
        for p in wmic_profiles:
            wm = p["wmic"]
            lines.append(f"- **采样分区**: `{p['name']}`（`ok={wm.get('ok')}`）")
            if wm.get("error"):
                lines.append(f"- **提示**: `{wm['error']}`")
            classes = wm.get("classes") or {}
            lines.append("")
            lines.append("| WMI 类 | 返回内容 |")
            lines.append("| --- | --- |")
            for cls_name, rows in classes.items():
                if not rows:
                    lines.append(f"| `{cls_name}` | 无返回值 |")
                    continue
                summary_parts = []
                for row in rows[:3]:
                    kv = ", ".join(f"{k}=`{v or '-'}`" for k, v in row.items())
                    summary_parts.append(kv)
                lines.append(f"| `{cls_name}` | {' ; '.join(summary_parts)} |")

    lines.extend(["", "## 4. 隔离性结论与建议", ""])
    lines.append(f"- **同实例共享字段**: {', '.join(f'`{f}`' for f in a['sharedHostFields'])}")
    for rec in a["recommendations"]:
        lines.append(f"- {rec}")
    lines.append("")
    lines.append("> 说明：本报告不包含任何 `X-Device-Token` 原文或 `FEEDER_API_KEY`。")
    return "\n".join(lines) + "\n"


def format_compare_markdown(comp: dict) -> str:
    lines = [
        "# Turing Feeder 跨实例硬件对比报告",
        "",
        f"- **对比实例数**: {comp['instanceCount']}",
        f"- **同硬件风险评估**: `{comp['sameHardwareLikelihood']}`",
        "",
        "| 实例 | Hostname | 宿主哈希 | CPU | 内存 | 公网 IP | 分区数 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in comp["instances"]:
        lines.append(
            f"| `{r['label']}` | `{r['hostname']}` | `{r['hostFingerprintHash']}` "
            f"| `{r['cpuModel']}` ({r['logicalCores']}C) | `{r['memTotalGb']} GB` "
            f"| `{r['publicIp'] or '-'}` | {r['profileCount']} |"
        )
    lines.append("")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="turing-feeder hardware & Wine isolation report")
    parser.add_argument("--format", choices=("json", "md"), default="json")
    parser.add_argument("--probe-ip", action="store_true", help="Probe outbound public IP via HTTPS")
    parser.add_argument("--probe-wmic", action="store_true", help="Probe Wine WMI classes (first initialized profile)")
    parser.add_argument("--compare", nargs="*", help="Compare multiple saved JSON report files")
    args = parser.parse_args()

    if args.compare:
        loaded = []
        for path in args.compare:
            with open(path, "r", encoding="utf-8") as fh:
                obj = json.load(fh)
                obj.setdefault("label", os.path.basename(path))
                loaded.append(obj)
        comp = compare_reports(loaded)
        if args.format == "md":
            sys.stdout.write(format_compare_markdown(comp))
        else:
            sys.stdout.write(json.dumps(comp, ensure_ascii=False, indent=2) + "\n")
        return 0

    report = build_report(probe_ip=args.probe_ip, probe_wmic=args.probe_wmic)
    if args.format == "md":
        sys.stdout.write(format_markdown(report))
    else:
        sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
