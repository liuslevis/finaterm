# A股银行股息定投回测

三类银行（国有大行 / 股份制 / 头部城商行）× 选股（市值TopN / 股息率TopN）× N∈{4,6} × 起投年 2015–2025，
每年首个交易日定投 1 万元，持有不卖，对比"吃股息（分红取现）"和"股息再投资"两种模式，基准为同节奏定投沪深300全收益。

```powershell
cd predictor\cn_bank_dividend
python backtest.py              # 数据缓存在 raw/（超过 1 天自动刷新），结果写入 output/
python -m unittest test_backtest
```

输出：
- `output/REPORT.md` — 各指标透视表（XIRR、最大回撤、最差浮亏、股息/成本、夏普、最长水下期占比）及综合排名
- `output/summary.csv` — 全部 264 个变体 × 指标
- `output/yearly_returns.csv` — 每个变体的逐年时间加权收益
- `output/picks.csv` — 2015 起投时每年实际买入的股票

数据来源：新浪（akshare `stock_zh_a_daily` 不复权价、`stock_history_dividend_detail` 分红/配股），中证指数 H00300。
脚本会用工商银行再投资收益和新浪后复权价交叉校验。

假设与局限：
- 市值TopN 使用当前市值静态排名（有前视/幸存者偏差）；股息率TopN 用买入日过去 365 天派息/股价，无前视。
- 当年未上市的入选股跳过（如 2015 年城商行只有宁波/北京/南京）。
- 允许碎股；佣金 0.025%；长期持有（>1 年）股息免税，故不扣税。
- 配股视为全额认购，认购款计入本金；"吃股息"模式下分红取出不计利息。
