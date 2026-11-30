# 文献初判模板

按自己的配置填写下列占位符。对每条输入记录，依据所给文献信息和定义填写初判，沿用输入的 `id`。每行输出一个 JSON 对象。

| 输入 | 内容 |
| --- | --- |
| `<READER_PROFILE>` | 阅读范围和目的。 |
| `<TOPIC_DEFINITIONS>` | 分类配置中的主题代码与定义。 |
| `<BADGE_DEFINITIONS>` | 分类配置中的徽章代码与定义。 |
| `<SPECIES_CODES>` | 分类配置 `species` 中的物种代码与显示名称，配置省略 `species` 时可留空。 |
| `<R_DEFINITIONS>` | 分类配置中各整数阅读优先级的含义。 |
| `<RECORD>` | 待判定记录的 ID、题名及可用的文献信息。 |

| JSON 字段 | 值 |
| --- | --- |
| `id` | 必填。与输入记录一致的非空字符串。 |
| `topic` | 必填。配置中的一个主题代码。 |
| `R` | 必填。配置中定义的整数优先级。 |
| `use` | 必填。徽章代码数组，无徽章时写 `[]`。 |
| `title` | 直接运行 `run` 时必填，沿用输入题名。通过 `merge` 合并时从书目记录取得。 |
| `alt` | 可选。备选主题代码，无备选时可填 `null`。 |
| `conf` | 可选。填写 `high`、`mid`、`low` 或 `null`。 |
| `why`、`why_use` | 可选。填写时用非空字符串简述主题判定和给出徽章的依据。无徽章时将 `why_use` 省略或填 `null`。 |
| `facts`、`badge_primary_results` | 可选。分别填写规则所需的结构化事实对象、以主要结果支持的徽章代码数组。 |
| `species` | 可选。填写物种代码数组。分类配置定义了 `species` 时，从 `<SPECIES_CODES>` 选取代码。配置省略 `species` 时，可填写由 ASCII 字母、数字、下划线或连字符组成的非空代码。 |
| `src` | 可选。初判来源标签，仅用 ASCII 字母、数字、下划线和连字符。 |

直接运行 `run` 时，可随初判附带 `keywords`、`authors`、`year`、`journal`、`abstract`、`doi`、`pmid` 等书目字段。使用 `merge` 时，书目字段来自与 `id` 匹配的输入记录。

以下是一条玩具配置初判。[玩具分类](../configs/toy/taxonomy.yaml)、[玩具夹具](../fixtures/toy/judgments.jsonl)

```json
{"id":"toy-01","title":"Proofing schedules and the firmness of rolls","topic":"BK","R":3,"use":["CR"],"conf":"high"}
```
