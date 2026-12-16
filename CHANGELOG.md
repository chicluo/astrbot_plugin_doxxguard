# 更新日志

本项目遵循 [语义化版本](https://semver.org/lang/zh-CN/)，版本号为 semver 格式（兼容 PEP 440）。

## [0.1.0-beta.10] - 2026-12-17

修复「全量消息」判定恒为真，导致前置能力校验形同虚设。

### 修复

- **`require_full_message` 从未生效**：原实现读 `raw.mentions` 里的
  `is_you` 字段判断「这条消息是不是 @ 了机器人」。但 botpy 的
  `GroupMessage._User` 只解出 `member_openid` 一个字段，平台下发的
  `is_you` / `id` / `username` 全被丢弃，`getattr(m, "is_you", False)`
  **永远是 False**。

  结果是：任何群只要收到过一条消息，就被判定「已开启全量消息」，
  7 个群全部通过校验，与实际只开了一个群完全对不上。

  改用消息链里的 `At` 组件：AstrBot 的适配器只在
  `GROUP_AT_MESSAGE_CREATE`（`force_group_mention=True`）时补
  `At(qq=self_id)`，全量事件不补，这是当前唯一可靠的区分依据。

- 附带影响：`docstring` 里那句「宁可少判一个群能用」现在才真正成立。

### 测试

- `tests/_astrbot_stub.py` 补 `At` 组件，让纯 Python 环境也能导入 `main.py`。
- 新增 `TestAtMarkup` 已在 beta.7 加入；本次验证覆盖 `At(qq=self_id)`
  / 无 At / @ 别人 / 真实 self_id 四种形状。

## [0.1.0-beta.9] - 2026-12-15

修复合并转发图片额度失效，并把统计里的「命中」拆成两栏。

### 修复

- **合并转发里的图只查了 2 张**：转发图原本用
  `max_images_per_message`（默认 2）扣掉普通图后的剩余额度，
  默认配置下剩余是 0～2。日志里出现「合并转发 1 条/10 图」，
  实际 OCR 只跑了 2 张，另外 8 张全漏。现在 `max_images_in_quote`
  （默认 3）独立生效，不再占用普通图额度。
- **统计里的「命中」会误导**：`text_hit` 把 medium 也算进去，
  日志显示「文本 93 条（命中 1）」但处置数是 0——那是「开盒」两个字
  降级成 medium 后的记录。现在拆成「违规」（high，会处置）和
  「仅记录」（medium），图片统计同样处理。

### 文档

- README 不再硬编码版本号，改为指向 `CHANGELOG.md` 与 `metadata.yaml`
- README「状态」一节改成当前实际情况（`act` 已实测、列出真实误杀案例、
  建议新部署从 `notify` 起步）

## [0.1.0-beta.8] - 2026-12-14

把 OCR 改成可选依赖，消除安装阶段的超时风险。

### 变更

- **`requirements.txt` 清空**：插件本体零第三方依赖。
  原声明 `rapidocr-onnxruntime>=1.4.0`，它会连带安装 `onnxruntime`
  （~200 MB）和 `opencv-python`（~46 MB），装一次要几分钟；
  插件市场做安装探测时直接 `runtime_execution_timed_out`，
  每次发版都会掉进人工审核队列。
- **图片 OCR 改为可选增强**：不装 `rapidocr-onnxruntime` 时，文本检测照常工作，
  图片通道静默跳过（日志一条 warning），不影响插件加载；装了才有图片识别。
  README 写了安装方式。
- `qq_action.py` 的 `aiohttp` 改成惰性导入，纯测试环境缺这个包时也能导入模块。

### 不受影响

- 文本规则（身份证号、手机号、社工库黑话）
- 撤回 / 禁言 / 私聊告警 / 留证
- 视觉模型通道（复用 AstrBot 现有 provider，本来不需要额外包）

## [0.1.0-beta.7] - 2026-12-14

修复「@ 群友」被误判为黑产引流的线上误杀。

### 修复

- **@ 标记被当成引流号（高危误杀）**：AstrBot 把 @ 渲染成 `<@openid>`，
  openid 是 32 位十六进制字母数字，正好符合 `@[A-Za-z0-9_]{4,}` 的
  「引流号」模式；再往后 24 字内出现「查询」，就命中
  `social_db_pattern`，`act` 模式下**直接撤回 + 禁言**。

  线上真实案例：群友 @ 某人问「有没有那种一键查询…」，被禁言 3600 秒。

  现在 `normalize()` 先剥掉 `<@…>` / `[At:…]` 标记再做匹配。手打的
  `@账号` 属于消息内容本身，仍然照常参与判定，黑产引流不受影响。
- 顺带堵掉一个隐患：openid 里的数字片段之前可能被拼成 11 位手机号。

### 回归测试

新增 `TestAtMarkup`（4 个用例），覆盖 `<@openid>`、`[At:openid]`、
`<@all>`、手打 `@账号` 两种情况。

## [0.1.0-beta.6] - 2026-12-13

补齐合并转发与引用消息的检测盲区，收紧误报，告警脱敏。

### 新增

- **合并转发 / 并行消息展开**（`forward_expand`）：QQ 官方协议里
  `message_type` 为 `101`（并行消息）/ `102`（聊天记录）时，AstrBot 适配器
  不展开内容。插件现在两条路都走：
  - `msg_elements` 有值 → 递归展开（深度上限 6）
  - `msg_elements` 为空 → 从 `content` 文本里解析。**这是实测的主路径**：
    正文写成 `[消息内容] xxx`、附件写成 `[附件N] … URL:…`
- **转发内嵌图片 OCR**（`ocr_embedded_images`）：把 `content` 里的图片 URL
  抠出来，下载到临时文件后走 OCR。
- **群能力前置校验**：
  - `require_bot_admin`：bot 不是群管理员就整体跳过（用
    `GET restrict_chat_setting` 探测，非管理员返回 `11310`）
  - `require_full_message`：未确认开启「接收所有消息」就整体跳过；
    判断依据是收到过一条**不带 @bot** 的群消息
- **工作量统计**（`stats_enable`）：白天每 30 分钟 / 夜间每 2 小时输出检查量、
  OCR 耗时、跳过原因。

### 修复

- **冷却把文本规则也跳过了**：原来同一发送者 60 秒内直接 `return`，
  开盒的人连发十条只有第一条被检查，后面全是盲区。现在冷却只限图片 OCR，
  文本每条都跑。
- **告警与留证未脱敏**：`events.jsonl` 的 `text` 与 `images[].text` 原样落盘，
  含完整身份证号/手机号。新增 `text_rules.redact()`，落盘前统一打码。
- **告警泄露 OCR 原文**：私聊告警里原本整段输出「图中文字」，含姓名、住址、
  QQ 号（这些没法用规则可靠打码）。现在告警只给来源/类别/置信度，
  原文只留在本地留证。
- `attachments` 只有 `url`、没有 `content_type`/`filename` 时，
  按 URL 后缀判断是否为图片。

### 调整

- **「开盒」单独出现不再告警**：`doxxing_word` 从 `high` 降为 `medium`。
  群里讨论「某某被开盒了」、科普、谴责都是正常话，判 high 会大量误杀。
  真正的证据是号码、证件图、社工库广告，那些本来就是 `high`。

## [0.1.0-beta.5] - 2026-12-10

修复市场审核驳回的安全问题。

### 安全修复

- **`export_report.py` 脱敏不彻底（高危）**：原实现对号码打码但保留原文，
  导致**姓名、住址、OCR 全文仍会输出**——导出文件号称「可直接公开粘贴」，
  实际会泄露群成员隐私。现改为**白名单输出**：
  - 只输出规则名、严重级别、图片类别、OCR 置信度
  - 原文只输出**长度**与「含哪类敏感信息」的统计，**不输出任何内容**
  - OCR 文本只输出字符数
- **`qq_action.py` 时区错误**：原用 `time.localtime()` 拼死 `+08:00` 后缀，
  在 UTC 环境（容器/服务器）下会把本地时间当成本地时区，
  实际**提前 8 小时**到期。现改用 `datetime.now(timezone.utc)` 生成真实 RFC 3339。

### 其他

- `.gitignore` 补 `.ruff_cache/`、`.mypy_cache/`（这些缓存含本机绝对路径）

## [0.1.0-beta.4] - 2026-12-10

### 修复

- **版本号格式**：此前用的 `0.1.0b3` 是 PEP 440 格式，AstrBot 插件市场
  不认（报「Version 必须是合法 semver」）。改为 `0.1.0-beta.4`——
  semver 与 PEP 440 双兼容，`packaging` 解析为 `0.1.0b4`。

## [0.1.0b3] - 2026-12-10

### 修复

- **合规问题**：`image_check.py` 之前引入了 Python 内置 `logging` 模块并自建
  `logging.getLogger("doxxguard")` 作为回退日志器。AstrBot 插件规范要求 logger
  **只能**从 `astrbot.api` 导入，禁止使用内置 logging 模块。现已改为
  `from astrbot.api import logger`，回退逻辑全部移除。
- 测试环境因此需要 AstrBot 才能 import：新增 `tests/_astrbot_stub.py`，
  在无 AstrBot 的环境（如 CI）里注册假的 `astrbot.api.logger`。
  **这只是测试用的 shim，插件代码本身不含任何内置 logging。**

## [0.1.0b2] - 2026-12-10

### 变更

- **`act_mute_seconds` 默认值改为 0（禁用）**。之前默认 600 秒，意味着只把
  `action_mode` 切成 `act` 就会顺带开启 10 分钟禁言。规则一旦误判，群友会被
  无故禁言——这个代价太高，改为必须显式设置时长才生效。
- 新增 `export_report.py`：把 `events.jsonl` 导出成**可直接粘贴到 issue 的脱敏摘要**。
  openid、群号、发送者全部移除，原文与 OCR 文字里的号码打码。
  用法：`python export_report.py --limit 20 --out report.txt`

### 修复

- `requirements.txt` 之前误写成了 Markdown 说明文档，导致安装器解析失败
  （插件市场审核报 `runtime` 阶段失败、多行 high 告警）。
  现改为标准 PEP 508 声明，说明文字移入 README。

## [0.1.0b1] - 2026-12-10

首个公开测试版。**建议先在 `notify` 模式下观察一段时间再启用自动处置。**

### 新增

- **文本检测**：归一化（全角转半角、零宽字符剥离、空格拆字还原）后匹配
  - 18 位身份证号（含 GB11643 校验位验证）
  - 15 位老身份证（需与「身份证/户籍/户口」共现）
  - 中国大陆手机号
  - 银行卡号、快递单号（默认关闭，误报偏高）
  - 社工库黑话词表与组合模式
- **图片检测**：本地 OCR（`rapidocr-onnxruntime`）提取文字，复用文本规则
  - 零 API 成本、离线可用，单张约 2.6 秒
  - 可选叠加视觉模型（`vision_provider_id`），识别无文字的照片
- **处置动作**：撤回群消息、禁言（最长 30 天）
- **告警**：私聊推送主人，群里不提示；推送失败时落盘 `alerts_failed.jsonl`
- **留证**：所有命中写入 `events.jsonl`，号码脱敏后入库
- **配置**：`/doxxguard` 命令查看当前状态（仅主人、仅私聊）

### 安全设计

- **只有 high 级别触发处置**，medium 仅记录。误杀代价远高于漏判。
- 号码匹配在保留换行的文本上进行，避免跨行数字被拼成手机号。
- 身份证必须通过校验位算法，否则「订单号 202401151234567890」会被误判。
- 反开盒、科普、举报等正常讨论语境自动降级。
- OCR 失败、置信度过低、模型解析异常时一律放行（fail-open）。

### 已知限制

- 仅支持 `qq_official` 平台
- **不支持踢人**：`batch_remove_members` 是内邀能力，普通开发者返回 `50105002`
- 拿不到群成员列表（`11253` 仅白名单），只能「来一个处理一个」
- openid 按「机器人 + 群」维度生成，不是 QQ 号
- 无文字的照片（如手持证件自拍）OCR 无法识别，需开视觉模型

### 依赖

- `rapidocr-onnxruntime`（含 `opencv-python`、`pyclipper`、`shapely`）
- 注意：AstrBot 用 `uv tool install --force` 升级会重建环境，这些包会丢失，需重装
