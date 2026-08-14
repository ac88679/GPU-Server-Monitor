# GPU Server Monitor

GPU Server Monitor 是一个面向 Linux/NVIDIA 算力节点的轻量级诊断采集与只读监控面板。本项目源于一次 GPU 服务器随机失联排查：机器在高负载或长期低负载运行时可能整机失联，重启后又恢复，因此需要在故障前持续保存 GPU、PCIe、内核、网络和主机资源证据。

项目保持单进程、单页面、无数据库设计。Python 同时完成指标采集、日志落盘、历史聚合、JSON API 和静态页面服务，不需要 Nginx，也不需要 Node.js 前端构建环境。

## 界面预览

![GPU Server Monitor 深色值守监控面板](docs/images/dashboard-overview.png)

## 特点

- 一秒级采样 GPU、CPU、内存、磁盘、PSI、网络和运行状态。
- 通过 NVML 读取 GPU 温度、HBM 温度、功耗、功耗上限、利用率、显存、时钟、P-State、PCIe 链路、Replay Counter 和 ECC 计数。
- 持续跟踪内核日志，识别 NVIDIA Xid、PCIe AER、MCE/EDAC、OOM、Soft Lockup、Hung Task、NIC Timeout 等故障信号。
- CSV 按天保存 49 个诊断字段；重启后可从最近日志恢复趋势。
- 提供 15 分钟、1 小时、6 小时和 24 小时趋势聚合。
- 深色值守面板，浏览器自动刷新；没有写入或控制接口。
- **低资源占用**：当前服务器实测长期运行约占用 `2% CPU`、`20–25 MiB` 内存；实际数值会随硬件、采样负载和页面访问量略有浮动。
- 使用 `uv` 锁定并安装 Python 依赖，使用 systemd 守护和 logrotate 控制日志保留。

> 本项目只读取并展示当前 GPU 功耗上限，不负责修改功耗或频率。现网的 GPU 功耗限制属于独立 systemd 服务，和本项目互不依赖。

## 架构

```text
浏览器
  ├─ GET /                       静态监控页面
  ├─ GET /api/current            当前快照
  ├─ GET /api/history?range=6h   聚合趋势
  └─ GET /healthz                服务健康检查
                 │
                 ▼
gpuserver_monitor.py（单个 Python 进程）
  ├─ HTTP 线程：页面与只读 JSON API
  ├─ 指标线程：/proc、/sys、NVML、磁盘与网络统计
  ├─ 内核日志线程：journalctl -k -f
  ├─ 内存历史：MetricStore 聚合最近趋势
  └─ 持久化：按日 CSV、kernel-events.log、events.log
```

默认运行位置：

| 项目 | 路径或名称 |
| --- | --- |
| 程序目录 | `/opt/gpuserver-monitor` |
| systemd 服务 | `gpuserver-diag.service` |
| 环境配置 | `/etc/default/gpuserver-monitor` |
| 诊断日志 | `/var/log/gpuserver-diag` |
| logrotate 配置 | `/etc/logrotate.d/gpuserver-diag` |
| 默认端口 | `8787` |

## 项目结构

```text
gpuserver-monitor/
├─ gpuserver_monitor.py                 # 采集器、历史存储和 HTTP 服务
├─ static/index.html                    # 单文件监控面板
├─ docs/images/dashboard-overview.png   # 监控面板效果图
├─ config/gpuserver-monitor.env.example # 配置示例
├─ packaging/systemd/                   # systemd 单元
├─ packaging/logrotate/                 # 日志轮转规则
├─ scripts/install.sh                   # 安装或原地升级
├─ scripts/uninstall.sh                 # 卸载
├─ tests/test_monitor.py                 # 单元与页面约束测试
├─ pyproject.toml                        # Python 项目定义
└─ uv.lock                               # 锁定依赖
```

## 环境要求

- Ubuntu 24.04 或兼容的 systemd Linux。
- Python 3.12 或更高版本。
- 已安装并可正常使用的 NVIDIA 驱动与 NVML。
- 已安装 Git，用于克隆和更新项目。
- 已安装 [`uv`](https://docs.astral.sh/uv/)。
- 安装脚本需要 root 权限。
- 采集内核日志需要服务以 root 运行；systemd 单元已启用文件系统保护、`NoNewPrivileges` 等限制。

## 配置

安装前编辑 `config/gpuserver-monitor.env.example`：

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `GPUSERVER_LISTEN` | `0.0.0.0` | HTTP 监听地址；允许通过服务器全部网卡访问 |
| `GPUSERVER_PORT` | `8787` | HTTP 端口 |
| `GPUSERVER_IFACE` | `enp8s0` | 需要监控的物理网卡 |
| `GPUSERVER_BLOCK_DEVICE` | `dm-0` | 需要统计的块设备 |
| `GPUSERVER_GPU_INDEX` | `0` | NVML GPU 序号 |
| `GPUSERVER_SAMPLE_INTERVAL` | `1` | 快速指标采样间隔，单位秒 |
| `GPUSERVER_SLOW_INTERVAL` | `5` | 低频指标采样间隔，单位秒 |
| `GPUSERVER_SYNC_INTERVAL` | `5` | 日志刷盘间隔，单位秒 |
| `GPUSERVER_LOG_DIR` | `/var/log/gpuserver-diag` | 诊断日志目录 |
| `GPUSERVER_STATIC_DIR` | `/opt/gpuserver-monitor/static` | 页面文件目录 |
| `GPUSERVER_LOG_LEVEL` | `INFO` | 服务日志等级 |

若只希望本机访问，可将 `GPUSERVER_LISTEN` 改为 `127.0.0.1`。使用 `0.0.0.0` 时建议仅在可信局域网开放 8787 端口，或通过主机防火墙限制来源地址。

## 部署

### 1. 克隆项目

```bash
git clone https://github.com/ac88679/GPU-Server-Monitor.git gpuserver-monitor
cd gpuserver-monitor
```

### 2. 检查配置并安装

```bash
vi config/gpuserver-monitor.env.example
sudo bash scripts/install.sh
```

安装脚本会：

1. 将程序安装到 `/opt/gpuserver-monitor`。
2. 通过 `uv sync --frozen --no-dev` 创建独立虚拟环境。
3. 安装 systemd 和 logrotate 配置。
4. 首次安装时创建 `/etc/default/gpuserver-monitor`；升级时保留现有配置。
5. 启用并重启 `gpuserver-diag.service`，然后检查健康接口。

### 3. 验证

```bash
systemctl status gpuserver-diag.service --no-pager
curl http://127.0.0.1:8787/healthz
```

浏览器访问：

```text
http://服务器局域网IP:8787/
```

### 4. 升级

进入最初克隆的项目目录，拉取 `main` 分支后重新执行安装脚本：

```bash
cd gpuserver-monitor
git pull --ff-only origin main
sudo bash scripts/install.sh
```

安装脚本会保留现有 `/etc/default/gpuserver-monitor` 配置，并将上一个程序目录保存为 `/opt/gpuserver-monitor.previous-时间戳`，便于人工回退。

## 日常运维

```bash
# 服务状态
systemctl status gpuserver-diag.service --no-pager

# 最近服务日志
journalctl -u gpuserver-diag.service -n 100 --no-pager

# 实时服务日志
journalctl -u gpuserver-diag.service -f

# 查看诊断文件大小
du -h /var/log/gpuserver-diag/*

# 重启服务
sudo systemctl restart gpuserver-diag.service
```

主要日志：

- `metrics-v2-YYYYMMDD.csv`：按日保存的 49 字段指标。
- `kernel-events.log`：服务运行期间跟随的内核日志。
- `events.log`：命中的关键故障事件，JSON Lines 格式。

## 测试

```bash
uv run --frozen python -m unittest discover -s tests -v
```

测试不要求 NVIDIA GPU，主要覆盖历史聚合、故障模式匹配、API 和页面结构约束。

## 卸载

保留诊断日志卸载：

```bash
sudo bash scripts/uninstall.sh
```

同时删除 `/var/log/gpuserver-diag` 中的历史诊断数据：

```bash
sudo bash scripts/uninstall.sh --purge
```

卸载脚本会停止并禁用 `gpuserver-diag.service`，删除程序、systemd 单元、环境配置和 logrotate 规则。默认保留日志，`--purge` 才会删除日志；该操作不可恢复。

## 边界与注意事项

- 面板没有身份认证，也没有 HTTPS；它面向可信局域网，不应直接暴露到公网。
- API 全部只读，不能重启主机、调整 GPU 功耗或执行系统命令。
- 服务器整机掉电或内核完全锁死时，最后几秒数据仍可能无法落盘；`GPUSERVER_SYNC_INTERVAL` 可在磁盘写入量和证据完整性之间取舍。
- 若需要观察服务器完全失联期间的可达性，应在另一台设备上增加外部探针；本机服务无法记录自身断电后的状态。
