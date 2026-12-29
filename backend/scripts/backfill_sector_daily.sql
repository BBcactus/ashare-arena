\pset pager off
\timing on
BEGIN;

WITH days(day) AS (
    VALUES (DATE '2026-12-03'), (DATE '2026-12-04')
),
boards AS (
    SELECT board_code, kind, board_name
      FROM sector_daily
     WHERE trade_date = DATE '2026-12-02'
),
stats AS (
    SELECT b.board_code,
           d.day,
           count(*) FILTER (WHERE k.close > p.close) AS up_count,
           count(*) FILTER (WHERE k.close < p.close) AS down_count,
           sum(k.amount)                            AS amount
      FROM boards b
      JOIN sector_member m ON m.board_code = b.board_code
      CROSS JOIN days d
      JOIN kline_daily k  ON k.code = m.code AND k.trade_date = d.day
      LEFT JOIN LATERAL (
            SELECT close
              FROM kline_daily p
             WHERE p.code = m.code AND p.trade_date < d.day
             ORDER BY p.trade_date DESC
             LIMIT 1
      ) p ON true
     GROUP BY b.board_code, d.day
)
INSERT INTO sector_daily (
        board_code, kind, trade_date, board_name,
        share, rank_pct, crowd, share_delta, ingested_at,
        up_count, down_count, main_net, zt_count, amount, source)
SELECT b.board_code,
       b.kind,
       d.day,
       b.board_name,
       NULL, NULL, NULL, NULL, now(),
       s.up_count,
       s.down_count,
       f.main_net,
       NULL,
       s.amount,
       'backfill'
  FROM boards b
  CROSS JOIN days d
  LEFT JOIN stats s ON s.board_code = b.board_code AND s.day = d.day
  LEFT JOIN sector_flow_daily f
         ON f.board_code = b.board_code AND f.trade_date = d.day
ON CONFLICT (board_code, kind, trade_date) DO NOTHING;

SELECT trade_date, kind, count(*),
       count(*) FILTER (WHERE up_count IS NULL) AS up_null,
       count(*) FILTER (WHERE amount IS NULL)   AS amount_null
  FROM sector_daily
 GROUP BY 1, 2
 ORDER BY 1 DESC, 2;

COMMIT;
