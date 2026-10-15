"""Monitoring (§11): health checks with a consecutive-failure threshold, RequestLog /
ServerMetrics retention pruning, and the analytics queries that back the dashboard and
analytics pages. The EWMA metrics registry and the RequestLog background writer live in
`routing/` because they are part of the routing hot path."""
