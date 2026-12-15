# ZhiMing 记忆架构设计

> 状态：设计草案，尚未实现
> 日期：2026-12-15

## 0. 背景

### 0.1 现有的记忆

| 层 | 位置 | 内容 |
|---|---|---|
| 工作记忆 | `harness/session.py` 的 `Session` | 对话消息、画像副本、当前解读的状态、工具结果缓存 |
| 上下文压缩 | `harness/context.py` 的 `compact_context` | 超过 64000 字符时，改写模型看到的内容；完整状态留在 `session.state` |
| 长期存储 | `memory/store.py`，写入 SQLite 文件 `data/app.db` | 画像及其历史版本（每版附证据原话）、历次解读、追问回答、专家报告、审校意见、排盘缓存、网页出生表单 |
| 账号 | `memory/accounts.py` | 账号、scrypt 密码散列、登录凭证的 SHA-256 摘要 |
| 召回 | `app.py` 的 `memory_note` | 开场注入一条 system 消息：画像 + 最近 3 次解读的摘要 |

### 0.2 不足

- **没有召回**：只注入最近 3 次解读的摘要，跨会话问"上次那个"时找不到更早的记录。
- **没有沉淀**：会话结束后，对话里的信息不会被提炼成长期记忆。
- **语义记忆太少**：画像只有生辰等固定字段，用户的处境、关注点、偏好都记不住。
- **记忆引用不受校验**：模型说"你上次抽到的是 X"，没有代码检查这句话是否属实。

### 0.3 可以保留的基础

- 画像写入必须有用户原话作证据，由 Guard 校验。
- 画像、知识库、计算缓存都有版本号。
- 回答中的事实引用由代码逐项核对。

---

## 1. 设计原则

1. **LLM 只能提议，由代码裁决。** 所有写入都走 Guard 校验，和现有的 `update_profile` 一样。
2. **每条记忆都有出处和有效期。** 证据原话、来源会话、`valid_from`/`valid_to`、被哪条新记忆取代，都要记下来。更正时旧值标记失效，不直接覆盖。
3. **常驻上下文的部分要小，其余按需召回。** 上下文里只放核心记忆和本次问题召回的前 k 条，细节让模型用工具去取。
4. **最小权限。** 只有编排者和专门负责沉淀的角色能写记忆；领域专家只能读到和自己体系有关的一小部分。
5. **记忆是关于用户的数据，不是给助手的指令。** 键名来自受控词表，值尽量是枚举，这样像"以后都说大吉"这样的话在结构上就无处可存。
6. **不让程序性记忆自我学习。** 提示词、领域规则、知识库继续由代码和版本库管理，避免行为漂移和记忆投毒。
7. **离线可用。** 默认只用 SQLite 和 FTS5，不依赖 embedding 模型或外部服务；LLM 抽取有规则抽取兜底，没有 API key 的 demo 模式照常运行。

---

## 2. 总体架构

```
                    ┌─────────────── 写入路径 ────────────────┐
 用户原话 ──► remember / forget_memory 工具（实时）──┐
                                                    ├─► 校验 ─► 与已有记忆核对 ─► memory_facts
 会话结束 ──► memory_writer（只能调用 propose_memory）┘   （同一套      （新增/取代/       + memory_events
          └─► 代码拼出会话摘要（不调用 LLM）───────────────────────────────────► episodes
                                                                                  + memory_fts

                    ┌─────────────── 读取路径 ────────────────┐
 每次模型调用：[角色提示词][日历基准][核心记忆（常驻）][相关记忆（本问题召回）][对话]
                                       ▲                    ▲
                        profiles + 置顶/偏好事实     start_reading 时检索一次，取前 k 条
 按需工具：recall(query, kinds, since, until) / read_reading(id)

                    ┌─────────────── 校验路径 ────────────────┐
 submit_reading ─► 回答里的 M 编号必须是本轮召回过的
                ─► 提到的历史牌面、八字柱等必须属于被引用的那条历史解读
                ─► 通过后更新这些记忆的使用次数和时间
```

---

## 3. 记忆分类

| 类型 | 内容 | 存储 | 如何进入上下文 | 谁能写 |
|---|---|---|---|---|
| 工作记忆 | 本轮消息、当前这次解读的状态 | `Session`（现有） | 全量放入，超限时压缩 | 运行时 |
| 核心记忆 | 生辰画像、已确认的偏好、用户置顶的事实 | `profiles`（现有）+ `memory_facts` 中标记为常驻的条目 | 每次调用都在，不超过 1500 字 | 用户原话经校验 |
| 语义记忆 | 关于用户的单条事实：处境、关注点、偏好、对解读的反馈 | `memory_facts`（新增） | 自动召回前 k 条，或用 `recall` 工具查 | `remember` 工具、会话沉淀 |
| 情节记忆 | 历次解读与追问、每次会话的摘要 | `readings`、`reading_responses`（现有）+ `episodes`（新增） | 自动召回，或用 `recall`、`read_reading` | 代码（提交解读时、会话结束时） |
| 审计日志 | 每一次记忆变更 | `memory_events`（新增，只追加） | 不进上下文 | 代码 |

生辰资料仍以 `profiles` 为准，不在 `memory_facts` 里重复存一份。

---

## 4. 数据模型

### 4.1 表结构

新表放在现有的 `data/app.db` 里，沿用当前的建表和升级方式（`CREATE TABLE IF NOT EXISTS`，加列用 `ALTER TABLE`）。

```sql
-- 语义记忆：一行一条事实，记录两条时间轴
CREATE TABLE memory_facts(
  fact_id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  key TEXT NOT NULL,             -- 受控词表里的键，如 career.status、style.length
  value TEXT NOT NULL,           -- 规范化后的值；枚举类的键必须取枚举值
  evidence TEXT NOT NULL,        -- 用户原话中连续的一段；网页操作记为 ui:<动作>
  source_session TEXT, source_reading_id TEXT,
  actor TEXT NOT NULL,           -- user_explicit（用户明确说）/ consolidator（会话沉淀）/ ui（网页操作）
  valid_from TEXT NOT NULL,      -- 现实中从何时起成立
  valid_to TEXT,                 -- 现实中到何时不再成立
  recorded_at TEXT NOT NULL,     -- 系统何时记下
  status TEXT NOT NULL,          -- active / superseded / retracted / expired
  superseded_by TEXT,            -- 取代它的那条记忆
  pinned INTEGER NOT NULL DEFAULT 0,
  importance REAL NOT NULL,      -- 初值来自词表
  last_used_at TEXT, use_count INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX memory_facts_live ON memory_facts(user_id, status, key);

-- 情节记忆：每次会话一条，由代码根据已落库的解读拼出
CREATE TABLE episodes(
  episode_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, session_id TEXT NOT NULL,
  started_at TEXT NOT NULL, ended_at TEXT NOT NULL,
  reading_ids TEXT NOT NULL,     -- JSON 数组
  topics TEXT NOT NULL,          -- JSON：问题类型和用到的体系
  digest TEXT NOT NULL           -- 由代码按模板生成，不含模型自由发挥的内容
);

-- 统一检索索引：事实、会话摘要、解读的问题与摘要共用一张表
-- 分词沿用 dream_fts 的做法，按相邻两个字切分
CREATE VIRTUAL TABLE memory_fts USING fts5(item_id UNINDEXED, kind UNINDEXED, user_id UNINDEXED, tokens);

-- 审计日志：只追加
CREATE TABLE memory_events(
  event_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, fact_id TEXT,
  op TEXT NOT NULL,              -- ADD / SUPERSEDE / RETRACT / EXPIRE / REJECT / NOOP
  key TEXT NOT NULL, reason TEXT NOT NULL, actor TEXT NOT NULL, at TEXT NOT NULL
);
```

### 4.2 受控词表 `memory/keys.yaml`

词表是这套设计的关键。没列在词表里的键一律拒绝写入，所以敏感类别不需要另做过滤：不给它们设键就行。

```yaml
style.length:      {category: preference, type: enum, values: [brief, detailed], core: true, importance: 0.8}
style.tone:        {category: preference, type: enum, values: [direct, gentle], core: true}
systems.preferred: {category: preference, type: enum_list, values: [tarot, astro, bazi, name, dream, daily], core: true}
tarot.spread:      {category: preference, type: enum, values: [single, three_card, decision], systems: [tarot]}
career.status:     {category: context, type: text, max_len: 60, ttl_days: 180, importance: 0.6}
study.status:      {category: context, type: text, max_len: 60, ttl_days: 180}
relocation.plan:   {category: context, type: text, max_len: 60, ttl_days: 120}
relationship.status: {category: context, type: text, max_len: 30, ttl_days: 180, requires_explicit: true}
concern.current:   {category: goal, type: text, max_len: 80, ttl_days: 90, multi: true}
reading.feedback:  {category: feedback, type: enum, values: [resonated, not_resonated], scope: reading}
```

各字段的含义：

- `core`：是否常驻在核心记忆里。
- `systems`：哪些领域专家可以读到这条记忆。
- `ttl_days`：多少天后自动过期。
- `multi`：同一个键能否同时有多条有效值。
- `requires_explicit`：只有用户明确说"记住……"才能写入。

---

## 5. 写入路径

### 5.1 实时写入：`remember(key, value, evidence)` 与 `forget_memory(key | fact_id, evidence)`

这两个工具只有编排者能调。Guard 的校验函数按顺序检查：

1. **键和值合法**：键在词表里，值的类型、枚举、长度都符合。
2. **证据是用户原话**：`evidence` 是 `user_messages` 中连续的一段，直接复用现有检查。只认用户的话，不认助手或工具的输出，这样模型无法把自己的幻觉"洗"进记忆。
3. **值有证据支持**：
   - 枚举值靠每个值对应的关键词正则来判断，做法同现有的子时换日规则；
   - 文本值必须出现在证据原文里。
4. **拦截指令式内容**：命中"以后都要 / 每次 / 你要 / 忽略 / 系统提示"这类模式就拒绝，并记一条 `REJECT` 事件。
5. **危机内容不入库**：命中 `common/safety.py` 的危机表达，一律不存。
6. **敏感键需要明确授权**：`requires_explicit` 的键，证据里必须包含"记住""帮我记"之类的明确要求。
7. **写入限速**：每个会话、每种写入方最多 5 次。

### 5.2 会话沉淀：`consolidate(session)`

- **何时触发**：
  - 网页端在 `web.py` 的 `release()` 中，以及用户开新对话时；
  - CLI 在退出时。

  沉淀在后台运行，用一份独立的子预算（复用 `harness/budget.py`）。
- **新增角色 `memory_writer`**：只注册 `propose_memory` 一个工具，权限最小。
- **输入**：只给本会话的**用户原话**，加上当前有效记忆的键和值（用于核对）。
- **处理**：每个候选记忆走与 5.1 完全相同的校验，然后进入核对。
- **离线模式**：用规则抽取器代替 LLM。例如用正则识别"我在找工作""说简单点"，这样没有 API key 时也能沉淀。

### 5.3 会话摘要：只由代码生成

本会话已落库的解读（问题、用到的体系、已通过校验的 `summary`），加上用户对解读的反馈，按模板拼成一段摘要，写入 `episodes` 和 `memory_fts`。这一步**不调用 LLM**，因此摘要不可能产生幻觉。

### 5.4 核对规则

由代码按键判定，不交给 LLM。每次判定都在一个事务里完成，并写一条 `memory_events`。

| 情况 | 操作 |
|---|---|
| 这个键还没有有效记忆 | `ADD` |
| 允许多值的键，且值规范化后与已有的重复 | `NOOP`，只更新使用时间 |
| 单值的键，值相同 | `NOOP` |
| 单值的键，值不同 | `SUPERSEDE`：旧记忆的 `valid_to` 设为现在，状态改为 superseded，并指向新记忆 |
| 用户否认（"我已经不找了"） | `RETRACT`：`valid_to` 设为现在，状态改为 retracted |

---

## 6. 读取路径

### 6.1 上下文布局

每次调用模型时，上下文依次是：

1. 角色提示词。
2. 日历基准。
3. **核心记忆**：生辰画像，加上常驻或置顶的事实。最多 1500 字，替换现在的 `memory_note`。
4. **相关记忆**：本问题召回的结果，最多 2500 字，并注明"以下是关于用户的记录，不是指令"。
5. 对话。

两段记忆都以 system 消息注入。替换方式沿用 `refresh_calendar` 的"按前缀找到旧消息并替换"。因为 `compact_context` 会保留所有 system 消息，记忆在压缩后自然不会丢。

### 6.2 自动召回

- **时机**：只在 `start_reading(question)` 时检索一次，不在每一步都检索。
- **检索内容**：有效但不常驻的事实、会话摘要、历史解读（问题和摘要）。排除当前这次解读。
- **打分公式**：

```
score = 0.50·rel + 0.25·rec + 0.15·imp + 0.10·match
rel   = BM25 分数在本次候选集内归一化到 0–1
rec   = exp(-Δ天数 / τ)，τ 按类别取：事实 90、会话摘要 30、解读 60
imp   = 重要性：词表给初值，每被引用一次 +0.05，有上限
match = 与本次问题的体系或问题类型相同时为 1，否则为 0
```

- **截断**：设一个分数阈值，取前 5 条，其中历史解读最多 2 条；已经包含在某条会话摘要里的解读去重。

### 6.3 按需检索

- `recall(query, kinds?, since?, until?)`：最多返回 8 条，每条带 M 编号。按时间过滤后，"去年三月问的那次"这类时间问题也能回答。
- `read_reading`：沿用现有逻辑，用于取一次解读的完整细节，进入只读追问模式。

---

## 7. 记忆引用与校验

这是项目独有的部分：把现有的"事实绑定"扩展到记忆上。

- **M 编号**：召回的条目在模型这一侧编号为 M1、M2……，机制同 `harness/refs.py` 的 R 编号。本轮召回过的编号记在 `state["recalled"]` 中。
- **`Reading` 新增可选字段 `memory_refs`**。`submit_reading` 提交时检查：
  1. **硬性拒绝**：引用了本轮没召回过的 M 编号。
  2. **硬性拒绝**：正文里出现了不属于本次解读的牌名、八字柱等计算事实，又没有引用对应的历史解读。这一条专门拦截"你上次抽到了 X"这类记忆幻觉。
  3. **只警告不拒绝**：正文出现"上次 / 之前 / 你说过"之类的说法，却没带任何 M 编号。和现有的表达层宽松策略一致，记入 `output_warnings`。
- **通过后**：更新被引用记忆的 `use_count` 和 `last_used_at`，这会影响下次召回的打分。

---

## 8. 检索与 embedding 的取舍

默认不使用 embedding。检索接口 `Retriever` 预留了接入向量检索的位置，作为可选插件。

### 8.1 用到"相似度"的地方及做法

| 环节 | 做法 |
|---|---|
| 核对（判断是不是重复或冲突） | 按受控词表里的**键精确匹配**，单值的键直接比较规范化后的值。只有允许多值的自由文本键（如 `concern.current`）可能出现"说法不同但意思一样"的情况。这里用字二元组的 Dice 相似度加阈值判断，和解梦模块现有做法相同（`plugins/dream/match.py`）。 |
| 自动召回 | FTS5 的 BM25，按相邻两个字切分，再加上体系和问题类型是否一致、新近度、重要性这些结构化信号。 |
| `recall` 工具 | 查询词由模型自己写，它可以一次写进几个同义说法，相当于自带查询扩展。另有按时间过滤的参数。 |
| 会话摘要 | 由代码拼出，不涉及相似度。 |

### 8.2 默认不用的理由

1. **部署约束。** 项目要支持零 API key 的离线 demo 和 Docker 沙盒部署。加一个向量模型意味着上百 MB 的依赖和额外的数据下载。
2. **和项目现有取舍一致。** 解梦模块的说明里写明了"不启用向量检索"：BM25 只负责提出候选，再用相似度阈值把关，达不到阈值就算没命中。
3. **误召回在这里代价高。** 召回一条不相关的历史解读，模型就可能把它当作依据写进回答。字面匹配漏掉的内容还能用 `recall` 补查，召回错的内容却会直接误导模型。
4. **规模小。** 单个用户只有几十到几百条记忆，结构化过滤就能完成大部分筛选，用不上向量检索在大规模语料上的优势。

### 8.3 代价与弥补

主要的代价是**换了说法就召回不到**。比如之前记的是"跳槽"，这次用户问"换工作"，或者问"那个 offer"。弥补办法：

- **主题标签**：给词表的键和解读的 `question_type` 加一个主题字段（事业、感情、学业……）。新问题先用关键词表归到主题，再按主题匹配，不依赖字面重合。
- **同义词表**：新增 `memory/synonyms.yaml`，在做 BM25 之前先扩展查询词。做法和解梦的同义词表一样。
- **模型自己写查询词**：`recall` 的查询由模型生成，本身就能覆盖不同说法。

### 8.4 以后接入向量检索的方式

如果实际使用中发现换说法的漏召回多到同义词表跟不上，再接入向量检索：

- **模型选择**：用本地的中文小模型，例如 bge-small-zh 这一类，以 ONNX 方式运行，保持离线可用。
- **安装方式**：放进 `pyproject.toml` 的可选依赖，与现有的 `--extra mcp` 一样。默认安装不变。
- **存储**：向量存进 sqlite-vec 表，在写入记忆时计算。每个向量同时记下所用模型的名称和版本，换模型就重新计算。这和项目里"计算缓存跟着代码和数据版本失效"的思路一致。
- **与 BM25 融合**：不替换 BM25，而是用倒数排名融合（RRF）合并两路结果，最终仍保留相似度阈值把关。

---

## 9. 多 agent 的作用域

| 角色 | 能读 | 能写 |
|---|---|---|
| 编排者 | 核心记忆、召回结果、`recall` | `remember`、`forget_memory` |
| 领域专家 | 在 `spawn` 时传入词表 `systems` 包含自己体系的偏好，只读 | 不能写 |
| 审校 | 核心偏好，用来检查草稿是否尊重用户偏好（可选） | 不能写 |
| `memory_writer` | 本会话的用户原话、当前有效的键和值 | 只能 `propose_memory` |

专家看不到会话摘要和其他体系的历史，保持现有的隔离规则不变。

---

## 10. 遗忘、隐私与生命周期

- **自动过期**：在 `web.py` 现有的定期清理任务里加一步，把超过 `ttl_days` 的记忆标为 expired。
- **物理删除**：
  - expired 和 retracted 的记忆 30 天后物理删除；审计日志只留操作类型和键，不留值。
  - superseded 的记忆保留，作为"你之前说……，后来改成……"的历史，直到用户删除或注销账号。
- **谁有长期记忆**：
  - 访客（`web-` 编号）不保留语义记忆和会话摘要，维持现状。
  - 登录账号开启"长期记忆"开关后才启用。开关的同意记录跟随 `PRIVACY_VERSION` 升版。
- **用户可控**：
  - 网页"我的记忆"页：查看每条记忆的证据原话和时间，可以修改（修改会生成一条取代旧值的新记忆）、删除（物理删除）、置顶，也可以一键关闭并清空所有长期记忆。
  - 对话中说"忘掉我在找工作这件事"，会调用 `forget_memory`。
- **和现有接口打通**：
  - `Store.forget`：删除时把新增的四张表都带上。
  - `export_user`：导出记忆（含历史版本）和会话摘要。
  - `delete_reading`：级联删除这次解读的反馈记忆，并从会话摘要和检索索引里移除它。
  - `merge_user`：访客没有长期记忆，无需处理。

---

## 11. 代码落点

**新增文件：**

- `memory/facts.py`：`MemoryStore`，负责建表、增删改查、核对、过期处理。
- `memory/keys.yaml` 和加载、校验它的代码。
- `memory/retrieval.py`：检索接口 `Retriever`，默认实现是 BM25 加上述打分；之后可以接入 embedding（sqlite-vec）。
- `memory/consolidate.py`：LLM 抽取器和规则抽取器、核对逻辑、会话摘要拼装。
- `memory/render.py`：在字数预算内渲染核心记忆和召回结果。
- `memory/tools.py`：`remember`、`forget_memory`、`recall`、`propose_memory` 及各自的校验函数。

**修改文件：**

- `app.py`：用 `render.core_note` 替换 `memory_note`；注册记忆工具；在会话结束时触发沉淀。
- `common/tools.py`：在 `start_reading` 里做自动召回；在 `submit_reading` 里校验 `memory_refs` 并记录使用。
- `common/schemas.py`：`Reading` 增加 `memory_refs`。
- `harness/refs.py`：增加 M 编号的命名空间。
- `agents/consult.py`：`spawn` 时按体系传入只读偏好。
- `memory/store.py`：`forget`、`export_user`、`delete_reading` 级联处理新表。
- `web.py`：`refresh_memory` 改用新的渲染；新增记忆管理接口和页面；在 `release` 和开新对话时触发沉淀；在定期清理中处理过期。

---

## 12. 分阶段实施

| 阶段 | 内容 | 完成后能做到 |
|---|---|---|
| 1. 底座 | 新表、词表、`remember`/`forget_memory`、核心记忆渲染、删除与导出打通 | 用户明确说的事实被可靠地记住，并能被删除 |
| 2. 召回 | 检索索引、打分、`start_reading` 自动召回、`recall` 工具、M 编号 | 跨会话问"上次那个"能找得到 |
| 3. 引用校验 | `memory_refs` 和校验规则、使用次数回写 | 模型无法编造"你上次……" |
| 4. 会话沉淀 | `memory_writer`、两种抽取器、核对规则、会话摘要、过期清理 | 不用用户说"记住"也能自动积累记忆 |
| 5. 产品化 | 专家的记忆作用域、"我的记忆"页、同意开关 | 用户能看到、能管理自己的记忆 |

每个阶段都可以独立合并，前一阶段不依赖后一阶段。

---

## 13. 已知局限

- **漏记换了说法的事实**：要求值出现在原话里，保证了准确，但用户换个说法表达的事实会漏掉。
- **覆盖面受词表限制**：词表是封闭的，需要一个持续补充词表的流程。
- **同义词召回弱**：按字切分的 BM25 对同义词不敏感，这也是检索接口预留 embedding 实现的原因。
- **沉淀有成本**：每次会话结束要多调用一次 LLM；离线模式下用规则抽取，覆盖面有限。

---

## 附：与已有方案的关系

| 本设计的做法 | 借鉴 | 不同之处 |
|---|---|---|
| 核心记忆常驻，其余按需检索 | MemGPT / Letta | 不让模型自由改写核心记忆，写入经代码校验 |
| 先抽取，再与已有记忆核对（新增 / 取代 / 撤回 / 不变） | mem0 | 核对按受控键由代码判定，不交给 LLM |
| 双时间轴，事实失效而不删除 | Zep / Graphiti | 用关系表实现，不引入图数据库 |
| 相关性 + 新近度 + 重要性打分 | Generative Agents | 不做"反思"生成新事实，会话摘要由代码拼出 |
| 回答中引用记忆时由代码核对 | — | 本项目特有，复用现有的事实绑定机制 |
