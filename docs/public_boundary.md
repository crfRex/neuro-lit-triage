# 公开边界

本项目提供方法和工具。用户自行选择数据来源并对其使用负责，须遵守所在机构及数据来源的适用条款。示例使用 PubMed 和自写虚构夹具。

## 随包文件与本地数据

随包提供使用说明、代码、示例配置、判定模板和虚构测试数据。[夹具说明](../fixtures/README.md)、[判定模板](../prompts/judgment_template.md)

抓取输出放在 Git 忽略的 `data/` 下。含真实摘要的 `records.jsonl`、完整 XML 及其中的版权声明、可能包含检索词的 `manifest.json` 均留在本地。`public.jsonl` 只含 `pmid`、`doi` 和 `labels`，抓取时 `labels` 为空对象。

## PubMed 和 NLM

Courtesy of the U.S. National Library of Medicine

**NLM 当前提供的数据可能比任何已保存的副本更新或更准确。** 使用 PubMed 数据时应醒目注明 NLM 来源。再发布数据时应保持数据为最新版本，或醒目说明副本可能不是 NLM 当前提供的最新或最准确的数据。项目不使用 PubMed 字标或标志，也不暗示 NLM、NIH 或 HHS 背书。相关条款见 NLM 数据下载使用条款和 PubMed 年度基线数据的 `README.txt`。

部分摘要可能受出版者或作者的版权保护，请将真实摘要留在本地。PMC 开放获取子集中的文章适用各篇所列许可证，自动批量获取 PMC 内容应使用 PMC 指定的渠道。用户若打算将 PubMed 或 PMC 摘要交给外部生成式工具，须自行确认并遵守出版者、NLM 和所在机构的适用条款。相关说明见 PMC 开放获取子集和版权说明。[NCBI 政策](https://www.ncbi.nlm.nih.gov/home/about/policies/)

开发期间曾将少量采用开放许可证的摘要交给外部生成式模型，辅助起草示例。该次使用不构成一般授权，默认不向外部生成式工具发送摘要。

## 抓取与预检

- 在线 `fetch` 通过 NCBI E-utilities 调用 `esearch` 和 `efetch`。请将 `NCBI_EMAIL` 设为你本人拥有的有效联系邮箱。未设置时读取配置中的 `email`，邮箱缺失、使用占位值或保留域名时会在发出请求前报错退出。请求包含 `tool` 和 `email`，可选 API 密钥仅从环境变量读取。工具最多每秒发送三次请求。安排大批量请求或提供对外服务时，请查阅 NCBI 的调用指南。[NCBI 脚本调用指南](https://www.ncbi.nlm.nih.gov/home/about/policies/#guidelines-for-scripting-calls-to-ncbi-servers)
- `--dry-run` 离线预检查询计划，不访问网络，也不写文件。`--offline --from-xml` 可用随包虚构 XML 演示解析和写出，无需邮箱或密钥。[抓取用法](../README.md#pubmed-fetch)
