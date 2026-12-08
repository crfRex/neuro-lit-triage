# 通用文献检索、分诊、打标签与 RIS 导出工具

[![CI](https://github.com/crfRex/neuro-lit-triage/actions/workflows/ci.yml/badge.svg)](https://github.com/crfRex/neuro-lit-triage/actions/workflows/ci.yml)

本项目提供文献检索 → 分诊 → 打标签 → RIS 导出的工作流。代码通用于不同领域，由配置决定文献主题、阅读优先级和徽章。神经科学只用作演示领域。下文的分诊示例使用面包主题的玩具配置，PubMed 查询示例也使用这一领域的检索词。

## 安装

仓库地址：https://github.com/crfRex/neuro-lit-triage

```sh
git clone https://github.com/crfRex/neuro-lit-triage.git
cd neuro-lit-triage
```

获取项目后，在项目根目录运行以下命令。项目只使用 Python 标准库，已在 Python 3.9 上验证，无需安装依赖。

## 快速开始

```sh
mkdir -p data
PYTHONPATH=src python3 -m neuro_lit_triage run --config configs/toy \
  --judgments fixtures/toy/judgments.jsonl --out-ris data/toy.ris
```

`run` 读取固定初判，按配置应用规则，再把原始关键词与生成的标签一起写到 RIS 的 `KW` 字段。主题 `topic` 表示文献归类，整数 `R` 表示阅读优先级，`use` 列出文献符合的徽章。以第一条面包示例为例，主题 `BK`、优先级 `3` 和徽章 `CR` 分别生成 `breadTopic_BK`、`breadRead_3` 和 `breadMethod_CR`，可用于组合筛选。分类配置定义代码、含义和标签前缀，规则配置决定如何修正初判。[玩具分类](configs/toy/taxonomy.yaml)、[玩具规则](configs/toy/rules.yaml)、[夹具说明](fixtures/README.md)

写入命令默认要求输出路径解析后位于项目的 `data/` 下，程序会解析符号链接和 `..`。如需写到其他目录，须显式加 `--force`。Git 忽略 `data/` 和生成的 RIS 文件，测试用的 RIS 黄金文件纳入版本控制。

### 比较规则

下面生成一份不保留徽章的玩具规则，并用同一批固定初判比较两份规则。

```sh
sed 's/^  limit: 1$/  limit: 0/' configs/toy/rules.yaml > data/toy-rules-example.yaml
PYTHONPATH=src python3 -m neuro_lit_triage diff --config configs/toy \
  --judgments fixtures/toy/judgments.jsonl \
  --rules-old configs/toy/rules.yaml --rules-new data/toy-rules-example.yaml
```

`diff` 输出有变化的记录 ID、字段及新旧值。本例中 `toy-01` 的 `use` 从 `["CR"]` 变为 `[]`。如需检查改变主题定义后对初判的影响，请先按新定义重新判定。

### 神经科学演示

用六条虚构记录运行第二套配置，再比较将徽章上限从两个改为一个的结果。[演示配置与规则](docs/demo_neuro.md)

```sh
mkdir -p data
PYTHONPATH=src python3 -m neuro_lit_triage run --config configs/demo_neuro \
  --judgments fixtures/demo_neuro/judgments.jsonl --out-ris data/demo_neuro.ris
sed 's/^  limit: 2$/  limit: 1/' configs/demo_neuro/rules.yaml > data/demo-neuro-rules-example.yaml
PYTHONPATH=src python3 -m neuro_lit_triage diff --config configs/demo_neuro \
  --judgments fixtures/demo_neuro/judgments.jsonl \
  --rules-old configs/demo_neuro/rules.yaml --rules-new data/demo-neuro-rules-example.yaml
```

`demo-01` 的 `use` 从 `["CF", "EP"]` 变为 `["CF"]`。

## 示例输出

以下输出来自在项目根目录实际运行上一节的神经科学演示命令，数据全部是虚构夹具。

```mermaid
flowchart LR
    A[PubMed 检索或本地 XML] --> B[fetch：书目记录 JSONL]
    B --> C[merge：并入人工初判]
    C --> D[run：按配置规则修正初判]
    D --> E[RIS：原始关键词加生成标签]
    E --> F[EndNote 或 Zotero 按标签筛选]
    D --> G[diff：比较两份规则的影响]
```

`run` 成功时不在终端打印内容，只写出 RIS。`diff` 的终端输出如下：

```text
[
  {
    "id": "demo-01",
    "fields": {
      "use": {
        "old": [
          "CF",
          "EP"
        ],
        "new": [
          "CF"
        ]
      }
    }
  }
]
```

按生成的主题标签和阅读优先级标签查看每条记录的分组：

```sh
awk '/^ID/{id=$3} /^KW  - demoT_/{t=$3} /^KW  - demoR/{r=$3} /^ER/{print id, t, r}' data/demo_neuro.ris
```

```text
demo-01 demoT_N02 demoR2
demo-02 demoT_N03 demoR4
demo-03 demoT_N04 demoR2
demo-04 demoT_Z01 demoR1
demo-05 demoT_Z01 demoR1
demo-06 demoT_N01 demoR5
```

`data/demo_neuro.ris` 中第一条记录如下。原始关键词之后依次是阅读优先级、徽章、分组、主题、来源和置信度标签。

```text
TY  - JOUR
ID  - demo-01
TI  - [FICTIONAL] Release at active zones across bouton shapes
AU  - Example, Author One
DO  - 10.5555/demo-neuro-01
KW  - active zone
KW  - release
KW  - demoR2
KW  - demoU_CF
KW  - demoU_EP
KW  - demoG_N02
KW  - demoT_N02
KW  - demoSRC_fixed
KW  - demoCONF_high
ER  -
```

## PubMed fetch

### 离线与预检

`--dry-run` 显示查询词、`retmax`、不计重试的预计请求数上限、节流和适用的大任务警告。预检不访问网络，也不写输出。实际命中数只能在线查询。联系邮箱缺失、使用占位值或保留域名时，预检仍会继续，并提示在线模式会拒绝抓取。

`--offline --from-xml PATH` 读取本地 efetch XML，无需查询词、邮箱或密钥，也不访问网络。它写出 `records.jsonl`、`public.jsonl`、输入 XML 的副本 `efetch-001.xml` 和来源清单 `manifest.json`。`--retmax` 用于在线查询和预检。请给离线演示与在线拉取使用各自的输出目录。

```sh
PYTHONPATH=src python3 -m neuro_lit_triage fetch --dry-run \
  --query "bread storage" --retmax 3
PYTHONPATH=src python3 -m neuro_lit_triage fetch --offline \
  --from-xml tests/fixtures/pubmed/efetch_fictional.xml --out-dir data/pubmed-offline
```

如果输出目录已有 `esearch.xml` 或其他 `efetch-*.xml`（`efetch-001.xml` 除外），离线模式默认拒绝写入。可换用新的输出目录，也可加 `--force` 继续写入并保留这些旧 XML。

### 在线拉取

在线模式需要网络和有效的 NCBI 联系邮箱。运行前请将 `NCBI_EMAIL` 设为你本人拥有的真实邮箱地址。未设置时，程序读取配置中的 `email`。邮箱缺失、使用占位值或保留域名时，程序会在发出请求前报错退出。

默认配置为 `configs/pubmed/fetch.yaml`。`--retmax` 可覆盖条数上限（最高 10,000）。可通过 `NCBI_API_KEY` 环境变量提供 API 密钥。

```sh
PYTHONPATH=src python3 -m neuro_lit_triage fetch \
  --query "bread storage" --retmax 3 --out-dir data/pubmed
```

终端显示检索命中数和实际写入的记录数。受 `--retmax` 截断时，程序会警告并建议提高上限或缩小查询范围。若返回的记录少于命中数且无法确认是上限所致，程序也会提示数量不足。

单次请求遇到 HTTP 429、5xx 或暂时性网络错误时最多重试 3 次，基础等待依次为 1、2、4 秒。若响应的 `Retry-After` 指定更长的等待，则采用该值，最多等 30 秒。所有请求均遵守每秒至多 3 次的节流限制。其他 4xx 响应立即报错。

`records.jsonl` 的 `id` 使用 PMID 字符串，`source_db` 记录数据来源。`authors` 保留 Unicode，个人姓名使用「姓, 名或首字母」，团体作者使用团体名。结构化摘要保留节标题和分节换行。`public.jsonl` 只包含 `pmid`、`doi` 和 `labels`，缺失的 DOI 为 `null`，`labels` 初始为空对象。[公开边界](docs/public_boundary.md)

### 来源清单与覆盖

两种写入模式成功后都在输出目录保存本地 `manifest.json`，记录模式、时间戳、工具版本、检索命中数和实际写出的记录数。在线来源记录原始查询词和服务端地址的 SHA-256 摘要。离线来源记录 XML 文件名和内容的 SHA-256 摘要，检索命中数为 `null`。

已有清单的模式或来源与本次不同，或清单无法读取时，默认拒绝覆盖。可换用新的输出目录，或加 `--force` 覆盖清单并写入本次结果。旧目录没有清单时沿用原有检查。同一目录同时只允许一个抓取进程写入。如果进程异常终止后留下 `.fetch-in-progress` 空目录，确认没有进程在使用该输出目录后，即可移除空目录并重试。

### 增量抓取

在线抓取和 `--offline --from-xml` 都可加 `--incremental`。在新目录执行以下离线命令两次：

```sh
PYTHONPATH=src python3 -m neuro_lit_triage fetch --offline --incremental \
  --from-xml tests/fixtures/pubmed/efetch_fictional.xml --out-dir data/pubmed-incremental-demo
```

```text
Listed 3 records, 0 already seen, fetched 3 new.
Listed 3 records, 3 already seen, fetched 0 new.
```

`state.json` 保存最近一次运行的统计、已抓取 PMID 和已合并初判的 ID。每次增量抓取覆盖写入的 `records.jsonl` 和 `public.jsonl` 只包含本次新记录，示例第二次运行时两者均为空。`records-all.jsonl` 按 PMID 累积记录。有状态的目录会保留未覆盖的旧 XML 批次。常规抓取会保留已有状态文件并提示本次未更新状态。

在线状态绑定检索式和服务端地址，离线状态可以接收不同 XML 文件。状态无效或来源冲突时，可另选输出目录，或加 `--force` 重建状态。在线增量只检查本次列出的 PMID。命中数大于列出数时，`--retmax` 范围外的新记录需要提高上限才能纳入检查。

给 `merge` 加 `--state data/pubmed-incremental-demo/state.json`，并将 `--records` 指向该目录的 `records-all.jsonl`。合并会跳过状态中已有初判的 ID，报告跳过数，并在成功后登记本次合并的 ID。

### 检索式检查

在线抓取、`--dry-run` 和 `check-query` 都支持在 `fetch.yaml` 中配置 `query: 'bread[tiab] OR flour[tiab]'`。`--query` 可覆盖配置，未配置 `query` 时须提供 `--query`。

```sh
PYTHONPATH=src python3 -m neuro_lit_triage check-query --query 'bread and flour[loaf]'
```

```text
WARNING lowercase-operator 6: Boolean operators should be uppercase: AND.
WARNING unknown-field-tag 15: Unknown field tag in this check's list of common tags. PubMed supports additional tags.
Query check: 0 error(s), 2 warning(s).
```

提示位置从 0 起按字符计数。发现语法错误时退出码为 `1`，只有警告时为 `0`。在线抓取和预检也会在发出请求前执行本地检查。`check-query --online` 在本地检查通过后请求 PubMed 命中数、检索式翻译和响应提示，沿用在线抓取的联系邮箱与密钥设置，不写文件。

Courtesy of the U.S. National Library of Medicine

**NLM 当前提供的数据可能比任何已保存的副本更新或更准确。** 部分摘要可能受版权保护，请将真实摘要留在本地。

## 合并人工初判

`merge` 按记录 ID 把书目元数据与初判合并。示例从玩具夹具读取元数据，在本地写入一份示范用的人工初判 CSV，然后合并并导出 RIS。抓取后可将 `--records` 指向抓取生成的 `records.jsonl`。

```sh
mkdir -p data
cat > data/toy-human.csv <<'CSV'
id,topic,R,use
toy-01,BK,3,CR
toy-02,ST,3,
toy-03,X,2,
CSV
PYTHONPATH=src python3 -m neuro_lit_triage merge --config configs/toy \
  --records fixtures/toy/judgments.jsonl --judgments data/toy-human.csv \
  --out-judgments data/toy-merged.jsonl
PYTHONPATH=src python3 -m neuro_lit_triage run --config configs/toy \
  --judgments data/toy-merged.jsonl --out-ris data/toy-merged.ris
```

人工初判也可用 JSONL，每行一个对象，填写与书目记录一致的字符串 `id`、主题 `topic`、整数 `R` 和徽章数组 `use`。UTF-8 CSV 的表头须含 `id`、`topic`、`R`，可选列有 `alt`、`use`、`conf`、`species`、`why`、`why_use`、`facts`、`badge_primary_results`、`src`。`use`、`species` 和 `badge_primary_results` 的多值以分号隔开，`use` 留空时视为空数组。填写 `facts` 时，将 JSON 对象按 CSV 规则转义。可参考 [判定模板](prompts/judgment_template.md) 中的字段说明和玩具示例。

可选字段 `species` 在 JSONL 中是物种代码数组。`taxonomy.yaml` 可用顶层 `species` 将唯一代码映射到非空显示名称。定义了映射时，填写其中的代码。省略映射时，可填写任意由 ASCII 字母、数字、下划线或连字符组成的非空代码。空映射只接受空数组，初判仍可省略该字段。

`merge` 按输入记录的顺序输出两侧 ID 匹配的记录，书目元数据以 `--records` 为准。标准错误输出两侧各自未匹配的 ID。任一输入有重复 ID 时默认报错，可用 `--duplicates first` 或 `--duplicates last` 保留该输入中最早或最晚的一行。

每条合并记录包含 `schema_version`（当前为整数 `1`）、`prompt_sha`（人工初判为 `null`）、`config_sha`（依次拼接 `taxonomy.yaml` 和 `rules.yaml` 的原始字节后取 SHA-256 摘要）和 `judge`（默认为 `human`，可用 `--judge` 设置）。旧抓取文件的 `src` 会读作 `source_db`。RIS 的判定来源标签使用初判的 `src`，合并时该字段缺省则使用 `judge`。

RIS 导出将作者逐行写入 `AU`，DOI 写入 `DO`，PMID 写入 `AN`，有 PMID 时在 `UR` 附上 PubMed 条目链接。缺失的元数据字段省略。[导入实测](docs/import_tests.md)

## 质量评测

`eval_sample` 按最终阅读优先级分层抽样，生成不含模型输出的盲标表、独立的键文件和代码表。标签由使用者独立盲标，`eval_report` 据此生成带置信区间的私有报告。本工具只提供方法，不给出质量结论。

```sh
PYTHONPATH=src python3 -m neuro_lit_triage.eval_sample --config configs/demo_neuro \
  --judgments fixtures/demo_neuro/judgments.jsonl --records fixtures/demo_neuro/abstracts.jsonl \
  --out-dir data/eval-demo/
```

抽样、盲标规程、指标和命令的完整说明见[质量评测](docs/eval.md)。

也可以按 DOI 从 PubMed 取得书目信息和摘要，逐条交给另一个命令行模型评委判定（`judge`），再用 `agreement` 比较两个判断来源（含少量人工盲标）之间的一致性。见[模型评委与交叉一致性](docs/eval.md#模型评委与交叉一致性)。

## 已知问题

EndNote 会拆开不带逗号的集体作者名、去掉标题末尾句号；Zotero 把 PMID 放在「档案位置」；两款软件都不保留 RIS 的 `ID`。详情与处理方法见[已知问题](docs/known_issues.md)。

## 贡献

| 角色 | 贡献 |
| --- | --- |
| 仓库所有者 | 负责项目决策与审阅。 |
| Codex | 协助实现配置驱动的规则、抓取、合并与导出，并编写示例和离线测试。 |

## 许可证

本项目采用 MIT 许可证，见 [LICENSE](LICENSE)。第三方数据与材料继续受各自条款约束。

## 数据边界

本项目提供方法和工具。用户自行选择数据来源并对其使用负责，须遵守所在机构及数据来源的适用条款。示例使用 PubMed 与自写虚构夹具。请将真实摘要、完整 XML、私有标注材料和凭据留在本地。默认不向外部生成式工具发送摘要。[公开边界](docs/public_boundary.md)

## 限制

- 当前导出格式为 RIS。实测中，同一份 RIS 再导入会生成重复条目。[导入实测](docs/import_tests.md)
- 工具读取人工或已保存的初判，按配置处理标签。判定质量需要另行评估。
- PubMed 在线抓取需要网络和有效的 NCBI 联系邮箱。预检、虚构 XML 解析、规则处理与导出可离线运行。[测试说明](tests/README.md)
