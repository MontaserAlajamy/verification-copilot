# Optional: custom CloudWatch metrics

Not wired into the app (the app has no AWS code besides S3). If you want the four numbers on a dashboard, add a tiny
emitter like this and call it where the event happens. The instance role already allows `cloudwatch:PutMetricData`
in the namespace `EduVerify` only.

```python
# src/eduverify/metrics.py  (optional; boto3 comes from the `aws` extra)
import os

_client = None


def emit(name: str, value: float = 1.0, unit: str = "Count") -> None:
    """Fire and forget. Does nothing unless METRICS=cloudwatch, and never breaks a request."""
    global _client
    if os.environ.get("METRICS") != "cloudwatch":
        return
    try:
        if _client is None:
            import boto3
            _client = boto3.client("cloudwatch", region_name=os.environ.get("S3_REGION", "me-central-1"))
        _client.put_metric_data(Namespace="EduVerify", MetricData=[{"MetricName": name, "Value": value, "Unit": unit}])
    except Exception:  # metrics must never fail a request
        pass
```

Call sites (names to use): `emit("CasesIngested")` when a case is created, `emit("RepliesRead")` after a university
reply is read, `emit("DocumentsRead")` after a document is extracted, `emit("CostUSD", cost, "None")` with the
estimate from `PRICE_IN` / `PRICE_OUT`. In production run it in a thread (`asyncio.to_thread`) so the HTTP call
does not block the event loop. Metrics cost about $0.30 per custom metric per month (4 metrics, about $1.20).

Alarm on daily cost for example: `aws cloudwatch put-metric-alarm --alarm-name eduverify-llm-cost --namespace EduVerify
--metric-name CostUSD --statistic Sum --period 86400 --evaluation-periods 1 --threshold 5
--comparison-operator GreaterThanThreshold --alarm-actions <SNS topic ARN>`.
