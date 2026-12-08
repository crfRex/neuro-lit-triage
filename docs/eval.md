# 质量评测

## 目的与边界

此工作流提供抽样、独立盲标和汇总的方法。结果来自使用者自己的数据，默认私有。报告仅描述本次样本及加权估计所覆盖的层，质量结论由使用者审阅后自行判断。

## 评测对象

默认以应用配置规则后的最终输出为对象，包括主主题、阅读优先级 `R` 和徽章。分类配置定义可用的主题、级别与徽章。使用 `--no-correct` 时，评测对象为固定初判。

## 事先定义判对口径

- 阅读优先级以级别精确一致为准。另报相差不超过一级的比例。模型与人工的级别差绝对值达到两级即列为大偏差，并区分模型偏高与偏低。
- 主主题按单标签精确一致计算。模型的备选主题另作参考。
- 徽章按集合精确一致计算，并另报逐徽章的 precision 和 recall。代码顺序与重复填写不影响集合比较。

## 抽样

按模型最终的 `R` 分层。默认尽量均分名额，余数优先给总体较大的层，同规模时优先较低级别。层内先按主主题分组，以固定种子打乱组内顺序，再按主题轮转抽取。可用 `--allocation` 设置各层名额；此时以名额之和为总量。

将曾用于开发、规则调整或提示词调试的记录通过 `--exclude-ids` 排除。排除表每行一个标识，空行和以 `#` 开头的注释可忽略。可先试标十条并计时，再决定总量，建议六十到一百条。置信区间的宽度取决于实际纳入的层内标注量。同样的总量分给更多层时，样本较少的层可能出现很宽的区间。

抽中的所有记录会再次打乱，再生成 `sample_no`。给定抽中的记录，表中任一固定长度的前缀，在每个层内都是从该层抽中记录取得的简单随机子集。可以按表序标到预定条数即停。报告按各层实际纳入的标注条数计算权重。主题轮转会影响各主题入选的机会，前缀随机性仅适用于已经抽中的记录。

## 标注规程

标签由使用者独立盲标。默认的 `annotation_sheet.csv` 只提供标识、阅读材料和待填字段。标注者不得先看模型输出再确认，也不得打开 `annotation_key.csv`。含模型列的 `--show-model` 版本仅供审阅，容易影响判断。

- `sample_no`、`id` 和阅读材料保持原样。显示材料由标题、年份、期刊、关键词和摘要组成。提供 `--records` 时，其中的值优先于初判中的同名字段，包括空字符串和空列表。遇到 `null` 或缺字段时回退到初判。两处都缺的单元格留空。
- `R_true` 填配置中定义的整数级别，`topic_true` 填最合适的一个主主题代码。
- `badges_true` 用分号分隔徽章代码，无徽章填 `NONE`。尚未标注时将三个标签字段全部留空。部分填写会报错。
- 拿不准时仍填写完整标签，在 `unsure` 填 `Y`，可在 `note` 写下原因。报告会汇总存疑条目，也可用 `--exclude-unsure` 将它们排除后查看结果。

标注表、键文件、原始记录和报告保存在仓库外或 `data/` 下，不提交、不公开。

## 指标

- 层内每条权重 = 层总体条数 ÷ 该层实际纳入的标注条数。没有纳入标注的层不参与加权估计。将 `sample_meta.json` 与原始键文件放在同一目录，可识别抽样名额为零的层。
- 精确一致比例 = 一致条数 ÷ 纳入条数。加权版本以对应的权重和替代条数。
- Precision = 命中数 ÷ 模型预测为该类的条数。Recall = 命中数 ÷ 人工标为该类的条数。阅读优先级的加权 recall 使用加权混淆矩阵。
- F1 = 两倍命中数 ÷（人工支持数 + 模型支持数）。Jaccard = 交集大小 ÷ 并集大小，两个空集记为完全一致。
- Cohen’s κ = 一减去观察分歧与随机期望分歧之比。阅读优先级的二次加权以级别差的平方衡量分歧。
- 原始比例用 Wilson 区间。加权估计及其他统计量用分层 bootstrap 百分位区间，在各层内按纳入条数有放回地重采样，使用固定种子。只用结果有定义的重采样计算区间。
- 报告会提示标注量较少的层及支持条数较少的类别。分母为零时相应指标显示为 `n/a`。层内只有单条标注时，重采样不会产生层内变化。

## 命令示例

在项目根目录运行以下命令。虚构演示的摘要文件可直接用作显示材料。

```sh
PYTHONPATH=src python3 -m neuro_lit_triage.eval_sample --config configs/demo_neuro \
  --judgments fixtures/demo_neuro/judgments.jsonl --records fixtures/demo_neuro/abstracts.jsonl \
  --out-dir data/eval-demo/
cp data/eval-demo/annotation_sheet.csv data/eval-demo/annotation_labels.csv
```

将 `annotation_labels.csv` 和 `codebook.md` 交给标注者。按代码表填写标签并保存为 UTF-8 CSV，再在保留键文件的目录中生成私有报告。

```sh
PYTHONPATH=src python3 -m neuro_lit_triage.eval_report --config configs/demo_neuro \
  --key data/eval-demo/annotation_key.csv --labels data/eval-demo/annotation_labels.csv \
  --out data/eval-demo/report.md --json data/eval-demo/report.json
```

报告默认不显示标题。需要定位大偏差记录时，可为报告命令附加 `--show-titles --records fixtures/demo_neuro/abstracts.jsonl`。命令默认拒绝覆盖既有输出文件，确需覆盖时加入 `--force`。

## 冻结与可追溯

评测前冻结提示词、分类、规则和固定初判，并事先确定判对口径、排除名单及标注停止条件。`sample_meta.json` 记录初判文件、分类文件、所用规则文件和键文件的 SHA-256，以及种子、名额、总体和排除条数。规则修正条数在排除记录前统计，层总体在排除后统计。将元数据与原始键文件一同保存。

## 局限

单标注者的标签反映其阅读判断。层内主题轮转可能改变样本相对于层总体的主题分布，按 `R` 加权无法补偿这种层内差异。存疑排除或挑选个别记录标注也可能改变层内分布。区间只反映已纳入记录在指定重采样方式下的变动，不检验对其他数据、配置或标注者的泛化。可优先为未覆盖或区间较宽的层增加独立盲标样本。

## 模型评委与交叉一致性

可用另一位模型评委独立判断同一批记录，再与现有判断做交叉核对。一致性反映这些来源在当前样本上的判断有多接近。各来源地位相同，判断是否妥当仍由使用者审阅。

先准备包含 `id` 和 `doi` 的 CSV，并设置用于 PubMed 请求的 `NCBI_EMAIL`。已有访问密钥时可通过 `NCBI_API_KEY` 提供。查询后仅用 PubMed 返回的书目信息和摘要作为模型的记录材料。缺少 DOI、未能确认 PMID 或没有摘要的记录会被排除，并在查询结果中按状态统计。用 `pubmed_matches.csv` 核对排除原因，用 `pubmed_summary.json` 查看状态汇总及本次查询的原始响应文件清单。

```sh
PYTHONPATH=src python3 -m neuro_lit_triage.pubmed_doi --config configs/pubmed \
  --input data/cross-check/doi.csv --out-dir data/cross-check/pubmed
```

从 PubMed 查询结果中读取 `pubmed_records.jsonl` 运行模型评委。命令逐条接收记录标识、标题、摘要、期刊、年份与关键词，可用 `--fields` 缩小字段范围。命令接收的记录数据中没有其他来源的判断。输入含判断列时默认报错，`--allow-extra-fields` 只允许读取带有这些列的文件，发送时仍过滤它们。可用 `--prompt-id-field pmid` 让评委看到 PMID，输出仍按原始 `id` 对齐。运行前在仓库以外创建空临时目录，将它配置为评委命令的工作目录。

将以下占位内容保存为运行配置。用实际的可执行文件、模型标识和临时目录替换尖括号字段，并按所用命令的参数要求调整模板。采用文件传递提示词时，将 `prompt_via` 设为 `file`，并在命令参数中加入 `{prompt_file}`。

```json
{
  "name": "<评委名称>",
  "model": "<模型标识>",
  "command": ["<cli>", "--print", "--model", "{model}"],
  "prompt_via": "stdin",
  "cwd": "<仓库以外的空临时目录>",
  "env": {},
  "quota_patterns": ["quota", "rate limit"]
}
```

以下示例假定已准备 `data/taxonomy/` 中的分类和规则，以及 `data/cross-check/` 内的提示词和运行配置。先加 `--dry-run` 检查渲染出来的提示词。遇到配额限制会停止，可用 `--resume` 跳过已有有效输出的记录继续运行。元数据记录输入哈希和本次运行的状态汇总。追加 `--raw-dir` 可保留评委原始响应，供私下核对。

```sh
PYTHONPATH=src python3 -m neuro_lit_triage.judge --config data/taxonomy \
  --prompt data/cross-check/prompt.md --runner data/cross-check/runner.json \
  --records data/cross-check/pubmed/pubmed_records.jsonl --prompt-id-field pmid \
  --out data/cross-check/second.jsonl
```

可请人工独立盲标一个小子集，作为第三个来源。允许仅标注其中部分行。待标行的标签字段全部留空，已标行填写完整。比较按每对来源共同具有有效判断的记录计算，并列出各侧缺失的标识。JSONL 默认应用配置规则，可用 `--no-correct` 指定跳过规则的来源。键文件和人工标注表按已有标签比较。需要查看来源分组时，提供带 `id` 的分组表及分组字段，也可指定样本编号来显示记录标识。

```sh
PYTHONPATH=src python3 -m neuro_lit_triage.agreement --config data/taxonomy \
  --source first=data/cross-check/annotation_key.csv \
  --source second=data/cross-check/second.jsonl \
  --source human=data/cross-check/annotation_labels.csv \
  --out data/cross-check/agreement.md --json data/cross-check/agreement.json
```

分组样本较少时报告会提示。比例使用 Wilson 区间，其他统计量使用按记录重采样的 bootstrap 百分位区间。原始响应、判断和报告均为私有材料，经所有者审阅后方可将结果写入 README 或简历。
