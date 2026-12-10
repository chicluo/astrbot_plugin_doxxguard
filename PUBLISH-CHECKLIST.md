# AstrBot 插件市场提交检查清单

来源：[发布插件文档](https://docs.astrbot.app/dev/star/plugin-publish.html)、
[插件开发指南](https://docs.astrbot.app/dev/star/plugin-new.html)、
[市场 JSON 规范 2026-11-25](https://docs.astrbot.app/dev/plugin-market/2026-11-25.html)

每次发布前逐条过。**已踩过的坑标 ⚠️。**

---

## 一、metadata.yaml

| 项 | 要求 | 易错点 |
|---|---|---|
| `name` | 必填，小写英文+下划线，建议 `astrbot_plugin_` 开头 | 与 `author` 组成插件 ID，**发布后不可变** |
| `author` | 必填，非空，不含 `/` | 同上，不可变 |
| `version` | 必填，**语义化版本（semver）** | ⚠️ 必须加引号；`0.1.0b3` 这种 PEP 440 格式**会被拒**，要用 `0.1.0-beta.3` |
| `desc` | 必填，支持 Markdown | |
| `display_name` | 可选 | |
| `short_desc` | 可选，市场卡片一句话 | 别写已废弃的功能 |
| `repo` | 可选，`https://github.com/{owner}/{repo}` | 不能带 `.git`、不能是子目录/release URL |
| `category` | 可选，**必须用官方 ID** | ⚠️ 是 `utility` 不是 `utilities`，单数 |
| `tags` | 可选，字符串数组 | |
| `support_platforms` | 可选，用官方适配器 ID | `qq_official` 合法 |
| `astrbot_version` | 可选，PEP 440 范围 | 加引号，如 `">=4.10.0"` |
| `license` | **不在官方字段表里** | ⚠️ 市场可能严格校验，建议删掉，靠 LICENSE 文件表达 |

### 官方推荐分类 ID

`utility` `ai_context` `entertainment` `game` `media`
`productivity` `integration` `platform_adapter` `provider_adapter` `other`

---

## 二、requirements.txt

- ⚠️ **必须是标准 PEP 508 依赖声明**，不能写 Markdown、说明文字、代码块
- 每行一个依赖，可带版本范围，如 `rapidocr-onnxruntime>=1.4.0`
- 注释只能用 `#` 开头
- 自测方法：

```python
from packaging.requirements import Requirement
for line in open("requirements.txt"):
    line = line.strip()
    if line and not line.startswith("#"):
        Requirement(line)   # 抛异常就是格式错
```

---

## 三、代码规范

| 要求 | 说明 |
|---|---|
| ⚠️ logger 只能从 `astrbot.api` 导入 | **禁止** `import logging` / `logging.getLogger()` |
| 不用 `requests` | 用 `aiohttp`、`httpx` 等异步库 |
| 持久化数据放 `data` 目录 | 用 `get_astrbot_plugin_data_path()`，不要写插件自身目录 |
| 良好错误处理 | 不能因单条消息异常导致插件崩溃 |
| 良好注释 | |
| 功能经过测试 | |
| 建议用 ruff 格式化 | `pip install ruff && ruff format .` |
| 借鉴他人代码要说明 | README 里写清灵感来源与项目链接 |

---

## 四、体积与文件

- ⚠️ **插件 zip 不得超过 16MB**，超了 CI 直接拒
  - 压缩图片/音频
  - `.gitignore` 排除 `.git`、`__pycache__`、`node_modules`、开发用文件
  - 大依赖考虑精简
- 建议加 `logo.png`（1:1，256×256）

---

## 五、发布流程

1. 代码推到 GitHub 公开仓库
2. 建 GitHub Release（市场只认 Release，**不认 tag**）
3. 到 https://cloud.astrbot.app/publish 提交（需 AstrBot Cloud 账号）
4. 等 CI 审核

### CI 审核阶段（第三方市场，非官方）

`plugins.eloina.cn` 的审核分阶段：`precheck` → `static` → `diff` → `import_graph`
→ `clamav` → `yara` → `runtime` → `dependency` → `routing`

`runtime` 阶段会真的尝试安装依赖并导入插件，**这一步能抓出 requirements
格式错误、缺少依赖、import 崩溃**。

---

## 六、本次踩坑记录（doxxguard）

| 次 | 问题 | 后果 |
|---|---|---|
| 1 | `requirements.txt` 写成 Markdown 文档 | `runtime` 阶段失败 + 15 条 high 告警 |
| 2 | `image_check.py` 用了内置 `logging` 做回退日志器 | 审核直接驳回 |
| 3 | `version: 0.1.0b3` 不是 semver | 发布页报「Version 必须是合法 semver」 |
| 4 | `category: utilities` | 拼错，应为 `utility` |
| 5 | `license` 字段 | 不在官方字段表 |

**教训**：这些都是「看着合理」但没对照规范。发布前一律按本清单过一遍，
不要凭印象提交。
