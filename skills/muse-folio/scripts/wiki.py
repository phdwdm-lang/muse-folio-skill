"""Query a curated, explicitly selected Muse Folio notebook. No writes or network."""
import argparse
import hashlib
import json
import re
import sqlite3
import subprocess
from pathlib import Path

from evidence import clean, collect
from library import LibraryError, PROFILES, locate, media, reader, rows, snapshot, uid
from muse import contains, normalize


def signature(item, fields):
    # Discard notes after changes to evidence, including corrected transcriptions.
    data = [item["id"], item["operationID"], item.get("assetHash"), item.get("recording"),
            [(e.field, e.text, e.seconds) for e in fields]]
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def personal(e):
    return e.field.startswith("收藏原话") or e.field in {
        "旁白转写", "提交描述", "笔记", "标注原文", "编辑标注"}


def load_catalog(folder):
    with reader(folder / "index.json") as stream:
        book = json.load(stream)
    notes = book["materials"]
    if (book["format"] != 1 or len({uid(n["id"]) for n in notes}) != len(notes)
            or len({n["slug"] for n in notes}) != len(notes)):
        raise LibraryError("版本不支持或索引重复。")
    for n in notes:
        if (not re.fullmatch("[a-z0-9-]+", n["slug"])
                or not set(n["intent"]) <= set(n["observed"]) <= book["concepts"].keys()):
            raise LibraryError("未知的索引条目。")
    return book


def concepts(text, vocabulary):
    text = normalize(text)
    return {k for k, entry in vocabulary.items()
            if any(contains(text, normalize(token)) for token in [k, *entry["aliases"]])}


def memory_type(query):
    recalled = re.search("我说|我觉得|我当时|我之前|我标注|我标记|我提到|我提过|我备注|"
                         "旁白|我的笔记|我的标注|标注过|标记过|说过|(?:之前|当时|上次).{0,4}(?:说|提|夸)", query)
    if (re.search("喜欢|偏好|最爱|我夸", query)
            or (recalled and re.search("好看|漂亮|很棒|很赞|夸", query))):
        return "偏好"
    if recalled and re.search("适合|用在|用于|能用|可以做|用来", query):
        return "用途"
    if recalled:
        return "提及"
    return None


def explain(note, fields, vocabulary, wanted, query):
    matched, sources = {}, []
    for e in fields:
        if not (personal(e) or e.field in {"名称", "标签", "分析标签", "录屏标注（整理）",
                                         "操作事件", "动作分析", "动效拆解"}):
            continue
        terms = concepts(e.text, vocabulary)
        overlap = wanted & terms
        if e.field in {"名称", "标签", "分析标签"} and len(query) >= 2:
            if normalize(query) in normalize(e.text) or (len(e.text) >= 2 and normalize(e.text) in query):
                overlap.add(e.text)
        if overlap:
            matched.setdefault(e.field, set()).update(overlap)
        # An analysis tag, generated annotation or adjacent comment is not evidence
        # of a preference. Check the particular source used during curation.
        if (personal(e) and e.field == note.get("intentSource")
                and terms.intersection(note["intent"])):
            sources.append({"field": e.field, "seconds": e.seconds,
                            "concepts": sorted(terms.intersection(note["intent"]))})
    return {k: sorted(v) for k, v in matched.items()}, sources


def select(query, vocabulary, note, fields):
    query = normalize(clean(query))
    wanted = concepts(query, vocabulary)
    matched, sources = explain(note, fields, vocabulary, wanted, query)
    memory = memory_type(query)
    observed = set(note["observed"])
    shared = wanted & observed
    objects = {k for k in wanted if vocabulary[k]["role"] == "对象"}
    changes = {k for k in wanted if vocabulary[k]["role"] == "变化"}
    # Metadata can retrieve a page on its own. It cannot prove a motion.
    metadata = matched.keys() & {"名称", "标签", "分析标签"}
    if not wanted:
        if not metadata or memory:
            return None
    elif not shared or (objects and not objects & observed):
        return None
    elif changes and not (changes & shared or objects & shared):
        return None

    missing = wanted - observed
    if (objects & set(note.get("fixed", [])) and note.get("mover") not in objects
            and shared & {"拖动", "横向"}):
        # The lamp moves, for instance, even though the portraits light up.
        shared -= {"拖动", "横向"}
        missing.update(wanted & {"拖动", "横向"})
    intent = {k for s in sources for k in s["concepts"]}
    if memory:
        if not intent or (memory != "提及" and memory != note["intentKind"]):
            return None
        # An object can identify a note, but never attribute another action to the user.
        if not (wanted - objects) <= intent or not objects <= observed:
            return None

    text_hits = {k for group in matched.values() for k in group}
    order = (not missing, len(shared & intent), len(shared), len(shared & text_hits), len(metadata))
    coverage = "局部可借" if missing else "要点匹配"
    if not wanted:
        coverage = "仅文字线索"
    elif not missing and (wanted <= objects or (memory and not wanted & intent)):
        coverage = "仅对象相关"
    return order, {"coverage": coverage,
                   "verified": sorted(shared), "unverified": sorted(missing),
                   "personalMatch": sorted(intent & wanted), "fieldMatches": matched,
                   "personalEvidence": sources, "intentKind": note.get("intentKind") if sources else None,
                   "userReason": note["reason"] if sources else None}


def current(root, book):
    """Check only catalog IDs and their associated review files."""
    with snapshot(root) as (db, _):
        for note in book["materials"]:
            item = next(rows(db, uid(note["id"])), None)
            if not item:
                continue
            fields, warnings = collect(root, item)
            if warnings or signature(item, fields) != note["signature"]:
                continue
            yield note, item, fields


def reference(root, note, item, fields):
    paths = media(root, item)
    if ("mov" if item["kind"] == "recording" else "png") not in paths:
        return None
    return {"id": item["id"], "page": note["slug"] + ".md", "title": clean(item["title"]),
            "tags": [e.text for e in fields if e.field == "标签"],
            "analysisTags": [e.text for e in fields if e.field == "分析标签"],
            "checkedFields": sorted({e.field for e in fields}),
            "mover": note.get("mover"), "fixed": note.get("fixed", []),
            "observation": note["observation"], "seconds": note["seconds"],
            "transferOnly": note["transfer"], "media": paths}


def lookup(root, book, query):
    query = normalize(clean(query))
    if re.search("不喜欢|不想|不要|别用|排除|去掉|讨厌|不适合", query):
        return {"hits": [], "related": [], "skipped": 0, "message": "试点暂不解析排除条件，请拆成正向查询。"}
    pages = {n["slug"]: (n, item, fields) for n, item, fields in current(root, book)}
    skipped = len(book["materials"]) - len(pages)
    ranked = []
    for slug, (note, _, fields) in pages.items():
        result = select(query, book["concepts"], note, fields)
        if result:
            order, evidence = result
            ranked.append((order, slug, evidence))
    hits, related, seen = [], [], set()
    for _, slug, evidence in sorted(ranked, key=lambda x: x[0], reverse=True):
        seen.add(slug)
        ref = reference(root, *pages[slug])
        if not ref:
            skipped += 1
            continue
        hits.append({**ref, **evidence})
        if len(hits) == 3:
            break
    # Links can help with a missing gesture. They do not prove that a composition
    # of two recordings exists, nor can they supply someone else's preference.
    if (0 < len(hits) < 3 and not memory_type(query) and hits[0]["unverified"]
            and not set(hits[0]["fixed"]).intersection(hits[0]["verified"])):
        primary = pages[hits[0]["page"][:-3]][0]
        for slug in primary["related"]:
            if slug in seen or slug not in pages:
                continue
            other = pages[slug][0]
            borrow = set(hits[0]["unverified"]) & set(other["observed"])
            if not borrow:
                continue
            seen.add(slug)
            ref = reference(root, *pages[slug])
            if not ref:
                skipped += 1
                continue
            related.append({**ref, "borrowOnly": sorted(borrow)})
            if len(related) + len(hits) >= 3:
                break
    message = []
    if skipped:
        message.append("部分记录已变化或不可用，已跳过。")
    if not hits:
        message.append("该知识库没有足够的个人依据。" if memory_type(query)
                       else "该知识库没有足够依据，不能据此断言全库无匹配。")
    return {"hits": hits, "related": related, "skipped": skipped, "message": "".join(message)}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--profile", choices=PROFILES)
    group.add_argument("--library")
    p.add_argument("--wiki", type=Path, required=True, help="本地知识库目录")
    p.add_argument("query")
    args = p.parse_args()
    try:
        book = load_catalog(args.wiki)
        if args.profile and book.get("profile") and book["profile"] != args.profile:
            raise LibraryError("索引与所选库不同。")
        _, root = locate(args)
        result = lookup(root, book, args.query)
    except (LibraryError, OSError, sqlite3.Error, subprocess.SubprocessError,
            ValueError, TypeError, KeyError, AttributeError, RecursionError):
        print(json.dumps({"error": "请核对知识库格式及原生库位置，确认两者对应。"}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
