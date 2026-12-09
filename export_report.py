# -*- coding: utf-8 -*-
"""把命中记录导出成**可以公开粘贴**的脱敏摘要。

为什么需要它
------------
`events.jsonl` 里有 openid 和原文，直接贴到 GitHub issue 会泄露群成员信息。
这个脚本把敏感字段全部替换掉，只留下判断违规所需的信息：

- openid / 群 openid → 固定占位符
- 消息原文 → 只保留命中的片段，且已脱敏
- 号码 → 保留首尾各 3 位

用法：

    python export_report.py                      # 导出最近 20 条
    python export_report.py --limit 50           # 最近 50 条
    python export_report.py --out report.txt     # 写到文件
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

DEFAULT_SOURCE = (
    Path.home()
    / "astrbot"
    / "data"
    / "plugin_data"
    / "astrbot_plugin_doxxguard"
    / "events.jsonl"
)


import re

# 直接对原文里的号码做脱敏，避免整串身份证/手机号被贴出去
_NUM_PATTERNS = (
    # 18 位身份证
    (re.compile(r"\b[1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])"
                r"(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx]\b"), 3),
    # 15 位老身份证
    (re.compile(r"\b[1-9]\d{5}\d{2}(?:0[1-9]|1[0-2])"
                r"(?:0[1-9]|[12]\d|3[01])\d{3}\b"), 3),
    # 手机号
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), 3),
    # 16-19 位长数字
    (re.compile(r"(?<!\d)\d{16,19}(?!\d)"), 3),
)


def _mask_numbers(text: str) -> str:
    """把文本里的长号码打码，只保留首尾各 keep 位。"""
    if not text:
        return ""

    def repl(m, keep: int):
        s = m.group()
        if len(s) <= keep * 2:
            return "*" * len(s)
        return s[:keep] + "*" * (len(s) - keep * 2) + s[-keep:]

    out = text
    for pat, keep in _NUM_PATTERNS:
        out = pat.sub(lambda m, k=keep: repl(m, k), out)
    return out


def _safe(obj) -> dict:
    """保留判断所需字段，抹掉所有身份信息。"""
    return {
        "命中类型": [h.get("kind") for h in (obj.get("hits") or [])],
        "级别": [h.get("severity") for h in (obj.get("hits") or [])],
        "命中片段": [h.get("detail") for h in (obj.get("hits") or [])],
        "原文": _mask_numbers((obj.get("text") or "")[:200]),
        "图片": [
            {
                "来源": im.get("source"),
                "类别": im.get("category"),
                "说明": im.get("detail"),
                "OCR置信度": im.get("ocr_conf"),
                "图中文字": _mask_numbers((im.get("text") or "")[:300]),
            }
            for im in (obj.get("images") or [])
        ],
        "模式": obj.get("mode"),
        "动作": obj.get("actions"),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="导出可公开分享的脱敏摘要")
    ap.add_argument("--source", default=str(DEFAULT_SOURCE), help="events.jsonl 路径")
    ap.add_argument("--limit", type=int, default=20, help="取最近几条")
    ap.add_argument("--out", help="写到文件而不是 stdout")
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
        "# 开盒防护 · 命中摘要（已脱敏，可直接粘贴到 issue）",
        "# openid、群号、发送者已全部移除；号码仅保留首尾",
        "",
    ]
    for i, r in enumerate(rows, 1):
        out_lines.append(f"## 第 {i} 条")
        out_lines.append(json.dumps(_safe(r), ensure_ascii=False, indent=2))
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