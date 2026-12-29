"""竞价过程探针（只读，不写库、不下单）。

用途：在 09:15–09:25 用真实源抓同一批票，回答 docs/design/auction-process-capture.md §5.3 的 V1–V7。
用法：
    python scripts/probe_auction_process.py --until 09:26 --interval 3 --out data/raw/auction_probe/20261210
    python scripts/probe_auction_process.py --report data/raw/auction_probe/20261210
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import time
from datetime import datetime
from pathlib import Path

import httpx

CODES = ["600000", "000001", "300750", "688981", "830799",
         "002594", "601318", "603259", "000651", "300059"]

SINA = "https://hq.sinajs.cn/list="
TENCENT = "https://qt.gtimg.cn/q="
EM = "https://push2.eastmoney.com/api/qt/stock/get"


def sina_symbol(code: str) -> str:
    return ("sh" if code[0] in "56" else "bj" if code[0] in "489" else "sz") + code


def em_secid(code: str) -> str:
    return ("1." if code[0] in "56" else "0." if code[0] in "03" else "0.") + code


def parse_sina(text: str) -> list[dict]:
    out = []
    for line in text.splitlines():
        if "=\"" not in line:
            continue
        # 新浪行形如 `var hq_str_sh600000="浦发银行,10.17,..."`：
        # 行首字段 p[0] 是中文名，代码只能从 `hq_str_<symbol>` 前缀取。
        head, body = line.split('="', 1)
        symbol = head.strip().rsplit("_", 1)[-1]  # hq_str_sh600000 → sh600000
        if len(symbol) != 8 or symbol[:2] not in ("sh", "sz", "bj"):
            continue
        body = body.rstrip('";')
        p = body.split(",")
        if len(p) < 32:
            continue
        out.append({
            "source": "sina", "code": symbol[2:], "name": p[0],
            "price": p[3], "prev_close": p[2], "open": p[1],
            "volume": p[8], "amount": p[9],
            "bid1_price": p[11], "bid1_vol": p[10],
            "ask1_price": p[21], "ask1_vol": p[20],
            "src_date": p[30], "src_time": p[31], "status": p[32],
        })
    return out


def parse_tencent(text: str) -> list[dict]:
    out = []
    for line in text.split(";"):
        if '="' not in line:
            continue
        p = line.split('="', 1)[1].rstrip('";\n').split("~")
        if len(p) < 40:
            continue
        out.append({
            "source": "tencent", "code": p[2], "name": p[1],
            "price": p[3], "prev_close": p[4], "open": p[5],
            "volume": p[6], "amount": p[38],
            "bid1_price": p[9], "bid1_vol": p[10],
            "ask1_price": p[19], "ask1_vol": p[20],
            "src_ts": p[30],
        })
    return out


async def fetch_sina(client: httpx.AsyncClient) -> list[dict]:
    url = SINA + ",".join(sina_symbol(c) for c in CODES)
    r = await client.get(url, headers={"Referer": "https://finance.sina.com.cn/"})
    return parse_sina(r.content.decode("gbk", "replace"))


async def fetch_tencent(client: httpx.AsyncClient) -> list[dict]:
    url = TENCENT + ",".join(sina_symbol(c) for c in CODES)
    r = await client.get(url, headers={"Referer": "https://gu.qq.com/"})
    return parse_tencent(r.content.decode("gbk", "replace"))


async def fetch_em(client: httpx.AsyncClient) -> list[dict]:
    out = []
    for code in CODES:
        try:
            r = await client.get(
                EM,
                params={"secid": em_secid(code),
                        "fields": "f43,f44,f45,f46,f47,f48,f57,f58,f60,f86,f169,f170"},
                headers={"Referer": "https://quote.eastmoney.com/"},
            )
            d = (r.json() or {}).get("data") or {}
            if d:
                out.append({"source": "eastmoney", "code": code,
                            "price": d.get("f43"), "volume": d.get("f47"),
                            "amount": d.get("f48"), "src_ts": d.get("f86")})
        except Exception as exc:  # 单票失败不影响整帧
            out.append({"source": "eastmoney", "code": code, "error": str(exc)})
    return out


async def run(until: str, interval: float, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    frames = (out_dir / "frames.jsonl").open("a", encoding="utf-8")
    async with httpx.AsyncClient(timeout=5.0) as client:
        while datetime.now().strftime("%H:%M") <= until:
            now = datetime.now()
            if not ("09:14" <= now.strftime("%H:%M") <= until):
                await asyncio.sleep(1)
                continue
            stamp = now.strftime("%H%M%S")
            for name, fn in (("sina", fetch_sina), ("tencent", fetch_tencent), ("em", fetch_em)):
                try:
                    rows = await fn(client)
                except Exception as exc:
                    rows = [{"source": name, "error": str(exc)}]
                (out_dir / f"{stamp}_{name}.json").write_text(
                    json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
                for row in rows:
                    row["captured_at"] = now.isoformat(timespec="milliseconds")
                    frames.write(json.dumps(row, ensure_ascii=False) + "\n")
            frames.flush()
            await asyncio.sleep(max(0.0, interval - (time.time() % interval)))
    frames.close()


def report(out_dir: Path) -> None:
    rows = [json.loads(x) for x in (out_dir / "frames.jsonl").read_text(encoding="utf-8").splitlines()]
    keys = sorted({k for r in rows for k in r})
    with (out_dir / "report.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)
    print(f"{len(rows)} 行 → {out_dir / 'report.csv'}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--until", default="09:26")
    ap.add_argument("--interval", type=float, default=3.0)
    ap.add_argument("--out", type=Path, default=Path("data/raw/auction_probe"))
    ap.add_argument("--report", type=Path)
    a = ap.parse_args()
    if a.report:
        report(a.report)
    else:
        asyncio.run(run(a.until, a.interval, a.out))
