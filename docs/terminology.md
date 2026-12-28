# Terminology: English ↔ target language, ruled

Every non-English word this project writes is **ruled once, here**. Without one shared table, a batch
re-invents the vocabulary: the catalog author works 16 lines at a time over a thousand-odd ids, so an
unfixed word becomes three words on one page (the `zh-Hans` pilot wrote 驻留地 — "residency *location*" —
for an abstract noun), and an agent handed a Chinese bug report renders 会话保持 as "session persistence"
while the UI, the code and the docs call it a **pin**. One table, readable in either direction, with the
ruling and its evidence on every row, prevents both.

This file is **data**, like `docs/routing-spec.md`: `scripts/locale/terminology.py` parses the tables, and
`tests/test_terminology.py` asserts what a reviewer would otherwise have to eyeball. For a quick dump, run
`python -m scripts.locale.terminology --print zh-Hans`.

## Reading this file in either direction

**English → target** — writing a catalog entry, docs, a commit message about UI copy, or a translation of
a screenshot. Use the locale's *Ruled terms* table for a word, *Ruled entries* for a whole message id
whose answer is not built from the word rules, and *Phrase shapes* for a sentence the dictionary words
cannot produce.

**Target → English** — logging an issue, forum post or support message written in Chinese. English is the
project's working language (AGENTS.md), so the agent's job is to produce English project text:

1. **Quote the reporter verbatim**, then give the English rendering beside it. Never silently replace
   their words: their wording is the evidence a later reader compares the fix against.
2. **Name the thing in the title with the English this codebase uses**, not a literal back-translation.
   会话保持命中率 → "pin hit rate", because `pin` is the word in the templates, admin API and docs. The
   *Ruled entries* and *Reading Chinese that is not our wording* tables exist for this step.
3. **Never translate a protected span** (see *Never translated*). A report quoting `503 queue_full` has
   given you the refusal code; rewriting it as 队列已满 destroys the only machine-readable fact in it.
4. **Use the ruled split**, since English already distinguishes what Chinese cloud docs distinguish:
   失败 is a failed request and 故障 an outage; 请求 is a client request, 调用 a model call, 尝试 an
   upstream attempt. Flattening either pair loses a distinction the ledger keeps.
5. **Never invent target-language wording for an English issue.** #353 makes English the source of truth:
   a catalog entry translates an English message id, and a translated doc is a derivative that must not
   diverge. If the Chinese word you want is not here, add a ruled row (with its evidence) before using it.

## Never translated

Both directions. These are literals the code compares, not prose to render:

* **Backquoted spans inside copy** — the extractor marks them protected and every locale reproduces them
  byte for byte; `tests/test_terminology.py` refuses a *Ruled entries* row whose target drops a word the
  id quotes in backquotes. The live example is the Servers page's Routing header tooltip, which says the
  model is `` `routable` `` or `` `hidden` `` — the badge words #533 decision 4a ruled as 可路由 and
  已隐藏. Translating the badges while that sentence stands would leave the page explaining words it no
  longer prints, so the **English copy changes first** (#537).
* **Refusal and reason codes**: `queue_full`, `queue_timeout`, `model_unavailable`, `model_warming`,
  `owner_disabled`, `never_tried`, `route_answered`, `forgotten_version`. Chinese prose explains them;
  the code stays Latin.
* **HTTP statuses and status enum values** (`403`, `429`, `503`, `504`) and stored `ServerStatus` values —
  display-only labels are translated; stored values never are (#115).
* **Credentials**: `sk-lr-…` key strings, `tunnel_token` values, admin tokens.
* **Model ids, engine names and config keys**: `qwen3.6-35b-a3b`, `vllmserve`, `--max-num-seqs`, `ui_locale`.
* **Placeholders and markup**: `%(count)s`, `{{ when }}`, `<strong>`, `<code>`, `{% trans %}` bodies' markup.
* **Units that are identifiers of a figure**, when the locale's table rules them Latin (`Tok/s`, `TTFT`).

## Locale: zh-Hans (简体中文)

Simplified Chinese as Mainland software writes it: 服务器 not 伺服器, 密钥 not 金鑰, 队列 not 佇列. The register
of a Chinese-language console, addressed to 你. Terms are matched to what a Chinese developer already reads
on 阿里云百炼, Kimi 开放平台, 智谱, DeepSeek, vLLM's Chinese docs, SGLang's Chinese engineering writing, and
Alibaba Cloud / Tencent / Huawei / Volcengine / Kubernetes / AWS / Azure / Nginx Chinese documentation — the
pattern those sources agree on is **translate the concept noun, keep the identifier** (限流、配额、会话保持、
负载均衡、故障切换、预热、集群、淘汰、模型列表 are Sinicised even where the English has an obvious dictionary
word; RPM/TPM、P50/P95、KV 缓存、API Key、Token stay Latin). Research with URLs: #533 comment 15522.

Deliberately **absent**: rulings for words the corpus never says (`rate limit`, `quota`, `cache hit`,
`retry`, `GPU`, `moderation`, `embeddings`). A row for a word nobody writes is noise in the judge, and
`tests/test_terminology.py` requires every ruled term to appear in the corpus, so the guide cannot accrete.

### Ruled terms

| English | 简体中文 | Never write | Why |
|---|---|---|---|
| server | 服务器 | 伺服器 | Mainland register, every vendor |
| model | 模型 | | universal |
| engine | 引擎 | 服务进程 | [bailian], [lmcache] |
| inference | 推理 | | [bailian-what] |
| machine | 机器 | 主机 | universal |
| cluster / fleet | 集群 | 机群 | [gke-zh]; 机群 is HPC register and MT noise |
| pool | 资源池 | | [huawei-dli] |
| request | 请求 | | [oss-metrics] |
| call (to a model) | 调用 | 请求 | [bailian-usage]: 总调用成功次数 |
| attempt | 尝试 | 重试次数 | [aws-retry]: 一次初始请求 + 最多两次重试 |
| failure / failed | 失败 | 故障 | [bailian-usage] names the rate 失败率 |
| fault | 故障 | 失败 | [aliyun-fault]: 故障 is an outage, 失败 is a request outcome |
| failover / failed over | 故障切换 | 容灾 | [tencent-failover]; 容灾 is the DR programme |
| error rate | 失败率 | 错误率 | [bailian-usage]; the pilot wrote 错误率 |
| queue | 队列 | | universal |
| queued | 排队中 | 已排队 | [volc-queue]: 排队超时 |
| limit / cap | 上限 | 速率限制 | [bailian-limit] heads the same page 限流 |
| concurrency / concurrent | 并发数 | 并行数 | [deepseek-limit], [bailian-limit] |
| usage | 用量 | 使用情况 | [bailian-usage] |
| cost / costs | 费用 | 成本 | [aliyun-billing]; 成本 is cost analysis only |
| price / priced | 单价 | 成本 | [aliyun-billing] |
| cache | 缓存 | | [bailian-usage] |
| evict / eviction | 淘汰 | 驱逐 · 逐出 | [sglang-evict]; 驱逐 is Kubernetes Pod eviction [k8s-evict] |
| displacement | 抢占 | 置换 | [vllm-args] uses 抢占 for preemption |
| resident / residency | 常驻 | 驻留地 | [baidu-deploy]: 常驻模型, 加载 / 卸载 / 显存 |
| load | 加载 | | [baidu-deploy] |
| unload | 卸载 | | [baidu-deploy] |
| warm / warming | 预热 | 暖机 | [aliyun-warm]; opposite 冷启动 |
| cold | 冷启动 | | [aliyun-warm] |
| prompt | 提示词 | 提示 | [qwen-prompt], [vllm-opt] |
| context window | 上下文窗口 | 上下文长度 | [baidu-perf] |
| prefill | 预填充 | | [vllm-opt]: "Prefill（预填充）和Decode（解码）" |
| decode | 解码 | | [vllm-opt] |
| streaming | 流式输出 | 流式传输 | [bailian-stream] |
| audio | 音频 | | universal |
| image | 图片 | 图像 | [huawei-maas] writes 图片分析 |
| latency | 延迟 | 延时 | [aliyun-perf] |
| throughput | 吞吐量 | 吞吐率 | [aliyun-perf] |
| session | 会话 | | [aliyun-slb] |
| conversation residency / sticky | 会话保持 | 会话粘滞 · 亲和性 | [aliyun-slb], [nginx-zh] |
| catalog | 模型列表 | 模型目录 · 目录 | [bailian-list]; 目录 is a filesystem directory |
| unsupported | 不支持 | 能力缺失 | [bailian-regions] |
| endpoint | 接入点 | 端点 | [volc-usage]; Aliyun keeps `Endpoint` [aliyun-endpoint] |
| key | 密钥 | 金鑰 | [kimi-key] in prose, `API Key` as a field label |
| revoke | 撤销 | 吊销 · 禁用 | [kimi-faq]: "密钥已过期或被撤销"; 吊销 is certificate-only |
| owner | 所有者 | 拥有者 | universal |
| share / shared | 共享 | | universal |
| public / private | 公开 / 私有 | | universal |
| timeout | 超时 | 超时时间 | [volc-queue] |
| priority | 优先级 | 优先权 | universal |
| preferred order | 优先顺序 | 最佳 | #988 naming ruling 2026-12-23: the virtual-model strategy formerly called `best` means the owner's pool order; `best` is the rejected spelling (accepted only as a temporary write-path alias) |
| health | 健康状态 | 健康度 | universal |
| window / windowed | 窗口 / 按窗口 | 时间窗 | the analytics window; [k8s-topology] writes 拓扑感知路由 for routing |
| average / avg | 平均 / 平均值 | 均值 | universal; 平均值 is the noun form of the same ruling, and the guide's own accepted answer for the windowed-average sentence writes it |
| median | 中位数 | | universal |
| capability | 能力 | 能力缺失 | [bailian-regions] |
| memory | 内存 | 显存 | 显存 is GPU memory specifically [baidu-deploy] |
| token | 令牌 | 词元 | #533 decision 3 **as ruled 2026-12-01**: the unit register only. 令牌 is the word in a sentence and for a credential; #550 settled the rest the same day — a line that *names a metered figure* this table's Latin headers name keeps that unit, which is what licenses `Tokens` in the prose tooltips that have no row of their own. The headers themselves are ruled per id in *Ruled entries*, because a locale-wide keep list cannot hold a word with two senses |
| shadow | 影子 | 流量镜像 · 影子模式 | #533 decision 4b; 流量镜像 means mirrored traffic [istio-zh] |
| pin / pinned | 固定 | 钉住 · 置顶 | #533 decision 4b; gloss with 会话保持 at first use |
| slot | 空闲并发位 | 槽位 | #533 decision 4b |
| drain | 排空 | 清空 | #533 decision 4b; [k8s-drain] writes 清空 for draining a *node*, another concept |
| would-flip | 预计翻转 | | #533 decision 4b, one entry |
| virtual model | 虚拟模型 | 虚拟档案 · 虚拟配置 | #994 ruling 2026-12-23 (English term) and #1006 re-coin (Chinese term): the concept formerly called *virtual profile* is 虚拟模型; `virtual profile` and 虚拟档案 are the rejected spellings, and 配置 collides with 设置 |
| proxy | 反向代理 | 代理 | what Aliyun and Tencent console copy prints; and 代理 is the word this guide already uses for **agent** (`Agent Tokens` → 代理令牌), so the two must not collide — #550 approved 2026-12-01. The row said `proxy / reverse proxy` until the 2026-12-26 hero sync removed the lede's "reverse proxy and router" sentence, the only corpus line that said it; the README and docs still do, and a UI line that says `reverse proxy` again needs the pair back |
| agent (the tunnel process) | 代理 | 客户端 | 31 ids say it; the guide already writes it in four ruled credential ids — #550 approved 2026-12-01 |
| admin / administrator | 管理员 | 超级管理员 | 39 + 19 ids; 超级管理员 names a superuser role this product does not have — #550 approved 2026-12-01 |
| profile | 档案 | 配置文件 | the account's own Profile page (not the virtual-model concept, which is virtual model → 虚拟模型 after #1006) — #550 approved 2026-12-01 |
| virtual | 虚拟 | | the modifier in 虚拟模型; the nav header `Virtual` is ruled under Ruled entries — #1006 |
| completion (tokens) | 输出 | 补全 | this file already rules `Completion tokens` → 输出 Tokens, so a tooltip that says the same quantity has to use the same word — #550 approved 2026-12-01 |
| cooldown | 冷却 | 降温 | 10 ids, all model-swap copy — #550 approved 2026-12-01 |
| benchmark | 基准测试 | 跑分 | 1 id — #550 approved 2026-12-01 |
| churn | 抖动 | 流失 | 1 id; 抖动 is what Chinese ops copy uses for flip-flopping — #550 approved 2026-12-01 |
| ledger | 台账 | 账本 | 2 ids — #550 approved 2026-12-01 |
| badge | 状态标签 | 徽章 | 3 ids; 徽章 is the literal gloss and not what the column holds — #550 approved 2026-12-01 |
| tooltip | 工具提示 | 悬浮提示 | 1 id; 工具提示 is what Microsoft's zh-Hans UI docs print — #550 approved 2026-12-01 |
| client / clients | 客户端 | | 89 ids say `client` or `clients`. Added by the first `zh-Hans` author run (#558): the shipped catalog already writes 客户端 51 times, and the *agent* row below bans that word as a rendering of **agent**, so the two cannot coexist without this row |
| enable / disable | 启用 / 禁用 | | 29 ids say `enable` or `disable`. Added by #558 for the same reason: *Ruled entries* already answers the chip `disabled` as 已禁用, and the *revoke* row's 禁用 ban is a ruling about `revoke`, not about this verb |
| id / ids | 编号 / 标识符 | | #561's ruling (comment 23256), the `token` shape (#533 decision 3) reached per id: a sentence is not a name, so prose ids say 编号 for a serial number and 标识符 for an identifier; the name-shaped ids — `Model id`, `Profile id`, `Bare model id(s)`, the bare `ID` — keep `ID` the way 阿里云百炼 writes 请求 ID and DeepSeek keeps `Request ID`, and each carries a row in *Ruled entries*. One row for both spellings because both take the same verdict — the slash in the target is the ruling's two words for the word, not a positional pair like `window / windowed`. The two-things guard cannot carry this (its key is shorter than its threshold), so `test_every_name_shaped_id_has_its_own_row` pins it |
| invite code | 邀请码 | | 11 catalog ids ask for one; the shipped zh-Hans writes 邀请码 for all 11, and [aliyun-invite] is the same word Aliyun's enterprise account docs print |
| admin approval | 管理员审批 | | the signup page's `no admin approval needed` promise, which the catalog already renders 管理员审批; [ms-uac] is Microsoft's zh-Hans copy for the same compound |
| open source | 开源 | | the kicker and the router bullet; the marketing site's badge names the same thing, ruled 2026-12-26 (buncha.ai-website `I18N.md`) |
| decision model | 决策模型 | | a model whose output is a decision, not text; the site's hero ruled it 2026-12-26 (`I18N.md`) and the landing bullet now says it in UI copy |
| web UI | Web 界面 | | the site's hero ruled it 2026-12-26 (`I18N.md`); the landing bullet says `Powerful web UI`, and 网页用户界面 is the MT shape the ruling exists to refuse |
| signup control | 注册控制 | | the site's hero ruled it 2026-12-26 (`I18N.md`); the landing bullet says `signup controls` |
| owner priority | 所有者优先 | | built from the *owner* and *priority* rows; the site ruled the feature name 2026-12-26 (`I18N.md`) and the landing bullet says it |
| key priorities | 密钥优先级 | | built from the *key* and *priority* rows; the site ruled the feature 2026-12-26 (`I18N.md`) under the singular name, and the only copy that says it is the landing bullet's plural, so the row keys the spelling the corpus says |
| single-concurrency | 单并发 | | the site ruled `single concurrency` 2026-12-26 (`I18N.md`); the corpus hyphenates the compound modifier, so the row is keyed on the hyphen the copy writes |
| multi-agent | 多智能体 | | the site ruled it 2026-12-26 (`I18N.md`); the AI-agent sense is 智能体 (see the landing entries in *Ruled entries*), the tunnel-process sense stays 代理 (*agent* row) |
| chat bot | 聊天机器人 | | the site's hero ruled it 2026-12-26 (`I18N.md`); the landing bullet says `chat bots` |
| locally hosted | 本地托管 | | the site's hero ruled it 2026-12-26 (`I18N.md`); the landing bullet draws the contrast with cloud-hosted engines |
| starve / starved | 饿死 | | the site's published hero bullet writes 饿死 (2026-12-26) and the landing keeps that word; the Analytics tooltips already write 饥饿 — the scheduler register the product docs would want — and the site's `I18N.md` leaves the choice open, so the two registers coexist until the maintainer picks one, and neither is banned for the other's lines |
| capacity | 容量 | 算力 | the shipped catalog answers 空闲容量 for *idle capacity* twice; the site's hero wrote 闲置算力, and the product keeps its own word — the guide is the primary source for both repos |
| peer (another router) | 对等路由器 | 同伴 · 对端 | 对等 is what Chinese cloud networking writes for a peer connection — 阿里云, 天翼云 and 华为云 all head it 对等连接, and the etcd/Kubernetes Chinese literature gloss `Peer` as 对等 — so the machine is 对等路由器. 同伴 is social register and 对端 is the *far end* of a link (天翼云 writes 本端和对端 for the two sides of one connection), not the router someone invited — #1203 added the page |
| peering code | 对等邀请码 | 对等代码 | the credential is an invite, not a wire secret (#1198's ruling): 邀请码 is what Chinese products print for a code you hand someone to open a relationship, and 代码 would read as source code |
| handle (the model-id prefix) | 命名前缀 | 句柄 · 手柄 | what the field holds is the prefix of every public model id on that peer (`<handle>/<model>`, #207), so 前缀 says what the reader types; 句柄 is an in-memory handle and 手柄 a controller |
| federation / federated | 联邦 | 联合 | 联邦学习 is the established Chinese word for a federation of independent machines, and this is the same shape between two routers rather than inside one cluster — #1203. One row for both spellings, the `resident / residency` shape: the inverse guard cannot let 联邦 answer two English words, and the adjective a Servers card prints on a peer's catalog row (#1205) is the same thing as the noun it names — 联邦对等路由器 for the row itself |

A row's *Never write* is advice about **that** English word, not a locale-wide ban: 请求 is the ruling for
`request` and the wrong answer for `call`. Locale-wide bans are the separate list below.

Neither half may fire on a wording this guide **itself rules**, and that is a question of what the table
contains, not of how the matcher guesses. Chinese has no word boundary, so 均值 sits inside 平均值; 31 of the
first `zh-Hans` author run's 121 refusals (#558) named 均值, on lines the guide had told the translator to
answer with 平均, including the row below, whose own accepted answer writes 平均值. The fix is the table's, not
the matcher's: the *average* row now rules both forms, so 平均值 is a ruling and the containment rule that
already protects 目录 inside 模型列表 covers 均值 inside 平均值. A 均值 written as itself — 窗口均值 — is still
refused, and 超时 stays a one-word ruling, so the *timeout* row's 超时时间 is still refused for being what it is.

The same table has to be complete in the other direction too: a *Never write* word is wrong for **one**
English word, so the English word it is right for needs a row of its own. 客户端 is the ordinary word for
`client`, and the *agent* row lists it as never-write — correct for `agent`, which this guide rules 代理
because 客户端 would make a tunnel agent read as the caller. 14 ids name both words, and the second
`zh-Hans` run (#558) refused 11 of them: the answer wrote 客户端 for `client` on a line that also said
`agent`, and the licence is read per row the source names, so a word the table never ruled was unlicensed
even though the catalog already used that wording 51 times. `client` and `enable / disable` are now rows,
which is what makes the *agent* and *revoke* rulings followable on a line that names both their words and
the neighbour's.

### Kept Latin

Identifiers and units, not prose: the whole target is the English, in the English's own case. This table is
what the author's keep-term rule reads on **every** line that uses the word, so a term listed here cannot
also be translated — which is why a word with two senses cannot live here. `token` is that word: it names a
metered figure (`Total tokens`) and a credential (`Your tokens`), and a locale-wide list can only rule one of
them. #533's ruling (2026-12-01) is the unit register — 令牌 in a sentence and for a credential — and #550's
answer settled the half that ruling left open: the Latin unit stays wherever the line **names the figure a
Latin header names**, so a tooltip explaining the `Completion Tokens` column keeps `Tokens`, because that is
the word the reader is looking at above it. That is why `token` is ruled per id, in *Ruled entries*, and the
`Overrides` column is how the judge learns that a given id is exempt. A word joins this table only when no
line in the corpus needs it translated.

The table works in **two directions**, and `scripts/locale/author.py` enforces both (#550, which approved
building the second one). A word here *must* stay whenever the English used it. And a Latin word an answer
left standing that nothing licenses — not this table, not a *Kept shapes* rule, not a *Ruled entries* row,
not a language tag, not the brief's `name_ids` — is refused: before that rule an answer that translated the
sentence and kept one English word (`每个请求的 token 数` for `tokens per request`) failed nothing at all.
The licence the *Ruled entries* carry is read **per line**, so no second list has to be kept in step with
the first: a row ruling `Completion tokens` as 输出 Tokens licenses `Tokens` for every line that names that
figure (`per million completion tokens` keeps it), and for no other line — which is what keeps `token` out
of this table while the header and its tooltips still use it. A word the whole language should keep in
Latin belongs in this table, not in a *Ruled terms* row with a Latin target.

| Latin | Why |
|---|---|
| `Tok/s` | [bailian-stream] keeps the unit Latin in headers |
| `tok/s` | the corpus spells the unit both ways; each entry is held to the spelling it was given |
| `TTFT` | [vllm-perf] keeps `TTFT` and glosses it once |
| `EWMA` | our own word for the live estimate; no Chinese equivalent anyone uses |
| `buncha.ai` | the product's name, stylised all lower case from 2026-12-21 — *"Previously i wanted it stylized as “Buncha.AI” but now i want it stylized as “buncha.ai” all lower case"* (#926). It is the spelling every surface writes: header and page titles, OpenAPI, MCP, the docs and code comments, and catalog message ids along with the translations that keep it Latin |
| `API` | [bailian] writes `API 接口`; the abbreviation is the word |
| `URL` | universal |
| `HTTP` | protocol name |
| `HTTPS` | protocol name |
| `TLS` | protocol name |
| `WebSocket` | protocol name, in the Method tooltip that explains the column whose rows print it (#1151 review) |
| `JSON` | a format name |
| `IP` | universal |
| `Bearer` | a scheme name in `Authorization: Bearer` |
| `OpenAI` | vendor name; the sentence around it is translated |
| `Anthropic` | vendor name; the sentence around it is translated |
| `Claude Code` | Anthropic's CLI product name, in the sentence that says the SDK and Claude Code append `/v1/...` to the base themselves (#1151 review) |
| `Gotify` | a vendor name |
| `Discord` | a vendor name, the second notification provider #683 added: it is the word in the option a person picks and in the hint that names it, and Chinese copy writes the service's own name the way it is spelled |
| `LM Studio` | an engine name |
| `llama.cpp` | an engine name |
| `vLLM` | an engine name |
| `MLX` | an engine name |
| `ms` | a unit symbol on compact headers (`Queue / TTFT / Latency avg (ms)`); this table already keeps `Tok/s` and `TTFT` for the same reason — #550 approved 2026-12-01 |
| `UTC` | `From (UTC)`, `To (UTC)`, and a clock readers compare against the ledger's own rows; #549's fix keeps the zone with the time it names — #550 approved 2026-12-01 |
| `JavaScript` | a product name, in four tooltips that say the browser runs it — #550 approved 2026-12-01 |
| `OpenCode` | a product name — #550 approved 2026-12-01 |
| `Docker` | a product name, in the text that explains the tunnel command — #550 approved 2026-12-01 |
| `CIDR` | a notation the operator types back into a box — #550 approved 2026-12-01 |
| `cookie` | browser state the UI names, and Chinese console copy writes Cookie in Latin — #550 approved 2026-12-01, the row offered for editing and kept |
| `slug` | the string clients address a server by, which the reader types, not reads — #550 approved 2026-12-01, the row offered for editing and kept |
| `anthropic-version` | the request header name a client sends to choose the door; the reader types it into code, the same reason as `CIDR` and `slug` (#1151 review) |
| `NAT` | [aliyun-nat] names its own product NAT 网关 and keeps the abbreviation in the page title; 网络地址转换 is the expansion a textbook writes, not a console |
| `REST` | [aliyun-rest] writes REST API through its Chinese docs, as its API-gateway pages do throughout; the sentence around it is translated, as with `OpenAI` |
| `oMLX` | an engine name, kept like `MLX`, `vLLM` and `LM Studio`; the corpus names it beside them |
| `Strata` | an engine name, in the same list as those four on the landing page and in the code that probes it |
| `Basalt` | an engine name, in the landing page's engine list beside `llama.cpp`, `oMLX` and `Strata`; a name is kept, not described |
| `Responses` | the API shape's own name (`/v1/responses`): the reader meets it in a path, an SDK and a request log, so a translated label would not match what they search for |
| `Messages` | the Anthropic API's own name (`/v1/messages`): same reason as `Responses` — a path, an SDK and a request log all carry it in Latin |
| `Mtok` | the per-million-token unit on a compact price header (`Cost cached in ($/Mtok)`); the same reason this table keeps `Tok/s` |
| `AI` | the project website's shorthand for artificial intelligence; the landing page uses it throughout |
| `SDK` | the client library a developer installs to call the router; a product-category name, not prose |
| `GPU` | the graphics processor in the landing page's hardware and team stories |
| `KV` | the key-value cache a resident conversation is pinned to (`KV 缓存`) |
| `VPS` | a directly reachable virtual private server on the landing page |
| `VPN` | the network a private server can sit behind instead of the tunnel agent |
| `SSL` | the TLS layer the default deployment terminates in front of the router |
| `MCP` | the Model Context Protocol server surface the landing page advertises |
| `Python` | the language the router is written in |
| `FastAPI` | the web framework the router runs on |
| `SQLite` | the single database file the router uses |
| `Kubernetes` | the orchestration layer the landing page says the router does not need |
| `Docker Compose` | the recommended way to run the router on the landing page |
| `Caddy` | the web server the default public deployment puts in front |
| `nginx` | a reverse proxy the landing page lists as a front end |
| `Coolify` | the deployment platform the landing page names |
| `Traefik` | Coolify's reverse proxy named on the landing page |
| `Let's Encrypt` | the certificate authority the landing page names |
| `Tailscale` | the VPN product the landing page names |
| `DeepSeek` | an upstream cloud provider tested with the router |
| `GitHub` | where the project source, docs, and issues live |
| `Allo` | the typeface the UI and the project website use |
| `AGPL-3.0-only` | the licence identifier the footer notice states (#1148). A licence is named, not described, in every language that names it; the sentence around it is translated, as with `OpenAI` |
| `Philip Edwards` | the copyright holder the footer notice names (#1148). A person's name is the person, kept as `GitHub` and `Let's Encrypt` are kept, so a later author run cannot invent a target-language name for somebody who has none |

### Kept shapes

What stays Latin because of **how it is written**, not which word it is. #353 ruled these in prose — never
translate a backquoted literal, a refusal code, a model id or a credential — and this table is that ruling
where a program can read it. `scripts/locale/page_gaps.py` implements each name and
`tests/test_terminology.py` refuses a name here with no implementation, or an implementation for a name this
table does not rule. A shape is the structural half of the keep rule: it keys on form, so it applies to
`zh-Hans`, `zh-Hant`, Japanese or Cyrillic identically and no vocabulary list is involved. Three
names are implemented from the product's own data rather than from a pattern on text — no pattern on a word
can tell a priority value away from the adjective in a tooltip, or a server somebody named away from an
English adjective — so their implementation reads the enums in `buncha_ai.models` and the ledger columns in
`docs/routing.md`, the tags and labels in `buncha_ai.i18n`, and the names the caller's own world contains.
The guard reads the copy a reader is **shown**: the element's own text plus `title`, `data-tip`, `alt` and
`aria-label`, and not a `placeholder`. A placeholder is an example of what to type (`sk-lr-…`, a slug, a
model id), and #533 keeps a string the reader must reproduce Latin; counting it would declare half the form
fields as gaps without adding one translated word.

| Shape | Why it stays Latin |
|---|---|
| `quoted literal` | A `` `…` `` span in copy is the string the router prints or accepts; translating it makes an instruction the reader cannot follow. |
| `code element` | The same rule when the markup says so: text inside `<code>`, `<pre>`, `<kbd>`, `<samp>` or `<var>`. |
| `key, env name or code` | A settings key, an env var, a refusal code, a door path: the reader types it into a config file or searches the docs for it. `queue_full` in a Chinese page is still `queue_full`. |
| `protocol or header name` | A header as the wire spells it (`X-Forwarded-For`, `Content-Type`): a translation would not match what the reader pastes. |
| `figure or instant` | A figure with its unit on it, glued or spaced (`512MB`, `24 h`, `120 ms`), an ISO instant and the `UTC` a printed timestamp carries, an address — an IP, or a bare host name that serves as one (`localhost`, #561). #112 and #40 keep number and date formatting out of localisation, so these are Latin in every locale by rule, and half-translating a figure is worse than leaving it whole. A sentence *about* the clock — "logged in UTC" — is the page's own prose and is not this shape. A figure the page prints **through** a placeholder is the same figure once rendered, so `in the last %(hours)s h` carries its unit Latin exactly as `24 h` does — the copy has no digit in it, the page does (#558). The host-name license is for names standing in for an address, not a general permission for any Latin word: a dotted token is an address only where it serves as one. |
| `value the router or the API prints` | A value the product defines and its APIs return — `ready`, `created`, `medium`, `direct`, `owner`, `blocklist`: the reader meets the same word in a JSON response and in `docs/routing.md`, so a translated cell would not match what they search for or paste back. This is not the UI's status *word*: a card says 在线 rather than `online`, because a status word is product copy and translates (#533 decision 4a). Only a value the product actually defines is exempt — the list is read from the enums in `buncha_ai.models` and the ledger's documented columns, and a named value the product no longer defines is refused. |
| `language tag or language name` | A BCP 47 tag (`zh-Hans`, the value a `?lang=` carries, #540) and a language's own name in the picker: a language's name is written in that language, which is why the control offers `English` beside 简体中文 instead of translating one into the other. |
| `name the operator typed` | A server name, a key label, a username, a model id somebody invented: the operator's data rather than the product's copy, and a translation of it would mislabel the thing they named. Exempt only where a region's whole text is such a name — a table cell, a card heading, the topbar's link to the signed-in account — because the same letters inside a sentence are the page speaking, and #546 refuses that. |
| `product wordmark` | The header brand is the product's name itself, and #936's stylisation splits it across spans so the ".ai" can carry its own colour: the reader is shown one word — `buncha.ai`, which *Kept Latin* already rules — so the halves are not two words to translate. Keyed on the brand's classes (`a.brand`, `span.brand-tld`) rather than on the words, because the split is presentational, and the anchor is chrome: the topbar's single link to `/`, never a sentence. |

### How a figure or instant is written

#567's ruling, and the number rulings here gain a second kind. The first kind is the shape above: a figure
with its unit stays whole, and stays Latin. The second kind is what the *answer* writes for it: **a figure
carrying a unit, a range, or a timestamp is a numeral** — `1 小时`, `24 小时总计 Tokens`, `最近 1 小时` —
because that is the ecosystem's own habit, which is the guide's deciding test throughout: Chinese software
writes figures-with-units as numerals. **A small count with no unit may be spelled** — `一个模型`,
`两个模型`, and `一小时` where the English sentence itself says *one hour* in prose.

The check keeps its digit-run shape and is extended only as this table requires (#567 decision 3): a
spelled small count passes because it carries no digits, and no inverse numeral-reading table is built —
reading 两 back would be the per-locale machinery the ruling refused. A figure the English wrote in digits
still may not be lost, that half of the shape unchanged (#564 stands), so `2 models` answers `2 个模型`;
the spelled form is for a figure the English stated in words (`one model` → `一个模型`) or for prose that
mirrors it. The one extension the table does require: a *Ruled entries* row licenses the figures its target
states, so a row may rule an implied digit the English never wrote — `Last hour` → `最近 1 小时`, the hour
the window names. The row is the ruling; `scripts/locale/author.py` reads it as data, the way it reads the
*Overrides* column.

### Never in the catalog

Words the locale must not use at all, whatever the English says. `tests/test_terminology.py` checks the
committed `zh-Hans` catalog against this list.

* **词元** — #533 decision 3. China's official word for `token`, not ours to use in a console the reader
  compares against an SDK.
* **机群** for a cluster or a fleet — HPC register and machine-translation noise; say 集群.
* **目录** for a model list — 目录 is a filesystem directory; say 模型列表.
* **仪表盘** for the landing page — it means a monitoring chart page; 控制台 means the whole admin UI.
* **会话粘滞** — blogs only; every vendor doc and our own ruling is 会话保持.
* **能力缺失** — no vendor writes it; say 不支持.
* **驱逐** for cache eviction — that is Kubernetes Pod eviction; say 淘汰.
* **容灾** for per-request failover — that is the disaster-recovery programme; say 故障切换.
* **端点** for an API base URL — k8s/network register; say 接入点 or keep `Endpoint`.
* **速率限制** as the headline for 429 behaviour — the ecosystem word is 限流.

### Ruled entries

Whole message ids whose answer is **not** built from the word rules. A row here also declares which word
rules it overrides, and `scripts/locale/terminology.py` uses that to decide which keep terms a line is held
to (`Guide.keeps_for`) — the `token` split is the reason the column exists: the unit stays Latin, the
credential becomes 令牌, and both are spelled `token` in English.

These are rulings, not suggestions, and `scripts/locale/author.py` enforces all three kinds: the answer for a
ruled id has to be the wording in this table, a *Never in the catalog* word is refused, and a *Never write*
word is refused on a line that says the English word it is wrong for (a line that also says another word
whose ruling *is* that word may use it — 请求 is correct for `request` even in a sentence that mentions a
call). What the judge does not enforce is a *Ruled terms* row on an id this table does not name: a word rule
reaches the model through the prompt, and only a whole-id row reaches the catalog. That is the boundary the
keep list has to be settled against before a language pass, not during one.

One row per message id, spelled byte for byte as the extractor writes it. The id column is never split, so
the guard can look a ruling up in the catalog without fuzzy matching — and `Errors / Unsupported` is the
row that shows why a slash there has to mean a slash.

| Message id | 简体中文 | Overrides | Why |
|---|---|---|---|
| `Agent Tokens` | 代理令牌 | `token` | the page's own name: admin-API credentials [entra-token] |
| `Agent tokens` | 代理令牌 | `token` | the same name in a sentence rather than a heading |
| `Your tokens` | 你的令牌 | `token` | credential sense |
| `All tokens` | 所有令牌 | `token` | the administrator's heading for the whole fleet's tokens (#822); the same credential sense as `Your tokens` |
| `Tokens` | 令牌 | `token` | the nav item for that page, not the unit |
| `Mint a token` | 签发令牌 | `token` | 签发 is what Chinese docs write for issuing a credential |
| `Mint token` | 签发令牌 | `token` | the button form of the same action |
| `Regenerate token` | 重新生成令牌 | `token` | credential sense |
| `Expired tokens` | 已过期令牌 | `token` | credential sense |
| `App token` | 应用令牌 | `token` | #683's Gotify field: the thing a person types here **is** the credential, so 令牌 the credential sense (#533 decision 3), with 应用 naming the Gotify app it belongs to |
| `Total tokens` | 总计 Tokens | | [bailian-stream] heads the same column 总计 Tokens |
| `Total tokens: %(figure)s` | 总计 Tokens：%(figure)s | | the analytics tile's tooltip form of the same column (#1084) |
| `Full figure: %(figure)s tokens` | 完整数字：%(figure)s Tokens | | the tile hover tooltip's unit figure (#1077): unit sense, like `Total tokens` |
| `Total tokens (24h)` | 24 小时总计 Tokens | | the windowed form of the same column |
| `Prompt tokens` | 输入 Tokens | | [bailian-stream] writes 输入 Tokens |
| `Completion tokens` | 输出 Tokens | | [bailian-stream] writes 输出 Tokens |
| `Tokens out` | 输出 Tokens | | the leaderboard's metric label; same unit sense as `Completion tokens`, so the same ruling applies |
| `Time to first token` | 首个 Token 时间 | | [vllm-perf] glosses TTFT as 首 token 生成的时间 |
| `Every windowed column below covers the last <strong>%(hours)s h</strong>.` | 下方所有窗口列的数据范围均为最近 <strong>%(hours)s h</strong>。 | | pilot-accepted shape; the `<strong>` span is markup, so it survives byte for byte |
| `Last hour` | 最近 1 小时 | | #567 decision 1: an instant is the `figure or instant` class — a numeral; the digit is the window's own, and this row is where the table states it |
| `No servers yet.` | 这里还没有服务器。 | | pilot-accepted shape |
| `Errors / Unsupported` | 「错误 / 不支持」 | `unsupported` | one cell holding two counts; the column name is quoted, not read |
| `Dashboard` | 概览 | | [aliyun-overview]; 仪表盘 is a chart page, 控制台 the whole admin UI |
| `Analytics` | 统计 | | #533 decision 5 |
| `Requests` | 请求 | | #533 decision 5; the page is not 请求数 |
| `Settings` | 设置 | | universal |
| `Servers` | 服务器 | | universal |
| `Peers` | 对等路由器 | | the nav item and heading for the federation page (#1203): the *peer* row's word, ruled per id because a nav name is what a reader navigates by, and 对等路由器 is the shortest answer that says which machine it is |
| `Keys` | 密钥 | | [kimi-key] |
| `Models` | 模型列表 | | [bailian-list] |
| `Costs` | 费用 | | [aliyun-billing] |
| `Parameters` | 参数 | | the nav item for the model-params page (#1074), replacing `Params` |
| `Admin tokens` | 管理员令牌 | `token` | the nav item for the admin-API tokens page (#1074): the credential sense of token, distinct from inference keys |
| `Request log` | 请求日志 | | the nav item and heading for the request log (#1074) |
| `Users` | 用户 | | universal |
| `Digest` | 摘要 | | the email digest |
| `Leaderboard` | 排行榜 | | the nav item for the leaderboard page; a ranking of accounts, servers, keys and models by usage |
| `Leaders` | 领先者 | | #990's heading over the ranked bars, which names the top entries of the board a reader is already on rather than the page. It must not be 排行榜: that is `Leaderboard`, the nav item, so a heading repeating it says nothing about which part of the page it is, and MT folds the two together. 领先者 is what Chinese league and sales tables write for the entries at the top of a ranking. |
| `Virtual models` | 虚拟模型 | | the nav item for the virtual-models page (#1074), using the #1006 coinage rather than the old `虚拟档案` |
| `Home` | 首页 | | the landing link in the collapsed menu; 概览 names the page itself, 首页 the way back to it |
| `Language` | 语言 | | the top bar's language control |
| `Automatic` | 自动 | | that control's default: follow the browser, which is not the same as choosing 英语 |
| `Save language` | 保存语言 | | the control's button |
| `Sign in` | 登录 | | Mainland register, not 登入 |
| `Sign up` | 注册 | | Mainland register, not 註冊 |
| `Sign out` | 退出登录 | | Mainland register, not 登出 |
| `active` | 有效 | | a credential that still authenticates; not 活跃, which reads as "busy" |
| `expired` | 已过期 | | [entra-token] |
| `revoked` | 已撤销 | | [kimi-faq]; 已吊销 is certificate language |
| `Revoked` | 已撤销 | | the Keys filter chip, which asks for a *set* of keys in that state; distinct from the lowercase row state above, and from the header below |
| `Revoked on` | 撤销时间 | | the Keys column header, which names the **moment**, not the state. One id used to cover both: 已撤销 reads correctly as a state and wrongly as a timestamp, 撤销时间 the reverse, so #537 split the ids by renaming the English header rather than by adding a message context |
| `retired` | 已停用 | | the state after "log in again"; not 已退休 |
| `deleted` | 已删除 | | universal |
| `blocked` | 已屏蔽 | | a model blocked by its own availability control |
| `may be available later` | 稍后可能可用 | | the chip for a model the engine stopped advertising |
| `owner deactivated` | 所有者已停用 | | the chip for a deactivated account |
| `run incomplete` | 本次测量未完成 | | a benchmark row that did not finish: amber, not red, so it must not read as 离线 |
| `online` | 在线 | | `status_label` writes the id now (#537); the CSS class keeps `online` untouched |
| `offline` | 离线 | | same; also the pool chip's state, one id for both badges |
| `unreachable` | 无法访问 | | #115's operator word for `degraded`, and the chip a degraded engine prints; 不可达 is a network error, not a fleet state |
| `degraded` | 已降级 | | #533 decision 4a. The badge prints `unreachable`; `degraded` survives inside the tooltip sentence, which is **pending #537**'s rewording, so this row has no id of its own yet |
| `ok` | 正常 | | the virtual model pool chip, an id through `pool_state_label` (#537) |
| `unknown` | 未知 | | the same chip's third state: nobody asked the engine, so it is not 离线 |
| `ready` | 就绪 | | the engine's word for a model resident in memory; warmth, not availability — 可用 would collide with the Routing column |
| `loading` | 加载中 | | `load` is ruled 加载 above; 载入 would give one page two verbs for it |
| `unloaded` | 已卸载 | | [baidu-deploy]: 加载 / 卸载; the model is not in memory, which is not the same claim as 离线 |
| `disabled` | 已禁用 | | the out-of-rotation chip: an owner's switch, not a fault. 已停用 is this table's `retired`, and two chips must not read the same |
| `guard off` | 开关停用 | | #277's private-engine URL switch stopped the row; the fix is that switch, so the chip names a switch, not an error |
| `address off` | 地址受限 | | #289's engine-address guard stopped the row; the fix is re-pointing the engine URL, so 不可达 would name the wrong thing |
| `own only` | 仅本人 | | the Keys column: a grant nobody else can authenticate with |
| `shared ok` | 可共享 | | the same column's other state; 已共享 would say it has been shared, which the flag does not know |
| `routable` | 可路由 | | #533 decision 4a |
| `hidden` | 已隐藏 | | #533 decision 4a |
| `Model id` | 模型 ID | | #561's ruling (comment 23256): a name-shaped header — 阿里云百炼 writes 请求 ID and DeepSeek keeps `Request ID`, so the ecosystem prints `ID` as a name and the header keeps it |
| `Virtual model id` | 虚拟模型 ID | | #994/#1006: the header names the virtual-model concept, not the account profile; the id keeps `ID` (#561) |
| `Key id` | 密钥 ID | | #561's ruling, name-shaped; 密钥 is the ruled word for the credential, so only `ID` is the name |
| `Bare model id` | 裸模型 ID | | #561's ruling, name-shaped; 裸模型 follows the mainland register for bare metal (裸金属), so the engine's own id keeps `ID` |
| `Bare model ids` | 裸模型 ID | | the plural of the row above; Chinese does not mark the plural here, and both spellings print the same name |
| `ID` | ID | | the bare column header is the name the ecosystem prints, so the answer is the source itself — the one identical-answer ruling #561 makes, declared in the brief's `name_ids` |
| `Identity` | 身份 | | the Servers legend names an identity, a word rather than a column; the catalog already answers it 身份, and #561's 编号/标识符 word row is for prose only |
| `This router's identity` | 本路由器的身份 | | #1206's heading on the Peers page, where §8's trust check needs the name of the key this box shows its peers. 身份 is the row above's answer and the possessive names the box, not a number: `identity` is the concept this id says, so #561's 编号/标识符 ruling for the noun `id` does not reach it, and Babel's fuzzy guess 本路由器的构建 (`This router's build`) is the wrong concept for the same reason |
| `Identify a key` | 识别密钥 | | the verb, not a name-shaped id: #561's 编号/标识符 ruling is for the noun `id`, and the paste-a-key lookup names the act of working out which key a value is. 识别 is the mainland's own word for that act (人脸识别), and 密钥 is the ruled credential word |
| `Identify` | 识别 | | the same verb as the form's button; the row above and this one are one ruling in two ids, and the fuzzy-match to 身份 — the `Identity` row's answer — is exactly the confusion they exist to prevent |
| `Not idle` | 非空闲 | | the Analytics column: a model not free to push out; 空闲 is the ruled slot word (#533 decision 4b), and the negation reads 非空闲, which the catalog already answers |
| `Request #%(id)s` | 请求 #%(id)s | | #561 pins the catalog's answer: 请求 is ruled above, and the ledger number prints through the placeholder, so `#%(id)s` stays byte-identical |
| `Public-id prefix: clients address %(name)s/&lt;model&gt;` | 公开标识符前缀：客户端通过 %(name)s/&lt;model&gt; 访问 | | a sentence, not a header, so #561's point 4 sends its `id` to the sentence's verdict: the public id is what clients paste, and the catalog says 标识符 for a requestable id; `%(name)s` and the `&lt;model&gt;` span stay byte-identical |
| `Type a model id to add` | 输入模型标识符以添加 | | prose — the ruling's own example ("A model id you invent") translates the word, and an id the reader types is a 标识符, the catalog's requestable-id word |
| `or type a model id` | 或输入模型标识符 | | the same sentence's verdict in the add-model input's placeholder |
| `Configure it with agents: a REST API and an MCP server` | 让智能体来配置：一个 REST API 和 MCP 服务器 | | the AI-agent sense is 智能体, the site's hero wording (2026-12-26, `I18N.md`); the *agent* row's 代理 is the tunnel process, and a word row cannot carry both senses |
| `Powerful web UI: configure it all, usage analytics, leaderboards and more` | 强大的 Web 界面：配置一切、用量分析、排行榜等 | | the *web UI* row rules Web 界面, and this row is what licenses the Latin `Web` the ruling keeps in the answer |
| `Key Priorities: background jobs don't starve your agents or chat bots` | 密钥优先级：后台任务不会饿死你的智能体或聊天机器人 | | the site's published bullet, with the *key priorities*, *chat bot* and *starve* rows above and 智能体 for the AI-agent sense |
| `Two agents, one server slot: <strong>100 s instead of 320 s</strong>, six times the responses.` | 两个智能体，一个空闲并发位：<strong>100 秒代替 320 秒</strong>，六倍的响应。 | | the site's bullet wrote 服务器槽位, but the *slot* row (#533 decision 4b) bans 槽位 in product copy: 空闲并发位, the word the catalog already answers for one-slot servers |

Two obstacles found while writing this table, both settled on #537 so the pass has one answer per id:

* **`Revoked` was one id with two senses** — the Keys filter chip naming a state and, two lines away, a
  column header naming a moment. #537 split it by **renaming the English header** to `Revoked on`, and the
  ruling above carries both. The alternative was `pgettext`, which the product does not use anywhere: a
  message context would have meant `msgctxt` in the catalog, a shim in `i18n.py`, extractor and author
  support, and a wrong context selecting the other string silently — a mechanism built for one header. The
  rename also fixes the English, which is the source of truth: a header called *Revoked* over a column of
  timestamps was imprecise for every reader, not only for a Chinese one.
* **A tooltip that quotes a badge word blocks translating it.** The Routing column's header tooltip used to
  say "…reaches the engine: `routable`, or `hidden` by the server's own model availability control", and
  backquoted spans are protected byte for byte in every locale, so translating the badges while that
  sentence stood would leave the page explaining words it no longer prints. #537 changed the English copy:
  prose that points at a chip now writes it in **typographic quotes**, which a locale renders into its own
  word, and backquotes are reserved for what the router prints verbatim — a refusal code, an environment
  variable, a door path. `tests/test_terminology.py` guards that, allowing only the two tooltips that spell
  admission reason codes (`server_id:reason`) exactly as the ledger rows print them.

### Phrase shapes

The noun tables are not enough: several of these nouns cannot sit inside our sentences as their dictionary
word. These are shapes to imitate, not strings to paste.

| English shape | 简体中文 shape | Why |
|---|---|---|
| served requests | 成功完成的请求 | [oss-metrics] counts 成功请求数; 已服务 does not read as a Chinese noun |
| tokens served in the window | 该窗口内生成的 Token 数 | the verb attaches to the token, not to the request |
| requests running now / waiting for a slot | 当前正在运行 / 等待空闲并发位 | our own wording, ruled in #533 decision 4b |
| queue until it drains | 排队，直到当前模型跑完 | single-model mode's sentence; 排空 is the verb, this is the clause |
| other models queue | 其余模型进入排队 | [volc-queue] |
| the pair in the Errors / Unsupported column | 「错误 / 不支持」这一列 | a column name is quoted with 「」, not translated inline |
| needs N served requests before an average is worth showing | 至少需要 %(need)s 条成功完成的请求才值得给出平均值 | the English's hedge is the point of the sentence; it must survive |

### Reading Chinese that is not our wording

For the **inverse** direction only: words a Chinese reader or reporter uses that our English copy does not
use, and what this project calls the thing behind them. Every row's English side is a word the corpus
actually contains, which is what makes the mapping safe to log an issue from.

| 中文 | This project calls it | Note |
|---|---|---|
| 限流 / 限流值 / 提额 | limit / cap | our copy says "limit", "cap" and "concurrency cap"; 限流值 is a vendor page, not a setting we have |
| 配额 / 模型限额 | cap | we have no quota object; say which cap |
| 会话保持 / 会话亲和性 | pin / conversation residency | [aliyun-slb]'s concept is our `pin` |
| 缓存淘汰 / KV 缓存淘汰 | eviction | our `evict`, and #309's residency rules |
| 常驻模型 | resident model | what `single_model_mode` and the warm gate hold |
| 冷启动 | cold start / load | we say "load wait" for the measured half |
| 预热中 | warming | `model_warming` is the refusal code |
| 排队超时 | queue timeout | `queue_timeout` is the refusal code |
| 调用量 / 调用次数 | requests | our ledger counts requests, not calls |
| 失败率 / 失败次数 | error rate / faults | keep the split: a rate is not an outage |
| 首 Token 延迟 / TTFT | TTFT | [vllm-perf]'s gloss |
| 词元 / Token 数 | token | #533 decision 3 ruled `Token` for our copy; a reader may write either |
| 令牌 / 访问令牌 | token (credential) | the Agent Tokens page, not the unit |
| 集群 / 机群 | cluster / fleet | we say "fleet" for all machines; 机群 is not a word to mirror |
| 流量镜像 | *not* our `shadow` | different concept; never map it to our shadow estimator |
| 控制台 | the admin UI | what 控制台 means: this whole panel, not the Dashboard page |

### Rulings this section encodes

* **#533 decision 1 — plurals.** `zh-Hans` declares `Plural-Forms: nplurals=1; plural=0;`: Chinese has one
  form, so `1 hour` and `%(count)s models` are answered with one string. Built in #539 — `sync.py` accepts a
  one-form header, `i18n.ngettext` selects by the forms the entry actually carries, and the author asks one
  line per plural site. Three- and six-form languages are still refused (#353's scope).
* **#533 decision 2 — sprinkled English.** An answer that leaves the English wording standing whole is
  refused **when the answer is written in a non-Latin script**. `Error rate 错误率` — the sentence intact
  with one Chinese word appended — is not translating, and both flourish rules missed it because they walk
  ASCII words and Chinese characters are invisible to them. Built in `scripts/locale/author.py`
  (`english_left_standing`): protected spans and the brief's `keep_terms` come out of both sides first, so
  `OpenAI /v1` and `平均 TTFT (ms)` pass, and the refusal names the surviving words because the other fix
  is declaring a term the brief never listed. Pirate's front-inserted flavour is #498's ruling and is not
  re-opened — the discriminator is the answer's script, per entry, so a Latin answer cannot trigger it.
* **#533 decision 3 — `token`: the unit register only** (answered by the maintainer 2026-12-01, #533 comment
  15796). 词元 is China's official term (国家数据局, 2026-04) and 百度 sells it, but no engineering-facing
  product uses it: [bailian-stream] keeps `Token` inside metric table headers. What the decision had not
  settled was *how far* the keep reached, and the two readings differ on 94 ids: read as a blanket keep, the
  guide's own 11 credential answers (令牌 for `Your tokens`, `Mint a token`, `Agent Tokens`, …) are refusals;
  read as the unit register, the word stays Latin only where the line *is* a figure's name and everything
  else says 令牌. The maintainer chose the second, on decision 3's own reasoning — the figures are read
  against Latin-labelled numbers elsewhere, which is an argument about headers and not about a button.
  词元 stays banned either way.
* **#533 decision 6 — a keep term is ruled in this file, before the run.** With decision 2 in force, any
  Latin word a non-Latin answer keeps counts as the English surviving unless the guide or the brief declares
  it, so the keep list is load-bearing for the whole corpus rather than for the 94 `token` ids. It is ruled
  here once and audited against all 1,144 ids before an author pass — not grown mid-run as refusals arrive,
  which costs redraws and leaves the first pass half English.
* **#533 decision 4a — status words** get translated: #537 turned the badge words into message ids
  (`status_label`, the new `model_state_label` and `pool_state_label` filters, `disable_label`, and the
  bare chips on the Keys page) and rewrote the tooltips that used to quote `routable` / `hidden` in
  backquotes, which was the thing holding the words below untranslatable.
* **#533 decision 4b — the coinages**: 影子 · 固定 · 空闲并发位 · 排空 · 预计翻转 · 虚拟档案.
* **#533 decision 5 — Analytics** is 统计; Dashboard 概览; Requests 请求.

## Sources

The tag each *Why* column cites. Full research write-up with the terms the corpus does not use:
`#533` comment 15522.

[bailian]: https://help.aliyun.com/zh/model-studio/what-is-model-studio
[bailian-what]: https://help.aliyun.com/zh/model-studio/what-is-model-studio
[bailian-usage]: https://www.alibabacloud.com/help/zh/model-studio/model-usage-statistics
[bailian-limit]: https://help.aliyun.com/zh/model-studio/rate-limit
[bailian-stream]: https://www.alibabacloud.com/help/zh/model-studio/stream
[bailian-list]: https://help.aliyun.com/zh/model-studio/model-studio-model-list/
[bailian-regions]: https://help.aliyun.com/zh/model-studio/regions
[kimi-key]: https://platform.kimi.com/docs/get-api-key
[kimi-faq]: https://www.kimi.com/code/docs/kimi-code/faq.html
[deepseek-limit]: https://api-docs.deepseek.com/zh-cn/quick_start/rate_limit/
[vllm-opt]: https://vllm.hyper.ai/docs/performance/optimization/
[vllm-args]: https://vllm.hyper.ai/docs/inference-and-serving/engine_args/
[vllm-perf]: https://vllm.hyper.ai/docs/0.8.x/models/performance-and-tuning/
[sglang-evict]: https://www.csdn.net/detail/weixin_31528001/178052
[baidu-deploy]: https://cloud.baidu.com/article/10074944
[baidu-perf]: https://cloud.baidu.com/article/9543648
[aliyun-overview]: https://help.aliyun.com/zh/cms/cloudmonitor-1-0/user-guide/cloud-monitoring-overview/
[aliyun-warm]: https://help.aliyun.com/zh/pai/warm-up-model-services
[aliyun-billing]: https://help.aliyun.com/zh/user-center/product-overview/
[aliyun-perf]: https://help.aliyun.com/zh/well-architected/performance-monitoring-indicators
[aliyun-endpoint]: https://help.aliyun.com/zh/oss/user-guide/regions-and-endpoints
[aliyun-fault]: https://help.aliyun.com/zh/redis/support/impact-of-data-shard-failure-on-request-success-rate
[aliyun-slb]: https://help.aliyun.com/zh/slb/application-load-balancer/configure-session-persistence-1
[aliyun-nat]: https://help.aliyun.com/zh/nat-gateway/product-overview/what-is-nat-gateway
[aliyun-rest]: https://help.aliyun.com/zh/api-gateway/cloud-native-api-gateway/user-guide/manage-rest-apis
[tencent-failover]: https://cloud.tencent.com/document/product/236/101880
[huawei-dli]: https://support.huaweicloud.com/usermanual-dli/dli_01_0506.html
[huawei-maas]: https://support.huaweicloud.com/model-call-maas/model-call-014.html
[volc-usage]: https://docs.volcengine.com/docs/ark/usage-statistics?lang=zh
[volc-queue]: https://docs.volcengine.com/docs/ark/traffic-burst-handling-best-practices?lang=zh
[k8s-evict]: https://kubernetes.io/zh-cn/docs/concepts/scheduling-eviction/node-pressure-eviction/
[k8s-drain]: https://kubernetes.io/zh-cn/docs/tasks/administer-cluster/safely-drain-node/
[k8s-topology]: https://kubernetes.io/zh-cn/docs/concepts/services-networking/topology-aware-routing/
[gke-zh]: https://docs.cloud.google.com/kubernetes-engine/docs/how-to/multi-cluster-ingress-setup?hl=zh-cn
[oss-metrics]: https://help.aliyun.com/zh/oss/user-guide/metrics
[aws-retry]: https://docs.aws.amazon.com/zh_cn/sdkref/latest/guide/feature-retry-behavior.html
[entra-token]: https://learn.microsoft.com/zh-cn/azure/active-directory/develop/access-tokens
[istio-zh]: https://istio.io/latest/zh/docs/tasks/traffic-management/mirroring/
[nginx-zh]: https://www.bookstack.cn/read/nginx-official-doc/24.md
[lmcache]: https://jimmysong.io/zh/book/ai-handbook/playbook/sglang-engineering/
[qwen-prompt]: https://www.promptea.me/zh/guides/qwen-prompt-guide
[aliyun-invite]: https://help.aliyun.com/zh/account/user-guide/enterprise-invitation-code-1
[ms-uac]: https://learn.microsoft.com/zh-cn/windows/security/application-security/application-control/user-account-control/settings-and-configuration
