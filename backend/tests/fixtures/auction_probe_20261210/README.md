# 竞价过程探针回放数据（2026-12-10）

来源：`backend/scripts/probe_auction_process.py` 于 **2026-12-10 09:14–09:26**（交易日竞价窗口）
抓取的 10 只票、三源同帧快照，原始落盘在主 checkout 的
`backend/data/raw/auction_probe/20261210/`（`data/` 不入库）。

这里的 10 个文件是该目录的**子集**（`091800/092200/092400/092503/092506` × 新浪/腾讯），
内容逐字节照抄，用于 `backend/tests/test_auction_process_source.py` 的无网回放。

两点必须知道（否则会以为 fixture 缺字段）：

1. **这是探针解析后的 JSON，不是原始 GBK 响应**。探针只落了 `parse_sina`/`parse_tencent`
   的结果（见脚本），所以没有原始行可回放；测试按
   `docs/design/auction-process-capture.md` §2.2 的字段位置把 JSON 还原成 raw 行，
   数值全部来自录制数据，只有字段位置是按文档重建的。
2. **探针没保存新浪的下标 6/7**（窗口内它们恒等于买一价/卖一价，见设计稿 §5.3.1 实测结论），
   测试用 JSON 里的 `bid1_price`/`ask1_price` 回填这两个位置。
3. 名称字段在 JSON 里是 GBK 乱码（探针解码口径），测试用代码占位——解析器不读名称。

对拍基准：同目录 `report.csv`（探针产出，未随本子集复制）里的
`source/code/price/volume/bid1_*/ask1_*/src_ts` 列。
