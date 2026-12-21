"""Export a new, private Markdown snapshot. Search always uses the live graph."""
from datetime import datetime
import html
import os
from pathlib import Path
import re
import tempfile

from library import LibraryError, media


def escape(value):
    # Keep source text inert even in a Markdown viewer that allows inline HTML.
    plain = re.sub(r"(?i)\b(?:https?://|file://|www\.)[^\s)]+", "（链接省略）", str(value))
    line = html.escape(" ".join(plain.split()))
    return re.sub(r"([\\`*_{}\[\]<>#+.!|~$])", r"\\\1", line)


def span(times):
    return "–".join(f"{t:.2f}" for t in times) + " 秒" if times else ""


def render_card(doc, related, topics, playable):
    k = doc.knowledge()
    out = ["# " + escape(doc.title or "未命名素材"), "",
           "[知识库首页](../index.md) · " + " · ".join(
               f"[{name}](../topics/{topics[name]}.md)" for name in sorted(doc.topics)),
           "", "## 素材档案", ""]
    out.append("录屏" if doc.kind == "recording" else "截图 · 只能支持静态判断")
    if not playable:
        out.extend(["", "**原件缺失或校验失败，仅保留文字线索。**"])
    out.extend(["", "素材标签　" + (" / ".join(map(escape, k["tags"])) or "空"),
                "", "分析标签　" + (" / ".join(map(escape, k["analysisTags"])) or "空"),
                "", "### 个人记录", ""])
    if not k["personalEvidence"]:
        out.append("没有找到可核对的个人记录。")
    seen = set()
    for s in k["personalEvidence"]:
        label = " · ".join(filter(None, (s["field"], span(s.get("seconds")), s["type"],
                                         "、".join(s["cues"]))))
        if label not in seen:
            out.append("- " + label)
            seen.add(label)
    out.extend(["", "原话保留在原生库。类型和关键词是检索线索，引用前按页末标识核对个人原文。",
                "", "### 已有分析与时间点", ""])
    details = [e for e in doc.fields if e.field == "动作分析"]
    if not details:
        details = [e for e in doc.fields if e.field in ("录屏分析", "截图拆解", "已存分析", "操作事件")][:4]
    if not details:
        out.append("暂无可用拆解。")
    for e in details:
        out.append("- " + " ".join(filter(None, [span(e.seconds), e.field, escape(e.text[:250])])))
    for warning in doc.warnings:
        out.append("- " + escape(warning))
    out.extend(["", "## 设计手法与适用场景", ""])
    if not doc.patterns:
        out.append("待归类。仍可按原始字段搜索。")
    for p in k["techniques"]:
        out.extend([f"### {p['name']}", "", p["problem"] + "？", "",
                    "可以尝试的做法　" + p["transferOnly"], "", "分类依据　" + "、".join(p["basis"]), ""])
    out.extend(["## 关联素材", ""])
    if not related:
        out.append("暂无可连接的其他素材。")
    for r in related:
        suggestion = "。可尝试" + r["transferOnly"] if r["transferOnly"] else ""
        out.append(f"- [{escape(r['title'])}]({r['id']}.md) · {r['relation']} · " +
                   "、".join(r["via"]) + suggestion)
    out.extend(["", "原生库标识　`" + doc.id + "`", ""])
    return "\n".join(out)


def export(root, graph, destination):
    target = Path(destination).expanduser()
    parent = target.parent.resolve(strict=True)
    target = parent / target.name
    if (target.exists() or target.is_symlink() or target == root or root in parent.parents
            or root == parent or any((p / "library.sqlite").exists() or p.suffix == ".musefolio"
                                     for p in [parent, *parent.parents])):
        raise LibraryError("请在素材库之外指定一个尚不存在的快照目录。")
    stats = graph.stats()
    topics = {name: f"topic-{i:02}" for i, name in enumerate(sorted(graph.by_topic), 1)}
    index = ["# Muse Folio · 素材知识库", "", datetime.now().strftime("%Y-%m-%d %H:%M") +
             f" 的本地快照 · {stats['recordings']} 条录屏 · {stats['screenshots']} 张截图 · {len(topics)} 个主题",
             "", "按设计问题选主题，打开素材看依据和时间点，再顺着关联查同类或互补手法。",
             "", "每次检索会重新读取原生库。本页是生成时的记录，删除或修改后的内容以实时查询为准。"
             "设计建议来自本地规则，个人偏好需核对原话。", "", "## 主题", ""]
    files = {}
    for name, key in topics.items():
        docs = graph.by_topic[name]
        index.append(f"- [{name}](topics/{key}.md) · {len(docs)} 条")
        lines = [f"# {name}", "", "[知识库首页](../index.md)", ""]
        patterns = sorted({p for d in docs for p in d.patterns if name in p.topics}, key=lambda p: p.name)
        for p in patterns:
            lines.extend(["## " + p.name, "", p.problem + "？", "", "设计建议　" + p.suggestion, ""])
            for d in sorted(docs, key=lambda x: x.id):
                if p in d.patterns:
                    kind = "录屏" if d.kind == "recording" else "截图"
                    lines.append(f"- [{escape(d.title)}](../materials/{d.id}.md) · {kind}")
            lines.append("")
        files["topics/" + key + ".md"] = "\n".join(lines)
    index.extend(["", "## 全部档案", ""])
    unavailable = 0
    for d in sorted(graph.docs.values(), key=lambda d: d.title):
        playable = ("mov" if d.kind == "recording" else "png") in media(root, d.item)
        unavailable += int(not playable)
        path = "materials/" + d.id + ".md"
        files[path] = render_card(d, graph.related(d), topics, playable)
        index.append(f"- [{escape(d.title or '未命名素材')}]({path}) · " +
                     ("、".join(p.name for p in d.patterns) or "待归类"))
    files["index.md"] = "\n".join(index) + "\n"
    # Never merge with an existing folder or follow user-supplied file names.
    with tempfile.TemporaryDirectory(dir=parent, prefix=".muse-") as staging:
        tmp = Path(staging) / "notebook"
        tmp.mkdir(mode=0o700)
        for name in ("topics", "materials"):
            (tmp / name).mkdir(mode=0o700)
        for relative, content in files.items():
            with os.fdopen(os.open(tmp / relative, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w",
                           encoding="utf-8") as f:
                f.write(content)
        tmp.rename(target)
    return {"index": stats, "unavailable": unavailable, "notebook": str(target / "index.md")}
