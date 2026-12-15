AI选股助手 V1.4｜原版指标保留 + 行情缓存修复

本版基于仓库当前 V1.3 scanner.py 与原手机网页接口更新，不是前一个 V2.0预筛骨架。
保留字段契约：/api/scan、/api/status，以及结果 code/name/price/cap_yi/turnover/volume_ratio/position20/ma5/score。

数据接入：
1. 东方财富全市场快照：每次扫描最多请求一次；15分钟内优先读SQLite缓存。
2. BaoStock：历史日线用于MA5、20日位置、近20日涨停代理、7日/30日换手率；周线/月线直接取BaoStock原生频率。
3. SQLite：持久化历史K线和行情快照，Render磁盘路径/var/data。
4. BaoStock按候选股逐只拉取历史，缓存后重复扫描不再请求；首次候选股较多时可能需要较长时间。
5. 请求间隔可用环境变量 BAOSTOCK_PAUSE 调整，默认0.25秒。

重要的真实限制：
- 这是接口修复候选版，未在你的 EthioDeploy 线上环境完成实测。
- BaoStock历史日线字段含turn/pctChg/isST等；其K线接口为 query_history_k_data_plus。
- 当前总市值、最新价、量比仍来自东方财富全市场快照，因此不能保证完全消除其IP限流；快照15分钟缓存只能降低调用频率。
- 解禁、定增及一年内退市风险公告筛查没有可靠免费公告源接入，结果会明确标注未核验，不会伪称已排除。
- 当前评分通过完整技术条件后为100分；各项原权重保留为100分结构，但此版只输出最终通过项，不输出分项拆分。
- 量比为行情快照字段，不是7日累计量能指标。
- 近20日涨停仍按主板涨幅>=9.7%近似识别；特殊交易制度和ST股已先过滤，但历史风险名称仍需公告核验。
- 该工具仅用于研究，不构成投资建议。

GitHub替换建议：
覆盖 app.py、scanner.py、storage.py、requirements.txt、render.yaml；
保留并继续使用原 templates/index.html。
若此前上传过V2.0的updater.py/update_job.py，不需要在本版使用，可留在仓库但不被调用。
部署平台必须支持持久化磁盘；如果不是Render或不支持/var/data，请将DB_PATH设为可写持久化目录。
