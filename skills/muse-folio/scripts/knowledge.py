"""A per-query graph over the active library. Only the opt-in exporter writes files."""
from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
import json
import re
import unicodedata

from evidence import clean, collect, obj
from library import LibraryError
from patterns import PAIRS, PATTERNS, detect

META = {"名称", "标签", "分析标签"}
HUMAN = {"收藏原话", "旁白转写", "提交描述", "笔记", "标注原文", "编辑标注"}
ANALYSIS = {"录屏分析", "已存分析", "截图拆解", "动作分析"}
PRAISE = re.compile(r"喜欢|好看|炫酷|酷炫|有意思|很棒|惊艳|特别好|不错|丝滑|高级|有质感|做得.{0,3}好|很赞")
PURPOSE = re.compile(r"适合|用来|用于|用在|用到|可以放")
NO = re.compile(r"不喜欢|不适合|不太|不够|不觉得|不怎么|讨厌|不想|不要|没有.{0,5}喜欢|不.{0,3}(?:好看|炫酷|满意|推荐)")
SITE = re.compile(r"网站|网页|整站|全站|首页|主页|web\s*site|website|portfolio")
PORTFOLIO = re.compile(r"作品集|个人网站|个人主页|portfolio|作品展示|展示.{0,15}(?:作品|自制|自己做|我的产品|我做的)|"
                       r"(?:自己做|自制|个人|我的).{0,10}(?:作品|项目|产品|交互).{0,6}(?:展示|陈列|展出)|"
                       r"(?:作品|项目)(?:站|网站|主页|陈列)")
WOW = re.compile(r"炫酷|酷炫|很酷|炫技|震撼|吸睛|惊艳|有冲击|沉浸|很炫")
# Primary role in a portfolio and applicability to a web page. No asset IDs.
ROLES = {
    "作品集分幕": (10, 8), "项目长页": (9, 7), "透视展场": (8, 8),
    "视角切换": (5, 6), "逐段聚焦": (4, 7), "叠卡展开与收拢": (6, 4),
    "物体随滚动翻面": (2, 5), "画廊陈列": (5, 3),
}
INTENT_WORDS = {
    "开关": r"开关|滑钮|滑块|拨钮", "卡片": r"作品卡片|一叠|卡片|卡叠|封面",
    "选人": r"选人|挑人|选队友|选角色", "展开": r"展开|摊开|拨开|铺开|舒展",
    "收拢": r"收回|收拢|缩回|叠回|聚拢|扣回|重新叠|回滚收", "拖动": r"拖动|拖拽|手指拨|横拖|横向拖|左右拖",
    "横向": r"横向|左右|横拖|横滑", "回弹": r"回弹|弹回|弹簧", "惯性": r"惯性|减速|滑行",
    "吸附": r"吸附|自动居中|停靠", "3D": r"3d|三维|立体", "炫酷": r"炫酷|酷炫|很酷|很炫",
    "拉伸": r"拉长|拉伸|变长", "复原": r"变圆|复原|恢复圆形", "滚动": r"滚动|下滚|回滚",
    "旋转": r"旋转|翻转", "点击": r"点击|点一下", "悬停": r"悬停|悬浮|hover",
    "排序": r"拖拽排序|重排|交换位置", "头像": r"人物头像|头像", "灯光": r"吊灯|光晕|灯光",
    "印章": r"印章|盖章|盖印", "日历": r"日历|月历", "音效": r"声音|音效",
    "按钮": r"按钮|按键", "颜色": r"颜色|配色", "展厅": r"展道|展厅|展场|展览",
}
OBJECTS = {"开关", "卡片", "头像", "灯光", "印章", "日历", "3D", "按钮", "展厅"}
BEHAVIOR = {"展开", "收拢", "拖动", "横向", "回弹", "惯性", "吸附", "拉伸", "复原",
            "滚动", "旋转", "点击", "悬停", "排序"}


def concepts(text):
    return {name for name, pattern in INTENT_WORDS.items() if re.search(pattern, text, re.I)}


def cues(text):
    return sorted(concepts(text) | set(re.findall(
        "无缝|衔接|克制|高级|简洁|重点|还原|分析|立体|好看|丝滑|直观|有质感|手绘|像素|悬浮|炫酷|拖拽", text)))


def signal(text):
    if NO.search(text):
        return "否定或保留"
    if PURPOSE.search(text):
        return "用途"
    if PRAISE.search(text) and not re.search(r"好看吗|喜欢吗|是不是|是否|[？?]", text):
        return "评价线索"
    if re.search("分析|还原|希望|怎么|想知道", text):
        return "研究请求"
    return "提及"


def anchor(e):
    info = {"field": e.field}
    if e.seconds:
        info["frameSeconds" if e.field in {"动效拆解", "录屏画面拆解"} else "seconds"] = e.seconds
    return info


def preview(text, limit):
    # Bulk browsing never needs an origin, filesystem path or contact address.
    text = re.sub(r"(?i)(?:[a-z][a-z0-9+.-]*://|www\.|(?:^|\s)[~/]|[\w.+-]+@)\S+",
                  "…", clean(text))
    return text if len(text) <= limit else text[:limit-1] + "…"


class Document:
    def __init__(self, item, fields, warnings):
        self.item, self.fields, self.warnings = item, fields, warnings
        self.id, self.kind = item["id"], item["kind"]
        self.title = clean(item.get("title"))
        self.metadata = [e for e in fields if e.field in META]
        self.personal = [e for e in fields if e.field in HUMAN and e.text]
        self.analysis = [e for e in fields if e.field in ANALYSIS]
        self.actions = [e for e in fields if e.field in {"动作分析", "操作事件"}]
        self.patterns, self.basis = detect(" ".join(e.text for e in self.metadata),
                                          " ".join(e.text for e in self.analysis))
        self.topics = {t for p in self.patterns for t in p.topics}
        self.key = (obj(item.get("recording")).get("movieHash") if self.kind == "recording"
                    else item.get("assetHash")) or self.id
        self.meta_terms = concepts(" ".join(e.text for e in self.metadata))
        self.action_terms = concepts(" ".join(e.text for e in self.actions))
        self.personal_terms = concepts(" ".join(e.text for e in self.personal))

    def signals(self):
        return [{**anchor(e), "type": signal(e.text), "cues": cues(e.text)}
                for e in self.personal]

    def summary(self):
        return {"id": self.id, "kind": self.kind, "title": self.title[:100]}

    def card(self):
        """Query-independent evidence for a model to compare, including unclassified items."""
        def values(field, width=24):
            return list(dict.fromkeys(preview(e.text, width) for e in self.fields
                                      if e.field == field and not e.private and e.text))

        motion = self.kind == "recording"
        summary = values("录屏分析" if motion else "已存分析", 108)
        details = values("动作分析" if motion else "截图拆解", 96)
        if not summary:
            summary = details or values("动效拆解", 96)
        # A recording can have many different actions. Give the model additional
        # leads beyond the opening scene without copying the entire transcript.
        labels = list(dict.fromkeys(t.split(" · ")[0][:20] for t in details))
        notes = sorted({e.field for e in self.fields if e.private and
                        (e.field in HUMAN or e.field.startswith("收藏原话") or
                         e.field == "录屏标注（整理）")})
        fields = {
            "tags": values("标签")[:8], "analysisTags": values("分析标签")[:8],
            "analysis": summary[0] if summary else "",
            "inputs": values("操作事件") if motion else [],
            "highlights": labels[:3] + labels[-2:] if len(labels) > 5 else labels,
            "techniques": [p.name for p in self.patterns],
            "noteFields": notes,
            "personalCues": sorted({c for e in self.personal for c in cues(e.text)})[:10],
            "warnings": self.warnings,
        }
        return {"id": self.id, "kind": self.kind, "title": preview(self.title, 56),
                **{k: v for k, v in fields.items() if v}}

    def knowledge(self):
        fields = self.metadata if self.basis == "标题或标签" else self.analysis
        return {
            "tags": [e.text for e in self.metadata if e.field == "标签"],
            "analysisTags": [e.text for e in self.metadata if e.field == "分析标签"],
            "personalEvidence": self.signals(), "topics": sorted(self.topics),
            "checkedFields": sorted({e.field for e in self.fields}),
            "techniques": [{"name": p.name, "problem": p.problem, "transferOnly": p.suggestion,
                            "basis": sorted({e.field for e in fields if re.search(p.evidence, e.text, re.I)})}
                           for p in self.patterns],
            "evidenceType": "仅静态画面" if self.kind == "screenshot" else
                            ("录屏动作记录" if self.actions else "缺少有效动作记录"),
        }


class Graph:
    def __init__(self, root, items):
        self.docs = {i["id"]: Document(i, *collect(root, i)) for i in items}
        self.by_topic = defaultdict(list)
        self.by_pattern = defaultdict(list)
        for doc in self.docs.values():
            for topic in doc.topics:
                self.by_topic[topic].append(doc)
            for p in doc.patterns:
                self.by_pattern[p.name].append(doc)

    def stats(self):
        kinds = Counter(d.kind for d in self.docs.values())
        return {"materials": len(self.docs), "recordings": kinds["recording"],
                "screenshots": kinds["screenshot"], "topics": len(self.by_topic),
                "techniques": len(self.by_pattern),
                "unclassified": sum(not d.patterns for d in self.docs.values()),
                "withWarnings": sum(bool(d.warnings) for d in self.docs.values())}

    def overview(self, size, cursor=None):
        """All active IDs exactly once, with no brief, ranking or media reads."""
        cards = [self.docs[key].card() for key in sorted(self.docs)]
        digest = hashlib.sha256(json.dumps(cards, ensure_ascii=False, sort_keys=True)
                                .encode("utf-8")).hexdigest()[:16]
        start = 0
        if cursor is not None:
            token, _, offset = cursor.partition("-")
            if token != digest or not re.fullmatch(r"[1-9][0-9]{0,11}", offset) or int(offset) >= len(cards):
                raise LibraryError("素材摘要已变动或分页标识无效，请重新读取 overview。")
            start = int(offset)
        end = min(start + size, len(cards))
        page = {"index": self.stats(), "offset": start, "cards": cards[start:end],
                "nextCursor": f"{digest}-{end}" if end < len(cards) else None}
        if not start:
            page["topics"] = {t: sorted({p.name for d in docs for p in d.patterns if t in p.topics})
                              for t, docs in sorted(self.by_topic.items())}
            page["complements"] = [[a, b] for a, b in PAIRS
                                   if a in self.by_pattern and b in self.by_pattern]
        return page

    def related(self, doc, limit=3):
        # Link through one shared design question; never import another item's evidence.
        choices = {d.id: d for t in doc.topics for d in self.by_topic[t] if d.key != doc.key}
        partners = {}
        for a, b in PAIRS:
            for source, target in ((a, b), (b, a)):
                if any(p.name == source for p in doc.patterns):
                    partners[target] = PAIRS[a, b]
                    choices.update({d.id: d for d in self.by_pattern.get(target, []) if d.key != doc.key})
        options = []
        for other in choices.values():
            shared = sorted(doc.topics & other.topics)
            same = sorted(p.name for p in set(doc.patterns) & set(other.patterns))
            pairing = next((p.name for p in other.patterns if p.name in partners), None)
            relation = "相似手法" if same else ("互补手法" if pairing else "相同主题")
            if not pairing and not same and len(shared) < 2:
                continue
            options.append((not same, not pairing, -len(shared), other.id, {
                **other.summary(), "relation": relation,
                "via": same or ([pairing] if pairing else shared), "technique": other.patterns[0].name,
                "transferOnly": partners.get(pairing) if not same else None}))
        result, seen = [], set()
        for *_, info in sorted(options):
            if info["technique"] in seen:
                continue
            seen.add(info["technique"])
            result.append(info)
            if len(result) == limit:
                break
        return result


@dataclass
class Brief:
    text: str

    def __post_init__(self):
        self.text = unicodedata.normalize("NFKC", self.text).casefold()
        self.site = bool(SITE.search(self.text))
        self.portfolio = bool(PORTFOLIO.search(self.text) or
                              (self.site and re.search("展示.{0,10}(产品|交互|项目|作品)|作品", self.text)))
        self.wow = bool(WOW.search(self.text))
        self.terms = concepts(self.text)
        self.explicit = {p.name for p in PATTERNS if re.search(p.requests, self.text, re.I)}
        self.topics = {t for p in PATTERNS for t in p.topics if t in self.text}
        self.explicit.update(p.name for p in PATTERNS if p.name in self.text)
        self.memory = None
        if NO.search(self.text):
            self.memory = "排除"
        elif re.search("我.{0,5}(?:喜欢|偏好|最爱|夸过)|我觉得.{0,8}(?:好看|炫酷|不错)|(?:之前|当时|上次)夸", self.text):
            self.memory = "评价线索"
        elif re.search(r"(?<!跟)(?<!给)我说过|我(?:之前|当时|上次|曾经)?(?:标注|提到|说适合|提过)|"
                       r"(之前|当时|上次).{0,4}(说|提|标注)|我的标注|我的笔记|旁白里", self.text):
            self.memory = "用途" if PURPOSE.search(self.text) else "提及"

    def goals(self):
        return (["作品展示"] if self.portfolio else []) + (["网站"] if self.site else []) + (
            ["强视觉动效"] if self.wow else []) + sorted(self.explicit | (self.topics - {"作品展示"}))

    def evaluate(self, doc, lexical):
        if self.memory == "排除":
            return None
        names = {p.name for p in doc.patterns}
        shared = names & self.explicit
        topic_match = self.topics & doc.topics
        evidence = doc.meta_terms | doc.action_terms
        raw = [e for e in doc.personal if signal(e.text) != "否定或保留"]
        if self.memory:
            raw = [e for e in raw if self.memory == "提及" or signal(e.text) == self.memory]
            # A general positive comment cannot substantiate a different behavior.
            human = concepts(" ".join(e.text for e in raw))
            if not raw or self.terms - OBJECTS - human or (self.terms & OBJECTS) - human - doc.meta_terms:
                return None
            if "3D" in self.terms and "3D" not in doc.personal_terms:
                return None
            if self.memory == "评价线索" and self.terms - OBJECTS and not any(
                    self.terms - OBJECTS <= concepts(clause) and signal(clause) == "评价线索"
                    for e in raw for clause in re.split(r"[，。！？,!?]", e.text)):
                return None
            if not self.terms and not shared and not (lexical and any(
                    m["field"] in HUMAN for m in lexical[1])):
                return None
        role = max((ROLES.get(n, (0, 0))[0 if self.portfolio else 1] for n in names), default=0)
        scope = self.portfolio or (self.site and (self.wow or re.search("动效|转场|交互|滚动|整站|全站", self.text)))
        if self.wow and not self.site and not self.portfolio and "炫酷" not in doc.personal_terms and not lexical:
            return None
        if scope and not role and not shared:
            return None
        deck = ("卡片" in self.terms and "叠卡展开与收拢" in names and
                bool(self.terms & {"横向", "拖动", "展开", "收拢"}))
        if not scope and not self.memory and (self.terms & {"头像", "灯光", "开关", "日历", "印章"}) - evidence:
            return None
        if not lexical and not shared and not (scope and role) and not deck and not topic_match:
            return None
        if not lexical and shared and not scope and self.terms and not self.terms & (
                evidence | doc.personal_terms) and not self.memory:
            return None
        score, matches = lexical if lexical else (0, [])
        why = []
        if scope and role:
            score = role * 5 + min(score, 4)
            why.append("作品展示" if self.portfolio else "网页叙事")
        if shared:
            score += 9
            why.extend(sorted(shared))
        if topic_match:
            score += 6
            why.extend(sorted(topic_match - set(why)))
        if deck:
            score += 32
            if {"收拢", "展开"} <= doc.personal_terms:
                score += 3
            why.append("叠卡展示")
        if not scope:
            score += 4 * len(self.terms & doc.action_terms)
            score += 2 * len(self.terms & doc.meta_terms)
            score -= 4 * len(self.terms - evidence - {"炫酷"})
            if self.terms & BEHAVIOR and doc.kind == "screenshot":
                score -= 8
        if self.wow and any(WOW.search(e.text) and signal(e.text) == "评价线索" for e in raw):
            score += 34
            why.append("个人评价用词吻合")
        if self.wow and doc.kind == "recording" and doc.actions:
            score += 3
        if self.terms & doc.personal_terms:
            score += 2
        if self.memory:
            why.append("个人记录可回查")
        if not matches:
            sources = [e for e in doc.metadata + doc.analysis
                       if any(re.search(p.evidence, e.text, re.I) for p in doc.patterns)]
            matches = [{**anchor(e), "terms": sorted(self.terms & concepts(e.text))}
                       for e in (sources or raw or doc.actions)[:3]]
        # Signals, source labels, and suggestions are kept separate. Words on
        # screenshots and simulated motion do not establish time-based behavior.
        missing = self.terms - evidence - {"炫酷"}
        missing |= (self.terms & BEHAVIOR) - doc.action_terms
        if "头像" in self.terms and "灯光" not in self.terms and "灯光" in evidence:
            missing |= self.terms & {"横向", "拖动"}
        return score, {"matches": matches, "matchedBy": why or ["原始字段"],
                       "unverified": sorted(missing),
                       "fieldMatches": sorted({e.field for e in doc.fields if self.terms & concepts(e.text)}
                                              | {m["field"] for m in matches})}
