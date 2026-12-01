#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""merge_recordings.py —— 把若干 B站录播分片合并成一个视频文件（异形画幅自动补黑边），
并把各段的 B站 XML 弹幕合并成一份与合并后时间轴对齐的新 XML。

为什么需要它
------------
B站录播姬在主播开/关 PK、换画幅时会另起一个新文件。想拼成一整场，直接用
「-f concat -c copy」是**不行**的：不同分辨率的分片会被塞进同一个容器头，
播放器按第一段的尺寸解码，后面的段就花屏/尺寸错乱（实测容器声明 1080x1920、
第 60 秒解出的帧却是 1600x1280）—— 这是静默损坏，不报错。

正确做法：目标画布锁「宽高比」而不是锁像素，每段先归一到同一画布
（等比缩放 + 补黑边，绝不拉伸）再按统一规格拼接。

设计要点
--------
* 画布：**比例按 list 内容自适应，像素取该比例里最大的那份**（都不写死）：
    - 全是 9:16 竖屏    → 成片 9:16，直接合并、不补黑边；
    - 全是 5:4（1.25）PK → 成片 5:4，直接合并、不补黑边；
    - 两者混在一起      → 成片取 5:4，9:16 段等比缩放填满高度、左右补黑边。
  1080p 场次自然落到 1600x1280，720p 场次自然落到 1280x1024。
* 同比例不同分辨率（1600x1280 + 1280x1024）：算同一类，直接缩放，不补黑边。
* 分组：与目标画布完全一致、编码参数也一致的分片走流拷贝（无损、68x 快），
  其余段重编码。混合拼接已验证可用；万一解码自检不过会自动整体重编码重试一次。
* 弹幕：各段 XML 的弹幕时间都是「段内相对秒」，按合并后的时间轴平移后汇总成
  一份新的 B站格式 XML，交给 一键拆弹.ps1 去转换/审查/烧录。
  本脚本**不生成 ASS**。
* 空档：默认丢弃，紧接拼接（成片时长 = 各段之和）。
* 源分片：合并成功且自检全过后删除（--delete-mode 可改成 move / keep）。

用法
----
    python merge_recordings.py --list                 # 扫当前工作目录
    python merge_recordings.py list.txt --list        # 按 list 列清单
    python merge_recordings.py list.txt --dry-run
    python merge_recordings.py list.txt

list 文件两种写法都认，且**优先按 ffmpeg concat 写法解析**（可直接喂给
`ffmpeg -f concat -i list.txt`）：`file 'xxx.flv'` / `duration 12.5` / `#` 注释；
也兼容老的「一行一个文件名或完整路径」。相对路径按 list 文件所在目录解析。

退出码：0 成功；1 失败/自检未过；2 参数或输入错误。
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import locale
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

FFMPEG_DEFAULT = "ffmpeg"
FFPROBE_DEFAULT = "ffprobe"

VIDEO_EXTS = (".flv", ".ts", ".mp4", ".mkv", ".mov")
PRODUCED_SUFFIXES = ("_消音版", "_弹幕版", "_手动修改")
MERGED_SUFFIX = "_合并"
RECORD_NAME = "合并记录.jsonl"
MOVED_DIRNAME = "_已合并"

# 目标比例容差：同一比例的不同分辨率（1600x1280 / 1280x1024 / 900x720）都算同一类
RATIO_TOL = 0.02
# PK 画面比例（B站 PK/多人连麦），多比例混排时的成片画布
PK_RATIO = 1.25
# 帧率比对容差
FPS_TOL = 0.02

# 解码自检里可忽略的既有告警（真实 B站 源本身就会带，不是合并引入的）
BENIGN_ERR = [
    re.compile(r"SEI type \d+ size \d+ truncated"),
    re.compile(r"missing picture in access unit"),
    re.compile(r"Last message repeated \d+ times?"),
    re.compile(r"non-existing SPS \d+ referenced in buffering period"),
    re.compile(r"non-existing PPS \d+ referenced"),
    re.compile(r"\[flv @ [^\]]*\] Video codec \(?.*\)? is not supported"),
]


# ─────────────────────────── 小工具 ───────────────────────────
def even(n: int) -> int:
    """取最接近的偶数（yuv420p 要求宽高为偶数）。"""
    n = int(round(n))
    if n < 2:
        return 2
    return n if n % 2 == 0 else n - 1


def fmt_dur(sec: float) -> str:
    sec = max(0.0, float(sec))
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec - h * 3600 - m * 60
    if h:
        return "%d:%02d:%04.1f" % (h, m, s)
    return "%d:%04.1f" % (m, s)


def fmt_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024 or unit == "TB":
            return ("%.0f %s" % (num, unit)) if unit == "B" else ("%.1f %s" % (num, unit))
        num /= 1024.0
    return str(num)


def fmt_ratio(ratio: float) -> str:
    """1.25 → '5:4'；认不出好看的比例就回 '1.25:1'。"""
    if not ratio or ratio <= 0:
        return "?"
    for (a, b) in ((16, 9), (9, 16), (5, 4), (4, 3), (3, 4), (4, 5), (1, 1), (16, 10), (21, 9)):
        if abs(ratio - a / float(b)) <= 0.005:
            return "%d:%d" % (a, b)
    return "%.2f:1" % ratio


def parse_ratio(text: str):
    """'5:4' / '1.25' / 'auto' → float 或 None。"""
    if text is None:
        return None
    t = str(text).strip().lower()
    if t in ("auto", ""):
        return None
    m = re.match(r"^(\d+(?:\.\d+)?)\s*[:/]\s*(\d+(?:\.\d+)?)$", t)
    if m:
        den = float(m.group(2))
        if den <= 0:
            raise ValueError("宽高比分母不能为 0: %s" % text)
        return float(m.group(1)) / den
    m = re.match(r"^(\d+(?:\.\d+)?)$", t)
    if m:
        return float(m.group(1))
    raise ValueError("宽高比格式应为 5:4 / 1.25 / auto，当前值: %s" % text)


def parse_size(text: str):
    if not text:
        return None
    m = re.match(r"^\s*(\d+)\s*[xX×*]\s*(\d+)\s*$", str(text))
    if not m:
        raise ValueError("--size 格式应为 宽x高（例如 1600x1280），当前值: %s" % text)
    w, h = even(int(m.group(1))), even(int(m.group(2)))
    return (w, h)


class Log:
    """同时写控制台与日志文件。"""

    def __init__(self, path=None, quiet=False):
        self.quiet = quiet
        self.fh = None
        if path:
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                self.fh = open(path, "w", encoding="utf-8")
            except Exception as exc:  # 日志写不了不影响主流程
                print("[警告] 日志文件打不开，仅输出到控制台: %s" % exc, file=sys.stderr)
                self.fh = None

    def _emit(self, prefix, msg, color=None):
        line = "%s%s" % (prefix, msg)
        if not self.quiet:
            if color and sys.stdout.isatty():
                print("\033[%sm%s\033[0m" % (color, line))
            else:
                print(line)
            sys.stdout.flush()
        if self.fh:
            stamp = _dt.datetime.now().strftime("%H:%M:%S")
            self.fh.write("%s %s\n" % (stamp, line))
            self.fh.flush()

    def __call__(self, msg=""):
        self._emit("", msg)

    def head(self, msg):
        self._emit("", "")
        self._emit("── ", msg, "36")

    def ok(self, msg):
        self._emit("   [OK] ", msg, "32")

    def skip(self, msg):
        self._emit("   [跳过] ", msg, "90")

    def warn(self, msg):
        self._emit("   [警告] ", msg, "33")

    def err(self, msg):
        self._emit("   [失败] ", msg, "31")

    def detail(self, msg):
        self._emit("   ", msg, "90")

    def close(self):
        if self.fh:
            try:
                self.fh.close()
            except Exception:
                pass
            self.fh = None


# ─────────────────────────── 进程调用 ───────────────────────────
def run(cmd, timeout=3600):
    """执行命令，返回 (returncode, stdout, stderr)。"""
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except FileNotFoundError:
        raise SystemExit("找不到可执行文件: %s" % cmd[0])
    except subprocess.TimeoutExpired:
        return (-9, "", "命令超时: %s" % " ".join(cmd[:4]))
    out = proc.stdout.decode("utf-8", "replace")
    err = proc.stderr.decode("utf-8", "replace")
    return (proc.returncode, out, err)


def quote_arg(a: str) -> str:
    if re.search(r"[\s&()]", a):
        return '"' + a.replace('"', '\\"') + '"'
    return a


def fmt_argv(cmd) -> str:
    return " ".join(quote_arg(str(c)) for c in cmd)


# ─────────────────────────── 探测 ───────────────────────────
def _to_float(v, default=0.0):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    if f != f or f in (float("inf"), float("-inf")):
        return default
    return f


def parse_fps(text) -> float:
    """'25/1' / '299/12' / '25' → float（只采信 1..120）。"""
    if not text:
        return 0.0
    t = str(text).strip()
    if "/" in t:
        a, _, b = t.partition("/")
        x, y = _to_float(a), _to_float(b)
        if y > 0:
            f = x / y
            return f if 1.0 <= f <= 120.0 else 0.0
        return 0.0
    f = _to_float(t)
    return f if 1.0 <= f <= 120.0 else 0.0


def norm_sar(text) -> str:
    t = (text or "").strip()
    if t in ("", "N/A", "0:1", "0/1", "1/1"):
        return "1:1"
    return t.replace("/", ":")


def scan_packets(ffprobe, path):
    """逐包扫描 DTS：返回每路的跨度/帧间隔与异常计数。"""
    rc, out, err = run([
        ffprobe, "-v", "error",
        "-show_entries", "packet=stream_index,dts_time",
        "-of", "csv=p=0", path,
    ])
    streams = {}
    if rc != 0 or not out.strip():
        return streams

    for line in out.splitlines():
        parts = line.strip().split(",")
        if len(parts) < 2:
            continue
        try:
            idx = int(parts[0])
        except ValueError:
            continue
        dts = _to_float(parts[1], None)
        if dts is None:
            continue
        st = streams.get(idx)
        if st is None:
            st = {"first": dts, "last": dts, "prev": None, "count": 0,
                  "dup": 0, "back": 0, "max_gap": 0.0}
            streams[idx] = st
        else:
            delta = dts - st["last"]
            if delta <= 0:
                if delta == 0:
                    st["dup"] += 1
                else:
                    st["back"] += 1
            elif delta > st["max_gap"]:
                st["max_gap"] = delta
        st["prev"] = st["last"]
        st["last"] = dts
        st["count"] += 1
    return streams


def probe_media(ffprobe, path):
    """返回该文件的视频/音频参数、时长与时间戳异常。"""
    rc, out, err = run([
        ffprobe, "-v", "error",
        "-show_streams", "-show_format", "-of", "json", path,
    ])
    if rc != 0:
        raise RuntimeError("ffprobe 读取失败: %s\n%s" % (path, (err or out).strip()[:400]))
    try:
        data = json.loads(out or "{}")
    except json.JSONDecodeError:
        raise RuntimeError("ffprobe 输出无法解析: %s" % path)

    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not video:
        raise RuntimeError("没有视频流: %s" % path)

    w = int(video.get("width") or 0)
    h = int(video.get("height") or 0)
    if w <= 0 or h <= 0:
        raise RuntimeError("读不到画面尺寸: %s" % path)

    fps = parse_fps(video.get("avg_frame_rate")) or parse_fps(video.get("r_frame_rate"))

    pk = scan_packets(ffprobe, path)
    vpk = pk.get(0)
    apk = pk.get(1)

    # 视频时长：优先容器时长（但要和包跨度接近），否则用包跨度 + 一帧
    container_dur = _to_float(fmt.get("duration"))
    vdur = 0.0
    if vpk and vpk["count"] >= 2:
        span = vpk["last"] - vpk["first"]
        frame = vpk["last"] - (vpk["prev"] if vpk["prev"] is not None else vpk["last"])
        if frame <= 0:
            frame = (span / max(1, vpk["count"] - 1))
        vdur = span + frame
    if container_dur > 0 and (vdur <= 0 or abs(container_dur - vdur) <= max(2.0, vdur * 0.05)):
        dur = max(container_dur, vdur)
    elif vdur > 0:
        dur = vdur
    else:
        dur = container_dur
    if dur <= 0:
        raise RuntimeError("读不到时长: %s" % path)

    ts_issues = []
    if vpk:
        if vpk["dup"] or vpk["back"]:
            ts_issues.append("视频 DTS 重复 %d / 倒退 %d" % (vpk["dup"], vpk["back"]))
        if vpk["max_gap"] > 1.0:
            ts_issues.append("视频最大帧间隔 %.2fs" % vpk["max_gap"])
    if apk:
        if apk["dup"] or apk["back"]:
            ts_issues.append("音频 DTS 重复 %d / 倒退 %d" % (apk["dup"], apk["back"]))
        if apk["max_gap"] > 1.0:
            ts_issues.append("音频最大包间隔 %.2fs" % apk["max_gap"])

    return {
        "path": path,
        "width": w,
        "height": h,
        "ratio": w / float(h),
        "codec": (video.get("codec_name") or "").lower(),
        "profile": video.get("profile") or "",
        "level": str(video.get("level") or ""),
        "pix_fmt": video.get("pix_fmt") or "",
        "sar": norm_sar(video.get("sample_aspect_ratio")),
        "fps": fps,
        "duration": dur,
        "has_audio": bool(audio),
        "audio_codec": (audio.get("codec_name") or "").lower() if audio else "",
        "audio_rate": int(_to_float(audio.get("sample_rate"))) if audio else 0,
        "audio_channels": int(_to_float(audio.get("channels"))) if audio else 0,
        "size": int(_to_float(fmt.get("size"))),
        "ts_issues": ts_issues,
        "max_gap": max(vpk["max_gap"] if vpk else 0.0, apk["max_gap"] if apk else 0.0),
        "video_span": (vpk["last"] - vpk["first"]) if vpk else 0.0,
    }


# ─────────────────────────── list.txt 与选片 ───────────────────────────
def _read_text_any(path):
    """读文本：先 UTF-8（含 BOM），失败再按系统 ANSI 代码页（老 txt 常见 GBK）。"""
    for enc in ("utf-8-sig", "utf-8"):
        try:
            with open(path, "r", encoding=enc, errors="strict") as fh:
                return fh.read(), enc
        except (UnicodeDecodeError, LookupError):
            continue
    try:
        enc = locale.getpreferredencoding(False) or "gbk"
        with open(path, "r", encoding=enc, errors="strict") as fh:
            return fh.read(), enc
    except (UnicodeDecodeError, LookupError):
        with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
            return fh.read(), "utf-8(replace)"


def _unquote_list_value(value):
    """去掉 ffmpeg concat 列表里的引号，并把 '…'\\''…' 这种转义还原成单引号。"""
    v = value.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        quote = v[0]
        inner = v[1:-1]
        if quote == "'":
            # ffmpeg 单引号内表示单引号的写法：'a'\''b'
            inner = inner.replace("'\\''", "'")
        else:
            inner = inner.replace('\\"', '"').replace("\\\\", "\\")
        return inner.strip()
    return v


LIST_IGNORE_PREFIXES = ("duration ", "inpoint ", "outpoint ", "stream ", "option ", "size ")


def read_list_file(path, log=None):
    """读 list.txt。两种写法都认，且**优先按 ffmpeg concat 写法**解析：

    1) ffmpeg concat demuxer 格式（`ffmpeg -f concat -i list.txt` 直接能吃）：
           file '录制-<房间号>-<日期>-<时间>-<序号>-<标题>.flv'
           file 'a'\''b.flv'          ← 文件名里有单引号时的转义写法
           duration 123.456
           # 注释
       `ffconcat version 1.0` / `duration` / `inpoint` / `outpoint` 等行自动忽略。
    2) 老写法：一行一个文件名或完整路径（可带引号）。

    相对路径按该文件所在目录解析（与 ffmpeg concat 的规则一致）。"""
    text, enc = _read_text_any(path)
    base = os.path.dirname(os.path.abspath(path))
    entries = []
    ffmpeg_style = 0
    for raw in text.splitlines():
        line = raw.strip().lstrip("\ufeff").strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith("ffconcat version"):
            continue
        if line.startswith("#") or low.startswith(LIST_IGNORE_PREFIXES):
            continue
        m = re.match(r"^(file|movie)\s+(.+)$", line, re.IGNORECASE)
        if m:
            ffmpeg_style += 1
            line = _unquote_list_value(m.group(2))
        else:
            line = _unquote_list_value(line)
        if not line:
            continue
        if not os.path.isabs(line):
            line = os.path.join(base, line)
        entries.append(os.path.normpath(line))

    if log is not None and entries:
        style = "ffmpeg concat 格式" if ffmpeg_style else "单行路径格式"
        if ffmpeg_style and ffmpeg_style != len(entries):
            style += "，另有 %d 行按普通路径处理" % (len(entries) - ffmpeg_style)
        log.detail("list 条目: %d 条（%s，编码 %s）" % (len(entries), style, enc))
    return entries


def scan_dir(folder):
    out = []
    if not os.path.isdir(folder):
        return out
    for name in sorted(os.listdir(folder)):
        full = os.path.join(folder, name)
        if not os.path.isfile(full):
            continue
        if os.path.splitext(name)[1].lower() not in VIDEO_EXTS:
            continue
        stem = os.path.splitext(name)[0]
        if any(stem.endswith(sfx) for sfx in PRODUCED_SUFFIXES):
            continue
        out.append(os.path.normpath(full))
    return out


def sidecar(path, ext):
    return os.path.splitext(path)[0] + ext


def xml_start_time(info):
    """从录播姬 XML 的 BililiveRecorderRecordInfo 里取开始时间。"""
    raw = (info.get("start_time") or "").strip()
    if not raw:
        return None
    # 录播姬会写 7 位小数（.1000000），Python 的 %f 只认 1..6 位，先截到 6 位
    text = re.sub(r"(\.\d{7,})", lambda m: m.group(1)[:7], raw)
    text = re.sub(r"(\.\d{7})$", lambda m: m.group(1)[:7], text)
    text = text.replace("+08:00", "+0800").replace("Z", "+0000")
    for pat in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return _dt.datetime.strptime(text, pat)
        except ValueError:
            continue
    # 兜底：干掉小数部分再试一次
    stripped = re.sub(r"\.\d+", "", raw).replace("+08:00", "+0800").replace("Z", "+0000")
    for pat in ("%Y-%m-%dT%H:%M:%S%z",):
        try:
            return _dt.datetime.strptime(stripped, pat)
        except ValueError:
            continue
    return None


def parse_danmaku_xml(path):
    """返回 (info dict, [{'p': [fields], 'text': str, 'user': str}, ...], [sc dict])。"""
    tree = ET.parse(path)
    root = tree.getroot()
    info = {}
    node = root.find("BililiveRecorderRecordInfo")
    if node is not None:
        info = dict(node.attrib)

    events = []
    for d in root.iter("d"):
        p = d.get("p") or ""
        fields = p.split(",")
        if len(fields) < 4:
            continue
        t = _to_float(fields[0], None)
        if t is None or t < 0:
            continue
        while len(fields) < 8:
            fields.append("0")
        events.append({
            "t": t,
            "p": fields,
            "text": d.text or "",
            "user": d.get("user", ""),
        })

    extras = []
    for tag in ("sc", "gift", "guard"):
        for node in root.iter(tag):
            d = dict(node.attrib)
            d["_tag"] = tag
            d["_text"] = node.text or ""
            extras.append(d)
    return info, events, extras


def _local_tz():
    """本机时区（Windows 上 astimezone() 给的是固定偏移，够用）。"""
    return _dt.datetime.now().astimezone().tzinfo or _dt.timezone.utc


def _as_aware(value):
    """把 naive datetime 补成本机时区，避免和带时区的 XML 时间比较时崩掉。"""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=_local_tz())
    return value


def _iso_local(value):
    """输出带实际时区偏移的 ISO 时间（录播姬 XML 用 +08:00 这种写法）。"""
    off = value.utcoffset() if value.tzinfo else None
    total = int(off.total_seconds()) if off is not None else 0
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    return "%s%s%02d:%02d" % (value.strftime("%Y-%m-%dT%H:%M:%S.%f"), sign,
                              total // 3600, (total % 3600) // 60)


def collect(list_paths, log):
    """按 list 收集分片，探测并补上开始时间。"""
    segments = []
    seen = set()
    for p in list_paths:
        key = os.path.normcase(os.path.abspath(p))
        if key in seen:
            log.warn("list 里重复出现，已去重: %s" % os.path.basename(p))
            continue
        seen.add(key)
        if not os.path.isfile(p):
            raise RuntimeError("list 里的文件不存在: %s" % p)
        if os.path.splitext(p)[1].lower() not in VIDEO_EXTS:
            raise RuntimeError("不是支持的视频文件: %s" % p)

        seg = probe_media(FFPROBE, p)
        seg["stem"] = os.path.splitext(os.path.basename(p))[0]
        seg["xml"] = sidecar(p, ".xml")
        if not os.path.isfile(seg["xml"]):
            seg["xml"] = None

        start = None
        if seg["xml"]:
            try:
                info, events, extras = parse_danmaku_xml(seg["xml"])
                start = xml_start_time(info)
                seg["xml_info"] = info
                seg["events"] = events
                seg["extras"] = extras
            except Exception as exc:
                log.warn("弹幕 XML 解析失败，按无弹幕处理: %s（%s）" % (os.path.basename(seg["xml"]), exc))
                seg["xml"] = None
        if "events" not in seg:
            seg["events"] = []
            seg["extras"] = []
            seg["xml_info"] = {}

        if start is None:
            # 没有 XML（或 XML 里没有 RecordInfo）时用文件修改时间兜底：
            # 补成本机时区，否则会和 XML 里带 +08:00 的时间混排比较时报
            # "can't compare offset-naive and offset-aware datetimes"。
            try:
                start = _dt.datetime.fromtimestamp(os.path.getmtime(p), _local_tz())
            except OSError:
                start = _dt.datetime(1970, 1, 1, tzinfo=_dt.timezone.utc)
            seg["start_fallback"] = True
        else:
            seg["start_fallback"] = False
        seg["start"] = _as_aware(start)
        segments.append(seg)

    # 开始时间相同时用文件名兜底，保证顺序稳定（5.1 的 Sort-Object 不保证稳定，Python 的 sort 是稳定的）
    segments.sort(key=lambda s: (s["start"], os.path.normcase(s["path"])))
    return segments


# ─────────────────────────── 画布与分组 ───────────────────────────
def _max_resolution_segment(members):
    """同比例的一批分片里分辨率最大的那份（宽高都更大的那份优先，平面积相同取更宽的）。"""
    return max(members, key=lambda s: (s["width"] * s["height"], s["width"]))


def _ratio_groups(segments):
    """按宽高比（RATIO_TOL 容差）分组。

    返回 [(代表比例, 成员列表, 成员里分辨率最大那段), ...]，组按分辨率面积降序。
    同比例不同分辨率（1600x1280 / 1280x1024）算同一组——比例相同就能直接缩放，
    不需要补黑边。
    """
    groups = []
    for s in segments:
        for g in groups:
            if abs(s["ratio"] - g["ratio"]) / g["ratio"] <= RATIO_TOL:
                g["members"].append(s)
                break
        else:
            groups.append({"ratio": s["ratio"], "members": [s]})
    out = []
    for g in groups:
        ref = _max_resolution_segment(g["members"])
        out.append((ref["ratio"], g["members"], ref))
    out.sort(key=lambda t: t[2]["width"] * t[2]["height"], reverse=True)
    return out


def derive_canvas(segments, ratio, size_override, log):
    """定成片画布：**比例按 list 内容自适应，像素取该比例里最大的那份**。

    规则（用户 2026-11 明确要求）：
      * list 里全是 9:16 竖屏  → 成片就是 9:16，直接合并，不补黑边；
      * list 里全是 1.25:1 PK → 成片就是 1.25:1，直接合并；
      * 两种混在一起          → 成片取 1.25:1，9:16 段等比缩放填满高度、左右补黑边。
    像素一律取「该比例那批分片里分辨率最大的那一份」，低分辨率的同比例分片
    直接缩放到这个尺寸（不写死 1600x1280，720p 场次自然落到 1280x1024）。
    """
    if size_override:
        w, h = size_override
        log.detail("画布: %dx%d（--size 指定）" % (w, h))
        return {"width": w, "height": h, "ratio": w / float(h), "source": "--size"}

    groups = _ratio_groups(segments)

    def _canvas_from(ref, source):
        w, h = even(ref["width"]), even(ref["height"])
        return {"width": w, "height": h, "ratio": w / float(h), "source": source}

    def _describe(members, ref):
        return "%d 段，最大 %dx%d" % (len(members), ref["width"], ref["height"])

    # ---- 显式 --ratio：只认这个比例，像素取匹配段里最大的那份 ----
    if ratio is not None:
        for rep, members, ref in groups:
            if abs(rep - ratio) / ratio <= RATIO_TOL:
                log.detail("画布: %dx%d（--ratio 指定 %s：%s 段里最大的一份）"
                           % (even(ref["width"]), even(ref["height"]),
                              fmt_ratio(ratio), _describe(members, ref)))
                return _canvas_from(ref, "--ratio")
        # 一份同比例的分片都没有：按面积最大那段的高度反推宽度
        biggest = max(segments, key=lambda s: s["width"] * s["height"])
        h = even(biggest["height"])
        w = even(round(h * ratio))
        log.warn("list 里没有 %s 比例的分片，按面积最大那段（%dx%d）的高度反推画布"
                 % (fmt_ratio(ratio), biggest["width"], biggest["height"]))
        log.detail("画布: %dx%d（由 %dx%d 反推）" % (w, h, biggest["width"], biggest["height"]))
        return {"width": w, "height": h, "ratio": w / float(h), "source": "反推"}

    # ---- 自动：按 list 内容决定 ----
    if len(groups) == 1:
        rep, members, ref = groups[0]
        log.detail("画布: %dx%d（list 里全是 %s：%s，直接合并、不补黑边）"
                   % (even(ref["width"]), even(ref["height"]), fmt_ratio(rep),
                      _describe(members, ref)))
        return _canvas_from(ref, "同比例直合")

    # 多比例混排：优先 PK 的 1.25:1；没有 PK 就取最宽的那组（竖屏内容补左右黑边）
    picked = None
    for g in groups:
        if abs(g[0] - PK_RATIO) / PK_RATIO <= RATIO_TOL:
            picked = g
            break
    if picked is None:
        picked = max(groups, key=lambda t: t[0])
        log.warn("list 里没有 %s 比例的 PK 分片，取最宽的 %s 作为成片画布"
                 % (fmt_ratio(PK_RATIO), fmt_ratio(picked[0])))
    rep, members, ref = picked
    others = [fmt_ratio(g[0]) for g in groups if g is not picked]
    log.detail("画布: %dx%d（list 里混有 %s；取 %s 为成片画布，%s 段缩放后补黑边）"
               % (even(ref["width"]), even(ref["height"]),
                  " + ".join([fmt_ratio(rep)] + others), fmt_ratio(rep),
                  " / ".join(others)))
    log.detail("           %s 段里最大的一份：%dx%d" % (fmt_ratio(rep), ref["width"], ref["height"]))
    return _canvas_from(ref, "混排取 PK")


def derive_fps(segments, canvas, fps_override):
    if fps_override and fps_override > 0:
        return fps_override
    base = [s for s in segments
            if s["width"] == canvas["width"] and s["height"] == canvas["height"] and s["fps"] > 0]
    pool = base or [s for s in segments if s["fps"] > 0]
    if not pool:
        return 25.0
    weights = {}
    for s in pool:
        key = round(s["fps"], 3)
        weights[key] = weights.get(key, 0.0) + s["duration"]
    return max(weights.items(), key=lambda kv: kv[1])[0]


def copy_signature(seg):
    return (seg["codec"], seg["profile"], seg["level"], seg["pix_fmt"], seg["sar"],
            seg["width"], seg["height"])


def plan_segments(segments, canvas, fps, copy_mode, gap_mode, log):
    """决定每段是 copy 还是 reencode。"""
    target_sig = None
    same_canvas = [s for s in segments
                   if s["width"] == canvas["width"] and s["height"] == canvas["height"]]
    if same_canvas:
        # 以「时长最长」的同画布段作为参照，它的编码参数决定能否 copy
        ref = max(same_canvas, key=lambda s: s["duration"])
        target_sig = copy_signature(ref)

    plan = []
    any_copy = False
    any_encode = False
    for s in segments:
        fps_ok = abs(s["fps"] - fps) <= max(0.05, fps * FPS_TOL) if s["fps"] > 0 else False
        eligible = (
            copy_mode != "never"
            and target_sig is not None
            and copy_signature(s) == target_sig
            and fps_ok
            and not s["ts_issues"]
        )
        if copy_mode == "always" and target_sig is not None and copy_signature(s) == target_sig:
            eligible = True
        if eligible:
            any_copy = True
            plan.append({"seg": s, "mode": "copy"})
        else:
            any_encode = True
            plan.append({"seg": s, "mode": "encode"})

    # 混合拼接（部分流拷贝 + 部分重编码）会产生**边界时间戳重复**：
    # 重编码段的视频从 0 开始，流拷贝段却保留源里的起始偏移（实测 0.044s），
    # concat 按声明的时长平移后两段在交界处撞出同一个 DTS（实测 375 帧里 1 处 d=0），
    # 平台会当成「时间戳跳变」拒收。原计划是混合失败再整体重编码重试，
    # 但那要多花一整个重编码周期的冤枉时间 —— 直接一开始就不混。
    if any_copy and any_encode:
        if copy_mode == "always":
            log.warn("--copy always 与本目标画布冲突：部分分片必须重编码，已改为整体重编码")
        log.detail("检测到画幅/编码不一致：为保证时间戳干净，整体重编码（不做混合拼接）")
        for item in plan:
            item["mode"] = "encode"
        any_copy, any_encode = False, True

    if gap_mode == "fill":
        # 补空档的黑屏段必须与其它段编码参数一致；纯 copy 场景无法保证。
        has_gap = any(g[1] > 0.05 for g in compute_gaps(segments))
        if has_gap and any_copy:
            log.warn("--gap fill 需要插入黑屏段，为保证拼接兼容已改为整体重编码")
            for item in plan:
                item["mode"] = "encode"
            any_encode, any_copy = True, False

    return plan, (any_copy and any_encode)


def compute_gaps(segments):
    """返回 [(在 segments 中的下标, 与上一段之间的墙钟空档秒数), ...]。"""
    gaps = []
    for i, s in enumerate(segments):
        if i == 0:
            gaps.append((i, 0.0))
            continue
        prev = segments[i - 1]
        wall = (s["start"] - prev["start"]).total_seconds() - prev["duration"]
        if wall < 0:
            wall = 0.0
        gaps.append((i, wall))
    return gaps


# ─────────────────────────── 编码 ───────────────────────────
def encoder_args(encoder, quality):
    if encoder == "nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-b:v", "0",
                "-cq", str(quality), "-pix_fmt", "yuv420p"]
    return ["-c:v", "libx264", "-preset", "medium", "-crf", str(quality), "-pix_fmt", "yuv420p"]


def encode_part_copy(seg, dest, log):
    dur = seg["duration"]
    dur_text = "%.3f" % max(0.04, dur)
    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-y", "-v", "error",
           "-i", seg["path"],
           "-map", "0:v:0"]
    if seg["has_audio"]:
        cmd += ["-map", "0:a:0",
                "-c:v", "copy",
                "-af", "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                       "apad,atrim=duration=" + dur_text,
                "-c:a", "aac", "-b:a", "192k"]
    else:
        cmd += ["-c:v", "copy", "-an"]
    cmd += ["-avoid_negative_ts", "make_zero", "-f", "flv", dest]
    rc, out, err = run(cmd)
    if rc != 0:
        raise RuntimeError("复制分片失败（%s）:\n%s" % (os.path.basename(seg["path"]),
                                                   (err or out).strip()[-800:]))


def encode_part_reencode(seg, dest, canvas, fps, oargs, log, label="重编码"):
    W, H = canvas["width"], canvas["height"]
    dur_text = "%.3f" % max(0.04, seg["duration"])
    vf = (
        "setpts=PTS-STARTPTS,"
        "scale=%d:%d:force_original_aspect_ratio=decrease:force_divisible_by=2,"
        "pad=%d:%d:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,"
        "fps=%s,format=yuv420p"
    ) % (W, H, W, H, ("%g" % fps))
    af = ("asetpts=PTS-STARTPTS,"
          "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
          "apad,atrim=duration=" + dur_text)

    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-y", "-v", "error", "-i", seg["path"]]
    if not seg["has_audio"]:
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
    cmd += ["-map", "0:v:0"]
    cmd += ["-map", "0:a:0"] if seg["has_audio"] else ["-map", "1:a:0"]
    cmd += ["-vf", vf, "-af", af]
    cmd += oargs
    cmd += ["-c:a", "aac", "-b:a", "192k", "-f", "flv", dest]
    if not seg["has_audio"]:
        cmd.insert(cmd.index("-c:a"), "-shortest")
    rc, out, err = run(cmd)
    if rc != 0:
        raise RuntimeError("%s分片失败（%s）:\n%s" % (label, os.path.basename(seg["path"]),
                                                 (err or out).strip()[-800:]))


def encode_gap(dest, seconds, canvas, fps, oargs, log):
    W, H = canvas["width"], canvas["height"]
    dur_text = "%.3f" % max(0.04, seconds)
    vf = ("setsar=1,format=yuv420p")
    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-y", "-v", "error",
           "-f", "lavfi", "-i", "color=c=black:s=%dx%d:r=%s" % (W, H, ("%g" % fps)),
           "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
           "-t", dur_text,
           "-map", "0:v:0", "-map", "1:a:0",
           "-vf", vf,
           "-af", "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo",
           ]
    cmd += oargs
    cmd += ["-c:a", "aac", "-b:a", "192k", "-f", "flv", dest]
    rc, out, err = run(cmd)
    if rc != 0:
        raise RuntimeError("生成空档黑屏失败:\n%s" % (err or out).strip()[-800:])


def concat_parts(parts, dest, container, log):
    """用 concat demuxer 拼接。每段后面显式写 duration：
    concat 按上一条声明的时长决定下一条的时间偏移，而 FLV 容器时长是毫秒取整、
    可能正好等于最后一帧的 DTS，于是相邻两段在边界撞出重复 DTS
    （平台会以「时间戳跳变」拒收）。声明的时长取「最后一帧 DTS + 一帧间隔」就不会撞。"""
    tmp_list = os.path.join(os.path.dirname(dest), "concat_list.txt")
    lines = []
    for p in parts:
        lines.append("file '" + p.replace("'", "'\\''") + "'")
        dur = _part_concat_duration(p)
        if dur > 0:
            lines.append("duration %.6f" % dur)
    with open(tmp_list, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")
    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-y", "-v", "error",
           "-f", "concat", "-safe", "0", "-i", tmp_list,
           "-c", "copy"]
    if container == "mp4":
        cmd += ["-movflags", "+faststart", "-f", "mp4"]
    else:
        cmd += ["-f", "flv"]
    cmd += [dest]
    rc, out, err = run(cmd)
    try:
        os.remove(tmp_list)
    except OSError:
        pass
    if rc != 0:
        raise RuntimeError("拼接失败:\n%s" % (err or out).strip()[-1200:])


def _part_concat_duration(path):
    """给 concat 列表用的段时长。

    concat demuxer 用上一条声明的「时长」决定下一条的时间偏移。两处坑：
    1) 容器时长是毫秒取整，可能正好等于最后一帧的 DTS，边界会撞出重复 DTS；
    2) AAC 一帧 1024 采样 ≈ 21.3ms，atrim=duration=5.000 的音频实际会到 5.013，
       若按视频时长声明 5.000，下一段音频的起点就落在上一段音频中间 → DTS 倒退。
    所以取「所有流里最晚的结束时间 + 一帧余量」，保证严格超过任何一条流。
    """
    pk = scan_packets(FFPROBE, path)
    if not pk:
        return measure_duration(path)
    latest = 0.0
    for st in pk.values():
        if st["count"] < 1:
            continue
        if st["count"] >= 2:
            step = (st["last"] - st["first"]) / max(1, st["count"] - 1)
        else:
            step = 0.04
        # 一帧余量；AAC 帧约 21ms，视觉帧约 40ms，都覆盖得住
        latest = max(latest, st["last"] + step)
    if latest <= 0:
        return measure_duration(path)
    return latest + 0.002


def measure_duration(path):
    rc, out, err = run([FFPROBE, "-v", "error", "-show_entries", "format=duration",
                        "-of", "csv=p=0", path])
    if rc == 0:
        d = _to_float((out or "").strip().splitlines()[0] if out.strip() else 0)
        if d > 0:
            return d
    pk = scan_packets(FFPROBE, path)
    spans = []
    for st in pk.values():
        if st["count"] >= 2:
            spans.append(st["last"] - st["first"])
    return max(spans) if spans else 0.0


# ─────────────────────────── 弹幕合并 ───────────────────────────
def merge_danmaku(segments, offsets, merged_start, out_path, log):
    """把各段 XML 弹幕按合并时间轴平移合并成一份新 XML。"""
    kept = []
    dropped_over = 0
    dropped_gap = 0
    extras_out = []

    for seg, off in zip(segments, offsets):
        dur = seg["duration"]
        for ev in seg.get("events") or []:
            t = ev["t"]
            if t > dur + 1.0:
                dropped_over += 1
                continue
            new_t = off + t
            fields = list(ev["p"])
            fields[0] = "%.3f" % new_t
            abs_ms = int(round((merged_start.timestamp() + new_t) * 1000))
            fields[4] = str(abs_ms)
            kept.append({"t": new_t, "p": fields, "text": ev["text"], "user": ev["user"]})
        for ex in seg.get("extras") or []:
            e = dict(ex)
            try:
                ts = float(e.get("ts") or 0)
            except (TypeError, ValueError):
                ts = 0.0
            if ts > dur + 1.0:
                dropped_over += 1
                continue
            e["ts"] = "%.3f" % (off + ts)
            extras_out.append(e)

    kept.sort(key=lambda e: e["t"])

    root = ET.Element("i")
    for tag, text in (("chatserver", "chat.bilibili.com"), ("chatid", "0"),
                      ("mission", "0"), ("maxlimit", "1000"), ("state", "0"),
                      ("real_name", "0"), ("source", "0")):
        ET.SubElement(root, tag).text = text
    ET.SubElement(root, "BililiveRecorder", {"version": "2.18.0"})

    first_info = segments[0].get("xml_info") or {}
    info_attrs = {
        "roomid": first_info.get("roomid", "0"),
        "shortid": first_info.get("shortid", "0"),
        "name": first_info.get("name", ""),
        "title": first_info.get("title", ""),
        "start_time": _iso_local(merged_start),
    }
    ET.SubElement(root, "BililiveRecorderRecordInfo", info_attrs)
    ET.SubElement(root, "MergeInfo", {
        "merged_at": _iso_local(_dt.datetime.now().astimezone()),
        "segments": str(len(segments)),
        "dropped_over_range": str(dropped_over),
    })

    for ev in kept:
        node = ET.SubElement(root, "d", {"p": ",".join(ev["p"]), "user": ev["user"]})
        node.text = ev["text"]
    for ex in extras_out:
        tag = ex.pop("_tag", "sc")
        text = ex.pop("_text", "")
        node = ET.SubElement(root, tag, {k: str(v) for k, v in ex.items() if not k.startswith("_")})
        node.text = text

    tree = ET.ElementTree(root)
    try:
        ET.indent(tree, space="  ")
    except AttributeError:
        pass
    tmp = out_path + ".tmp"
    tree.write(tmp, encoding="utf-8", xml_declaration=True)
    os.replace(tmp, out_path)

    log.detail("弹幕合并: 保留 %d 条，超界丢弃 %d 条%s"
               % (len(kept), dropped_over,
                  (", SC/礼物 %d 条" % len(extras_out)) if extras_out else ""))
    return {"kept": len(kept), "dropped": dropped_over, "extras": len(extras_out)}


# ─────────────────────────── 自检 ───────────────────────────
def check_decode(ffmpeg, path):
    """全片解码，返回真实错误行（过滤掉源素材自带的既有告警）。"""
    rc, out, err = run([ffmpeg, "-hide_banner", "-nostdin", "-v", "error",
                        "-i", path, "-f", "null", "-"], timeout=7200)
    bad = []
    for line in (err or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if any(p.search(line) for p in BENIGN_ERR):
            continue
        bad.append(line)
    return rc, bad


def check_timestamps(path):
    pk = scan_packets(FFPROBE, path)
    issues = []
    for idx, st in sorted(pk.items()):
        if st["dup"] or st["back"]:
            issues.append("流 #%d DTS 重复 %d / 倒退 %d" % (idx, st["dup"], st["back"]))
        if st["max_gap"] > 1.0:
            issues.append("流 #%d 最大间隔 %.2fs" % (idx, st["max_gap"]))
    av_drift = 0.0
    if 0 in pk and 1 in pk:
        v_end = pk[0]["last"]
        a_end = pk[1]["last"]
        av_drift = abs(v_end - a_end)
    return issues, av_drift


def check_letterbox(ffmpeg, path, times):
    """在指定时间点用 cropdetect 看非黑内容边界。"""
    results = []
    for t in times:
        if t is None or t < 0:
            continue
        rc, out, err = run([ffmpeg, "-hide_banner", "-nostdin", "-v", "info",
                            "-ss", "%.2f" % t, "-i", path, "-frames:v", "20",
                            "-vf", "cropdetect=24:2:0", "-f", "null", "-"])
        text = (err or "") + (out or "")
        found = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", text)
        if found:
            w, h, x, y = (int(v) for v in found[-1])
            results.append({"t": t, "w": w, "h": h, "x": x, "y": y})
        else:
            results.append({"t": t, "w": None, "h": None, "x": None, "y": None})
    return results


# ─────────────────────────── 主流程 ───────────────────────────
def print_list(segments, canvas, log, show_delete=False):
    log.head("待合并分片（按开始时间排序）")
    log("   %-3s %-19s %10s %12s %6s %8s %7s" %
        ("#", "开始时间", "时长", "画布", "比例", "弹幕", "大小"))
    for i, s in enumerate(segments, 1):
        ratio = s["width"] / float(s["height"])
        mark = ""
        if canvas and s["width"] == canvas["width"] and s["height"] == canvas["height"]:
            mark = " *"
        log("   %-3d %-19s %10s %12s %6.3f %8d %7s%s" % (
            i,
            s["start"].strftime("%Y-%m-%d %H:%M:%S"),
            fmt_dur(s["duration"]),
            "%dx%d" % (s["width"], s["height"]),
            ratio,
            len(s.get("events") or []),
            fmt_size(s["size"]),
            mark,
        ))
    total = sum(s["duration"] for s in segments)
    log("   合计 %d 段，%s%s" % (len(segments), fmt_dur(total),
                                "（* = 与目标画布一致，可流拷贝）" if canvas else ""))


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="merge_recordings.py",
        description="合并 B站录播分片（异形画幅自动补黑边）并合并弹幕 XML",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""示例:
  python merge_recordings.py --list                      # 扫当前工作目录
  python merge_recordings.py --list --dir "D:\\录播\\B"
  python merge_recordings.py list.txt --list             # 按 list 列清单
  python merge_recordings.py list.txt --dry-run
  python merge_recordings.py list.txt
  python merge_recordings.py list.txt --delete-mode keep --copy never

list 文件兼容 ffmpeg concat 写法（file 'xxx.flv' / duration …，可直接给
「ffmpeg -f concat -i list.txt」用），也兼容一行一个文件名或完整路径。
""")
    ap.add_argument("listfile", nargs="?",
                    help="list 文件路径：兼容 ffmpeg concat 写法（file 'xxx.flv'）与每行一个路径")
    ap.add_argument("--list", action="store_true", help="只列出候选清单与计划，不做任何改动")
    ap.add_argument("--dir", default=None,
                    help="扫描目录（没给 list 文件时用；默认当前工作目录）；也用作删除安全边界")
    ap.add_argument("--ratio", default="auto",
                    help="目标宽高比，默认 auto（按 list 内容定：全是 9:16 就出 9:16、"
                         "全是 PK 就出 1.25:1、两者混排出 1.25:1）；也可写 5:4 / 1.25")
    ap.add_argument("--size", default=None,
                    help="强制输出像素尺寸，如 1600x1280（默认取该比例里最大的那份分片）")
    ap.add_argument("--fps", type=float, default=0.0, help="强制输出帧率（默认取本场多数分片的帧率）")
    ap.add_argument("--quality", type=int, default=19, help="重编码质量：NVENC 用 -cq / x264 用 -crf（默认 19）")
    ap.add_argument("--encoder", default="auto", choices=["auto", "nvenc", "x264"], help="视频编码器")
    ap.add_argument("--copy", default="auto", choices=["auto", "always", "never"],
                    help="auto=同画布同参数才流拷贝（默认）；always/never 强制")
    ap.add_argument("--gap", default="drop", choices=["drop", "fill"],
                    help="drop=丢弃空档紧接拼接（默认）；fill=补黑屏+静音")
    ap.add_argument("--max-gap", type=float, default=60.0, help="--gap fill 时只补小于该秒数的空档")
    ap.add_argument("--danmaku", default="auto", choices=["auto", "xml", "none"],
                    help="auto/xml=输出合并后的 XML（默认）；none=不产出弹幕")
    ap.add_argument("--delete-mode", default="delete", choices=["delete", "move", "keep"],
                    help="delete=合并成功后删除源分片（默认）；move=移到 _已合并/；keep=不动")
    ap.add_argument("--out-dir", default=None, help="输出目录（默认与 list 文件同目录）")
    ap.add_argument("--out", default=None, help="输出文件的完整路径（覆盖默认命名）")
    ap.add_argument("--work-dir", default=None, help="中间分片目录（默认 %%TEMP%%/merge_<guid>）")
    ap.add_argument("--keep-parts", action="store_true", help="保留中间分片（调试用）")
    ap.add_argument("--ffmpeg-path", default=FFMPEG_DEFAULT)
    ap.add_argument("--ffprobe-path", default=FFPROBE_DEFAULT)
    ap.add_argument("--log-dir", default=None, help="日志目录（默认脚本目录/logs）")
    ap.add_argument("--no-log", action="store_true", help="不写日志文件")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划与命令，不动任何文件")
    ap.add_argument("--yes", action="store_true", help="跳过交互确认")
    ap.add_argument("--skip-missing", action="store_true", help="list 里缺失的文件跳过而不中止")
    ap.add_argument("--allow-merged", action="store_true", help="允许把历史合并产物再次合并（防自吞）")
    ap.add_argument("-q", "--quiet", action="store_true")
    args = ap.parse_args(argv)

    global FFMPEG, FFPROBE
    FFMPEG = args.ffmpeg_path
    FFPROBE = args.ffprobe_path

    script_dir = os.path.dirname(os.path.abspath(__file__))
    log_dir = args.log_dir or os.path.join(script_dir, "logs")
    log_path = None
    if not args.no_log and not args.dry_run:
        stamp = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        log_path = os.path.join(log_dir, "合并_%s.log" % stamp)
        if os.path.exists(log_path):
            log_path = os.path.join(log_dir, "合并_%s_2.log" % stamp)
    log = Log(log_path, quiet=args.quiet)

    try:
        return _main(args, log, script_dir, log_dir)
    finally:
        log.close()


def _resolve_encoder(args, log):
    if args.encoder != "auto":
        return args.encoder
    probe = ["-f", "lavfi", "-i", "color=c=black:s=320x240:d=0.1", "-c:v", "h264_nvenc", "-f", "null", "-"]
    rc, out, err = run([FFMPEG, "-hide_banner", "-v", "error"] + probe)
    if rc == 0:
        return "nvenc"
    log.warn("NVENC 不可用，改用 libx264")
    return "x264"


def _read_recorded_outputs(paths):
    """汇总若干份合并记录里登记过的产物文件名（归一成 basename、小写无关）。"""
    known = set()
    for path in paths:
        if not path or not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    for name in rec.get("outputs") or []:
                        known.add(os.path.normcase(os.path.basename(name)))
        except OSError:
            continue
    return known


def _main(args, log, script_dir, log_dir):
    # 合并记录跟运行日志放同一个目录（默认 脚本目录/logs，--log-dir 可改），
    # 和 ps1 的 run_stats.jsonl 一个归置方式。素材目录只放用户的视频/弹幕，不放工具状态。
    record_dir = os.path.abspath(log_dir)
    log.head("合并 B站录播分片")
    log.detail("目标比例 : %s" % ("按 list 内容自动（全竖屏出 9:16 / 全 PK 出 5:4 / 混排出 5:4）"
                                  if args.ratio in ("auto", "", None) else args.ratio))
    log.detail("空档处理 : %s" % ("丢弃（紧接拼接）" if args.gap == "drop" else "补黑屏+静音"))
    log.detail("弹幕     : %s" % ("输出合并 XML" if args.danmaku != "none" else "不处理"))
    log.detail("删除源   : %s" % {"delete": "合并成功后删除", "move": "移到 " + MOVED_DIRNAME,
                                  "keep": "不删除"}[args.delete_mode])
    if args.dry_run:
        log.detail("模式     : DryRun（只预览，不改动任何文件）")

    # ---- 收集输入 ----
    # 输入优先级：list 文件 > --dir > 当前工作目录。
    # list 文件无论是 ffmpeg concat 写法（file 'xxx.flv'）还是每行一个路径，都按同一套逻辑解析，
    # 与是否 --dry-run 无关（--list 也一样）。
    if args.listfile:
        if not os.path.isfile(args.listfile):
            log.err("找不到 list 文件: %s" % args.listfile)
            return 2
        paths = read_list_file(args.listfile, log)
        base_dir = os.path.dirname(os.path.abspath(args.listfile))
        log.detail("list 文件: %s" % os.path.abspath(args.listfile))
    else:
        # --list 没给 --dir 时，默认扫当前工作目录（不是脚本目录）
        base_dir = os.path.abspath(args.dir or os.getcwd())
        paths = scan_dir(base_dir)
        log.detail("扫描目录 : %s" % base_dir)

    if args.dir:
        base_dir = os.path.abspath(args.dir)
        log.detail("删除边界 : %s" % base_dir)

    if not paths:
        log.warn("没有待合并的分片（list 为空或目录里没有视频）")
        return 2

    # ---- 探测 ----
    missing = [p for p in paths if not os.path.isfile(p)]
    if missing:
        for m in missing:
            log.err("文件不存在: %s" % m)
        if not args.skip_missing:
            log.err("已中止（--skip-missing 可跳过缺失项）")
            return 2
        paths = [p for p in paths if os.path.isfile(p)]
        if not paths:
            return 2

    try:
        segments = collect(paths, log)
    except RuntimeError as exc:
        log.err(str(exc))
        return 2

    # ---- 自吞检测 ----
    # 记录跟日志放一起（脚本目录/logs，--log-dir 可改），和 run_stats.jsonl 同一个归置方式：
    # 产物目录是用户素材目录，不是本工具的私人状态存放点，绝不往里面丢文件。
    # 旧版把记录写在产物目录根下，这里兼容读一下旧位置，免得升级后防自吞闸门失效。
    out_dir_hint = os.path.abspath(args.out_dir or base_dir)
    record_path = os.path.join(record_dir, RECORD_NAME)
    legacy_record = os.path.join(out_dir_hint, RECORD_NAME)
    log.detail("合并记录 : %s" % record_path)
    if os.path.normcase(os.path.abspath(legacy_record)) != os.path.normcase(os.path.abspath(record_path)) \
            and os.path.isfile(legacy_record):
        log.warn("发现旧位置的合并记录（%s），已按新位置读取；建议把它移到 %s"
                 % (legacy_record, record_dir))
    known_outputs = _read_recorded_outputs([record_path, legacy_record])
    if known_outputs and not args.allow_merged:
        hits = [s for s in segments
                if os.path.normcase(os.path.basename(s["path"])) in known_outputs]
        if hits:
            for s in hits:
                log.err("这是历史合并产物: %s" % os.path.basename(s["path"]))
            log.err("疑似要把已合并的成品再拼一遍。确认无误请加 --allow-merged")
            return 2

    # ---- 画布 / 帧率 / 分组 ----
    try:
        ratio = parse_ratio(args.ratio)
        size_override = parse_size(args.size)
    except ValueError as exc:
        log.err(str(exc))
        return 2

    canvas = derive_canvas(segments, ratio, size_override, log)
    fps = derive_fps(segments, canvas, args.fps)
    log.detail("帧率     : %g" % fps)
    log.detail("输出画布 : %dx%d（比例 %s）"
               % (canvas["width"], canvas["height"],
                  fmt_ratio(canvas["width"] / float(canvas["height"]))))

    plan, mixed = plan_segments(segments, canvas, fps, args.copy, args.gap, log)
    n_copy = sum(1 for p in plan if p["mode"] == "copy")
    n_enc = len(plan) - n_copy
    log.detail("分片处理 : 流拷贝 %d 段，重编码 %d 段" % (n_copy, n_enc))

    if args.list:
        target_ratio = canvas["width"] / float(canvas["height"])
        print_list(segments, canvas, log)
        log.head("计划")
        for i, item in enumerate(plan, 1):
            s = item["seg"]
            if item["mode"] == "copy":
                how = "流拷贝"
            elif abs(s["ratio"] - target_ratio) / target_ratio <= RATIO_TOL:
                how = "缩放到 %dx%d" % (canvas["width"], canvas["height"])
            else:
                how = "重编码 %dx%d（补黑边）" % (canvas["width"], canvas["height"])
            log.detail("%2d. %s  %dx%d  %s  ->  %s"
                       % (i, s["stem"][:40], s["width"], s["height"],
                          fmt_dur(s["duration"]), how))
        return 0

    print_list(segments, canvas, log)

    # ---- 空档 ----
    gaps = compute_gaps(segments)
    if args.gap == "fill":
        filled = [(i, g) for i, g in gaps if 0.05 < g <= args.max_gap]
        skipped = [(i, g) for i, g in gaps if g > args.max_gap]
        for i, g in skipped:
            log.warn("第 %d 段前有 %.1fs 空档，超过 --max-gap，按丢弃处理" % (i + 1, g))
        if filled:
            log.detail("将插入 %d 段黑屏，共 %s" % (len(filled), fmt_dur(sum(g for _, g in filled))))

    # ---- 输出名 ----
    first = segments[0]
    stem = first["stem"]
    out_dir = os.path.abspath(args.out_dir or base_dir)
    ext = ".mp4" if args.ratio and False else ".flv"
    if args.out:
        out_path = os.path.abspath(args.out)
        out_dir = os.path.dirname(out_path)
        ext = os.path.splitext(out_path)[1].lower() or ".flv"
    else:
        ext = ".flv"
        out_path = os.path.join(out_dir, stem + ext)

    collide = os.path.normcase(out_path) in {os.path.normcase(os.path.abspath(s["path"])) for s in segments}
    if args.delete_mode == "keep" and os.path.exists(out_path):
        out_path = os.path.join(out_dir, stem + MERGED_SUFFIX + ext)
        log.detail("输出名: %s（原名已被占用，加 %s 后缀）" % (os.path.basename(out_path), MERGED_SUFFIX))
    elif collide and args.delete_mode == "move":
        pass  # move 模式会先把源移走，最终名可用
    log.detail("输出     : %s" % out_path)

    # ---- 删除安全校验 ----
    if args.delete_mode != "keep":
        bad = []
        for s in segments:
            p = os.path.normcase(os.path.abspath(s["path"]))
            root = os.path.normcase(os.path.abspath(base_dir)) + os.sep
            if not (p + os.sep).startswith(root) and os.path.dirname(p) + os.sep != root:
                bad.append(s["path"])
        if bad:
            for b in bad:
                log.err("拒绝删除：不在 %s 之下: %s" % (base_dir, b))
            log.err("--delete-mode %s 只允许删除 list 所在目录内的分片" % args.delete_mode)
            return 2

    # ---- DryRun ----
    if args.dry_run:
        target_ratio = canvas["width"] / float(canvas["height"])
        log.head("DryRun 预览")
        for i, item in enumerate(plan, 1):
            s = item["seg"]
            log.detail("%2d. %s" % (i, os.path.basename(s["path"])))
            if item["mode"] == "copy":
                how = "流拷贝（画布与编码参数一致）"
            elif abs(s["ratio"] - target_ratio) / target_ratio <= RATIO_TOL:
                how = "等比缩放到 %dx%d（比例相同，不补黑边）" % (canvas["width"], canvas["height"])
            else:
                how = "等比缩放填满高度、左右补黑边到 %dx%d" % (canvas["width"], canvas["height"])
            log.detail("    %dx%d %s -> %s" % (s["width"], s["height"], fmt_dur(s["duration"]), how))
        log("")
        log("   [DryRun] 将生成 %s" % out_path)
        if args.danmaku != "none":
            log("   [DryRun] 将生成 %s" % (os.path.splitext(out_path)[0] + ".xml"))
        if args.delete_mode == "delete":
            log("   [DryRun] 合并成功后删除以下 %d 个源文件:" % len(segments))
            for s in segments:
                log("        - %s" % s["path"])
                if s["xml"]:
                    log("        - %s" % s["xml"])
        elif args.delete_mode == "move":
            log("   [DryRun] 合并成功后把 %d 个源文件移到 %s"
                % (len(segments), os.path.join(base_dir, MOVED_DIRNAME)))
        log("")
        log("   下一步: python merge_recordings.py 选中.txt   （去掉 --dry-run）")
        return 0

    # ---- 交互确认 ----
    if args.delete_mode == "delete" and not args.yes and sys.stdin.isatty():
        log("")
        log("   即将合并 %d 段并【删除】它们（共 %s）。继续？[y/N] "
            % (len(segments), fmt_size(sum(s["size"] for s in segments))), )
        try:
            ans = input().strip().lower()
        except EOFError:
            ans = ""
        if ans not in ("y", "yes"):
            log("   已取消，未做任何改动")
            return 2

    # ---- 检查磁盘空间 ----
    need = sum(s["size"] for s in segments) * 1.2
    try:
        free = shutil.disk_usage(out_dir).free
        if free < need:
            log.err("输出目录空间不足：需要约 %s，可用 %s" % (fmt_size(need), fmt_size(free)))
            return 2
    except OSError:
        pass

    # ---- 编码 + 拼接 + 自检（混合模式失败会自动整体重编码重试一次）----
    encoder = _resolve_encoder(args, log)
    oargs = encoder_args(encoder, args.quality)
    log.detail("编码器   : %s (quality=%d)" % (encoder, args.quality))

    work_dir = args.work_dir or os.path.join(tempfile.gettempdir(),
                                             "merge_" + _dt.datetime.now().strftime("%Y%m%d%H%M%S") + "_"
                                             + os.urandom(3).hex())
    os.makedirs(work_dir, exist_ok=True)
    os.makedirs(out_dir, exist_ok=True)
    tmp_out = out_path + ".tmp"

    attempts = [("auto", plan)]
    try:
        result = None
        for attempt_no, (label, cur_plan) in enumerate(attempts, 1):
            log.head("生成中间分片（%s）" % ("自动" if label == "auto" else "整体重编码"))
            parts = []
            offsets = []
            acc = 0.0
            gap_map = {i: g for i, g in gaps}
            for i, item in enumerate(cur_plan):
                s = item["seg"]
                if args.gap == "fill" and i > 0 and 0.05 < gap_map.get(i, 0.0) <= args.max_gap:
                    gap_dest = os.path.join(work_dir, "gap_%03d.flv" % i)
                    encode_gap(gap_dest, gap_map[i], canvas, fps, oargs, log)
                    gd = measure_duration(gap_dest)
                    log.detail("插入黑屏 %s（第 %d 段前）" % (fmt_dur(gd), i + 1))
                    parts.append(gap_dest)
                    acc += gd
                dest = os.path.join(work_dir, "part_%03d.flv" % i)
                t0 = _dt.datetime.now()
                if item["mode"] == "copy":
                    encode_part_copy(s, dest, log)
                    tag = "流拷贝"
                else:
                    encode_part_reencode(s, dest, canvas, fps, oargs, log)
                    tag = "重编码"
                offsets.append(acc)
                d = measure_duration(dest)
                secs = (_dt.datetime.now() - t0).total_seconds()
                log.detail("%2d/%d %s %s -> %s（%.1fs，%.0fx）"
                           % (i + 1, len(cur_plan), tag,
                              os.path.basename(s["path"])[:36], fmt_dur(d), secs,
                              (s["duration"] / secs) if secs > 0 else 0))
                parts.append(dest)
                acc += d

            log.head("拼接（-c copy）")
            if os.path.exists(tmp_out):
                os.remove(tmp_out)
            concat_parts(parts, tmp_out, "flv", log)
            merged_dur = measure_duration(tmp_out)
            log.detail("合并时长 : %s（各段相加 %s）" % (fmt_dur(merged_dur), fmt_dur(acc)))

            log.head("自检")
            ok = True
            rc, bad = check_decode(FFMPEG, tmp_out)
            if bad:
                ok = False
                log.err("解码有 %d 条错误，例如：" % len(bad))
                for line in bad[:5]:
                    log.detail(line[:160])
                log.warn("（源素材自带的 SEI/缺失参考帧告警已过滤，这里只剩真实错误）")
            else:
                log.ok("全片解码无错误")

            ts_issues, av_drift = check_timestamps(tmp_out)
            if ts_issues:
                ok = False
                for it in ts_issues:
                    log.err("时间戳: %s" % it)
            else:
                log.ok("时间戳: DTS 单调、无重复/倒退/超 1s 空洞")

            if av_drift > 1.0:
                ok = False
                log.err("音画末尾相差 %.2fs（超过 1s）" % av_drift)
            else:
                log.ok("音画末尾相差 %.2fs" % av_drift)

            # 硬闸门：自检不过就到此为止 —— 绝不写入成品、绝不删除源文件。
            # （这里曾经只是「混合拼接时再重试一次」，一旦 mixed=False 就会
            #   带着失败的自检结果继续走写盘和删源，属严重缺陷，已改成无条件中止。）
            if not ok:
                log.err("自检未通过：不写入成品、不删除任何源文件")
                return 1

            result = {"duration": merged_dur, "offsets": offsets, "sum": acc}
            break

        if result is None:
            return 1

        # 画布/时长校验
        info = probe_media(FFPROBE, tmp_out)
        if (info["width"], info["height"]) != (canvas["width"], canvas["height"]):
            log.err("输出画布 %dx%d 与目标 %dx%d 不一致"
                    % (info["width"], info["height"], canvas["width"], canvas["height"]))
            return 1
        total_src = sum(s["duration"] for s in segments)
        filler = max(0.0, result["sum"] - total_src)
        if not (total_src - 1.5 <= info["duration"] <= total_src + 1.5 + filler):
            log.err("输出时长 %.2fs 与各段相加 %.2fs 偏差过大" % (info["duration"], total_src))
            return 1
        log.ok("画布 %dx%d、时长 %s" % (info["width"], info["height"], fmt_dur(info["duration"])))

        # 黑边抽查
        # 抽查每个「比例与目标不同」的段（最多 3 个），确认黑边位置对
        probe_times = []
        target_ratio = canvas["width"] / float(canvas["height"])
        for i, item in enumerate(plan):
            s = item["seg"]
            if abs(s["ratio"] - target_ratio) / target_ratio > RATIO_TOL:
                mid = result["offsets"][i] + max(1.0, s["duration"] / 2.0)
                if mid < result["duration"] - 0.5:
                    probe_times.append(round(mid, 2))
            if len(probe_times) >= 3:
                break
        boxes = check_letterbox(FFMPEG, tmp_out, probe_times)
        for box in boxes:
            if box["w"] is None:
                log.detail("黑边抽查 t=%.1fs: 场景过暗，cropdetect 无法判断（不影响结果）" % box["t"])
            else:
                log.detail("黑边抽查 t=%.1fs: 内容 %dx%d 偏移 (%d,%d)"
                           % (box["t"], box["w"], box["h"], box["x"], box["y"]))

        # ---- 弹幕 ----
        merged_start = segments[0]["start"]
        xml_out = os.path.splitext(out_path)[0] + ".xml"
        if args.danmaku != "none":
            log.head("合并弹幕")
            stats = merge_danmaku(segments, result["offsets"], merged_start,
                                  xml_out if not args.dry_run else xml_out + ".tmp", log)
            log.ok("已生成 %s（保留 %d 条）" % (os.path.basename(xml_out), stats["kept"]))
        else:
            log.skip("指定 --danmaku none，不产出弹幕文件")

        # ---- 落地 ----
        log.head("写入成品")
        if collide:
            # 输出名与最早那段同名：先原子替换，再删其余源
            os.replace(tmp_out, out_path)
            log.ok("已写入 %s（原子替换同名源分片）" % os.path.basename(out_path))
        else:
            if os.path.exists(out_path):
                os.remove(out_path)
            os.replace(tmp_out, out_path)
            log.ok("已写入 %s" % os.path.basename(out_path))

        # ---- 删除 / 移动源 ----
        deleted = []
        moved = []
        if args.delete_mode == "delete":
            log.head("清理源分片")
            # 成品本身必须排除：输出名可能正好等于「最早那段」的 stem，
            # 合并后的 XML 也可能与第 1 段的 XML 同名，绝不能被当成源文件删掉。
            keep = {os.path.normcase(os.path.abspath(out_path))}
            if args.danmaku != "none":
                keep.add(os.path.normcase(os.path.abspath(xml_out)))
            for s in segments:
                for target in [s["path"], s["xml"]]:
                    if not target:
                        continue
                    if os.path.normcase(os.path.abspath(target)) in keep:
                        continue
                    try:
                        os.remove(target)
                        deleted.append(target)
                        log.detail("已删除 %s" % target)
                    except OSError as exc:
                        log.warn("删除失败 %s: %s" % (target, exc))
        elif args.delete_mode == "move":
            log.head("移动源分片")
            moved_dir = os.path.join(base_dir, MOVED_DIRNAME)
            os.makedirs(moved_dir, exist_ok=True)
            keep = {os.path.normcase(os.path.abspath(out_path))}
            if args.danmaku != "none":
                keep.add(os.path.normcase(os.path.abspath(xml_out)))
            for s in segments:
                for target in [s["path"], s["xml"]]:
                    if not target or not os.path.exists(target):
                        continue
                    if os.path.normcase(os.path.abspath(target)) in keep:
                        continue
                    dest = os.path.join(moved_dir, os.path.basename(target))
                    try:
                        shutil.move(target, dest)
                        moved.append(dest)
                        log.detail("已移动 %s" % target)
                    except OSError as exc:
                        log.warn("移动失败 %s: %s" % (target, exc))
        else:
            log.skip("--delete-mode keep：保留全部源分片")

        # ---- 记录 ----
        try:
            os.makedirs(os.path.dirname(record_path) or ".", exist_ok=True)
            rec = {
                "time": _dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
                "output": out_path,
                "outputs": [out_path, xml_out],
                "canvas": "%dx%d" % (canvas["width"], canvas["height"]),
                "duration": round(info["duration"], 2),
                "sources": [s["path"] for s in segments],
                "deleted": deleted,
                "moved": moved,
            }
            with open(record_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError as exc:
            # 记录只用于防自吞，写不了不影响成品；但要说清楚写到哪里失败了
            log.warn("写合并记录失败（不影响成品）: %s" % exc)
            log.detail("记录位置: %s（可用 --log-dir 指到可写目录）" % record_path)

        # ---- 收尾 ----
        log.head("完成")
        log.ok("成品: %s" % out_path)
        if args.danmaku != "none":
            log.ok("弹幕: %s" % xml_out)
        if deleted:
            log.detail("已删除 %d 个源文件，释放 %s" % (len(deleted), fmt_size(sum(s["size"] for s in segments))))
        log("")
        log("   下一步（用一个键拆弹）:")
        log("   .\\一键拆弹.ps1 -Directory \"%s\" -ExpectedRatio %s"
            % (out_dir, fmt_ratio(canvas["width"] / float(canvas["height"]))))
        return 0

    except RuntimeError as exc:
        log.err(str(exc))
        log.warn("未删除任何源文件（成品未写入或自检未通过）")
        return 1
    finally:
        # 成功路径已经把 .tmp 换成了成品；走到这里还留着就说明没成功
        # （中断/异常/自检失败），必须清掉，不能让半成品占着最终名旁边。
        try:
            if os.path.exists(tmp_out):
                os.remove(tmp_out)
        except OSError:
            pass
        if args.keep_parts:
            log.detail("中间分片保留在: %s" % work_dir)
        else:
            shutil.rmtree(work_dir, ignore_errors=True)


FFMPEG = FFMPEG_DEFAULT
FFPROBE = FFPROBE_DEFAULT

if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    sys.exit(main())
