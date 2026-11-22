#!/usr/bin/env bash
# 从同机 PostgreSQL 的旧项目库 `longtou` 回填 marketdata 历史数据，避免重新向东财拉一个月。
#
# 用法（必须在 WSL 内以能 sudo 到 postgres 的用户执行）：
#     wsl.exe -d Ubuntu-24.04 -u root bash /mnt/d/projects/ashare-arena/backend/scripts/import_longtou.sh
#
# 设计：
# - 源库和目标库都走 `runuser -u postgres` 的 peer 认证，脚本里不出现任何口令。
# - 逐表 `psql -d longtou -c "\copy (SELECT …) TO STDOUT"` 管道进 `\copy … FROM STDIN`，
#   服务端流式转换，不落中间文件（kline_daily 1800 万行 ≈ 1.5GB）。
# - 每张目标表先 TRUNCATE 再灌，脚本可重跑（本库此时还没有自己的采集数据）。
# - 口径转换写在源侧 SELECT 里：单位、复权、时间戳、jsonb 合成，见各段注释。
set -euo pipefail

# 已停用（2026-11-22）：本脚本会 TRUNCATE 目标表并只搬三池的 7 列（name/price/涨跌幅/换手/行业
# 全丢），曾导致涨停页历史日期只能显示代码。改用 Python 版（带 --dry-run、字段补齐、幂等 upsert）：
#     cd backend && .venv/Scripts/python.exe -m scripts.import_from_longtou --what pools,zb,dt,emotion --dry-run
cat >&2 <<'EOF'
import_longtou.sh 已停用：会 TRUNCATE 目标表且字段不全。
请用: python -m scripts.import_from_longtou --what pools,zb,dt,emotion [--dry-run]
EOF
exit 1

SRC_DB="${SRC_DB:-longtou}"
DST_DB="${DST_DB:-ashare_arena}"
PSQL=(runuser -u postgres -- psql -v ON_ERROR_STOP=1 -X -q)

log() { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*"; }

# copy_table <目标表> <列清单> <源侧 SELECT>
copy_table() {
  local table="$1" cols="$2" sql="$3"
  log "→ ${table}"
  "${PSQL[@]}" -d "$DST_DB" -c "TRUNCATE TABLE ${table};"
  "${PSQL[@]}" -d "$SRC_DB" -c "\\copy (${sql}) TO STDOUT WITH (FORMAT csv, NULL '')" \
    | "${PSQL[@]}" -d "$DST_DB" -c "\\copy ${table} (${cols}) FROM STDIN WITH (FORMAT csv, NULL '')"
  "${PSQL[@]}" -d "$DST_DB" -Atc "SELECT '    ' || '${table}' || ': ' || count(*) FROM ${table};"
}

log "源库 ${SRC_DB} → 目标库 ${DST_DB}"

# ── 证券主数据 ───────────────────────────────────────────────────────────────
# 源：board = 主板/创业板/科创板/北交所（对应我们 market）；industry = 细分行业（对应我们 board）。
# 源没有交易所列（SH/SZ/BJ 可由代码前缀推），delisted 全为 false → status 一律 active。
copy_table securities \
  "code,name,market,board,is_st,listed_date,status,ingested_at" \
  "SELECT code, name, board,
          nullif(industry, ''),
          coalesce(is_st, false),
          list_date,
          CASE WHEN coalesce(delisted, false) THEN 'delisted' ELSE 'active' END,
          now()
     FROM securities"

# ── 个股日线 ─────────────────────────────────────────────────────────────────
# 口径：
# - 主列 open/high/low/close 存**不复权原价**（raw_*，真实成交价，唯一事实且不随未来
#   分红而变）；源侧主列（前复权）落到 adj_*，只在前复权 > 0 时保留——累计分红送转多的
#   老票会被源侧算成 0 或负数（如 600000 2000-01-04：原价 25.57 → 前复权 -2.08），
#   这类行 adj_* 落 NULL，符合「缺数据不当 0」。这样 1837 万行一行不丢。
# - source 侧 hfq_*（后复权）与 raw_* 的日收益对不上，不可信，不用。
# - volume 源侧单位是「手」，我方是「股」，×100。
# - change_pct 源侧是**百分数**（9.99 = +9.99%），我方 RATIO 是**小数**（0.0999），÷100。
#   源侧缺值（最近 9 个交易日 + 早期少量行）时用原价序列前后差补算，但只在 |涨跌幅| ≤ 50%
#   时采用——超过的极可能是除权跳空，宁可 NULL 也不编一个假涨跌。新股首日 +1800% 这类
#   真值走源侧值，按小数存 18.0000，列宽 Numeric(7,4) 刚好不溢出。
copy_table kline_daily \
  "code,trade_date,open,high,low,close,adj_open,adj_high,adj_low,adj_close,volume,amount,change_pct,ingested_at" \
  "WITH src AS (
     SELECT code, trade_date,
            raw_open AS o, raw_high AS h, raw_low AS l, raw_close AS c,
            CASE WHEN open > 0 AND high > 0 AND low > 0 AND close > 0 THEN open  END AS adj_o,
            CASE WHEN open > 0 AND high > 0 AND low > 0 AND close > 0 THEN high  END AS adj_h,
            CASE WHEN open > 0 AND high > 0 AND low > 0 AND close > 0 THEN low   END AS adj_l,
            CASE WHEN open > 0 AND high > 0 AND low > 0 AND close > 0 THEN close END AS adj_c,
            volume, amount, change_pct
       FROM kline_daily
      WHERE raw_open > 0 AND raw_high > 0 AND raw_low > 0 AND raw_close > 0
   ), calc AS (
     SELECT *,
            round((c / lag(c) OVER (PARTITION BY code ORDER BY trade_date) - 1) * 100, 4) AS pct_calc
       FROM src
   ), fin AS (
     SELECT *,
            coalesce(change_pct, CASE WHEN abs(pct_calc) <= 50 THEN pct_calc END) AS pct
       FROM calc
   )
   SELECT code, trade_date,
          round(o, 3), round(h, 3), round(l, 3), round(c, 3),
          round(adj_o, 3), round(adj_h, 3), round(adj_l, 3), round(adj_c, 3),
          round(volume * 100)::bigint,
          round(amount, 2),
          -- 源侧涨跌幅与原价序列自相矛盾时（原价只动了几毛，源侧却报 >2000%）：说明源侧
          -- 前复权前一日被算到接近 0，这个百分比是废数，置 NULL 而不是照抄。
          CASE WHEN abs(pct) > 2000 AND abs(pct_calc) <= 50 THEN NULL
               ELSE round(pct / 100, 4) END,
          now()
     FROM fin
    ORDER BY code, trade_date"

# ── 指数日线 ─────────────────────────────────────────────────────────────────
# 源 code 是文本符号（sh/sz/hs300/cyb/kc50/bj50），与我方 index_kline.code 同口径。
copy_table index_kline \
  "code,trade_date,open,high,low,close,volume,amount,ingested_at" \
  "SELECT code, trade_date,
          round(open, 3), round(high, 3), round(low, 3), round(close, 3),
          round(volume * 100)::bigint,
          round(amount, 2),
          now()
     FROM index_kline
    WHERE close > 0
    ORDER BY code, trade_date"

# ── 涨停池 ───────────────────────────────────────────────────────────────────
# board_count → limit_days；first_seal 是「时:分:秒」，拼上交易日再按 Asia/Shanghai 转 timestamptz。
copy_table zt_pool \
  "code,trade_date,first_limit_time,limit_days,seal_amount,status,ingested_at" \
  "SELECT code, trade_date,
          (trade_date + coalesce(first_seal, time '00:00')) AT TIME ZONE 'Asia/Shanghai',
          greatest(coalesce(board_count, 1), 1),
          coalesce(seal_amount, 0),
          '封板',
          now()
     FROM zt_pool"

# ── 炸板池 ───────────────────────────────────────────────────────────────────
# break_count → open_times；连板天数取 raw.zttj.days（源侧没单列），为 0 时按首板记 1。
copy_table zb_pool \
  "code,trade_date,first_limit_time,limit_days,seal_amount,status,open_times,ingested_at" \
  "SELECT code, trade_date,
          (trade_date + coalesce(first_seal, time '00:00')) AT TIME ZONE 'Asia/Shanghai',
          greatest(coalesce((raw #>> '{zttj,days}')::int, 1), 1),
          0,
          '炸板',
          coalesce(break_count, 0),
          now()
     FROM zb_pool"

# ── 跌停池 ───────────────────────────────────────────────────────────────────
# days = 连续跌停天数（→ limit_days）；源侧无封单额，记 0 并在 status 上说明是跌停。
copy_table dt_pool \
  "code,trade_date,first_limit_time,limit_days,seal_amount,status,ingested_at" \
  "SELECT code, trade_date,
          NULL,
          greatest(coalesce(days, 1), 1),
          0,
          '跌停',
          now()
     FROM dt_pool"

# ── 板块水位 ─────────────────────────────────────────────────────────────────
# share_bp 是万分比（16.80 = 0.168%），我方 share 是 0~1 小数；rank_pct/crowd/share_delta
# 源侧没有，留 NULL（不填 0 冒充）。kind 保留源侧四口径 concept/industry/sw1/sw2。
copy_table sector_daily \
  "board_code,board_name,kind,trade_date,share,rank_pct,crowd,share_delta,ingested_at" \
  "SELECT board_code, board_name, kind, trade_date,
          round(share_bp / 10000, 4),
          NULL, NULL, NULL,
          now()
     FROM sector_daily
    WHERE board_code IS NOT NULL"

# ── 集合竞价 ─────────────────────────────────────────────────────────────────
# match_ratio = 竞价成交额 / 昨日成交额（取该股上一根日线，停牌断层取最近一根）。
copy_table auction_daily \
  "code,trade_date,auction_price,auction_volume,auction_amount,match_ratio,ingested_at" \
  "SELECT a.code, a.trade_date,
          round(a.price, 3),
          round(a.volume * 100)::bigint,
          round(a.amount, 2),
          round(a.amount / nullif(k.amount, 0), 4),
          now()
     FROM auction_daily a
     LEFT JOIN LATERAL (
       SELECT k.amount
         FROM kline_daily k
        WHERE k.code = a.code AND k.trade_date < a.trade_date
        ORDER BY k.trade_date DESC
        LIMIT 1
     ) k ON true
    WHERE a.price > 0"

# ── 资讯 ─────────────────────────────────────────────────────────────────────
# 源 ts 是 epoch 秒；topics 由 sectors + stocks 合成（带 type 区分），GIN 索引可查。
# 源 id 已带来源前缀（cls-/wscn-/…），直接当主键。
copy_table news \
  "id,source,title,content,topics,published_at,ingested_at" \
  "SELECT n.id, n.source, n.title, nullif(n.content, ''),
          coalesce((
            SELECT jsonb_agg(jsonb_build_object('type', 'sector', 'name', s ->> 'name'))
              FROM jsonb_array_elements(coalesce(n.sectors, '[]'::jsonb)) s
          ), '[]'::jsonb)
          ||
          coalesce((
            SELECT jsonb_agg(jsonb_build_object(
                     'type', 'stock', 'name', s ->> 'name', 'code', s ->> 'code'))
              FROM jsonb_array_elements(coalesce(n.stocks, '[]'::jsonb)) s
          ), '[]'::jsonb),
          to_timestamp(n.ts),
          now()
     FROM news n
    WHERE n.id IS NOT NULL AND n.title IS NOT NULL AND n.ts IS NOT NULL"

log "ANALYZE …"
"${PSQL[@]}" -d "$DST_DB" -c "ANALYZE;"
log "完成。核对：SELECT relname, n_live_tup FROM pg_stat_user_tables ORDER BY n_live_tup DESC;"
