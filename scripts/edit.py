"""本地自动剪辑。计划采用原片秒数，配画和字幕采用剪后秒数。"""
import argparse
import hashlib
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
from fractions import Fraction
from pathlib import Path

FF = ["ffmpeg", "-nostdin", "-hide_banner", "-n"]
VIDEO = ["-c:v", "libx264", "-crf", "18", "-preset", "veryfast", "-pix_fmt", "yuv420p"]
CLEAN = ["-map_metadata", "-1", "-map_chapters", "-1"]


def require(condition, message):
    if not condition:
        raise ValueError(message)


def run(*args, cwd=None):
    result = subprocess.run([str(x) for x in args], cwd=cwd, capture_output=True,
                            encoding="utf-8", errors="replace")
    if result.returncode:
        raise ValueError(result.stderr[-1600:] or "外部工具运行失败")
    return result


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def save(path, data):
    with path.open("x", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False, allow_nan=False)


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def probe(path, audio=True):
    require(path.is_file(), f"找不到素材 {path}")
    data = json.loads(run("ffprobe", "-v", "error", "-show_streams", "-show_format",
                          "-of", "json", path.resolve()).stdout)
    streams = data["streams"]
    video = next((s for s in streams if s["codec_type"] == "video"), None)
    sound = next((s for s in streams if s["codec_type"] == "audio"), None)
    require(video and (sound or not audio), f"缺少视频或必需的音轨 {path.name}")
    length = float(data["format"]["duration"])
    require(math.isfinite(length) and length > 0, "无法获取有效时长")
    width, height = video["width"], video["height"]
    rotate = next((s["rotation"] for s in video.get("side_data_list", []) if "rotation" in s),
                  video.get("tags", {}).get("rotate", 0))
    if int(rotate) % 180:
        width, height = height, width
    rate = video.get("avg_frame_rate", "0/0")
    if rate in ("0/0", "0/1"):
        rate = video["r_frame_rate"]
    return dict(seconds=length, size=[width, height], fps=rate,
                videoSeconds=video.get("duration"), audioSeconds=sound.get("duration") if sound else None)


def intervals(rows, length):
    merged = []
    for left, right in sorted(rows):
        require(0 <= left < right <= length, f"时间段 {left}–{right} 超出范围 0–{length}")
        if merged and left <= merged[-1][1]:
            merged[-1][1] = max(right, merged[-1][1])
        else:
            merged.append([left, right])
    return merged


def decide(item):
    end = item["seconds"]
    margin = item["margin"]
    require(0 <= margin, "保留的气口长度无效")
    keep = intervals(item.get("protect", []), end)
    drops = intervals(item.get("remove", []), end)

    def protected(a, b):
        return any(a < y and x < b for x, y in keep)

    require(not any(protected(a, b) for a, b in drops), "人工删除与保护区间冲突")
    for a, b in intervals(item["silence"], end):
        if not protected(a, b) and b - a > 2 * margin:
            drops.append([a + margin, b - margin])
    start, pieces = 0, []
    for a, b in intervals(drops, end) + [[end, end]]:
        if start < a:
            pieces.append([start, a])
        start = b
    require(pieces, "该段没有保留内容，请调整计划")
    return pieces


def scan(args):
    require(-100 <= args.db < 0 and args.gap > 0 and 0 <= args.margin < args.gap / 2,
            "需满足 -100 ≤ db < 0 且 0 ≤ margin < gap/2")
    sources = []
    for src in args.inputs:
        src = src.resolve()
        info = probe(src)
        log = run(*FF, "-i", src, "-map", "0:a:0", "-af",
                  f"silencedetect=n={args.db}dB:d={args.gap}", "-f", "null", "-").stderr
        ranges = []
        start = None
        for kind, number in re.findall(r"silence_(start|end):\s*([-+0-9.eE]+)", log):
            t = min(max(float(number), 0), info["seconds"])
            if kind == "start":
                start = t
            elif start is not None and t > start:
                ranges.append([start, t])
                start = None
        if start is not None and start < info["seconds"]:
            ranges.append([start, info["seconds"]])
        require(sum(b-a for a, b in ranges) < info["seconds"] - 0.01,
                f"{src.name} 几乎全静音，请检查音轨或调低阈值")
        sources.append(dict(file=str(src), sha256=digest(src), seconds=info["seconds"],
                            silence=ranges, margin=args.margin, protect=[], remove=[]))
        if len(sources) == 1:
            first = info
    size = args.size or first["size"]
    save(args.plan, dict(size=size, fps=args.fps or first["fps"], sources=sources))
    print(f"已扫描 {len(sources)} 段，计划尚未渲染。")


def canvas(plan):
    w, h = plan["size"]
    fps = Fraction(str(plan["fps"]))
    require(all(type(x) is int and x > 0 and x % 2 == 0 for x in (w, h)) and 0 < fps <= 240,
            "宽高需为正偶数，帧率需在 0 到 240 之间")
    return (f"fps={fps},scale={w}:{h}:force_original_aspect_ratio=decrease:"
            f"force_divisible_by=2,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1"), fps


def verify(src, expected=None):
    info = probe(src)
    frame = 1 / float(Fraction(info["fps"]))
    tolerance = max(0.12, frame * 2)
    if expected is not None:
        require(abs(info["seconds"] - expected) < tolerance, "成片时长偏差过大，请检查源文件时间戳")
    if info["videoSeconds"] and info["audioSeconds"]:
        delta = abs(float(info["videoSeconds"]) - float(info["audioSeconds"]))
        require(delta < tolerance, "音视频轨道时长差异过大")
    run(*FF, "-v", "error", "-xerror", "-i", src.resolve(), "-map", "0:v:0", "-map",
        "0:a:0", "-f", "null", "-")
    return dict(info, sha256=digest(src), decode="通过")


def cut(args):
    plan = read(args.plan)
    vf, fps = canvas(plan)
    jobs = []
    for number, item in enumerate(plan["sources"], 1):
        src = (args.plan.parent / item["file"]).resolve()
        require(digest(src) == item["sha256"], "素材发生变化，请重新扫描")
        require(abs(probe(src)["seconds"] - item["seconds"]) < .001, "计划中的原片时长已变化")
        for a, b in decide(item):
            count = round((b - a) * fps)
            require(count > 0, "存在不足一帧的保留段，请合并相邻剪点")
            jobs.append((number, src, a, b, count))
    require(jobs, "没有输入镜头")
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    timeline, total = [], 0
    with tempfile.TemporaryDirectory(dir=out) as temp:
        root = Path(temp)
        # 每次只解码一个区间，避免长视频的滤镜图随剪点数量增长。
        for i, (number, src, a, b, count) in enumerate(jobs):
            seconds = float(count / fps)
            start = float(total / fps)
            total += count
            timeline.append(dict(source=number, original=[a, b], edited=[start, float(total / fps)]))
            run(*FF, "-v", "error", "-ss", a, "-t", b-a, "-i", src, "-map", "0:v:0",
                "-map", "0:a:0", "-vf", vf + f",tpad=stop_mode=clone:stop_duration=1,trim=end_frame={count}",
                "-af", f"aresample=48000,apad,atrim=end_sample={round(seconds*48000)}",
                *CLEAN, *VIDEO, "-ac", "2", "-c:a", "pcm_s16le", root / f"{i}.mkv")
        with (root / "parts.txt").open("w", encoding="ascii") as f:
            for i, row in enumerate(timeline):
                a, b = row["edited"]
                f.write(f"file '{i}.mkv'\nduration {b-a:.9f}\n")
        filters = ["-af", f"loudnorm=I={args.lufs}:TP=-1.5:LRA=11"] if args.lufs else []
        run(*FF, "-v", "error", "-f", "concat", "-safe", "1", "-i", "parts.txt",
            *CLEAN, "-c:v", "copy", *filters, "-ar", "48000", "-c:a", "aac", "-b:a",
            "192k", "-movflags", "+faststart", "rough.mp4", cwd=root)
        report = verify(root / "rough.mp4", float(total / fps))
        save(out / "timeline.json", timeline)
        save(out / "check.json", report)
        (root / "rough.mp4").rename(out / "rough.mp4")
    print(f"已输出 {len(jobs)} 个保留区间，共 {report['seconds']:.2f} 秒。")


def timestamp(seconds):
    minutes, ms = divmod(round(seconds * 1000), 60000)
    h, m = divmod(minutes, 60)
    return f"{h:02}:{m:02}:{ms//1000:02},{ms%1000:03}"


def transcribe(args):
    from faster_whisper import WhisperModel
    for name in ("model.bin", "config.json", "tokenizer.json"):
        require((args.model / name).is_file(), f"本地模型目录缺少 {name}")
    model = WhisperModel(str(args.model.resolve()), device="cpu", compute_type="int8",
                         local_files_only=True)
    segments, _ = model.transcribe(str(args.video.resolve()), language=args.language,
                                   initial_prompt=args.hint)
    rows = []
    length = probe(args.video)["seconds"]
    for segment in segments:
        a, b = timestamp(segment.start), timestamp(min(segment.end, length))
        if segment.text.strip() and a < b:
            rows.append(f"{len(rows)+1}\n{a} --> {b}\n{segment.text.strip()}\n\n")
    require(rows, "未检测到可用语音，请检查原声与模型")
    with args.srt.open("x", encoding="utf-8") as f:
        f.writelines(rows)


def check_srt(path, length):
    body = path.read_text(encoding="utf-8-sig").strip()
    end = 0
    for i, block in enumerate(re.split(r"\n[ \t]*\n+", body), 1):
        lines = block.splitlines()
        require(len(lines) >= 3 and lines[0].strip() == str(i), f"检查字幕序号或正文 {i}")
        times = lines[1].split(" --> ")
        require(len(times) == 2, f"检查时间轴 {i}")
        pair = []
        for stamp in times:
            require(re.fullmatch(r"\d{2,}:[0-5]\d:[0-5]\d,\d{3}", stamp), f"检查时间格式 {i}")
            h, m, s, ms = map(int, re.split("[:,]", stamp))
            pair.append(h*3600 + m*60 + s + ms/1000)
        a, b = pair
        require(end <= a < b <= length+.001, f"字幕重叠或越界 {i}")
        end = b


def finish(args):
    src = args.video.resolve()
    info = probe(src)
    vf, fps = canvas(info)
    seconds = info["seconds"]
    require(args.shots or args.srt, "配画表和字幕至少提供一个")
    if args.srt:
        check_srt(args.srt, seconds)
    shots = read(args.shots) if args.shots else []
    require(isinstance(shots, list) and (shots or args.srt), "配画表需要有效的镜头数组")
    args.output.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(dir=args.output.resolve()) as temp:
        root = Path(temp)
        inputs = ["-i", src]
        graph = ["[0:v]setpts=PTS-STARTPTS[base0]"]
        end = 0
        for i, shot in enumerate(shots, 1):
            a, b, offset = shot["start"], shot["end"], shot.get("offset", 0)
            require(end <= a < b <= seconds and offset >= 0 and b-a >= 1/float(fps),
                    f"第 {i} 段配画重叠、过短或越界")
            end = b
            clip = (args.shots.parent / shot["file"]).resolve()
            require(probe(clip, audio=False)["seconds"] >= offset+b-a-.001,
                    f"第 {i} 段配画时长不足")
            inputs += ["-ss", offset, "-t", b-a, "-i", clip]
            graph += [f"[{i}:v]{vf},setpts=PTS-STARTPTS+{a}/TB[shot{i}]",
                      f"[base{i-1}][shot{i}]overlay=eof_action=pass:enable='gte(t,{a})*lt(t,{b})'[base{i}]"]
        tail = "null"
        if args.srt:
            shutil.copyfile(args.srt, root / "captions.srt")
            tail = "subtitles=captions.srt"
        graph.append(f"[base{len(shots)}]{tail}[out]")
        run(*FF, "-v", "error", *inputs, "-filter_complex", ";".join(graph),
            "-map", "[out]", "-map", "0:a:0", *CLEAN, *VIDEO, "-c:a", "aac",
            "-b:a", "192k", "-movflags", "+faststart", "final.mp4", cwd=root)
        save(args.output / "check.json", verify(root / "final.mp4", seconds))
        (root / "final.mp4").rename(args.output / "final.mp4")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    scan_cmd = commands.add_parser("scan", help="检测长静音，按输入顺序写出剪辑计划")
    scan_cmd.add_argument("inputs", nargs="+", type=Path)
    scan_cmd.add_argument("--plan", type=Path, required=True)
    scan_cmd.add_argument("--db", type=float, default=-38)
    scan_cmd.add_argument("--gap", type=float, default=0.75)
    scan_cmd.add_argument("--margin", type=float, default=0.16)
    scan_cmd.add_argument("--size", type=int, nargs=2, metavar=("WIDTH", "HEIGHT"))
    scan_cmd.add_argument("--fps")
    edit = commands.add_parser("cut", help="执行计划，生成粗剪和时间映射")
    edit.add_argument("plan", type=Path)
    edit.add_argument("output", type=Path)
    edit.add_argument("--lufs", type=float)
    asr = commands.add_parser("transcribe", help="以本地 faster-whisper 模型转写")
    asr.add_argument("video", type=Path)
    asr.add_argument("srt", type=Path)
    asr.add_argument("--model", type=Path, required=True)
    asr.add_argument("--language")
    asr.add_argument("--hint")
    render = commands.add_parser("finish", help="按剪后时间配画或烧录字幕")
    render.add_argument("video", type=Path)
    render.add_argument("output", type=Path)
    render.add_argument("--srt", type=Path)
    render.add_argument("--shots", type=Path)
    check = commands.add_parser("verify", help="完整解码并核对音画时长")
    check.add_argument("video", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "verify":
            print(json.dumps(verify(args.video), indent=2, ensure_ascii=False))
        else:
            actions = dict(scan=scan, cut=cut, transcribe=transcribe, finish=finish)
            actions[args.action](args)
    except (OSError, ValueError, TypeError, KeyError, ImportError, RuntimeError,
            ZeroDivisionError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
