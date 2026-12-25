"""Build a private, inline reference reel from one verified library and a short brief."""
import argparse
import base64
import hashlib
import html
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile

from evidence import annotation_fields, clean, collect, obj, reference_source
from library import LibraryError, PROFILES, locate, media, rows, snapshot, uid

TEMPLATE = Path(__file__).resolve().parents[1] / "assets" / "brief.html"
FPS = 20
LIMIT = 1_000_000


def check(condition, message):
    if not condition:
        raise LibraryError(message)


def number(value):
    return type(value) in (float, int) and math.isfinite(value)


def resolve_refs(root, spec):
    check(isinstance(spec, dict), "请提供建议和引用记录。")
    if "choices" in spec:
        groups, refs = choice_groups(spec)
        return groups, resolve_media(root, refs)
    text, refs = clean(spec.get("plan")), spec.get("refs")
    check(isinstance(refs, list) and refs, "请至少提供一处引用。")
    check(0 < len(text) <= 320 and re.findall(r"\{(\d+)\}", text)
          == [str(i + 1) for i in range(len(refs))], "请按出现顺序各放置一次素材标记。")
    return text, resolve_media(root, refs)


def choice_groups(spec):
    groups, refs = [], []
    check(not ({"plan", "refs"} & spec.keys()) and isinstance(spec["choices"], list)
          and spec["choices"], "请将参考选项与确认前的整体建议分开。")
    for g in spec["choices"]:
        topic = clean(obj(g).get("topic"))
        options, mode = obj(g).get("options"), obj(g).get("mode")
        check(0 < len(topic) <= 64 and all(topic != x["topic"] for x in groups)
              and mode in ("single", "multiple") and isinstance(options, list) and options,
              "请为每个问题指定不同名称、单选或多选，并提供已核实的选项。")
        group = dict(topic=topic, mode=mode, options=[])
        question = clean(g.get("question"))
        check(len(question) <= 80, "请缩短选材问题。")
        if question:
            group["question"] = question
        for ref in options:
            label, use = clean(obj(ref).get("label")), clean(obj(ref).get("use"))
            check(0 < len(label) <= 40 and 0 < len(use) <= 160
                  and all(label != x["label"] for x in group["options"]),
                  "选项需要不同的素材简称和一句具体用法。")
            recommended = ref.get("recommended", False)
            check(isinstance(recommended, bool), "请用布尔值标注推荐项。")
            group["options"].append(dict(label=label, use=use, recommended=recommended))
            refs.append(dict(ref, cue=label[:6]))
        picks = sum(o["recommended"] for o in group["options"])
        check(mode == "multiple" or picks <= 1, "单选组只能有一个推荐项。")
        if not picks:
            group["options"][0]["recommended"] = True
        groups.append(group)
    return groups, refs


def resolve_media(root, refs):
    result = []
    with snapshot(root) as (db, _):
        for ref in refs:
            check(isinstance(ref, dict), "引用格式有误。")
            name, cue = clean(ref.get("label")), clean(ref.get("cue"))
            check(0 < len(name) <= 40 and 0 < len(cue) <= 6, "素材简称或动作标注长度不合适。")
            material = next(rows(db, uid(ref["id"])), None)
            check(material, "当前库找不到引用，可能已移入回收站。")
            still = material["kind"] == "screenshot"
            path = media(root, material).get("png" if still else "mov")
            check(path, "原件不可读或校验失败，无法引用。")
            crop = ref.get("crop")
            check(isinstance(crop, list) and len(crop) == 4
                  and all(type(n) is int and 0 <= n <= 32768 for n in crop)
                  and min(crop[2:]) >= 8, "请核对每条素材的可展示像素区域。")
            if still:
                check("start" not in ref and "end" not in ref, "截图不能标注动作时间。")
                start, end, length, times = 0, None, 3 * FPS, "截图 · 静态"
            else:
                start, end = ref["start"], ref["end"]
                duration = obj(material.get("recording")).get("duration")
                check(all(number(v) for v in (start, end, duration)) and 0 <= start < end <= duration
                      and 0.5 <= end - start <= 12, "请核对录屏时间范围，单段应为 0.5 至 12 秒。")
                length = round((end - start) * FPS)
                times = f"原片 {start:g}–{end:g} 秒"
            fields, _ = collect(root, material, annotations_only=True)
            result.append(dict(id=material["id"], name=clean(material.get("title"))[:42] or name,
                               **reference_source(material, start, end),
                               annotationFields=annotation_fields(fields, start, end),
                               label=name, cue=cue, path=path, offset=start, length=length,
                               times=times, stillOnly=still, crop=crop, end=end))
    return result


def run(args):
    return subprocess.run(args, check=True, capture_output=True, timeout=60).stdout


def data_url(path, mime):
    return "data:" + mime + ";base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def encode(refs, work, width, quality, *, individual=False):
    """The crop must be explicitly chosen. Do not decode audio or carry metadata."""
    ff = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-xerror"]
    inputs, filters, frame, chapters = [], [], 0, []
    height = round(width * 370 / 680 / 2) * 2
    if individual:
        w, h = refs[0]["crop"][2:]
        scale_factor = min(width / max(w, h), 1)
        width, height = (max(2, round(n * scale_factor / 2) * 2) for n in (w, h))
    for i, ref in enumerate(refs):
        x, y, w, h = ref["crop"]
        info = json.loads(run(["ffprobe", "-v", "error", "-protocol_whitelist", "file",
                               "-select_streams", "v:0", "-show_entries", "stream=width,height,start_time",
                               "-of", "json", ref["path"]]))["streams"][0]
        check(x + w <= info["width"] and y + h <= info["height"], "裁剪范围超出素材。")
        source = ["-protocol_whitelist", "file", "-noautorotate"]
        if not ref["stillOnly"]:
            # Muse Folio's annotations use the original movie timeline. Screen
            # capture may deliver its first frame well after timestamp zero.
            check(ref["offset"] + 1 / FPS >= float(info.get("start_time", 0)),
                  "片段起点早于首帧，请按原片时间核对可见画面。")
            source += ["-seek_timestamp", "1", "-ss", str(ref["offset"])]
        source += ["-t", str(ref["length"] / FPS), "-i", ref["path"]]
        scale = (f"crop={w}:{h}:{x}:{y}:exact=1,scale={width}:{height}:force_original_aspect_ratio=decrease,"
                 f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1")
        if individual:
            scale = f"crop={w}:{h}:{x}:{y}:exact=1,scale={width}:{height},setsar=1"
        poster = work / f"{i}.jpg"
        still = ""
        if not individual or ref["stillOnly"]:
            run(ff + source + ["-map", "0:v:0", "-vf", scale, "-frames:v", "1", "-q:v", "7",
                               "-map_metadata", "-1", "-an", "-sn", "-dn", str(poster)])
            check(poster.is_file(), "片段没有可用画面。")
            still = data_url(poster, "image/jpeg")
        chapters.append(dict(name=ref["name"], start=frame / FPS, end=(frame + ref["length"]) / FPS,
                             times=ref["times"], stillOnly=ref["stillOnly"], still=still))
        inputs.extend(source)
        pad = 3 if ref["stillOnly"] else 0.2
        filters.append(f"[{i}:v:0]setpts=PTS-STARTPTS,{scale},format=yuv420p,fps={FPS},"
                       f"tpad=stop_mode=clone:stop_duration={pad},trim=end_frame={ref['length']},"
                       f"setpts=N/({FPS}*TB)[v{i}]")
        frame += ref["length"]
    if all(c["stillOnly"] for c in chapters):
        return "", chapters
    filters.append("".join(f"[v{i}]" for i in range(len(refs))) + f"concat=n={len(refs)}:v=1:a=0[out]")
    dest = work / "reel.mp4"
    run(ff + inputs + ["-filter_complex", ";".join(filters), "-map", "[out]", "-map_metadata", "-1",
                       "-map_chapters", "-1", "-an", "-sn", "-dn", "-c:v", "libx264", "-crf", str(quality),
                       "-preset", "fast", "-pix_fmt", "yuv420p", "-g", str(FPS), "-force_key_frames",
                       ",".join(str(c["start"]) for c in chapters), "-movflags", "+faststart", str(dest)])
    streams = json.loads(run(["ffprobe", "-v", "error", "-show_entries",
                              "stream=codec_type,nb_frames", "-of", "json", str(dest)]))["streams"]
    check(len(streams) == 1 and streams[0]["codec_type"] == "video"
          and int(streams[0]["nb_frames"]) == frame, "片段长度与标记不一致。")
    if individual:
        # Pick an in-progress frame from the already trimmed, silent preview.
        poster = work / "preview.jpg"
        run(ff + ["-ss", str(int(frame * .62) / FPS), "-i", dest, "-frames:v", "1",
                  "-q:v", "7", "-map_metadata", "-1", poster])
        chapters[0]["still"] = data_url(poster, "image/jpeg")
    return data_url(dest, "video/mp4"), chapters


def render(text, refs, movie, chapters):
    duration = chapters[-1]["end"]
    markers, links = [], []
    for i, ref in enumerate(refs):
        cue, label = html.escape(ref["cue"]), html.escape(ref["label"])
        attr = f'type="button" aria-current="{str(i == 0).lower()}"'
        markers.append(f'<button class="cursor-interaction" {attr}>{cue}</button>')
        if ref["stillOnly"]:
            attr += " data-still"
        verb = "查看截图" if ref["stillOnly"] else "播放"
        links.append(f'<button class="ref cursor-interaction" {attr} aria-label="{verb}{label}，{cue}">「{label}」</button>')
    proposal = re.sub(r"\{(\d+)\}", lambda m: links[int(m[1]) - 1], html.escape(text))
    clips = json.dumps(chapters, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c")
    cuts = "".join(f'<i class="cut" style="left:{100 * c["start"] / duration:.5f}%"></i>'
                   for c in chapters[1:])
    # If even one proportional label would be crowded, wrap the cues below the track.
    compact = 46 + math.ceil(max((len(r["cue"]) * 13 + 12) * duration * FPS / r["length"]
                                 for r in refs))
    values = dict(POSTER=chapters[0]["still"], MOVIE=movie, PLAN=proposal, CLIPS=clips,
                  TIME=html.escape(chapters[0]["times"]), TITLE=html.escape(chapters[0]["name"]),
                  MARKERS="".join(markers), DURATION=str(duration), CUTS=cuts, COMPACT=str(compact),
                  TRACKS=" ".join(f"minmax(0,{r['length']}fr)" for r in refs))
    template = TEMPLATE.read_text(encoding="utf-8")
    if not movie:
        template = template.replace(' src="@@MOVIE@@"', '')
    return re.sub(r"@@([A-Z0-9]+)@@", lambda m: values[m[1]], template).encode("utf-8")


def render_choices(groups, refs, work, width, quality):
    # Keep the source ledger local. Only the reviewed crops and short, authored
    # labels belong in a choice card; never serialize notes, file paths or URLs.
    inputs = iter(refs)
    cards = []
    for group in groups:
        options = []
        for option in group["options"]:
            ref = next(inputs)
            movie, clips = encode([ref], work, width, quality, individual=True)
            w, h = ref["crop"][2:]
            options.append(dict(option, time=ref["times"], poster=clips[0]["still"], movie=movie,
                                ratio=round(w / h, 4), duration=ref["length"] / FPS if movie else 0))
        cards.append(dict(group, options=options))
    payload = json.dumps(cards, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    key = hashlib.sha256(payload.encode()).hexdigest()[:16]
    template = TEMPLATE.with_name("choices.html").read_text(encoding="utf-8")
    return template.replace("@@KEY@@", key).replace("@@CARDS@@", payload).encode("utf-8")


def build(root, spec, output):
    path = Path(output).expanduser()
    parent = path.parent.resolve(strict=True)
    path = parent / path.name
    check(re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*\.html", path.name)
          and not path.exists() and not path.is_symlink()
          and not any(p == root or p.suffix == ".musefolio" or (p / "library.sqlite").exists()
                      for p in (parent, *parent.parents)), "请在原生库之外使用新的小写英文 HTML 文件名。")
    content, refs = resolve_refs(root, spec)
    with tempfile.TemporaryDirectory(prefix="muse-brief-", dir=parent) as temp:
        for width, quality in [(680, 27), (560, 30), (448, 33)]:
            if "choices" in spec:
                data = render_choices(content, refs, Path(temp), min(width, 540), quality)
            else:
                movie, clips = encode(refs, Path(temp), width, quality)
                data = render(content, refs, movie, clips)
            if len(data) < LIMIT:
                break
        check(len(data) < LIMIT, "超过内联大小上限，请缩短片段或按场景分组展示。")
        # Resolve again in case the user trashed or replaced an item during encoding.
        check(refs == resolve_refs(root, spec)[1], "素材已更改，请重新核对。")
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
            f.write(data)
    # Keep exact native coordinates in the local receipt. The displayed time
    # label is rounded, and the preview timeline can join several recordings.
    sources = []
    for ref in refs:
        source = {k: ref[k] for k in ("id", "label", "times", "crop", "sourceContext",
                                      "webSource", "annotationFields")}
        if not ref["stillOnly"]:
            source.update(start=ref["offset"], end=ref["end"])
        sources.append(source)
    if "choices" in spec:
        ledger = iter(sources)
        for group in content:
            for option in group["options"]:
                next(ledger).update(topic=group["topic"], use=option["use"])
    return {"path": str(path), "bytes": len(data), "sources": sources}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sel = p.add_mutually_exclusive_group(required=True)
    sel.add_argument("--profile", choices=PROFILES)
    sel.add_argument("--library")
    p.add_argument("--out", required=True)
    args = p.parse_args()
    try:
        _, root = locate(args)
        result = build(root, json.loads(sys.stdin.buffer.read(262144)), args.out)
    except LibraryError as e:
        result = {"error": str(e)}
    except (OSError, ValueError, KeyError, TypeError, IndexError, OverflowError,
            RecursionError, sqlite3.Error, subprocess.SubprocessError):
        result = {"error": "请检查引用参数、目录权限与本机 ffmpeg、ffprobe。未能生成时请保留文字和本地定位。"}
    print(json.dumps(result, ensure_ascii=False))
    return int("error" in result)


if __name__ == "__main__":
    raise SystemExit(main())
