# 故障排查演示：支付请求超时

从 Services 的异常指标定位失败请求，再通过 Trace ID 找到原因日志，最后验证恢复。三类遥测都来自实际 HTTP 请求，经中国区白名单过滤后转发到 Global。

## 场景

checkout 有四个路由。正常请求处理约 25ms；故障模式只给 `/api/pay` 注入约 300ms 的处理延迟。应用根据实际耗时检查 200ms 支付处理预算，超时返回 HTTP 502，记录 `PAYMENT_DEADLINE_EXCEEDED` 和 ERROR Span。

这是应用内部的受控延迟，不连接外部支付系统。切换模式不改变应用版本，不将故障开关描述成一次软件发布。

```mermaid
flowchart LR
    A[Services：错误率和延迟上升] --> B[操作：POST /api/pay]
    B --> C[ERROR Trace：约 300ms]
    C -->|相同 Trace ID| D[日志：超过 200ms 预算]
    D --> E[撤销延迟注入]
    E --> F[HTTP 200、OK Span、无新增错误]
```

## 1. 准备

先按[遥测接入配置](telemetry.md)启动应用并完成 Global 接收配置。确认 checkout 的 Logs、Traces、Metrics 已关联，Global OTel enrichment 为 Running。

应用与演示脚本必须使用同一个 `OMNI_DEMO_STATE` 文件。下面使用 `/etc/omni-demo/state`；端口与应用的 `PORT` 保持一致。对账前暂停其他压测进程，避免它们进入相同统计窗口。

## 2. 运行正常、故障、恢复三个阶段

在应用所在主机执行：

```bash
sudo python3 scripts/run_incident_demo.py \
  --url http://127.0.0.1:3300 \
  --state-file /etc/omni-demo/state \
  --requests 160 --align-minutes \
  --output /tmp/incident-result.json
```

每个阶段从整分钟开始，依次请求四个路由各 40 次，并等待该分钟结束。完整运行约三至四分钟。脚本最后恢复原模式；演示前应处于 normal。

| 阶段 | 请求 | 预期错误 | 支付结果 |
|---|---:|---:|---|
| baseline | 160 | 0 | HTTP 200，约 25ms |
| incident | 160 | 40 | HTTP 502，约 300ms |
| recovery | 160 | 0 | HTTP 200，约 25ms |

输出文件保存各阶段时间、响应、Trace ID 和实际耗时，供两端对账。也可以手动切换：

```bash
printf 'incident\n' | sudo tee /etc/omni-demo/state
curl -X POST http://127.0.0.1:3300/api/pay
printf 'normal\n' | sudo tee /etc/omni-demo/state
```

## 3. 从 Services 定位受影响操作

在 Omni 选择 application `omni-demo`、service `checkout`。选择包含故障阶段的时间范围并点击 Refresh。

查看请求数、错误率、P99 延迟；打开 checkout 详情，比较四条路由。预期错误集中在 `POST /api/pay`，其他路由保持成功。

Services 的 Health 需要统计窗口内至少 100 次请求。单个路由每阶段只有 40 次，因此 Operation health 可能仍显示 No data；用错误数与延迟继续定位。撤销注入后，HTTP 立即恢复，滚动窗口中的错误率要等故障数据移出窗口才会归零。

PromQL 示例：[错误率与 P99](../queries/incident-metrics.promql)。Services 使用原生 delta scope；ADOT 自动导出的 HTTP 耗时直方图独立查询，不与 Services 指标相加。

## 4. 从失败 Trace 查到原因日志

先执行[失败链路查询](../queries/incident-traces.sql)，取一个 ERROR Span 的 `traceId`，确认操作是 `POST /api/pay`、耗时约 300ms。

再在日志查询中使用相同 ID：

```sql
SELECT ts, route, status, latency_ms, error_code, msg, trace_id, version
FROM "logs.default"
WHERE `@timestamp` BETWEEN NOW() - INTERVAL '30' MINUTE AND NOW()
  AND service = 'checkout'
  AND trace_id = '<复制的 Trace ID>'
ORDER BY `@timestamp` DESC
```

日志应包含 `PAYMENT_DEADLINE_EXCEEDED`，以及 `timeout_budget_ms=200; fault_mode=controlled_delay`。这把异常指标、失败请求与注入原因关联起来。也可用[错误日志查询](../queries/incident-logs.sql)检查全部失败请求。

## 5. 用 Omni AI 辅助同一次排查

可以在 Omni 对话中输入：

> 排查过去 30 分钟 checkout 服务的支付失败。比较四个 HTTP 操作的请求数、错误率和延迟，找一个失败 Trace，再用相同 Trace ID 查询日志。给出有数据支持的原因和恢复情况，附上查询与时间范围。

核对回答是否引用了实际 Trace ID、错误码和超时预算，并区分故障阶段与恢复阶段。本次实测中，Omni AI 已按分钟与操作比较请求、错误率和延迟，找到失败 Trace，并关联到同一 Trace ID 的预算超限日志；恢复分钟的支付请求为 40 次、0 错误、约 25ms。原因限定为应用内部受控延迟，不推断未采集到的外部依赖。

## 6. 验证恢复与对账

按输出文件中的三个完整分钟分别核对：两端访问日志、唯一 Trace ID、错误 Span、指标请求数和错误数。故障阶段应为 160 / 40，恢复阶段为 160 / 0；恢复请求应为 HTTP 200、OK Span，耗时回到约 25ms。

ADOT 指标每10秒自动导出；日志订阅、Dataset、原生服务指标与服务图存在处理延迟。使用相同事件时间窗口比较，不以页面瞬时状态替代对账。
