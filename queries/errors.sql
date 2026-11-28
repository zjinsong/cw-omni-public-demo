SELECT route, COUNT(*) AS requests,
       COUNT(*) FILTER (WHERE status >= 500) AS errors,
       AVG(latency_ms) AS avg_ms
FROM "logs.default"
WHERE `@timestamp` BETWEEN NOW() - INTERVAL '15' MINUTE AND NOW()
  AND service = 'checkout' AND route IS NOT NULL
GROUP BY route
ORDER BY errors DESC
