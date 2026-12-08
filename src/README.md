# 源码

`neuro_lit_triage` 使用 Python 标准库。命令见[仓库首页](../README.md)。

- `yaml_subset.py` 读取缩进式映射和列表，支持字符串、整数、布尔值和空值。可用 `[]` 和 `{}` 表示空集合，其他行内集合、锚点和自定义标签超出该子集。
- `config.py` 与 `judgments.py` 校验配置和固定初判。初判至少包括 `id`、`title`、`topic`、`R`、`use`，`alt` 可为空。导出可读取初判中附带的 `keywords`、`year`、`journal`、`abstract`、`src` 和 `conf`。未提供 `src` 时使用 `fixed`。
- `engine.py` 按配置处理初判的主题、阅读优先级和徽章，并用同一批固定初判比较两份规则的结果。
- `ris.py` 输出带标签和原有关键词的 RIS。
- `pubmed.py` 支持通过 E-utilities 拉取记录、离线预检请求计划，以及从本地 efetch XML 写出记录。两种写入模式使用相同的 JSONL 格式，`public.jsonl` 仅含 PMID、DOI 和 `labels`。
- `evaluation.py` 实现分层抽样、标签校验、指标和置信区间计算。`eval_sample.py` 生成盲标表、独立键文件、代码表和抽样元数据，`eval_report.py` 读取独立盲标结果，生成私有 Markdown 报告及可选 JSON。
- `pubmed_doi.py` 按 DOI 核验 PubMed 记录，`judge.py` 逐条调用外部评委命令（命令模板由配置文件给出），`agreement.py` 汇总判断来源之间的一致性。
