#!/usr/bin/env python3
"""Read-only native retrieval with optional notebook export. Python 3.9+."""
import argparse
import json
import re
import sqlite3
import subprocess
import sys
import unicodedata

from evidence import annotation_fields, clean, collect, obj, reference_source, source_info
from knowledge import Brief, Graph
from library import PROFILES, LibraryError, locate, media, rows, snapshot, uid


# Terms in one group count once. Related effects improve recall, not evidence.
GROUPS = {
    "横拖": "横拖 左右拖 左右滑 横向拖 横向滑 横向滚 横滑 横滚 水平拖 水平滑 横向移动 向左拖 向右拖 横向划 左右划 左滑 右滑 swipe horizontal",
    "拖动": "拖动 拖拽 拖拉 拖移 拖曳 drag dragging draggable",
    "轮播": "轮播 走马灯 卡片滑动 滑动切换 滑动翻页 横向翻页 滑轨 carousel swiper slider",
    "吸附": "吸附 吸住 自动对齐 自动居中 贴齐 停靠 卡位 吸合 snap snapping",
    "惯性": "惯性 惯性滑动 滑行 惯性滚动 减速 缓停 momentum inertia",
    "回弹": "回弹 弹回 弹性 橡皮筋 弹簧 反弹 越界回拉 spring bounce overscroll",
    "卡片": "卡片 卡牌 卡组 卡面 card cards",
    "作品": "作品集 作品 案例集 portfolio gallery",
    "悬停": "悬停 悬浮 鼠标移入 hover rollover",
    "展开": "展开 折叠 收起 手风琴 accordion expand",
    "转场": "过渡 转场 切换动画 transition",
    "弹窗": "弹窗 弹层 对话框 浮层 modal dialog",
    "导航": "导航 导航栏 navbar navigation",
    "按钮": "按钮 按键 button",
    "留白": "留白 间距 间隙 whitespace spacing",
    "排版": "排版 字体 字号 字重 typography",
    "配色": "配色 色彩 色板 色调 palette color",
}
MOTION = {"横拖", "拖动", "轮播", "吸附", "惯性", "回弹", "悬停", "展开", "转场"}
STOP = re.compile(r"我想|我希望|帮我|请你|一下|一个|一些|一排|这种|那种|好看|怎么|怎样|有没有|设计|效果|实现|想要|类似|参考|素材|界面|做个|给|的|了|和|做|个|找|要|很|更|请|想|看看|那样|可以|感觉|交互|动效|截图|录屏")
WORDS = re.compile(r"[\u3400-\u9fff]+|#[a-f0-9]{6}|[a-z0-9][a-z0-9_-]+")
BASIC = {"a", "an", "the", "for", "to", "of", "with", "in", "my", "make", "ui", "like", "and"}


def normalize(text):
    return unicodedata.normalize("NFKC", text).casefold()


def contains(text, word):
    if word.isascii():
        return re.search(r"(?<![a-z0-9])" + re.escape(word) + r"(?![a-z0-9])", text) is not None
    return word in text


def query_terms(query):
    query = normalize(query)
    weights = {}
    for group, aliases in GROUPS.items():
        if any(contains(query, word) for word in aliases.split()):
            weights[group] = 3 if group in MOTION else 2
    if "横拖" in weights:
        for k in ("轮播", "拖动", "吸附", "惯性", "回弹"):
            weights.setdefault(k, 1.5 if k == "轮播" else 1)
    # Keep arbitrary Chinese names/styles searchable without a vocabulary service.
    remainder = STOP.sub(" ", query)
    for alias in sorted({a for k in weights for a in GROUPS[k].split()}, key=len, reverse=True):
        if not alias.isascii():
            remainder = remainder.replace(alias, " ")
    for token in WORDS.findall(remainder):
        if token in BASIC or len(token) < 2:
            continue
        if not token.isascii() and len(token) > 2:
            for n in range(len(token) - 1):
                word = token[n:n+2]
                if not any(word in group.split() for group in GROUPS.values()):
                    weights.setdefault(word, .55)
        if not any(token in group.split() for group in GROUPS.values()):
            weights.setdefault(token, 2)
    return weights


def describe(e):
    span = {}
    if e.seconds:
        key = "frameSeconds" if e.field in ("动效拆解", "录屏画面拆解") else "seconds"
        span[key] = e.seconds
    return {"field": e.field, **span}


def snippet(text, word="", width=100):
    index = max(0, normalize(text).find(word) - 20)
    return ("…" if index else "") + text[index:index+width] + ("…" if len(text) > index+width else "")


def rank(fields, weights, recording):
    best, matches = {}, []
    for entry in fields:
        value = normalize(entry.text)
        hits = {}
        for group, weight in weights.items():
            term = next((a for a in GROUPS.get(group, group).split() if contains(value, a)), None)
            if term:
                hits[group] = term
                best[group] = weight
        if not hits:
            continue
        strength = sum(weights[g] for g in hits)
        if entry.seconds:
            strength += 1.2
        if entry.field in ("操作事件", "动作分析", "录屏标注（整理）"):
            strength += .6
        reason = {**describe(entry), "terms": list(dict.fromkeys(hits.values()))}
        if not entry.private:
            reason["excerpt"] = snippet(entry.text, reason["terms"][0])
        matches.append((strength, reason))
    if not best:
        return None
    intent = weights.keys() & MOTION
    motion = best.keys() & MOTION
    if intent and not motion:
        return None
    if "横拖" in weights and not (motion & {"横拖", "轮播"}):
        # A generic click/bounce, or a vertical drag, is not a horizontal reference.
        if not (best.keys() & {"卡片", "作品"} or len(motion) >= 2):
            return None
    if max(best.values()) < 1 and len(best) < 2:
        return None
    # Prefer a specific term over a generic matching noun in multi-word queries.
    if (not motion and set(best) <= {"卡片", "作品", "按钮", "导航"}
            and any(k not in best and w >= 2 for k, w in weights.items())):
        return None
    matches.sort(key=lambda x: x[0], reverse=True)
    reasons, used = [], set()
    for _, reason in matches:
        if reason["field"] not in used:
            reasons.append(reason)
            used.add(reason["field"])
        if len(reasons) == 3:
            break
    timed = any("seconds" in r or "frameSeconds" in r for r in reasons)
    score = sum(best.values()) + matches[0][0] * .4 + (2 if recording and motion else 0) + timed
    return score, reasons


def summary(item):
    return {"id": item["id"], "kind": item["kind"], "title": clean(item.get("title"))[:100]}


def search(root, graph, args):
    weights = query_terms(args.query)
    brief = Brief(args.query)
    candidates = []
    for doc in graph.docs.values():
        if args.kind and doc.kind != args.kind:
            continue
        result = brief.evaluate(doc, rank(doc.fields, weights, doc.kind == "recording"))
        if result:
            score, reasons = result
            candidates.append((score, doc, reasons))
    seen, families, hits = set(), set(), []
    ordered = sorted(candidates, key=lambda x: (-x[0], x[1].id))
    # Prefer a different technique before repeating one for broad briefs.
    for diverse in (True, False):
        for _, doc, reasons in ordered:
            family = doc.patterns[0].name if doc.patterns else doc.id
            if doc.key in seen or (diverse and family in families):
                continue
            seen.add(doc.key)
            families.add(family)
            hits.append({**doc.summary(), **reasons, "knowledge": doc.knowledge(),
                         "media": media(root, doc.item), "warnings": doc.warnings})
            if len(hits) >= args.limit:
                break
        if len(hits) >= args.limit:
            break
    result = {"index": graph.stats(), "goals": brief.goals(), "hits": hits}
    if not hits:
        result["message"] = ("暂不处理排除条件，请分开查询。" if brief.memory == "排除" else
                             "没有足够的个人依据。" if brief.memory else "未找到足够相关的素材。")
    if result["index"]["withWarnings"]:
        result["coverage"] = "部分录屏证据无法核实，结果可能不完整。"
    return result


def show(root, graph, args):
    doc = graph.docs.get(args.id)
    if not doc:
        raise LibraryError("当前库中没有这条可引用的素材。")
    item, fields = doc.item, doc.fields
    out = {**doc.summary(), "media": media(root, item), "warnings": doc.warnings,
           **reference_source(item, args.at), "annotationFields": annotation_fields(fields, args.at),
           "knowledge": doc.knowledge(), "related": graph.related(doc)}
    if args.source:
        out["sources"] = list(source_info(item, args.at))[:10]
    selected = []
    for e in fields:
        if e.field == "名称" or not e.text or (e.private and not args.notes):
            continue
        if args.at is not None and e.seconds and not (min(e.seconds) - 0.5 <= args.at <= max(e.seconds) + 0.5):
            continue
        record = {**describe(e), "text": snippet(e.text, width=750)}
        if args.notes and e.narration_ids:
            record["narrationIDs"] = e.narration_ids
        selected.append(record)
    if len(selected) > 48:
        out["truncated"] = True
        if args.notes:
            # Long action timelines should not crowd out explicitly requested notes.
            selected.sort(key=lambda record: record["field"] not in ("录屏标注（整理）", "旁白转写"))
    out["evidence"] = selected[:48]
    if item["kind"] == "recording":
        duration = obj(item.get("recording")).get("duration")
        if type(duration) in (int, float) and 0 < duration <= 8640000:
            out["durationSeconds"] = duration
    return out


def check(root, items):
    # Only booleans. No counts, IDs, titles, paths, text, media or source URLs.
    flags = {"screenshot": False, "recording": False, "timedReview": False}
    for item in items:
        flags[item["kind"]] = True
        if item["kind"] == "recording" and not flags["timedReview"]:
            fields, _ = collect(root, item)
            flags["timedReview"] = any(e.field == "动作分析" and e.seconds for e in fields)
        if all(flags.values()):
            break
    return {"readable": True, "detected": flags}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--library", help="原生库目录，也可设 MUSE_FOLIO_LIBRARY")
    choice.add_argument("--profile", choices=PROFILES)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="仅返回兼容性标记")
    overview = commands.add_parser("overview", help="选材入口，按 ID 读取全库摘要和主题关联，不做关键词预筛")
    overview.add_argument("--page-size", type=int, default=18, help="每批条数，默认 18，可调整")
    overview.add_argument("--cursor", help="上一批返回的 nextCursor")
    book = commands.add_parser("notebook", help="导出独立的本机知识库快照")
    book.add_argument("--out", required=True, help="原生库外的新目录")
    find = commands.add_parser("search", help="可选的关键词补查，结果不能代替全库摘要")
    find.add_argument("query")
    find.add_argument("--kind", choices=["recording", "screenshot"])
    find.add_argument("--limit", type=int, default=3, help="最多返回多少条去重候选，默认 3，可按需增加")
    detail = commands.add_parser("show", help="按素材 UUID 取得引用依据")
    detail.add_argument("id", type=uid)
    detail.add_argument("--notes", action="store_true", help="含收藏原话、笔记、标注与旁白")
    detail.add_argument("--source", action="store_true", help="含来源应用与站点")
    detail.add_argument("--at", type=float, help="筛选指定秒数附近的录屏证据")
    args = parser.parse_args()
    if args.command == "overview" and args.page_size < 1:
        overview.error("每批条数须为正整数")
    if args.command == "search" and not 1 <= len(args.query.strip()) <= 180:
        parser.error("请提供 1 至 180 个字符的设计需求")
    if args.command == "search" and args.limit < 1:
        find.error("候选数量须为正整数")
    try:
        profile, root = locate(args)
        with snapshot(root) as (db, version):
            items = rows(db)
            if args.command == "check":
                result = check(root, items)
            elif args.command == "overview":
                result = Graph(root, items).overview(args.page_size, args.cursor)
            elif args.command == "notebook":
                from notebook import export
                result = export(root, Graph(root, items), args.out)
            elif args.command == "search":
                result = search(root, Graph(root, items), args)
            else:
                result = show(root, Graph(root, items), args)
        output = {"profile": profile, "version": version, **result}
    except LibraryError as exc:
        output = {"error": str(exc)}
    except (OSError, sqlite3.Error, subprocess.SubprocessError, RuntimeError):
        output = {"error": "无法安全读取原生库，请检查库格式、位置或权限，稍后重试。"}
    print(json.dumps(output, ensure_ascii=False, allow_nan=False,
                     separators=(",", ":") if args.command == "overview" else None))
    return 1 if "error" in output else 0


if __name__ == "__main__":
    sys.exit(main())
