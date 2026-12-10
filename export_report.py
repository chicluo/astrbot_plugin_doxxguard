# -*- coding: utf-8 -*-
"""把命中记录导出成**可以公开粘贴**的脱敏摘要。

为什么需要它
------------
`events.jsonl` 里有 openid、会话 ID、消息原文、OCR 全文，直接贴到 GitHub issue
会泄露群成员信息。这个脚本只输出**判断违规所需的最小信息**，其余一律丢弃。

脱敏策略（白名单，不是打码）
----------------------------
- 只输出**命中的规则名**与**严重级别**，不输出规则匹配到的具体内容
- 图片只输出**类别**与**OCR 置信度**，不输出图中文字
- 消息原文只输出**长度与特征摘要**（如「含 2 个手机号」），不输出原文
- 会话/用户/群 ID 全不输出

> 之前版本只对号码打码、保留原文，姓名/住址/OCR 文本仍会泄漏——这是审核驳回的原因。

用法：

    python export_report.py                       # 导出最近 20 条
    python export_report.py --limit 50
    python export_report.py --out report.txt
    python export_report.py --with-verdict        # 额外输出 human 判断建议（不含原文）
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

DEFAULT_SOURCE = (
    Path.home()
    / "astrbot"
    / "data"
    / "plugin_data"
    / "astrbot_plugin_doxxguard"
    / "events.jsonl"
)

# 只用来统计「原文里有什么类型的敏感信息」，不输出任何原文
_PROBE_PATTERNS = {
    "身份证号": re.compile(
        r"\b[1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])"
        r"(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx]\b"
    ),
    "手机号": re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    "长数字": re.compile(r"(?<!\d)\d{16,19}(?!\d)"),
}


def _describe_text(text: str) -> dict:
    """只描述文本特征，不泄露内容。"""
    if not text:
        return {"长度": 0, "含": []}
    found = [name for name, pat in _PROBE_PATTERNS.items() if pat.search(text)]
    return {"长度": len(text), "含": found}


def _safe(obj) -> dict:
    """白名单输出：只有规则名、级别、类别、置信度，没有任何原始内容。"""
    imgs = []
    for im in obj.get("images") or []:
        imgs.append(
            {
                "来源": im.get("source"),
                "类别": im.get("category"),
                "OCR置信度": im.get("ocr_conf"),
                # 只给字符数，不给内容
                "OCR字符数": len(im.get("text") or ""),
            }
        )

    return {
        "命中类型": [h.get("kind") for h in (obj.get("hits") or [])],
        "级别": [h.get("severity") for h in (obj.get("hits") or [])],
        "文本特征": _describe_text(obj.get("text") or ""),
        "图片": imgs,
        "模式": obj.get("mode"),
        # 动作里只有 recall:ok / mute:ok:600 这类，无敏感内容
        "动作": obj.get("actions"),
    }


def _summary(rows: list[dict]) -> str:
    """汇总统计，方便快速判断误报率。"""
    kinds = Counter()
    severities = Counter()
    modes = Counter()
    for r in rows:
        for h in r.get("hits") or []:
            kinds[h.get("kind")] += 1
            severities[h.get("severity")] += 1
        modes[r.get("mode")] += 1
    return json.dumps(
        {
            "条数": len(rows),
            "命中类型分布": dict(kinds),
            "级别分布": dict(severities),
            "模式分布": dict(modes),
        },
        ensure_ascii=False,
        indent=2,
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="导出可公开分享的脱敏摘要")
    ap.add_argument("--source", default=str(DEFAULT_SOURCE), help="events.jsonl 路径")
    ap.add_argument("--limit", type=int, default=20, help="取最近几条")
    ap.add_argument("--out", help="写到文件而不是 stdout")
    ap.add_argument(
        "--with-verdict",
        action="store_true",
        help="额外输出误报判断建议（仍然不含原文）",
    )
    args = ap.parse_args()

    src = Path(args.source)
    if not src.exists():
        print(f"找不到 {src}", file=sys.stderr)
        print("提示：用 --source 指定 events.jsonl 的实际路径", file=sys.stderr)
        return 1

    rows = []
    for line in src.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue

    rows = rows[-args.limit :]

    out_lines = [
        "# 开盒防护 · 命中摘要（白名单脱敏，可直接粘贴到 issue）",
        "# 只含规则名/级别/特征描述；不含 openid、群号、原文、OCR 文本",
        "",
        "## 汇总",
        "```json",
        _summary(rows),
        "```",
        "",
    ]

    for i, r in enumerate(rows, 1):
        out_lines.append(f"## 第 {i} 条")
        out_lines.append("```json")
        out_lines.append(json.dumps(_safe(r), ensure_ascii=False, indent=2))
        out_lines.append("```")
        if args.with_verdict:
            kinds = [h.get("kind") for h in (r.get("hits") or [])]
            high = any(h.get("severity") == "high" for h in (r.get("hits") or []))
            verdict = "疑似误报（请人工确认）" if not high else "规则判定为高置信"
            out_lines.append(f"> 判断建议：{verdict}；命中 {kinds}")
        out_lines.append("")

    text = "\n".join(out_lines)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"已写入 {args.out}（{len(rows)} 条）")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
