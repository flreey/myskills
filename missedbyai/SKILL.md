---
name: missedbyai
description: 用本地 `mba` CLI 驱动 MissedByAI（ChatGPT 可见度顾问）的完整 GEO 自闭环：查站点状态与下一步、体检与写卡片、对照本地源码校准并确认审计、按页改站并标已改、到期复测与新页接入跟踪线、配置自动复测、以及站外榜单/缺页/相邻功能扩量。站长说到 MissedByAI、mba、ChatGPT 可见度、查下一步、拿改法、标我改了、确认卡片、跑复测、扩量清单、站外榜单，或在网站项目里推进一轮 GEO 时使用。不用于开发 MissedByAI 本身代码、不做传统关键词 SEO（用 site-research/site-plan）。
---

# MissedByAI 本地自闭环（`mba` CLI）

通过全局薄命令 `mba`（`~/.local/bin/mba`，直接转发线上 `POST https://missedbyai.com/api/mcp`）驱动完整 GEO 循环，平时零常驻 MCP schema 开销，所有服务端 27 个工具实时同步（支持多目标隔离、聚焦审计与撞页护栏）。

Token 解析优先级：当前项目 `.env`（支持单项目限定域名 Key）→ `MISSEDBYAI_TOKEN` 环境变量 → `~/.config/missedbyai/token` → `~/.zshrc`。

---

## 一、五条铁律

1. **源码校准卡片**：遇到 `next.step = "confirm"` 时，先跑 `mba scan <scanId>`（若由 `mba wait` 唤醒则直接用返回的 `scan.review`）读取 `review`（含草稿 `positioning`、`dimensions`、`defaults`、`conditionChoices`、`sizes`、`balance`），**对照当前项目源码、`PRODUCT.md` 和真实路由修正定位、产品维度、竞品和条件**，确认无幻觉能力、维度不重叠后再提交。
2. **扣积分必先预演再核验**：所有会消耗积分的工具（`confirm_audit`、`start_audit`、`start_retest`、`manage_scan(resume)`、`configure_auto_retest(active=true)`、`suggest_needs(discover)`），**必须先传 `dryRun=true` 获取报价与余额**（注意 `start_retest add` 等快速预演可能返回 `estimatedMax` 估算上限而非最终精确值，向站长汇报时须如实说明）；正式执行必须传 `maxCredits=<报价或估算上限>`。首次或大额扣费先向站长汇报预计消耗积分与余额、待站长确认后再执行。对于 `start_audit`、`start_retest`、`suggest_needs(source=discover)`，**从首次正式调用起就必须生成并携带稳定 `idempotencyKey`**，超时或网络中断重试时只复用原 `idempotencyKey`；若首次遗漏该键且结果不明，扫描类操作先查 `mba site` / `mba scan` 核对，不建扫描单的 `suggest_needs(source=discover)` 核对 `mba account` 余额与现有候选，**仍无法确认时直接停止汇报站长，严禁因查不到扫描单而盲目重发**。
3. **长任务后台监控 + 超时熔断（绝不死等，也绝不甩给站长记时间）**：
   - 发起异步任务（`start_peek`、`draft_audit`、`confirm_audit`、`start_audit`、`start_retest`）或进入 `peek_running` / `scanning` 时，**用宿主命令工具的后台异步模式启动 `mba wait`**（不要同步阻塞等待），向站长简短说明“已开跑并在后台监控，完成后自动通知”，然后**立刻结束本轮 turn** 等待宿主在命令退出时自动唤醒（绝不循环 `sleep`、绝不轮询查后台状态）。
   - 按任务类型显式传 `kind` 以启用对应的冗余超时上限与无进展熔断（草稿扫描必须显式传 `kind=draft`）：
     - 免费检查 `peek`：`mba wait <scanId> kind=peek`（总上限 **5 分钟** / 无进展 **3 分钟** 熔断）
     - 起草卡片 `draft_audit`：`mba wait <scanId> kind=draft`（总上限 **10 分钟** / 无进展 **5 分钟** 熔断）
     - 正式审计 / 复测：`mba wait <scanId> kind=audit`（总上限 **30 分钟** / 无进展 **10 分钟** 熔断）
   - 后台监控退出唤醒后按结果处理：
     - `outcome = "awaiting_review"`（退出码 `0`）→ 直接用返回的 `scan.review` 对照源码校准卡片并跑 `confirm_audit dryRun=true` 报价，**汇报所需积分请站长确认**；
     - `outcome = "done"`（退出码 `0`）→ 自动拉取 `mba site` / `mba changes`；若完成的是复测（`retest`），先按第二节第 3 步输出「改动成效与归因简报」，再通知站长继续下一步；
     - `outcome = "failed"`（退出码 `0`）→ 立即汇报错误原因，给出 `manage_scan(resume)` 或 `cancel` 选项请站长拍板；
     - `outcome = "canceled"`（退出码 `0`）→ 汇报扫描已取消及退回积分情况，不再尝试 `resume` 或 `cancel`，按 `mba site` 当前状态决定是否新开任务；
     - `outcome = "timeout"` / `"stalled"`（退出码 `124`）、`"network_error"` / `"error"`（退出码 `1`）、缺 Token（退出码 `2`）、进程被中断（退出码 `130`/`143`）或任何非预期/无 JSON 输出 → **严禁自动重新挂起无限续等**！立刻向站长汇报退出原因、最后阶段与进度百分比，并说明本地中断/超时不会取消远端扫描，由站长决定继续查状态还是取消。
   - 若当前宿主不支持后台命令完成自动唤醒，则退化为汇报进度结束本轮，严禁同步阻塞死等。
4. **公网部署核验后再标 `mark_fixed`**：改完本地代码 ≠ 线上生效。必须等改动**部署到公网并实测验证线上页面标题/首屏已更新**后，再调用 `mba mark-fixed <domain> page=<path>`，避免提前起算 7 天倒计时导致复测打到旧页。
5. **人工拍板边界不越权**：`features`（是否开发新产品功能）、需要人工外联/投稿的 `offsite` 榜单、买积分/删站/管理 Token，一律汇总证据交站长拍板，不自作主张。

---

## 二、标准执行流程（每次被唤起时）

1. **先查全局与多目标进度**（永远以线上服务端状态为准，不靠记忆猜进度）：
```bash
mba goals <domain>                  # 盘点所有目标（goalId/status/isActiveGoal/counts/sharedPages）
mba site <domain> goalId=<goalId>   # 读取当前目标的精确 next.step、activeScan 与 next.expand
mba account                         # 查余额与单价
```
- **入口进度简报**：先用 2–3 行向站长汇报现状——当前 `next.step`、活跃扫描或上次运行时间、`needs` 分布（`named` / `namedInPart` / `notNamed`）、已改与生效数（`changes.marked` / `changes.namedNow`），若处于 `wait` 写出 `next.checkWorthItAfter` 具体到期日。
- **漏标 `mark_fixed` 自检**：若处于 `fix` 且存在未标已改页面，快速对照本地近期 `git log` 与公网页面实况；如确认某页已改完部署生效却漏调 `mark_fixed`，先核验线上内容再补标，避免重复改页或白推迟 7 天复测。
- **单默认目标**：只有 1 个 `default` 目标时，可省略 `goalId` 直接按 `next.step` 推进。
- **多目标站点**：存在 ≥2 个活跃目标时，先向站长简报各目标状态；若站长指定了目标则锁定该 `goalId`，未指定时优先推进 `isActiveGoal: true`（或有 `fix` / `confirm` / `retest` 待办的目标），**后续所有读写命令都必须显式带 `goalId=<目标>`**，且改页前核对 `sharedWithGoals` 撞页提醒，避免改坏另一目标的主落地页。

2. **按返回的 `next.step` 单点推进，做完一步立即回查 `mba site` 让循环滚起来**：

| `next.step` | 做什么 |
|---|---|
| `new` | 新站尚未接入：先跑免费检查 `mba call start_peek domain=<d>`（0 积分，随后后台异步挂 `mba wait <scanId> kind=peek`），或直接起草卡片 `mba call draft_audit domain=<d>`（0 积分，随后后台异步挂 `mba wait <scanId> kind=draft`）等待自动唤醒。 |
| `peek_running` | 免费检查运行中：后台异步运行 `mba wait <peek.id> kind=peek`（5 分钟上限）并结束本轮，待完成后自动唤醒推进；超时/异常时停下汇报。 |
| `peek_failed` | 免费检查失败：用 `mba call start_peek domain=<d> fresh=true` 重试，或直接 `draft_audit`（发起后同样挂后台 `mba wait`）。 |
| `peek` / `audit` | 已有免费检查或无审计：确认爬虫通畅后跑 `mba call draft_audit domain=<d>` 生成卡片草稿（0 积分，约 2–3 分钟），随后后台异步挂 `mba wait <scanId> kind=draft`（10 分钟上限），卡片就绪自动唤醒后对照源码校准并报价请站长确认。 |
| `scanning` | 运行中：后台异步运行 `mba wait <activeScan.id> kind=audit`（若正在写卡片则用 `kind=draft`）并结束本轮，等待自动唤醒；完成后通知站长继续，若触发超时/停滞/网络熔断则停止等待并汇报最后进度。 |
| `confirm` | 卡片就绪：读 `scan.review`（或 `mba scan <activeScan.id>`）→ 对照本地源码校准卡片 → `confirm_audit` 先 `dryRun=true` 报价并请站长确认消耗积分 → 确认后带 `maxCredits` 开跑（省略 `competitors`/`extraFeatures`/`size` 会保留 `review.defaults`，显式 `[]` 才清空）→ 立即后台异步挂 `mba wait <activeScan.id> kind=audit`（30 分钟上限）等待完成通知。 |
| `failed` | 运行停止：跑 `mba scan <activeScan.id>` 看原因 → 可续跑则 `manage_scan action=resume dryRun=true` 报价、站长确认后带 `maxCredits` 续跑并后台挂 `mba wait <activeScan.id> kind=audit`；不再需要则 `manage_scan action=cancel`（可先 `dryRun=true` 查预计退回积分）。 |
| `fix` | 跑 `mba changes <domain> goalId=<g> changed=false` 拿按页改法并留意 `sharedWithGoals` 撞页提醒（必要时 `mba question <domain> <id> goalId=<g>` 看完整竞品证据与 `sourceType`）→ 汇总改站清单向站长确认时，首行直接给出**唯一推荐执行批**（推荐改哪几页、新建哪几页、移出哪些低匹配需求及理由），让站长一步拍板开工 → 不做的需求用 `set_need_aside` / `batch_mute_needs` 移出或批量静默 → 改代码、跑测、部署到公网并实测验证生效 → `mba mark-fixed <domain> goalId=<g> page=<path>` → **立即重查 `mba site <domain> goalId=<g>` 确认下一项（继续改下一页，或自动转入 `wait` / `expand`）**。 |
| `retest` | 改后满 7 天：先 `mba call start_retest domain=<d> pending=true dryRun=true` 看报价并请站长确认 → 带 `maxCredits` 和 `idempotencyKey` 开跑后后台异步挂 `mba wait <scanId> kind=audit` 等待自动唤醒（或用 `configure_auto_retest` 配每周自动复测）。 |
| `wait` / `done` / `expand` | 循环永不为空：说明附带状态（等待满 7 天或已全被提到），按 `next.expand[0]` 顺序推进：<br>1. `refix`：改过复测仍未提到 → 查 `question` 证据换策略（转站外或重写页面）<br>2. `offsite`：站外榜单/评测页 → 站长上榜后 `mark_offsite_listed`（必须用 `get_site.beListedOn` 里的 `off-...` id）<br>3. `pages`：`mba missing <domain> section=worth` → 建页部署上线 → 用 `start_retest` 的 `add: [{"text":"...","page":"/new-path"}]` 抽查并接回跟踪线<br>4. `audit`：`start_audit` 先 `dryRun=true` 报价后沿用/微调卡片开新审计<br>5. `features`：`mba missing <domain> section=adjacent` → 汇总给站长拍板，回写 `decide_feature`（`choice`: `"yes"` / `"no"` / `"later"` / 显式 `null` 清除） |

3. **复测验收：自动输出「改动成效与归因简报」（L2 可见度验证）**：
   - **触发时机**：本轮 `start_retest` 经 `mba wait` 返回 `done`，或入口自检发现服务端已完成新一轮复测（含 `configure_auto_retest` 自动复测）。
   - **成效汇总**：结合 `mba site` 的 `changes`（`marked` / `namedNow`）、`next.expand` 的 `refix` 与 `mba questions <domain> status=all`，向站长列出本轮改过需求的 **Before → After 结果**（转 `named` 已生效、转 `named_in_part`、仍未提到进入 `refix`）。
   - **未生效项归因**：对 `refix` 需求调 `mba question <domain> <needId>` 读最新回答，直接区分三类根因并给出下步改法：
     - `searched_not_found`：核对公网是否生效与引擎是否重抓/收录，或标题用词偏离 `chatgptSearchedFor` → 调整标题/补收录；
     - `read_not_named`：ChatGPT 已读到本站但仍推竞品 → 对照 `recommendedInstead` 补强首屏硬条件与证据；
     - 仅引用第三方榜单/对比页 → 转 `offsite` 榜单上榜，不再死磕官网文案。
   - **长周期衔接**：首次完成一轮 `mark_fixed` 且 `monitor.active !== true` 时，主动询问站长是否用 `configure_auto_retest`（先 `dryRun=true` 报价）开启按周自动复测，省去人工记 7 天；AI 引荐流量、GSC 与转化等真实业务归因（L3）交由 `site-ops` 周度复盘，不混入本 Skill。

---

## 三、常用命令速查

```bash
# 查看服务端全部 27 个工具与详细参数（与线上永远同步）
mba tools
mba help <tool_name>
mba instructions

# 多目标管理（单默认目标时省略 goalId；多目标站点读写务必显式传 goalId）
mba goals <domain>
mba call create_goal '{"domain":"example.com","goalId":"ai-mcp","title":"AI / MCP","focus":"...","exclude":"...","primaryPages":["/for-ai"],"setActive":true}'
mba call update_goal '{"domain":"example.com","goalId":"default","title":"主业务","primaryPages":["/"]}'

# 高频快捷命令（均支持附加 goalId=<g>，输出干净 JSON，可配 jq 过滤）
mba account
mba sites
mba site <domain> goalId=<g>
mba scan <scanId>
mba wait <scanId> kind=draft        # 后台监控卡片生成（10 分钟上限 / 5 分钟无进展熔断）
mba wait <scanId> kind=audit        # 后台监控正式审计/复测（30 分钟上限 / 10 分钟无进展熔断）
mba wait <scanId> kind=peek         # 后台监控免费检查（5 分钟上限 / 3 分钟无进展熔断）
mba changes <domain> goalId=<g> changed=false
mba questions <domain> goalId=<g> status=open limit=20
mba question <domain> <needId> goalId=<g>
mba missing <domain> goalId=<g> section=worth limit=30
mba mark-fixed <domain> goalId=<g> page=/

# 通用调用（支持 k=v 或 JSON；多目标场景透传 goalId）
mba call start_peek domain=example.com
mba call draft_audit '{"domain":"example.com","goalId":"ai-mcp","dryRun":true}'
mba call draft_audit '{"domain":"example.com","goalId":"ai-mcp"}'
mba call confirm_audit '{"scanId":"<id>","goalId":"ai-mcp","size":15,"dryRun":true}'
mba call mark_offsite_listed domain=example.com id=off-xxxx listed=true
mba call set_need_aside domain=example.com id=<needId> aside=true
mba call batch_mute_needs '{"domain":"example.com","goalId":"ai-mcp","needIds":["id1","id2"],"muted":true}'
mba call decide_feature '{"domain":"example.com","goalId":"ai-mcp","key":"k1","choice":"dismissed"}'
mba call start_retest '{"domain":"example.com","goalId":"ai-mcp","pending":true,"dryRun":true}'
mba call start_retest '{"domain":"example.com","goalId":"ai-mcp","add":[{"text":"...","page":"/new"}],"dryRun":true}'
mba call configure_auto_retest '{"domain":"example.com","goalId":"ai-mcp","active":true,"schedule":{"chatgpt":7},"questions":"open","cap":200,"dryRun":true}'
```
