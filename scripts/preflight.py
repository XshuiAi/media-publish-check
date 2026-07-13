#!/usr/bin/env python3
"""Context-preserving candidate scanner for media-publish-check.

This script does not decide legality or platform approval. It locates phrases
that require human review and emits their surrounding context.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any


SKILL_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RULES = SKILL_ROOT / "references" / "term-patterns.json"
SEVERITY_ORDER = {"R4": 4, "R3": 3, "R2": 2, "R1": 1, "R0": 0}
PLATFORMS = ("all", "douyin", "xiaohongshu", "weixin-video-accounts", "kuaishou")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Find candidate compliance risks in Chinese social content."
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--file", type=Path, help="UTF-8 text file to scan")
    source.add_argument("--text", help="Text to scan directly")
    parser.add_argument("--platform", choices=PLATFORMS, default="all")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--rules", type=Path, default=DEFAULT_RULES)
    parser.add_argument("--context", type=int, default=28, help="Characters around a hit")
    return parser.parse_args()


def load_text(args: argparse.Namespace) -> str:
    if args.text is not None:
        return args.text
    try:
        return args.file.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise SystemExit(f"Input must be UTF-8 text: {exc}") from exc
    except OSError as exc:
        raise SystemExit(f"Cannot read input: {exc}") from exc


def load_rules(path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"Cannot load rules from {path}: {exc}") from exc
    if not isinstance(data, list):
        raise SystemExit("Rules file must contain a JSON array")
    required = {"id", "category", "severity", "platforms", "pattern", "review", "action"}
    for index, rule in enumerate(data):
        missing = required - set(rule)
        if missing:
            raise SystemExit(f"Rule {index} is missing fields: {sorted(missing)}")
        if rule["severity"] not in SEVERITY_ORDER:
            raise SystemExit(f"Rule {rule['id']} has invalid severity")
        try:
            re.compile(rule["pattern"], re.IGNORECASE)
        except re.error as exc:
            raise SystemExit(f"Rule {rule['id']} has invalid regex: {exc}") from exc
    return data


def line_and_column(text: str, position: int) -> tuple[int, int]:
    line = text.count("\n", 0, position) + 1
    previous_newline = text.rfind("\n", 0, position)
    column = position + 1 if previous_newline < 0 else position - previous_newline
    return line, column


def compact_context(text: str, start: int, end: int, radius: int) -> str:
    left = max(0, start - radius)
    right = min(len(text), end + radius)
    snippet = re.sub(r"\s+", " ", text[left:right]).strip()
    return ("…" if left else "") + snippet + ("…" if right < len(text) else "")


def scan(
    text: str, rules: list[dict[str, Any]], platform: str, context: int
) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for rule in rules:
        scopes = rule["platforms"]
        if platform != "all" and "all" not in scopes and platform not in scopes:
            continue
        regex = re.compile(rule["pattern"], re.IGNORECASE)
        for match in regex.finditer(text):
            line, column = line_and_column(text, match.start())
            hits.append(
                {
                    "rule_id": rule["id"],
                    "category": rule["category"],
                    "severity": rule["severity"],
                    "match": match.group(0),
                    "line": line,
                    "column": column,
                    "context": compact_context(text, match.start(), match.end(), context),
                    "review": rule["review"],
                    "action": rule["action"],
                }
            )
    hits.sort(
        key=lambda item: (
            -SEVERITY_ORDER[item["severity"]],
            item["line"],
            item["column"],
            item["rule_id"],
        )
    )
    return hits


def result_payload(text: str, platform: str, hits: list[dict[str, Any]]) -> dict[str, Any]:
    counts = Counter(hit["severity"] for hit in hits)
    return {
        "tool": "media-publish-check/preflight",
        "platform": platform,
        "characters_scanned": len(text),
        "candidate_count": len(hits),
        "counts_by_severity": {
            severity: counts.get(severity, 0)
            for severity in sorted(SEVERITY_ORDER, key=SEVERITY_ORDER.get, reverse=True)
        },
        "disclaimer": (
            "Candidate hits only. A match is not a legal or platform verdict; "
            "review commercial context, sources, rights, qualifications, visuals, audio, and current rules."
        ),
        "hits": hits,
    }


def md_escape(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def render_markdown(payload: dict[str, Any]) -> str:
    counts = payload["counts_by_severity"]
    lines = [
        "# 文本预检候选命中",
        "",
        f"- 平台：`{payload['platform']}`",
        f"- 扫描字符：{payload['characters_scanned']}",
        f"- 候选命中：{payload['candidate_count']}",
        "- 风险计数：" + "，".join(f"{key}={value}" for key, value in counts.items()),
        "- 说明：词语命中不是违规结论，必须结合语境、画面、音轨、来源和当前规则人工复核。",
        "",
    ]
    if not payload["hits"]:
        lines.append("未发现词表候选命中；这不代表内容已通过完整审核。")
        return "\n".join(lines)

    lines.extend(
        [
            "| 等级 | 类别 | 命中 | 位置 | 上下文 | 人工复核 | 建议动作 |",
            "|---|---|---|---|---|---|---|",
        ]
    )
    for hit in payload["hits"]:
        lines.append(
            "| {severity} | {category} | `{match}` | L{line}:C{column} | {context} | {review} | {action} |".format(
                **{key: md_escape(value) for key, value in hit.items()}
            )
        )
    return "\n".join(lines)


def main() -> int:
    args = parse_args()
    text = load_text(args)
    rules = load_rules(args.rules)
    hits = scan(text, rules, args.platform, max(0, args.context))
    payload = result_payload(text, args.platform, hits)
    if args.format == "json":
        json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
    else:
        sys.stdout.write(render_markdown(payload) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
