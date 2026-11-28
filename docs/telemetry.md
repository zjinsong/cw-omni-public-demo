# 增加 Trace 与 Metrics

应用在中国区产生三类遥测，由中国区 Lambda 统一过滤和跨分区转发。EC2 不获取 Global 凭证，也不直接访问 Global OTLP 端点。原有 IAM 出站身份联合继续复用。

| 信号 | 中国区 | Lambda 处理 | Global / Omni |
|---|---|---|---|
| Logs | Agent → 源日志组 | 字段白名单、打码、可信资源身份 | 目标日志组 → Dataset → 日志查询 |
| Traces | 请求 Span → 源 Trace 日志组 | 校验 ID / 时间 / HTTP 属性，重建 OTLP | OTLP Traces → `aws/spans` → Dataset → Trace / Services |
| Metrics | 应用指标 → CloudWatch Metrics | 定时读取完整分钟统计，按维度白名单重建 OTLP | OTLP Metrics → CloudWatch Metrics → Omni PromQL |

## 1. 应用生成关联数据

为每个实际 HTTP 请求记录 SERVER Span，保留 Trace ID、Span ID、起止时间、HTTP 方法、路由模板和响应状态。访问日志携带相同 Trace ID。统一设置 `service.name`、`service.namespace`、`deployment.environment.name`；接收端兼容字段 `deployment.environment` 使用相同值。

日志转发器在 `resource.attributes` 中补齐相同服务身份，原有扁平资源字段继续保留。通过 `SERVICE_NAME`、`SERVICE_NAMESPACE`、`SERVICE_ENVIRONMENT` 配置，值必须与遥测白名单一致。

中国区指标保存请求数、错误数、延迟 Sum / SampleCount 和直方图桶；仅使用服务、路由模板和状态码等有限维度。Trace ID、用户 ID、原始 URL 不作为指标维度。

转发参考代码：[telemetry.py](../lambda/telemetry.py)；白名单：[telemetry-policy.json](../lambda/telemetry-policy.json)。打包执行 `python scripts/build_telemetry.py`，产物 `build/telemetry.zip`，Lambda handler 为 `telemetry.lambda_handler`。

实际 HTTP 服务示例：[checkout](../examples/checkout/)。默认监听本机 3000；设置 `OMNI_DEMO_LOG`、`OMNI_TRACE_FILE`、`OMNI_METRIC_QUEUE`、`OMNI_DEMO_STATE` 为本地路径后执行 `python examples/checkout/web_service.py`。本地预览设置 `OMNI_EXPORT_METRICS=0`；中国区 EC2 使用实例角色上报指标。应用的指标命名空间须与 Lambda 的 `SOURCE_METRIC_NAMESPACE` 一致。

## 2. 配置中国区采集与触发

在现有 CloudWatch Agent 配置上追加 Trace 文件采集。每行保存一个 OTLP JSON 请求，写入专用源日志组；日志流使用实例 ID。给该日志组配置订阅，触发独立的遥测 Lambda。

应用角色只需中国区 `cloudwatch:PutMetricData`，使用 `cloudwatch:namespace` 条件限定指标命名空间。指标先进入本地持久队列，再后台批量上报。

为遥测 Lambda 配置每分钟 EventBridge 调度，授予中国区 `cloudwatch:GetMetricData` 和状态存储权限。读取分钟结束后三分钟的统计；通过水位避免每次重发最近几分钟。原有日志订阅和转发器保持独立。

参考函数使用 DynamoDB 按需表，字符串分区键 `id`，TTL 属性 `expires`；执行角色只需该表的 GetItem / PutItem / UpdateItem。配置环境变量：`SOURCE_ACCOUNT`、`SOURCE_INSTANCE`、`SOURCE_REGION`、`SOURCE_TRACE_LOG_GROUP`、`SOURCE_METRIC_NAMESPACE`、`STATE_TABLE`、`DEST_REGION`、`DEST_ROLE_ARN`、`AUDIENCE`。限定 Lambda 并发数为 2；保留指标互斥租约。

参考代码读取 Calls / Duration / DurationBucket。Calls 使用 Sum；Duration 使用 Sum 和 SampleCount；DurationBucket 增加 `BucketIndex` 维度，范围 0–16。延迟桶边界为 2、4、6、8、10、50、100、200、400、800、1000、1400、2000、5000、10000、15000ms，其余进入 +Inf 桶。新增路由或状态码需同步修改白名单和应用上报维度。

## 3. 配置 Global 接收

在原 Global 写入角色追加 Trace / Metric 接收权限：

```json
{
  "Effect": "Allow",
  "Action": ["xray:PutTraceSegments", "xray:PutTelemetryRecords", "cloudwatch:PutMetricData"],
  "Resource": "*"
}
```

先完成 Global Omni 默认的指标接收配置，确认 OTel enrichment 为 `Running`。本示例实测关闭该配置后，OTLP 指标仍可查询，但 Services 的 metrics metadata 会消失。已有配置为 Running 时保留其筛选范围，不覆盖。

```bash
# 使用 boto3 >= 1.44.13；脚本先保存原状态，已开启时不修改。
python scripts/enable_global_metrics.py --profile target-global --region us-east-1
aws cloudwatch get-otel-enrichment --profile target-global --region us-east-1
# Status: Running
```

参考脚本默认仅启用 AWS/EC2 CPUUtilization 的原生指标 enrichment，不附带资源标签；已有筛选配置会保留。这个接收端配置不改变中国区应用指标的白名单。部署后检查 Services 的请求数、错误率和 Health。

在 **Global 接收区域**开启 Transaction Search，配置 X-Ray 向 `aws/spans` 和 `/aws/application-signals/data` 写入的资源策略。按照[官方 API 步骤](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Enable-TransactionSearch.html)完成设置后验证：

```bash
aws xray get-trace-segment-destination --profile target-global --region us-east-1
# Destination: CloudWatchLogs，Status: ACTIVE
```

为现有 Dataset integration 执行角色追加 `logs:IntegrateWithDataset`，仅覆盖 `aws/spans`。该权限使用日志组 ARN `arn:aws:logs:<region>:<account-id>:log-group:aws/spans`，不加 `:*`。保留已有日志组权限与 `cloudwatch:PutRecords`。权限变更生效后，新到达的 Span 才会转入 Dataset。

## 4. Lambda 过滤并发送 OTLP

复用已有 `GetWebIdentityToken → AssumeRoleWithWebIdentity` 流程。Lambda 使用目标临时凭证进行 SigV4 签名：

| 信号 | 接收 URL | SigV4 service |
|---|---|---|
| Traces | `https://xray.<region>.amazonaws.com/v1/traces` | `xray` |
| Metrics | `https://monitoring.<region>.amazonaws.com/v1/metrics` | `monitoring` |

Trace 白名单保留结构字段和批准的 HTTP 属性，不复制 header、cookie、请求体、query 或任意异常文本。资源身份根据受信任的源账号、区域和实例配置生成。检查 HTTP 响应及 OTLP `partialSuccess`，存在拒收时重试。

中国区汇总后转发的指标采用兼容 CloudWatch OTel 插件的 span metrics 契约：

- scope：`cloudwatch.plugin.otel.span_metrics`。
- `traces.span.metrics.calls`：cumulative Sum，单位 `{call}`。
- `traces.span.metrics.duration`：cumulative Histogram，单位 `s`。
- resource 包含服务身份；datapoint 包含 `span.name`、`span.kind`、`status.code` 和批准的 HTTP 属性。

datapoint 同时写入固定的 `service.name`，供转发指标查询筛选。服务身份以转发配置为准，不接受正文覆盖。累计计数和累计直方图必须持久化，并设置稳定的累计起始时间；函数重启不清零。

请求数和桶计数使用中国区 CloudWatch 的 `Sum`，延迟保留 Sum / SampleCount。毫秒转换为秒；保留真实桶计数，不用平均值重建分布。Trace 事件使用稳定事件 ID 记录投递状态；指标使用水位、互斥租约与固定重试载荷。至少一次投递及确认超时仍可能导致重复。

### Services 的服务指标

Global 根据经过白名单过滤的 Trace 生成原生服务指标，scope 为 `cloudwatch.aws/xray/span-metrics`。这组指标用于 Services 的请求数、错误率、延迟与 Health；中国区 CloudWatch 汇总后经 OTLP 转发的累计指标用于独立查询和对账。

自定义 Trace 转发器不添加 `aws.otel.span.metrics.schema`。该标记用于 SDK span metrics；手动添加会影响云端原生 span metrics 的生成。本示例保持 Global OTel enrichment 为 Running，并移除手动添加的 SDK 标记后，Services 能识别请求数与耗时指标。

两组指标名称相同，查询必须指定 scope；不能将原生 delta 指标与转发的 cumulative 指标相加。原生指标由已转发的 Span 生成，若 Trace 采样或丢弃，请求统计也会受影响；需要全量统计时，保留中国区汇总指标独立对账。

## 5. 验收

暂停背景流量，向应用发出固定 100 次 HTTP 请求，其中 10 次返回 5xx。比较相同时间窗口：

1. 中国区与 Global 均有 100 条访问日志，Trace ID 一致。
2. Global `aws/spans` 包含 100 个对应 Span，10 个为 ERROR。
3. 中国区请求数 / 错误数为 100 / 10；Global OTLP 的计数、延迟 count / sum 与直方图桶一致。
4. Omni `traces.default` 能查询新 Span；Services 显示对应服务，验证请求率、错误率、延迟与 instrumentation 状态。

数据接收、PromQL 可查询和 Services 自动关联分别验收。指标能查询不代表 Services 的 Health 已填充，应检查节点的 metrics metadata 与页面实际结果。

Trace SQL 示例：

```sql
SELECT traceId, spanId, name, status, durationNano
FROM "traces.default"
WHERE `@timestamp` BETWEEN NOW() - INTERVAL '15' MINUTE AND NOW()
  AND resource['attributes']['service.name'] = 'checkout'
ORDER BY `@timestamp` DESC
LIMIT 100
```

累计请求数趋势示例：

```promql
sum(increase({"traces.span.metrics.calls", "@instrumentation.@name"="cloudwatch.plugin.otel.span_metrics", "@resource.service.name"="checkout", "service.name"="checkout"}[5m]))
```

错误请求数增加 `"status.code"="ERROR"` 过滤。固定窗口验收使用窗口两端累计值之差；`increase` 可能进行边界外推，不用于逐条精确对账。Metrics 不经过 Dataset integration。

查看 Services 使用的原生请求数：

```promql
sum(sum_over_time({"traces.span.metrics.calls", "@instrumentation.@name"="cloudwatch.aws/xray/span-metrics", "@resource.service.name"="checkout"}[5m]))
```

部署后等待新数据进入 Context Graph，在 Services 刷新当前时间范围；样本不足时 Health 仍可显示 No data。

## 参考

- [发送遥测与 Dataset integration](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/omni-send-telemetry.html)
- [OTLP 端点与限制](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/CloudWatch-OTLPEndpoint.html)
- [Transaction Search](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Enable-TransactionSearch.html)
- [CloudWatch OTel span metrics](https://github.com/aws-observability/aws-otel-python-instrumentation/tree/main/cloudwatch-plugin-otel)
- [PromQL 查询](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/CloudWatch-PromQL-Querying.html)
