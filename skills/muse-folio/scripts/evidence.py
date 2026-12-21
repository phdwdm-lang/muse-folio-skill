"""Keep human records, computed events and saved interpretations distinct."""
import base64
from dataclasses import dataclass
import hashlib
import json
import math
import re
from urllib.parse import quote, unquote, urlsplit

from library import HASH, LibraryError, asset, reader, uid


@dataclass(frozen=True)
class Evidence:
    field: str
    text: str
    seconds: tuple = ()
    private: bool = False
    narration_ids: tuple = ()


def clean(value):
    return " ".join(value.split()) if isinstance(value, str) else ""


def entries(value):
    return value if isinstance(value, list) else []


def obj(value):
    return value if isinstance(value, dict) else {}


def seconds(value, duration):
    if type(value) not in (int, float) or not 0 <= value <= duration:
        raise ValueError("invalid movie time")
    return value


def interval(row, duration):
    start, end = seconds(row["start"], duration), seconds(row["end"], duration)
    if end < start:
        raise ValueError("reversed movie time")
    return (start, end)


def design_text(row):
    return " · ".join(filter(None, (clean(row.get(k)) for k in ("heading", "body", "evidence"))))


def saved_evidence(item):
    for field, key in [("名称", "title"), ("文件夹", "collection"), ("收藏原话", "rawTranscript"),
                       ("提交描述", "userInput"), ("笔记", "userRecord"), ("当时回答", "answerSummary"),
                       ("已存分析", "analysisSummary")]:
        if clean(item.get(key)):
            if key == "rawTranscript" and item.get("transcriptFinal") is False:
                field = "收藏原话（部分转写）"
            yield Evidence(field, clean(item[key]), private=key not in ("title", "analysisSummary"))
    for tag in entries(item.get("tags")):
        yield Evidence("标签", clean(tag))
    for note in map(obj, entries(item.get("annotations"))):
        for field, k in [("标注原文", "originalText"), ("编辑标注", "editedText"), ("标注对象", "subject")]:
            if clean(note.get(k)):
                yield Evidence(field, clean(note[k]), private=True)
    design = obj(item.get("designBreakdown"))
    if (item["kind"] == "screenshot" and item.get("assetHash")
            and design.get("assetHash") == item["assetHash"]):
        for row in map(obj, entries(design.get("observations"))):
            yield Evidence("截图拆解", design_text(row))
        for row in map(obj, entries(design.get("colorPurposes"))):
            yield Evidence("截图配色", clean(row.get("hex")) + " " + clean(row.get("evidence")))


def _web_url(raw):
    """Only construct a review link. Never resolve, visit or trust a captured URL."""
    if not isinstance(raw, str) or len(raw) > 4096 or re.search(r"[\s\x00-\x1f\x7f\\]", raw):
        return None
    try:
        url = urlsplit(raw)
        host = url.hostname or ""
        if (url.scheme not in {"http", "https"} or "@" in url.netloc
                or url.port not in (None, 443 if url.scheme == "https" else 80)
                or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host)
                or host.endswith((".local", ".internal", ".localhost", ".lan", ".home", ".onion", ".arpa"))):
            return None
        return url
    except ValueError:
        return None


def _page_reference(page):
    raw = obj(page).get("url")
    if not raw:
        return {"state": "missing"}
    url = _web_url(raw)
    if not url:
        return {"state": "withheld"}
    if page.get("status") not in ("correlated", "userProvided"):
        return {"state": "uncertain"}
    path = unquote(url.path)
    # A page can contain secrets even before '?' or '#'. Keep only simple public-looking paths.
    if (len(path) > 512 or not re.fullmatch(r"[\w./~-]*", path)
            or re.search(r"(?i)(?:^|/)(?:\.{1,2}|private|login|logout|auth|oauth|account|"
                         r"settings|invite|reset|token|secret|admin|session|share|inbox|edit)(?:/|$)", path)
            or re.search(r"[a-zA-Z0-9_]{28,}|\d{12,}", path)
            or re.search(r"(?i)%2f", url.path)):
        return {"state": "withheld"}
    return {"state": "trimmed" if url.query or url.fragment else "recorded",
            "url": f"{url.scheme}://{url.hostname}{quote(path)}",
            "scope": "page" if path.strip("/") else "home", "verified": False}


def _app_name(page):
    name = clean(page.get("appName"))
    if not name or len(name) > 80 or re.search(r"[/\\@<>\x00-\x1f]", name):
        return ""
    return name


def _capture(page):
    """Identify the capture surface, never the author or the origin of the displayed work."""
    page = obj(page)
    web = _page_reference(page)
    app = _app_name(page)
    bundle = clean(page.get("appBundleID")).lower()
    browser = (page.get("browserWindowID") is not None or page.get("tabID") is not None
               or bundle.startswith(("com.google.chrome", "com.apple.safari", "org.mozilla.firefox",
                                     "com.microsoft.edgemac", "com.brave.browser", "company.thebrowser.browser"))
               or re.fullmatch(r"(?:google )?chrome|chromium|safari|firefox|arc|brave(?: browser)?|"
                               r"(?:microsoft )?edge|opera|vivaldi|zen browser|.*浏览器", app, re.I))
    if "url" in web:
        kind = "web"
    elif page.get("status") == "changed":
        kind = "uncertain"
    elif clean(page.get("localFilePath")) and page.get("status") == "correlated" and not page.get("url"):
        kind = "local"
    elif browser:
        kind = "browser"
    elif app:
        kind = "app"
    else:
        kind = "unknown"
    context = {"kind": kind}
    if app and kind != "uncertain":
        context["app"] = app
    if kind == "web":
        host = urlsplit(web["url"]).hostname
        for site, name in (("ui-feed.dev", "UI Feed"), ("xiaohongshu.com", "小红书"),
                           ("xhslink.com", "小红书"), ("bilibili.com", "哔哩哔哩"), ("buildwithtaste.com", "Taste")):
            if host == site or host.endswith("." + site):
                context["platform"] = name
                break
    return {"sourceContext": context, "webSource": web}


def reference_source(item, start=None, end=None):
    """Resolve the observed surface for a screenshot, an instant or a half-open clip."""
    uncertain = {"sourceContext": {"kind": "uncertain"}, "webSource": {"state": "uncertain"}}
    if item.get("kind") != "recording":
        return _capture(item.get("source"))
    rec = obj(item.get("recording"))
    duration = rec.get("duration")
    if start is not None and (type(duration) not in (float, int) or not 0 <= start <= duration):
        return uncertain
    if end is not None and (start is None or not start < end <= duration):
        return uncertain
    timeline = []
    for segment in entries(rec.get("sources")):
        when = obj(segment).get("start")
        if type(when) not in (int, float) or not 0 <= when <= 8640000:
            return uncertain
        timeline.append((when, _capture(segment.get("page"))))
    if not timeline:
        return _capture(item.get("source"))
    timeline.sort(key=lambda pair: pair[0])
    if start is None:
        refs = [ref for _, ref in timeline]
    else:
        active = next((ref for t, ref in reversed(timeline) if t <= start), uncertain)
        refs = [active] + [ref for t, ref in timeline if end is not None and start < t < end]
    if any(ref != refs[0] for ref in refs):
        return {"sourceContext": {"kind": "multiple"}, "webSource": {"state": "multiple"}}
    return refs[0]


def web_reference(item, start=None, end=None):
    return reference_source(item, start, end)["webSource"]


def annotation_fields(fields, start=None, end=None):
    """Only labels. An empty list says nothing about the user's opinion or the visible motion."""
    def overlaps(span):
        if not span or start is None:
            return True
        if end is None:
            return span[0] <= start <= span[-1]
        return span[0] < end and start < span[-1]
    return sorted({e.field for e in fields if e.text and e.field in
                   {"标注原文", "编辑标注", "录屏标注（整理）"} and overlaps(e.seconds)})


def source_info(item, at=None):
    # No source documents, local paths, query parameters or fragments.
    if at is not None and reference_source(item, at)["sourceContext"]["kind"] == "uncertain":
        return
    pages = [(None, item.get("source"))]
    for segment in map(obj, entries(obj(item.get("recording")).get("sources"))):
        pages.append((segment.get("start"), segment.get("page")))
    if at is not None and len(pages) > 1:
        eligible = [(t, p) for t, p in pages[1:] if type(t) in (int, float) and 0 <= t <= at]
        if not eligible:
            return
        pages = [max(reversed(eligible), key=lambda pair: pair[0])]
    for start, page in pages:
        page = obj(page)
        source = {"app": _app_name(page), "status": clean(page.get("status"))[:24]}
        url = _web_url(page.get("url"))
        if url:
            source["origin"] = f"{url.scheme}://{url.hostname}"
        if type(start) in (int, float) and 0 <= start <= 8640000:
            source["start"] = start
        if source["app"] or "origin" in source:
            yield source


def sidecar(root, item, kind):
    path = root / "recordings" / (item["operationID"] + "." + kind + ".json")
    with reader(path) as f:
        raw = f.read(64 * 1024 * 1024 + 1)
    if len(raw) > 64 * 1024 * 1024:
        raise ValueError
    data = json.loads(raw)
    ref = data["review"] if kind == "review" else data
    info = item["recording"]
    if (uid(data["materialID"]) != item["id"] or uid(data["operationID"]) != item["operationID"]
            or any(not HASH.fullmatch(ref[k]) or ref[k] != info[k] for k in ("movieHash", "eventsHash"))):
        raise ValueError
    return data


def gesture(action):
    kind = action["kind"]
    if kind == "drag":
        dx, dy = abs(action["endX"] - action["x"]), abs(action["endY"] - action["y"])
        return "指针横向拖动" if dx > max(0.002, dy * 2) else "指针拖动"
    return {"click": "点击", "scroll": "滚动", "command": "快捷操作",
            "hover": "疑似悬停", "interrupted": "未完成的按压"}.get(kind, "")


def review_timeline(data, duration):
    """Mirror RecordingReview.timeline before applying selection to the review."""
    actions = data["actions"]
    hovers = data["review"].get("hoverActions")
    if hovers is None:
        hovers = []
    if not isinstance(actions, list) or not isinstance(hovers, list) or len(hovers) > 32:
        raise ValueError
    if not hovers:
        return actions
    end = 0
    for h in hovers:
        start, stop = interval(h, duration)
        if (h["kind"] != "hover" or not end <= start < stop or h["samples"] != 1
                or any(h.get(k) is not None for k in ("label", "startWindow", "endWindow"))
                or not (0 <= h["x"] == h["endX"] <= 1 and 0 <= h["y"] == h["endY"] <= 1)):
            raise ValueError
        end = stop
    return sorted(actions + hovers, key=lambda a: seconds(a["start"], duration))


# Keep old response bodies readable while preserving the source evidence times.
_CITATION = re.compile(
    r"[ \t]*[（(【\[]\s*((?:见|参考|依据|图像|图片|图|截帧|关键帧|帧|第|frames?|images?|#|[:：\s])*)"
    r"([0-9]{1,2}(?:\s*[-–—~～至、，,]\s*#?[0-9]{1,2})*)\s*(帧|图)?\s*[）)】\]]", re.I)


def recording_text(text, frames, count):
    support = set(frames)

    def replace(match):
        numbers = [int(n) for n in re.findall(r"[0-9]+", match[2])]
        labeled = match[1].strip() or match[3]
        if (all(1 <= n <= count for n in numbers)
                and (labeled or (support.intersection(numbers) and (len(numbers) > 1 or support == set(numbers))))):
            return ""
        return match[0]

    return _CITATION.sub(replace, text).strip()


def review_evidence(data, duration):
    if data["version"] != 1:
        raise ValueError
    review = data["review"]
    raw = base64.b64decode(review["response"], validate=True)
    if len(raw) > 512000:
        raise ValueError
    design = json.loads(raw)
    times = [seconds(t, duration) for t in review["times"]]
    actions = review_timeline(data, duration)
    selection = review.get("selection", list(range(len(actions))))
    notes, ranges = design.get("annotations"), review.get("ranges")
    notes = [] if notes is None else notes
    ranges = [] if ranges is None else ranges
    if (not 1 <= len(times) <= 32 or not isinstance(selection, list) or not 1 <= len(selection) <= 32
            or len(selection) != len(design["actions"])
            or any(type(i) is not int for i in selection)
            or sorted(set(selection)) != selection or selection[0] < 0 or selection[-1] >= len(actions)
            or not isinstance(notes, list) or not isinstance(ranges, list) or len(notes) != len(ranges)
            or len(data.get("phrases", [])) != review.get("phraseCount", 0)):
        raise ValueError
    for i, action in enumerate(actions):
        if action["kind"] != "hover":
            continue
        start, stop = interval(action, duration)
        if (i not in selection or not any(start <= t < stop for t in times)
                or (i > 0 and actions[i-1]["end"] > start)
                or (i+1 < len(actions) and actions[i+1]["start"] < stop)):
            raise ValueError
    frames_used = [n for group in design["observationFrames"] for n in group]
    summary = recording_text(clean(design.get("summary")), frames_used, len(times))
    yield Evidence("录屏分析", clean(design.get("title")) + " " + summary)
    for tag in entries(design.get("tags")):
        yield Evidence("分析标签", clean(tag))
    # Review actions use one-based IDs into a zero-based selection, not into the full timeline.
    for i, action in enumerate(design["actions"]):
        if action["id"] != i + 1:
            raise ValueError
        original = actions[selection[i]]
        span = interval(original, duration)
        yield Evidence("操作事件", gesture(original), span)
        yield Evidence("动作分析", clean(action["label"]) + " · " + clean(action["description"]), span)
    for note, span in zip(notes, ranges):
        start, end = interval(span, duration)
        if not start <= span["focus"] < end:
            raise ValueError
        ids = tuple(note.get("narrationIDs", ()))
        if any(type(n) is not int or not 1 <= n <= review["phraseCount"] for n in ids) or len(set(ids)) != len(ids):
            raise ValueError
        yield Evidence("录屏标注（整理）", clean(note.get("text")), (start, end), True, ids)
        yield Evidence("标注依据（分析）", clean(note.get("reason")), (start, end))
    block = design["breakdown"]
    rows = block.get("motionObservations", block.get("observations", []))
    if len(rows) != len(design["observationFrames"]):
        raise ValueError
    for row, frames in zip(rows, design["observationFrames"]):
        if not frames or row["body"] == "暂无法判断":
            continue
        if any(type(n) is not int or n < 1 or n > len(times) for n in frames):
            raise ValueError
        # Sample timestamps are evidence points, not the boundaries of a gesture.
        label = "动效拆解" if "motionObservations" in block else "录屏画面拆解"
        body = recording_text(design_text(row), frames, len(times))
        yield Evidence(label, body, tuple(sorted({times[n-1] for n in frames})))


def event_evidence(root, info):
    """Fallback when no review exists. A pointer trace never proves a UI response."""
    digest = info["eventsHash"]
    previous, count, held = 0, 0, {}
    sha = hashlib.sha256()
    with reader(asset(root, digest, "jsonl")) as stream:
        while True:
            line = stream.readline(4098)
            if not line:
                break
            if not line.endswith(b"\n") or len(line) > 4097:
                raise ValueError
            sha.update(line)
            event = json.loads(line)
            t = seconds(event["time"], info["duration"])
            if t < previous:
                raise ValueError
            previous, count = t, count + 1
            key, kind = event.get("button", 0), event["kind"]
            if kind == "press":
                held[key] = event
            elif kind == "drag" and key in held:
                a = held[key]
                if math.hypot(event["x"] - a["x"], event["y"] - a["y"]) > .002:
                    a["kind"] = "drag"
            elif kind == "release" and key in held:
                a = held.pop(key)
                a.update(endX=event["x"], endY=event["y"])
                text = gesture(a) if a["kind"] == "drag" else "点击"
                yield Evidence("操作事件", text, (a["time"], t))
            elif kind == "scroll" and (event.get("dx") or event.get("dy")):
                yield Evidence("操作事件", "滚动", (t,))
    if count != info["eventCount"] or sha.hexdigest() != digest.lower():
        raise ValueError


BAD_DATA = (OSError, ValueError, TypeError, KeyError, IndexError, OverflowError,
            RecursionError, LibraryError, AttributeError)


def collect(root, item, *, annotations_only=False):
    result, warnings = list(saved_evidence(item)), []
    if item["kind"] != "recording":
        return result, warnings
    info = obj(item.get("recording"))
    duration = info.get("duration")
    if type(duration) not in (int, float) or not 0 < duration <= 8640000:
        return result, ["录屏时间轴不可用"]
    review = None
    try:
        data = sidecar(root, item, "review")
        derived = list(review_evidence(data, duration))
        result.extend(derived)
        review = data
    except FileNotFoundError:
        pass
    except BAD_DATA:
        warnings.append("录屏分析不匹配或无法读取，已忽略")
    if annotations_only:
        # A clip needs the annotation types only. Do not open event traces or separate transcripts.
        return result, warnings
    if review is None:
        try:
            events = list(event_evidence(root, info))
            result.extend(events)
        except BAD_DATA:
            warnings.append("无法核实操作事件")
    try:
        try:
            transcript = sidecar(root, item, "transcript")
        except FileNotFoundError:
            transcript = review
        if transcript and transcript.get("voice") == "transcribed":
            same = review is not None and transcript["phrases"] == review.get("phrases")
            result.extend([Evidence("旁白转写", clean(p["text"]), interval(p, duration), True, (i,) if same else ())
                           for i, p in enumerate(transcript["phrases"], 1)])
    except BAD_DATA:
        warnings.append("无法核实旁白转写")
    return [e for e in result if e.text], warnings
