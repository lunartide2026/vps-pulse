# VPSPulse — 个人 VPS 多服务监控与告警面板

面向低配 Linux VPS（如 1GB 内存节点）设计的轻量级基础设施、Docker 容器与 HTTP 服务监控告警平台。  
采用「PostgreSQL 16 时序存储 + FastAPI 控制面 + 独立只读采集 Agent」三容器编排，稳态总内存控制在 **~100 MiB**，重点实践 PostgreSQL 时序写入/范围查询优化、MVCC 死元组治理（分批清理 + `VACUUM ANALYZE`）、宿主机只读挂载隔离与防风暴告警状态机。

---

## 核心特性

- **独立采集 Agent 容器（只读安全隔离）**：通过只读挂载宿主机 `/proc`、`/sys`、`/` 与 `/var/run/docker.sock`，在容器内精准采集宿主机真实 CPU、Load、内存、Swap、磁盘、网络速率及全部 Docker 容器状态。
- **PostgreSQL 时序优化与死元组治理**：
  - 高频时序表（`host_metrics`、`container_snapshots`、`probe_results`）建立复合索引 `(node_id, recorded_at DESC)` 与极小体积 `BRIN (recorded_at)` 索引。
  - 内置每小时分批过期数据清理（默认保留 7 天，每批 5000 行避免长锁）+ `VACUUM (ANALYZE)`，面板实时展示 `pg_stat_user_tables` 活/死元组比例与表/索引体积。
- **多服务 HTTP 健康探活**：支持动态增删探活 URL（如监控同机部署的 ComfyForge `/health` 接口），统计 24h 可用率与毫秒级延迟。
- **带冷却防抖与恢复通知的告警引擎**：支持 CPU/内存/磁盘阈值、Docker 容器异常退出、HTTP 探活失败与节点失联告警；内置 `firing → resolved` 状态机和冷却时间（Cooldown）防止告警风暴，支持 Telegram Bot、飞书/企业微信/钉钉及通用 Webhook。
- **轻量安全边界**：Web 控制台与管理 API 支持 `.env` 一键开启 HTTP Basic Auth 密码锁；Agent 上报接口独立使用 `X-Agent-Token` 恒定时间校验；PostgreSQL 仅运行在 Docker 隔离内网 `pulse-net`，不暴露宿主机端口。

---

## 系统架构

```text
[宿主机 /proc, /sys, / (ro) & /var/run/docker.sock (ro)]
                         │
                         ▼
               [pulse-agent 采集容器] ── HTTP 探活 ──▶ [业务服务 / ComfyForge :8080/health]
                         │
                         │ POST /api/ingest/* (X-Agent-Token)
                         ▼
[浏览器] ─ Basic Auth ─▶ [pulse-api (FastAPI + Web 面板, :8081)] ──▶ [Telegram / 飞书 / 企微 Webhook]
                         │
                         ▼
               [PostgreSQL 16 (仅 pulse-net 内网)]
                 ├─ nodes / host_metrics / container_snapshots
                 ├─ probe_targets / probe_results
                 └─ alert_rules / alert_events
```

---

## 快速启动（本地 / Ubuntu VPS）

```bash
git clone <你的仓库地址> vps-pulse
cd vps-pulse
cp .env.example .env
# 按需修改 POSTGRES_PASSWORD / AGENT_TOKEN / ADMIN_PASSWORD / TELEGRAM_* 或 WEBHOOK_URL
docker compose up -d --build
```

启动后访问：
- 监控大屏：`http://<你的IP或localhost>:8081`
- Swagger API：`http://<你的IP或localhost>:8081/docs`
- 健康检查：`http://<你的IP或localhost>:8081/health`

### 运行自动化验证（时序写入 + 告警状态机 + 分批清理与 VACUUM）

```bash
python tests/test_retention_and_alerts.py
```
