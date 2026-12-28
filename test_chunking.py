#!/usr/bin/env python3
"""切分逻辑测试：静音处切分、跨段上下文、拼接。"""
import subprocess, sys, tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))
import worker  # noqa: E402


def make_audio(path, total=40.0, silences=((9.0, 10.5), (19.5, 21.0), (30.0, 31.5))):
    """生成一段带静音的测试音频：语音段用 440Hz 正弦，静音段用 0 音量。"""
    parts = []
    t = 0.0
    for s, e in silences:
        if s > t:
            parts.append((t, s, 0.3))
        parts.append((s, e, 0.0))
        t = e
    if t < total:
        parts.append((t, total, 0.3))
    inputs = []
    filt = []
    for i, (a, b, vol) in enumerate(parts):
        inputs += ["-f", "lavfi", "-t", f"{b - a:.3f}", "-i", f"sine=frequency=440:sample_rate=16000"]
        filt.append(f"[{i}:a]volume={vol}[v{i}]")
    concat = "".join(f"[v{i}]" for i in range(len(parts))) + f"concat=n={len(parts)}:v=0:a=1[out]"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", ";".join(filt + [concat]),
         "-map", "[out]", "-c:a", "aac", "-b:a", "64k", str(path)],
        check=True, timeout=120,
    )


def main():
    tmp = Path(tempfile.mkdtemp(prefix="scribe-chunk-"))
    audio = tmp / "test.m4a"
    make_audio(audio)
    dur = worker.probe_duration(audio)
    print("时长", dur)
    assert dur and 38 < dur < 42, dur

    silences = worker.detect_silences(audio)
    print("检测到静音:", [(round(a, 1), round(b, 1)) for a, b in silences])
    assert len(silences) >= 3, silences

    # 每段 12 秒：理想切点 12 / 24 / 36，应吸附到 9.75 / 20.25 / 30.75 附近
    segs = worker.plan_cuts(dur, 12, silences)
    print("切分:", [(round(a, 1), round(b, 1)) for a, b in segs])
    assert len(segs) >= 3
    for a, b in segs[1:]:
        # 每个切点都应落在某段静音内部
        assert any(s - 0.6 <= a <= e + 0.6 for s, e in silences), f"切点 {a} 不在静音里"

    # 切出来的片段时长之和应接近原时长
    parts = worker.cut_segments(audio, segs, tmp / "chunks")
    print("片段数", len(parts), [round(worker.probe_duration(p) or 0, 1) for p in parts])
    assert len(parts) == len(segs)
    total = sum(worker.probe_duration(p) or 0 for p in parts)
    assert abs(total - dur) < 1.5, (total, dur)

    # 没有静音时退回按时间等分
    segs2 = worker.plan_cuts(100.0, 30, [])
    print("无静音切分:", segs2)
    assert len(segs2) >= 3

    # 跨段提示词
    p1 = worker.build_chunk_prompt("基础提示词", 0, 3, "", [], 0.0)
    assert "第 1/3 段" in p1 and "说话人" not in p1
    p2 = worker.build_chunk_prompt("基础提示词", 1, 3, "说话人1：上一段结尾", [1, 2], 12.0)
    assert "第 2/3 段" in p2 and "说话人1、说话人2" in p2 and "上一段结尾" in p2
    print("提示词:\n" + p2)

    # 说话人编号提取
    assert worker.speakers_in("说话人1：你好\n说话人2：嗯\n说话人1：再见") == [1, 2]
    assert worker.speakers_in("没有编号") == []

    # 拼接：上一段没说完就直接接上
    assert worker.join_chunks(["说话人1：今天天气", "不错。"]) == "说话人1：今天天气不错。"
    assert worker.join_chunks(["说话人1：你好。", "说话人2：嗯。"]) == "说话人1：你好。\n\n说话人2：嗯。"
    print("拼接 OK")

    print("\n全部通过 ✅")


if __name__ == "__main__":
    main()