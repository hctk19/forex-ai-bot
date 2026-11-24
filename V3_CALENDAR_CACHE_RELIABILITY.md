# Economic calendar cache reliability

The public weekly feed was fetched almost every five-minute scan because its
300-second cache TTL matched the scan interval. Rate limits then discarded
the still-fresh previous result, producing an unverified calendar.

Refresh is now 480 seconds, below the unchanged 600-second risk freshness
limit. Cache content and its validation timestamp are saved atomically in
V2_STATE_DIR/public_calendar_cache.json and can survive a deployment.
A cached payload is parsed against the actual requested interval and calendar
week on every use. Missing, stale, future-dated or uncovered data stays unknown.
No stale cache receives a new timestamp merely because a request failed.

Conditional If-None-Match requests allow the source to revalidate unchanged
content with HTTP 304. Only that successful source response refreshes its
validation timestamp. HTTP 429 Retry-After seconds or date is respected;
a bounded retry cooldown prevents repeated scans hammering the source.
A network failure may use only covered data within its existing 600 seconds.
Even an empty covered event interval retains its verified flag during backoff.

Calendar risk gates, strategy thresholds, PAPER-only authority and notification
destinations are unchanged. This reduces avoidable verification outages; it
does not guarantee availability of an external feed or create extra signals.
