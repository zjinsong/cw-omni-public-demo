# ADOT 自动埋点与跨分区 OTLP

checkout 使用 Flask，由 ADOT Python 的 `opentelemetry-instrument` 自动生成 HTTP SERVER Span 和请求耗时直方图。应用只读取当前 Span 的 Trace ID 关联业务日志，不手工创建 Span、不调用 PutMetricData。

## 数据路径

| 信号 | 中国区 | 跨分区 | Global / Omni |
|---|---|---|---|
| Logs | 访问日志 → CloudWatch Agent → 日志组 | 日志 Lambda：字段白名单、打码 | 目标日志组 → Dataset → SQL |
| Traces | ADOT → 本机 OTLP 适配器 → traces.log → Agent → Trace 日志组 | 遥测 Lambda：结构校验、资源身份重建 | X-Ray OTLP → aws/spans → Dataset → Trace / Services |
| Metrics | ADOT 每10秒导出 → 本机适配器 → otlp-metrics.log → Agent → Metric 日志组 | 同一遥测 Lambda：直方图与维度白名单 | Metrics OTLP → CloudWatch → Omni PromQL |

两个 Lambda 均通过 `GetWebIdentityToken → AssumeRoleWithWebIdentity` 获取 Global 临时凭证；EC2 不获取 Global 凭证。Trace / Metrics 均由日志订阅触发转发，不需要 EventBridge 定时调用 GetMetricData。

## 1. 安装与启动

先按 [README](../README.md) 完成日志基础链路和两个分区的身份配置。

```bash
python3 -m venv .venv
.venv/bin/pip install -r examples/checkout/requirements-adot.txt
```

示例使用 ADOT Python 0.24.0、OpenTelemetry 1.45.2、Flask instrumentation 0.66b2。配置见 [adot.env](../examples/checkout/adot.env)：AWS distro/configurator、100%采样、loopback OTLP/HTTP protobuf、10秒指标导出，以及 cumulative 显式桶直方图。服务标识为 checkout / omni-demo / demo。

确保运行用户可写 `/var/log/omni-demo`；也可通过 `OMNI_DEMO_LOG`、`OMNI_TRACE_FILE`、`OMNI_OTLP_METRIC_FILE` 指定其他路径并同步 Agent 配置。在两个终端或两个 systemd 服务中分别启动：

```bash
.venv/bin/python examples/checkout/otlp_receiver.py
```

```bash
set -a
. examples/checkout/adot.env
set +a
PORT=3300 .venv/bin/opentelemetry-instrument .venv/bin/python examples/checkout/auto_app.py
```

支持 GET `/api/cart`、`/api/item`，POST `/api/order`、`/api/pay`；SDK 自动记录 HTTP 请求生命周期、状态与耗时。

[otlp_receiver.py](../examples/checkout/otlp_receiver.py) 是本项目的协议适配器，**不是官方 ADOT Collector**。它监听 `127.0.0.1:4318`，将 OTLP protobuf 转为 JSONL，先落盘再确认接收，并将 Trace/Span ID 转为 OTLP JSON 要求的十六进制。只转存 Flask HTTP 耗时指标。应配置日志轮转和磁盘监控；SDK、本机接收端、日志订阅的重试边界不同，不承诺 exactly-once。

## 2. 中国区采集与遥测 Lambda

在现有 CloudWatch Agent 配置中追加以下采集项，保留业务日志配置：

```json
{"logs":{"logs_collected":{"files":{"collect_list":[
  {"file_path":"/var/log/omni-demo/traces.log","log_group_name":"/omni/source/traces","log_stream_name":"{instance_id}"},
  {"file_path":"/var/log/omni-demo/otlp-metrics.log","log_group_name":"/omni/source/otlp-metrics","log_stream_name":"{instance_id}"}
]}}}}
```

独立遥测函数入口为 `telemetry.lambda_handler`；[源码](../lambda/telemetry.py)、[白名单](../lambda/telemetry-policy.json)。执行 `python scripts/build_telemetry.py` 得到 `build/telemetry.zip`。README 的 `configure.py deploy` 只部署日志函数，不包含该遥测函数。

| 环境变量 | 内容 |
|---|---|
| SOURCE_ACCOUNT / SOURCE_INSTANCE / SOURCE_REGION | 批准的中国区账号、实例与区域 |
| SOURCE_TRACE_LOG_GROUP | /omni/source/traces |
| SOURCE_OTLP_METRIC_LOG_GROUP | /omni/source/otlp-metrics |
| STATE_TABLE | DynamoDB 去重状态表 |
| DEST_REGION / DEST_ROLE_ARN / AUDIENCE | Global 区域、写入角色、联合受众 |

为两个源日志组分别创建空过滤模式的订阅，目标均为同一遥测 Lambda。调用授权限定 SourceAccount 和对应日志组 ARN；宁夏区本例验证的服务主体为 `logs.cn-northwest-1.amazonaws.com`，其他区域须核对区域服务主体。

DynamoDB 使用字符串分区键 `id`、TTL 属性 `expires`，执行角色只需该表 GetItem / PutItem / UpdateItem；保留 Lambda 运行日志权限，建议并发数为2。**不为新链路创建指标拉取调度**；迁移时验收后禁用旧 EventBridge 规则并停止旧手工指标生产端，避免重复上报。

Lambda 根据订阅来源重建资源身份，不转发任意 header、cookie、请求体和 exemplar。Metrics 只接受 `opentelemetry.instrumentation.flask` scope 的 `http.server.request.duration`，单位秒；校验批准的 route/method/status、时间、count/sum 和桶计数一致性。

## 3. Global 接收

在写入角色追加 `xray:PutTraceSegments`、`xray:PutTelemetryRecords`、`cloudwatch:PutMetricData`。遥测 Lambda 以临时凭证签名调用：

| 信号 | OTLP 接收 URL | SigV4 service |
|---|---|---|
| Traces | https://xray.<region>.amazonaws.com/v1/traces | xray |
| Metrics | https://monitoring.<region>.amazonaws.com/v1/metrics | monitoring |

在 Global 接收区域开启 [Transaction Search](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Enable-TransactionSearch.html)，确认 destination 为 CloudWatchLogs / ACTIVE。为 Dataset integration 角色追加 `logs:IntegrateWithDataset`，资源为 `arn:aws:logs:<region>:<account-id>:log-group:aws/spans`，不加 `:*`；保留原日志权限。

本例保持 Global OTel enrichment 为 Running，已有筛选范围不覆盖；可执行 `scripts/enable_global_metrics.py --profile target-global --region us-east-1` 检查和配置。Services 使用 Global 从 Trace 派生的原生指标，scope 为 `cloudwatch.aws/xray/span-metrics`；自定义转发器不添加 `aws.otel.span.metrics.schema` 标记。

## 4. 查询与验收

自动 HTTP 直方图 count 表示请求数，按状态码筛选错误数；sum/count 计算平均耗时，桶用于分位数。累计样本不能跨导出周期直接求和。查询见 [service-metrics.promql](../queries/service-metrics.promql)；Services 指标见 [incident-metrics.promql](../queries/incident-metrics.promql)。两组指标分别查询，不混加。

```promql
sum(histogram_count({"http.server.request.duration", "@resource.service.name"="checkout", "@instrumentation.@name"="opentelemetry.instrumentation.flask"}))
```

验收包括：实际响应 Trace ID 在两端日志和 Omni Trace 中逐一对应；Trace scope 显示 Flask 自动埋点；固定 SDK 导出时间的 histogram count/sum 与 Global 一致；停止旧同步后指标仍增长；Services 具备 Logs / Traces / Metrics。故障场景见 [incident-demo.md](incident-demo.md)。

参考：[ADOT Python 自动埋点](https://aws-otel.github.io/docs/getting-started/python-sdk/auto-instr/)、[CloudWatch OTLP 端点](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/CloudWatch-OTLPEndpoint.html)、[Omni 遥测接入](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/omni-send-telemetry.html)。
