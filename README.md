# 开盒防护 · astrbot_plugin_doxxguard

拦截群聊里的「开盒」类消息——即**通过非法手段获取、传播他人身份证、住址、手机号等个人信息**的内容，含文字与图片。

> **Beta**。建议先用 `action_mode = notify` 观察误报，确认后再启用自动处置。
> `act_mute_seconds` 默认 0，需显式设置才会禁言。
>
> 当前版本与版本历史见 [CHANGELOG.md](CHANGELOG.md) 与 `metadata.yaml`，本文件不重复记录版本号。
>
> 本项目以 **AGPL-3.0** 发布。

## 为什么需要它

群里的开盒消息有两种形态，传统方案都拦不住：

| 形态 | 常见做法 | 为什么不行 |
|---|---|---|
| 文字含身份证号/手机号 | 关键词、正则 | 拆字、全角、零宽字符一绕就过 |
| 图片是身份证/快递单/社工库广告 | 内容安全 API | 腾讯云/百度审核的是色情、暴恐、广告、辱骂，**「这是别人的身份证」「这是社工库广告」不在分类体系里，会直接放行** |

本插件的对策：

- **文字**：先归一化（全角转半角、剥零宽、还原空格拆字），再跑结构正则 + 黑话词表
- **图片**：**本地 OCR** 把图里的字抠出来，丢给同一套文本规则判断

## 为什么不调视觉大模型

能做到，但默认不这么做，原因是：

1. **成本**：每张图一次 API 调用，群活跃时账单很可观
2. **依赖**：需要用户自备支持图片的 provider 和 key
3. **速度**：本地 OCR 单张约 2.6 秒，不排队

社工库广告、证件截图、快递面单、聊天记录——**开盒类图片的核心信息几乎都在文字上**，OCR 足够。只有「没有文字的照片」（如手持身份证自拍）需要视觉模型，那部分可以按需开启（`vision_provider_id`）。

## 特性

- 文字归一化：全角→半角、零宽字符剥离、空格拆字还原
- 结构识别：18/15 位身份证（含出生日期合法性校验）、手机号、银行卡号、快递单号
- 社工库黑话词表：社工库、开盒、人肉、查户籍、永久防丢链接等
- 图片 OCR：本地识别，零 API 成本，离线可用
- 可选视觉模型：叠加识别无文字的照片
- 处置分级：**只告警**或**自动撤回 + 禁言**
- 私聊告警主人，群里不提示（不打草惊蛇）
- 全部命中落盘 `events.jsonl` 留证，身份证号脱敏后入库
- 失败放行（fail-open）：OCR 失败、置信度低时宁可不拦，避免误杀

## 状态

**Beta**。`act` 模式（自动撤回 / 禁言）已实测可用，但规则仍在按真实群反馈迭代——
线上已经出现过「@ 群友 + 查询」被误判成引流号的案例，所以**新部署建议先从
`notify` 起步**，观察一段时间误报再开处置。

## 安装

```bash
# 1. 把本目录放到 AstrBot 的 data/plugins/astrbot_plugin_doxxguard
# 2. 重启 AstrBot（或面板里重载插件）
# 3. 可选：需要识别图片里的文字时，再装 OCR
uv pip install rapidocr-onnxruntime
```

**不装 OCR 也能用。** 文本检测（身份证号、手机号、社工库黑话）不需要任何第三方包。
缺 OCR 时图片通道自动跳过，日志里有一条 `本地 OCR 不可用` 的 warning，不影响插件加载。

首次 OCR 会初始化引擎（约 5 秒），之后复用。

### 可选依赖：本地 OCR

`requirements.txt` **刻意留空**——插件本体零第三方依赖，`aiohttp` 由 AstrBot 自带。

为什么把 OCR 放在额外步骤里：`rapidocr-onnxruntime` 会连带安装
opencv、onnxruntime，总体积上百 MB、装一次要几分钟。写进 `requirements.txt`
会让「安装插件」这一步变慢甚至超时，而不用图片检测的人根本不需要它。

| 包 | 用途 | 体积 |
|---|---|---|
| `rapidocr-onnxruntime` | OCR 引擎 + 识别模型 | ~14 MB |
| `onnxruntime` | 推理运行时（AstrBot 常见环境已装） | ~200 MB |
| `opencv-python` | 图像处理 | ~46 MB |
| `pyclipper` / `shapely` | 文本框后处理 | ~2 MB |

> **升级注意**：AstrBot 用 `uv tool install --force` 升级时会重建整个 Python 环境，
> 不在 astrbot 自身依赖树里的包会全部丢失。升级后重新执行
> `uv pip install rapidocr-onnxruntime`，否则退化成「只有文字检测，图片不工作」。

视觉模型不装任何包——复用 AstrBot 已有的 provider。
在配置里填 `vision_provider_id` 即可，留空则只用 OCR。

## 配置

至少填三项：

| 配置 | 说明 |
|---|---|
| `group_scope` | 要守护的群 openid 列表；`["0"]` 表示所有群；空列表=不启用 |
| `owner_openids` | 管理员 openid，**这些人不受检测** |
| `alert_umo` | 告警私聊目标，形如 `<平台实例ID>:FriendMessage:<你的openid>` |

**推荐先用 `action_mode = notify` 跑一周**，翻 `plugin_data/astrbot_plugin_doxxguard/events.jsonl` 看误报率，确认没问题再切 `act`。

### 主要配置项

| 配置 | 默认 | 说明 |
|---|---|---|
| `action_mode` | `notify` | `notify` 只告警；`act` 自动处置 |
| `text_rules.id_card` | `true` | 身份证号直接判违规 |
| `text_rules.phone` | `true` | 手机号直接判违规 |
| `text_rules.bank_card` | `false` | 16-19 位卡号，误报偏高，默认关 |
| `ocr_enable` | `true` | 本地 OCR 识别图中文字 |
| `ocr_min_confidence` | `0.5` | 低于此置信度不判断，防糊图乱码 |
| `vision_provider_id` | 空 | 可选，填了才调视觉模型 |
| `max_images_per_message` | `2` | 单条最多审几张图 |
| `user_cooldown_seconds` | `60` | 同一人冷却，防刷屏 |
| `act_recall` | `true` | act 模式下撤回消息 |
| `act_mute_seconds` | `600` | act 模式下禁言秒数，上限 30 天 |

## 平台要求

**仅支持 `qq_official`（QQ 官方机器人）平台。**

通用内容审核插件基本都依赖 `aiocqhttp` / NapCat 来撤回和禁言；本插件直接对接官方 v2 接口，因为 botpy 只封装了频道撤回，**群消息撤回要自己实现**（见 `qq_action.py`）。

### 机器人必须是管理员

撤回和禁言都需要。

### 处置手段：撤回 + 禁言（不支持踢人）

`POST /v2/groups/{gid}/batch_remove_members` 是**内邀能力**，普通开发者调用返回
`500 50105002 处理失败，请稍后重试`（2026-12-09 用真实 openid 实测），所以本插件不做踢人。

对开盒这种内容，禁言 1-7 天通常已经足够威慑。真要移除成员，只能走入群审批
（`decline` + `add_to_member_blacklist`）。

## 已知限制

- **拿不到成员列表**（`11253` 仅白名单），只能「来一个处理一个」
- **openid 不是 QQ 号**，且按「机器人 + 群」维度生成，同一人在不同群值不同
- **OCR 有延迟**：单张 2-3 秒，图片多时会排队
- **无文字的照片识别不了**（手持证件自拍等），需要开视觉模型
- **OCR 会认错**：手写体、艺术字、严重打码的图准确率下降

## 目录结构

```
main.py           插件主流程：事件 → 检测 → 处置 → 告警
text_rules.py     文本规则（可独立测试，不依赖 AstrBot）
image_check.py    OCR 引擎 + 可选视觉模型
qq_action.py      qq_official 群接口：撤回 / 禁言
tests/            单元测试，27 个用例
```

## 测试

```bash
python -m unittest discover -s tests -v
```

覆盖：归一化绕过、身份证校验、手机号误切、正常聊天不误判、社工库词表、
OCR 真实图片识别、视觉模型输出解析。

## 许可

[GNU Affero General Public License v3.0](LICENSE)

```
Copyright (C) 2026 chicluo

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU Affero General Public License as published
by the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.
```

因本插件运行于 [AstrBot](https://github.com/AstrBotDevs/AstrBot)（AGPL-3.0）之上，采用同一协议，保持兼容。