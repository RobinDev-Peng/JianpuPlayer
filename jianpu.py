#!/usr/bin/env python3
"""jianpu —— 读取按规则书写的简谱 txt 文件，合成音频并直接播放。

只用 Python 标准库：解析简谱 → 合成 WAV → 调用系统播放器
（macOS: afplay；Linux: paplay/aplay；Windows: winsound）。

格式说明见 README.md，或运行 `python3 jianpu.py --help-format`。
"""
from __future__ import annotations

import argparse
import array
import cmath
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import wave
from dataclasses import dataclass, field
from fractions import Fraction
from itertools import accumulate, chain, islice, repeat
from operator import mul

SAMPLE_RATE = 44100
MAJOR_SCALE = [0, 2, 4, 5, 7, 9, 11]  # 1..7 相对主音的半音数
LETTER_SEMITONES = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}

HEADER_ALIASES = {
    "标题": "title", "曲名": "title", "title": "title",
    "调": "key", "调号": "key", "key": "key",
    "速度": "bpm", "bpm": "bpm", "tempo": "bpm",
    "拍号": "time", "节拍": "time", "time": "time",
    "音色": "timbre", "timbre": "timbre", "instrument": "timbre",
    "音量": "volume", "volume": "volume",
    "混响": "reverb", "reverb": "reverb",
}

FORMAT_HELP = """\
简谱 txt 格式（每行要么是头部字段，要么是音符行）

头部字段（`字段: 值`，中英文冒号均可，都可省略）
  标题: 小星星        title
  调: C               key     也可写 1=D、bB、F#；简写一行 "1=G" 亦可
  速度: 100           bpm     每分钟拍数，默认 90
  拍号: 4/4           time    用于小节线校验；简写一行 "3/4" 亦可
  音色: piano         timbre  piano 钢琴 / celesta 钢片琴 / strings 弦乐 / violin 小提琴 / pizz 拨弦 /
                              organ 风琴 / sine 正弦 / chip 芯片（中英文都可以）
  音量: 0.8           volume  0~1
  混响: 0.25          reverb  0~1，0 为干声；默认 0.25

音符（以空格分隔，也可连写，如 1_2_）
  1~7     唱名 do re mi fa sol la si，默认一拍
  0       休止符
  #4 b7   升降半音（写在数字前）
  1' 1''  高八度（每个 ' 高一个八度）
  5, 5,,  低八度（每个 , 低一个八度）
  1_ 1__  减时线：八分音符（半拍）、十六分音符（1/4 拍）
  1.      附点，时值 ×1.5（1_. 为附点八分）
  -       增时线：前一个音延长一拍
  |       小节线（可选，用于校验每小节拍数）

力度与演奏记号
  {pp} {p} {mp} {mf} {f} {ff}   力度，写在音符前，对这个声部之后的音都有效；默认 mf
  {<} … {f}   渐强到 f；{>} … {p} 渐弱到 p（按拍数平滑过渡；不写终点就变一级）
  5^      重音（这个音更响）
  5!      断奏（只发出一半时值，短促）
  {声像=-0.5}            从这里起换到左边（-1 左 ~ 1 右），也可写 {pan=-0.5}
  {声像~} … {声像=0.5}   在这段里从当前位置平滑移到 0.5

多声部（可同时演奏任意多个声部，如旋律 + 伴奏）
  [名字] 音符…     行首写 [声部名]，这一行及之后不带 [ ] 的行都属于该声部
  [伴奏 音色=弦乐 音量=0.6 八度=-1]
                   声部属性写在方括号里：音色 timbre、音量 volume（相对，默认 1）、
                   八度 octave（整体升降八度）、声像 pan（-1 左 ~ 1 右，默认 0 居中）；
                   属性写一次即可，之后用 [伴奏] 切换
  两种写法都行：一行一个声部交替书写（像总谱），或一个声部写完再写下一个。
  各声部从头同时开始；长度不同时短的声部末尾自动补休止，并给出提醒。

注释：`//` 到行尾；或以 `#` 开头且后面不是数字的整行。

方块路径（--blocks，网页里勾选「方块」）
  把乐谱摆成一条路：每个音是一个 1×1 方块，1 格 = 一个八分音符（--cell-beats 可改），
  最小移动半格；休止和长音的后半段是空格。路宽默认 2（--lanes）。
  同一时刻重叠的方块超过路宽就摆不下，会逐个指出；十六分音符隔半格交错占满两列，
  所以那些位置不能再有伴奏方块。不同声部在同一位置的同一个音自动合并成一个方块
  （--no-merge 关闭）。
"""


class JianpuError(Exception):
    """简谱文件格式错误。"""


@dataclass
class Note:
    midi: int | None  # None 表示休止
    beats: float
    line: int
    token: str
    col: int = 0          # 在原始行中的列（从 1 起）
    dashes: int = 0       # 后面跟的增时线 '-' 个数
    bar_after: bool = False  # 后面是否有小节线
    vel: float = 1.0      # 力度（mf = 1）
    accent: bool = False  # 重音 ^
    staccato: bool = False  # 断奏 !
    mark: str = ""        # 写在这个音前面的力度记号（显示用），如 "mf"、"<"
    pan: float | None = None  # 声像；None 表示用声部的声像


@dataclass
class Track:
    name: str
    timbre: str | None = None  # None 表示用全曲音色
    volume: float = 1.0        # 相对音量
    octave: int = 0            # 整体八度偏移
    pan: float = 0.0           # 声像：-1 最左，0 居中，1 最右
    declared: bool = False     # 是否用 [名字] 显式声明
    muted: bool = False
    notes: list[Note] = field(default_factory=list)
    # 解析时的小节计数
    _bar_beats: float = field(default=0.0, repr=False)
    _bar_index: int = field(default=0, repr=False)
    _dyn: float = field(default=1.0, repr=False)           # 当前力度
    _hairpin: tuple | None = field(default=None, repr=False)  # 渐强/渐弱：(起始音序号, 起始力度, 方向)
    _mark: str = field(default="", repr=False)              # 还没落到音符上的力度记号
    _pan: float | None = field(default=None, repr=False)    # 当前声像（None 表示声部默认）
    _pan_glide: tuple | None = field(default=None, repr=False)  # 声像滑动：(起始音序号, 起始声像)

    @property
    def total_beats(self) -> float:
        return sum(n.beats for n in self.notes)


@dataclass
class Score:
    title: str = ""
    key: str = "C"
    tonic_midi: int = 60  # 1 的音高，默认 C4
    bpm: float = 90.0
    beats_per_bar: int | None = None
    timbre: str = "piano"
    volume: float = 0.8
    reverb: float = 0.25  # 混响量 0~1
    tracks: list[Track] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def notes(self) -> list[Note]:
        """第一个声部的音符（单声部乐谱的便捷入口）。"""
        return self.tracks[0].notes if self.tracks else []

    def track_timbre(self, track: Track) -> str:
        return track.timbre or self.timbre

    @property
    def total_beats(self) -> float:
        return max((t.total_beats for t in self.tracks), default=0.0)

    @property
    def duration_seconds(self) -> float:
        return self.total_beats * 60.0 / self.bpm


# ---------------------------------------------------------------- 解析

KEY_RE = re.compile(r"^(?:1\s*=\s*)?([#b]?)([A-Ga-g])([#b]?)$")
TOKEN_RE = re.compile(r"\|+:?|:\|+|-|\{[^}]*\}|[#b]?[0-7][',_.^!]*|\S")
NOTE_RE = re.compile(r"^([#b]?)([0-7])([',_.^!]*)$")
DYNAMICS = {"ppp": 0.3, "pp": 0.4, "p": 0.55, "mp": 0.75, "mf": 1.0, "f": 1.3, "ff": 1.6, "fff": 1.9}
HEADER_RE = re.compile(r"^\s*([^\s:：]+)\s*[:：]\s*(.*?)\s*$")
TRACK_RE = re.compile(r"^\[([^\]]*)\]\s*(.*)$")
TRACK_ATTRS = {
    "音色": "timbre", "timbre": "timbre", "instrument": "timbre",
    "音量": "volume", "volume": "volume",
    "八度": "octave", "octave": "octave",
    "声像": "pan", "pan": "pan",
}


def parse_key(text: str) -> tuple[str, int]:
    """'C' / '1=D' / 'bB' / 'F#' → (规范名, 主音 MIDI 号，落在 C4~B4)。"""
    m = KEY_RE.match(text.strip())
    if not m:
        raise JianpuError(f"无法识别的调：{text!r}（示例：C、1=D、bB、F#）")
    pre, letter, post = m.groups()
    if pre and post:
        raise JianpuError(f"无法识别的调：{text!r}")
    acc = pre or post
    semis = LETTER_SEMITONES[letter.upper()] + {"#": 1, "b": -1, "": 0}[acc]
    name = ("b" if acc == "b" else "") + letter.upper() + ("#" if acc == "#" else "")
    return name, 60 + semis


def parse_time(text: str) -> int:
    m = re.match(r"^\s*(\d+)\s*/\s*(\d+)\s*$", text)
    if not m or int(m.group(1)) == 0:
        raise JianpuError(f"无法识别的拍号：{text!r}（示例：4/4、3/4、6/8）")
    # 简谱中一个不带线的音符就是一拍（以分母为一拍），每小节拍数 = 分子
    return int(m.group(1))


def note_duration(marks: str, token: str, lineno: int) -> float:
    marks = marks.replace("^", "").replace("!", "")
    if not re.match(r"^[',_]*\.*$", marks):
        raise JianpuError(f"第 {lineno} 行：附点必须写在最后：{token!r}")
    underscores = marks.count("_")
    dots = marks.count(".")
    base = 1.0 / (2 ** underscores)
    return base * (2 - 0.5 ** dots)


def strip_comment(line: str) -> str:
    line = line.split("//", 1)[0]
    s = line.strip()
    if s.startswith("#") and not re.match(r"^#[0-7]", s):
        return ""
    return line


def parse(text: str, key_override: str | None = None) -> Score:
    """解析简谱文本。key_override 非空时忽略文件中的调。"""
    score = Score()
    if key_override:
        score.key, score.tonic_midi = parse_key(key_override)
    by_name: dict[str, Track] = {}
    current: Track | None = None

    for lineno, raw in enumerate(text.splitlines(), 1):
        line = strip_comment(raw).strip()
        indent = len(raw) - len(raw.lstrip())
        if not line:
            continue

        # 声部声明 / 切换：[名字 属性=值 …] 后面可以直接跟音符
        tm_ = TRACK_RE.match(line)
        if tm_:
            current = _declare_track(score, by_name, tm_.group(1), lineno)
            rest = tm_.group(2)
            indent += len(line) - len(rest)
            line = rest.strip()
            if not line:
                continue
        else:
            # 头部字段
            hm = HEADER_RE.match(line)
            if hm and hm.group(1)[0].isalpha() and not re.match(r"^[#b]?[0-7]", hm.group(1)):
                field_name = HEADER_ALIASES.get(hm.group(1).lower())
                if field_name is None:
                    raise JianpuError(f"第 {lineno} 行：未知的字段 {hm.group(1)!r}")
                _apply_header(score, field_name, hm.group(2), lineno, key_override)
                continue
            if re.match(r"^1\s*=\s*\S+$", line):  # 简写 "1=G"
                if not key_override:
                    score.key, score.tonic_midi = parse_key(line)
                continue
            if re.match(r"^\d+\s*/\s*\d+$", line):  # 简写 "3/4"
                score.beats_per_bar = parse_time(line)
                continue

        if current is None:  # 没声明声部就写音符：放进默认声部
            current = Track("旋律")
            by_name[current.name] = current
            score.tracks.append(current)
        _parse_notes(score, current, line, lineno, indent)

    for t in score.tracks:   # 没写终点的渐强/渐弱：到声部结尾时变一级
        if t._hairpin:
            _close_hairpin(t, t._hairpin[1] * (1.3 if t._hairpin[2] > 0 else 1 / 1.3))
    score.tracks = [t for t in score.tracks if t.notes or not t.declared]
    for t in list(by_name.values()):
        if t.declared and not t.notes:
            score.warnings.append(f"声部「{t.name}」没有任何音符，已忽略")
    if not any(t.notes for t in score.tracks):
        raise JianpuError("文件里没有任何音符")

    longest = score.total_beats
    if len(score.tracks) > 1:
        for t in score.tracks:
            if longest - t.total_beats > 1e-9:
                score.warnings.append(
                    f"声部「{t.name}」共 {t.total_beats:g} 拍，比最长的声部少 "
                    f"{longest - t.total_beats:g} 拍，结尾按休止处理")
    return score


def _declare_track(score: Score, by_name: dict, spec: str, lineno: int) -> Track:
    parts = [p for p in re.split(r"[\s,，]+", spec.strip()) if p]
    if not parts or re.search(r"[=＝]", parts[0]):
        raise JianpuError(f"第 {lineno} 行：声部需要名字，如 [伴奏] 或 [伴奏 音色=organ]")
    name = parts[0]
    track = by_name.get(name)
    if track is None:
        track = Track(name, declared=True)
        by_name[name] = track
        score.tracks.append(track)
    track.declared = True
    for attr in parts[1:]:
        m = re.match(r"^([^=＝]+)[=＝](.+)$", attr)
        key = m and TRACK_ATTRS.get(m.group(1).lower())
        if not key:
            raise JianpuError(f"第 {lineno} 行：无法识别的声部属性 {attr!r}"
                              f"（可用：音色=、音量=、八度=、声像=）")
        value = m.group(2)
        try:
            if key == "timbre":
                try:
                    track.timbre = normalize_timbre(value)
                except JianpuError as e:
                    raise JianpuError(f"第 {lineno} 行：{e}") from None
            elif key == "volume":
                track.volume = float(value)
                if not 0 <= track.volume <= 2:
                    raise JianpuError(f"第 {lineno} 行：声部音量应在 0~2 之间")
            elif key == "pan":
                track.pan = float(value)
                if not -1 <= track.pan <= 1:
                    raise JianpuError(f"第 {lineno} 行：声像应在 -1（左）~1（右）之间")
            elif key == "octave":
                track.octave = int(value)
                if not -3 <= track.octave <= 3:
                    raise JianpuError(f"第 {lineno} 行：八度应在 -3~3 之间")
        except ValueError:
            raise JianpuError(f"第 {lineno} 行：声部属性 {attr!r} 的值不是数字") from None
    return track


def _parse_notes(score: Score, track: Track, line: str, lineno: int, indent: int) -> None:
    label = f"声部「{track.name}」" if track.declared else ""
    for tm in TOKEN_RE.finditer(line):
        tok = tm.group(0)
        if tok.startswith("|") or tok.startswith(":"):
            if score.beats_per_bar and track._bar_beats > 0:
                if track._bar_index > 0 and abs(track._bar_beats - score.beats_per_bar) > 1e-9:
                    score.warnings.append(
                        f"第 {lineno} 行：{label}第 {track._bar_index + 1} 小节有 "
                        f"{track._bar_beats:g} 拍，拍号要求 {score.beats_per_bar} 拍")
                track._bar_index += 1
            track._bar_beats = 0.0
            if track.notes:
                track.notes[-1].bar_after = True
            continue
        if tok.startswith("{"):
            _apply_dynamic(track, tok[1:-1].strip(), lineno)
            continue
        if tok == "-":
            if not track.notes:
                raise JianpuError(f"第 {lineno} 行：增时线 '-' 前面没有音符")
            track.notes[-1].beats += 1.0
            track.notes[-1].dashes += 1
            track._bar_beats += 1.0
            continue
        nm = NOTE_RE.match(tok)
        if not nm:
            raise JianpuError(f"第 {lineno} 行：无法识别的符号 {tok!r}（第 {indent + tm.start() + 1} 列）")
        acc, digit, marks = nm.groups()
        beats = note_duration(marks, tok, lineno)
        if digit == "0":
            midi = None
        else:
            octave = marks.count("'") - marks.count(",") + track.octave
            semis = MAJOR_SCALE[int(digit) - 1] + {"#": 1, "b": -1, "": 0}[acc]
            midi = score.tonic_midi + semis + 12 * octave
            if not 12 <= midi <= 120:
                raise JianpuError(f"第 {lineno} 行：{tok!r} 音高超出范围")
        track.notes.append(Note(midi, beats, lineno, tok, col=indent + tm.start() + 1,
                                vel=track._dyn, accent="^" in marks, staccato="!" in marks,
                                mark=track._mark, pan=track._pan))
        track._mark = ""
        track._bar_beats += beats


PAN_MARK_RE = re.compile(r"^(?:声像|pan)\s*(?:([=＝])\s*([-+]?\d*\.?\d+)|(~|～))$", re.I)


def _apply_dynamic(track: Track, mark: str, lineno: int) -> None:
    """力度记号：{pp} {p} {mp} {mf} {f} {ff}，渐强 {<}、渐弱 {>}（到下一个力度记号为止）。
    声像记号：{声像=0.5} 从这里起换位置；{声像~} … {声像=-0.5} 在这段里平滑移过去。"""
    pm = PAN_MARK_RE.match(mark)
    if pm:
        cur = track.pan if track._pan is None else track._pan
        if pm.group(3):
            track._mark = (track._mark + " ↔~").strip()
            track._pan_glide = (len(track.notes), cur)
            return
        value = float(pm.group(2))
        if not -1 <= value <= 1:
            raise JianpuError(f"第 {lineno} 行：声像应在 -1（左）~1（右）之间")
        track._mark = (track._mark + f" ↔{value:g}").strip()
        if track._pan_glide:
            start, p0 = track._pan_glide
            track._pan_glide = None
            notes = track.notes[start:]
            span = sum(n.beats for n in notes)
            t = 0.0
            for n in notes:
                n.pan = p0 + (value - p0) * (t / span if span else 1.0)
                t += n.beats
        track._pan = value
        return
    if mark.startswith(("声像", "pan")):
        raise JianpuError(f"第 {lineno} 行：声像记号写成 {{声像=0.5}} 或 {{声像~}}，不是 {{{mark}}}")
    track._mark = (track._mark + " " + mark).strip()
    if mark in ("<", ">", "cresc", "dim"):
        track._hairpin = (len(track.notes), track._dyn, 1 if mark in ("<", "cresc") else -1)
        return
    if mark not in DYNAMICS:
        raise JianpuError(f"第 {lineno} 行：不认识的力度记号 {{{mark}}}"
                          f"（可用：{' '.join(DYNAMICS)}，渐强 {{<}}，渐弱 {{>}}）")
    _close_hairpin(track, DYNAMICS[mark])
    track._dyn = DYNAMICS[mark]


def _close_hairpin(track: Track, target: float) -> None:
    """把渐强/渐弱范围里的音按拍数位置在起止力度之间线性过渡。"""
    if not track._hairpin:
        return
    start, v0, _ = track._hairpin
    track._hairpin = None
    notes = track.notes[start:]
    span = sum(n.beats for n in notes)
    t = 0.0
    for n in notes:
        n.vel = v0 + (target - v0) * (t / span if span else 1.0)
        t += n.beats


def _apply_header(score: Score, name: str, value: str, lineno: int,
                  key_override: str | None = None) -> None:
    try:
        if name == "title":
            score.title = value
        elif name == "key":
            if not key_override:
                score.key, score.tonic_midi = parse_key(value)
        elif name == "bpm":
            score.bpm = float(value)
            if not 10 <= score.bpm <= 400:
                raise JianpuError("速度应在 10~400 之间")
        elif name == "time":
            score.beats_per_bar = parse_time(value)
        elif name == "timbre":
            score.timbre = normalize_timbre(value)
        elif name == "reverb":
            score.reverb = float(value)
            if not 0 <= score.reverb <= 1:
                raise JianpuError("混响应在 0~1 之间")
        elif name == "volume":
            score.volume = float(value)
            if not 0 <= score.volume <= 1:
                raise JianpuError("音量应在 0~1 之间")
    except ValueError:
        raise JianpuError(f"第 {lineno} 行：{name} 的值 {value!r} 不是数字") from None
    except JianpuError as e:
        if str(e).startswith("第 "):
            raise
        raise JianpuError(f"第 {lineno} 行：{e}") from None


def build_score(text: str, *, bpm: float | None = None, key: str | None = None,
                timbre: str | None = None, transpose: int = 0, reverb: float | None = None,
                mute: list[str] | None = None, solo: list[str] | None = None) -> Score:
    """解析并应用命令行 / 界面上的覆盖参数。

    timbre 覆盖所有声部的音色；mute / solo 是声部名列表。
    """
    score = parse(text, key_override=key or None)
    names = {t.name for t in score.tracks}
    for n in (mute or []) + (solo or []):
        if n not in names:
            raise JianpuError(f"没有名为「{n}」的声部（现有：{'、'.join(t.name for t in score.tracks)}）")
    for t in score.tracks:
        t.muted = (t.name in (mute or [])) or bool(solo and t.name not in solo)
    if bpm:
        if not 10 <= bpm <= 400:
            raise JianpuError("速度应在 10~400 之间")
        score.bpm = bpm
    if timbre:
        score.timbre = normalize_timbre(timbre)
        for t in score.tracks:
            t.timbre = None
    if reverb is not None:
        if not 0 <= reverb <= 1:
            raise JianpuError("混响应在 0~1 之间")
        score.reverb = reverb
    if transpose:
        for n in (n for t in score.tracks for n in t.notes):
            if n.midi is not None:
                n.midi += transpose
                if not 12 <= n.midi <= 120:
                    raise JianpuError(f"第 {n.line} 行：{n.token!r} 移调后音高超出范围")
    return score


# ---------------------------------------------------------------- 合成

TAU = 2 * math.pi
WT_SIZE = 4096                      # 波表长度（2 的幂，取下标时用位与）

# 持续发声的音色：波表 + 包络。amps 为各次谐波振幅；voices 为合奏的失谐（音分），
# 多个略微走音的声部叠在一起就有「一群人在拉」的厚度；vib 为揉弦（频率、深度、起始延迟）。
SUSTAINED = {
    "strings": dict(amps=[1.0, 0.62, 0.46, 0.38, 0.26, 0.21, 0.15, 0.12, 0.09, 0.07, 0.05, 0.04],
                    voices=(-7, 0, 6), vib=(5.3, 0.0035, 0.20), attack=0.10, release=0.30,
                    gain=0.85),
    "violin": dict(amps=[1.0, 0.75, 0.62, 0.5, 0.36, 0.28, 0.2, 0.16, 0.12, 0.09, 0.07, 0.05, 0.04],
                   voices=(0,), vib=(5.8, 0.0060, 0.12), attack=0.06, release=0.22, gain=0.9),
    "organ": dict(amps=[1.0, 0.6, 0.35, 0.0, 0.2, 0.0, 0.0, 0.1],
                  voices=(0,), vib=None, attack=0.012, release=0.06, gain=0.9),
    "sine": dict(amps=[1.0], voices=(0,), vib=None, attack=0.008, release=0.05, gain=1.0),
    "chip": dict(amps=[1.0, 0, 1 / 3, 0, 1 / 5, 0, 1 / 7, 0, 1 / 9, 0, 1 / 11, 0, 1 / 13],
                 voices=(0,), vib=None, attack=0.002, release=0.02, gain=0.55),
}
# 击弦 / 拨弦：每个泛音单独衰减（高次泛音衰减更快）；inharm 为琴弦的非谐性，
# hammer 为起音瞬间的击槌噪声，release 为松键后制音的时间。
STRUCK = {
    "piano": dict(amps=[1.0, 0.55, 0.36, 0.22, 0.15, 0.10, 0.07, 0.05],
                  decay=0.9, slope=0.45, inharm=0.0003, hammer=0.05, attack=0.003, release=0.16, gain=1.0),
    # 钢片琴：基音 + 高两个八度的泛音，衰减慢、略带非谐性，像小钟 / 八音盒
    "celesta": dict(amps=[1.0, 0.0, 0.0, 0.3, 0.0, 0.0, 0.0, 0.07],
                    decay=2.0, slope=0.25, inharm=0.0008, hammer=0.02, attack=0.002, release=0.3, gain=1.1),
    "pizz": dict(amps=[1.0, 0.55, 0.32, 0.22, 0.14, 0.09, 0.05],
                 decay=6.0, slope=0.55, inharm=0.0, hammer=0.03, attack=0.002, release=0.05, gain=1.7),
}
TIMBRES = ("piano", "celesta", "strings", "violin", "pizz", "organ", "sine", "chip")
TIMBRE_NAMES = {"piano": "钢琴", "celesta": "钢片琴", "strings": "弦乐", "violin": "小提琴", "pizz": "拨弦",
                "organ": "风琴", "sine": "正弦", "chip": "芯片"}
TIMBRE_ALIASES = {v: k for k, v in TIMBRE_NAMES.items()}

_tables: dict[tuple, list[float]] = {}


def normalize_timbre(value: str) -> str:
    v = value.strip()
    v = TIMBRE_ALIASES.get(v, v.lower())
    if v not in TIMBRES:
        raise JianpuError("音色只能是 " + " / ".join(f"{k}（{TIMBRE_NAMES[k]}）" for k in TIMBRES))
    return v


def midi_to_freq(midi: int) -> float:
    return 440.0 * 2 ** ((midi - 69) / 12)


def _wavetable(amps: tuple) -> list[float]:
    table = _tables.get(amps)
    if table is None:
        table = [0.0] * WT_SIZE
        for k, a in enumerate(amps, 1):
            if a:
                w = TAU * k / WT_SIZE
                for i in range(WT_SIZE):
                    table[i] += a * math.sin(w * i)
        peak = max(map(abs, table)) or 1.0
        table = [x / peak for x in table]
        _tables[amps] = table
    return table


def _render_sustained(f: float, n: int, spec: dict, sr: int) -> list[float]:
    rel = int(spec["release"] * sr)
    total = n + rel
    # 超过奈奎斯特频率的谐波会混叠，按音高截掉
    nparts = max(1, min(len(spec["amps"]), int(sr * 0.45 / f)))
    table = _wavetable(tuple(spec["amps"][:nparts]))
    mask = WT_SIZE - 1
    out = [0.0] * total
    voices = spec["voices"]
    vib = spec["vib"]
    block = 32                       # 揉弦按 32 个样本一段更新
    for vi, cents in enumerate(voices):
        base = f * 2 ** (cents / 1200) * WT_SIZE / sr
        vphase = vi * 1.7
        if vib:
            incs = []
            for s in range(0, total, block):
                t = s / sr
                depth = vib[1] * min(1.0, max(0.0, (t - vib[2]) / 0.3))
                incs.append(base * (1 + depth * math.sin(TAU * vib[0] * t + vphase)))
            steps = chain.from_iterable(repeat(x, block) for x in incs)
            phases = accumulate(islice(steps, total - 1), initial=(vi * 0.37 % 1.0) * WT_SIZE)
        else:
            phases = accumulate(repeat(base, total - 1), initial=(vi * 0.37 % 1.0) * WT_SIZE)
        out = [o + table[int(p) & mask] for o, p in zip(out, phases)]
    g = spec["gain"] / len(voices)
    att = max(1, min(int(spec["attack"] * sr), n))
    for i in range(att):             # 起音：缓入（弦乐运弓）
        x = i / att
        out[i] *= g * x * x * (3 - 2 * x)
    out[att:n] = [x * g for x in out[att:n]]
    if rel:                          # 松开后指数衰减
        env = accumulate(repeat(math.exp(-6.0 / rel), rel), mul, initial=g)
        next(env)
        out[n:] = [x * e for x, e in zip(out[n:], env)]
    return out


def _render_struck(f: float, n: int, spec: dict, sr: int, seed: int) -> list[float]:
    rel = int(spec["release"] * sr)
    total = n + rel
    out = [0.0] * total
    nyq = sr * 0.45
    # 低音衰减慢、高音衰减快
    base_decay = spec["decay"] * (0.55 + f / 520)
    damp = math.exp(-6.0 / max(rel, 1))
    used = 0.0
    for k, amp in enumerate(spec["amps"], 1):
        fk = f * k * math.sqrt(1 + spec["inharm"] * k * k)
        if fk >= nyq:
            break
        if not amp:
            continue
        used += amp
        d = math.exp(-base_decay * (1 + spec["slope"] * (k - 1)) / sr)
        # 复数旋转：z 每个样本乘一次 d·e^{iw}，虚部就是衰减的正弦波
        r = cmath.rect(d, TAU * fk / sr)
        length = min(n, int(math.log(1e-5 / amp) / math.log(d)) + 1)
        zs = list(accumulate(repeat(r, length - 1), mul, initial=complex(amp, 0.0)))
        out[:length] = [o + z.imag for o, z in zip(out, zs)]
        if length == n and rel:      # 松键：继续响但加快衰减（制音器）
            tail = accumulate(repeat(r * damp, rel - 1), mul, initial=zs[-1] * r * damp)
            out[n:] = [o + z.imag for o, z in zip(out[n:], tail)]
    norm = spec["gain"] / (used or 1.0)
    out = [x * norm for x in out]
    att = max(1, min(int(spec["attack"] * sr), n))
    for i in range(att):
        out[i] *= i / att
    if spec["hammer"]:               # 击槌噪声：几毫秒的高频噪声
        rnd = _Lcg(seed)
        h = spec["hammer"]
        prev = 0.0
        for i in range(min(int(0.012 * sr), total)):
            r_ = rnd.next()
            out[i] += h * (r_ - prev) * math.exp(-i / (0.003 * sr))
            prev = r_
    return out


class _Lcg:
    """确定性的小随机数发生器：同一份乐谱每次合成的结果都一样。"""

    def __init__(self, seed: int):
        self.s = (seed * 2654435761 + 1) & 0xFFFFFFFF

    def next(self) -> float:
        self.s = (1103515245 * self.s + 12345) & 0x7FFFFFFF
        return self.s / 0x3FFFFFFF - 1.0


def render_note(midi: int, n: int, timbre: str, sample_rate: int) -> list[float]:
    """合成一个音：前 n 个样本是音符本身，之后还带一小段自然衰减的余音。"""
    f = midi_to_freq(midi)
    if timbre in STRUCK:
        return _render_struck(f, n, STRUCK[timbre], sample_rate, midi * 7919 + n)
    return _render_sustained(f, n, SUSTAINED[timbre], sample_rate)


def _comb(x: list[float], d: int, g: float) -> list[float]:
    """y[n] = x[n] + g·y[n-d]；按 d 个样本一段整段计算（每段只依赖上一段）。"""
    y = x[:]
    for s in range(d, len(y), d):
        e = min(s + d, len(y))
        y[s:e] = [a + g * b for a, b in zip(y[s:e], y[s - d:e - d])]
    return y


def _allpass(x: list[float], d: int, g: float) -> list[float]:
    """y[n] = -g·x[n] + x[n-d] + g·y[n-d]"""
    y = [-g * a for a in x[:d]] + [0.0] * (len(x) - d)
    for s in range(d, len(x), d):
        e = min(s + d, len(x))
        y[s:e] = [-g * a + b + g * c for a, b, c in zip(x[s:e], x[s - d:e - d], y[s - d:e - d])]
    return y


def _reverb_wet(x: list[float], sr: int, spread: int = 0) -> list[float]:
    """Schroeder 混响的湿声：4 个并联梳状滤波器 + 2 个串联全通滤波器，再做一点低通让尾巴更暖。
    spread 把延迟错开几个样本，左右声道用不同的值，混响就有了宽度。"""
    wet = [0.0] * len(x)
    for sec, g in ((0.0297, 0.80), (0.0371, 0.81), (0.0411, 0.78), (0.0437, 0.77)):
        c = _comb(x, int(sec * sr) + spread, g)
        wet = [a + b for a, b in zip(wet, c)]
    wet = _allpass(wet, int(0.0050 * sr) + spread // 3, 0.7)
    wet = _allpass(wet, int(0.0017 * sr), 0.7)
    for _ in range(2):
        wet = [(a + b) * 0.5 for a, b in zip(wet, [0.0] + wet[:-1])]
    return wet


def reverb(mix: list[float], sr: int, amount: float) -> list[float]:
    """单声道混响（干声 + 湿声）。"""
    if amount <= 0 or not mix:
        return mix
    wet = _reverb_wet(mix, sr)
    dry, w = 1.0 - 0.25 * amount, 0.16 * amount
    return [dry * a + w * b for a, b in zip(mix, wet)]


def tail_seconds(score: Score) -> float:
    """乐谱结束后留的时间：给最后的余音和混响尾巴。"""
    return 0.35 + (1.4 * score.reverb if score.reverb > 0 else 0.0)


def _pan_gains(pan: float) -> tuple[float, float]:
    """等功率声像：居中时左右各 0.707，总响度不随位置变。"""
    a = (pan + 1) * math.pi / 4
    return math.cos(a), math.sin(a)


def render_stereo(score: Score, sample_rate: int = SAMPLE_RATE,
                  loop: bool = False) -> tuple[list[float], list[float]]:
    """合成左右两个声道（浮点、未归一化）。
    loop=True 时长度正好是乐谱长度：结尾溢出的余音和混响尾巴叠回开头，循环播放时接缝听不出来。"""
    spb = 60.0 / score.bpm * sample_rate  # 每拍样本数
    body = int(round(score.total_beats * spb))
    tail = int(tail_seconds(score) * sample_rate)
    total = body + tail
    left, right = [0.0] * total, [0.0] * total
    cache: dict[tuple, list[float]] = {}

    for track in score.tracks:
        if track.muted or track.volume == 0:
            continue
        timbre = score.track_timbre(track)
        t = 0.0
        for note in track.notes:
            # 按累计拍数定位，保证各声部严格对齐
            a, b = int(round(t * spb)), int(round((t + note.beats) * spb))
            t += note.beats
            if note.midi is None or b <= a:
                continue
            n = max(1, (b - a) // 2) if note.staccato else b - a
            ck = (timbre, note.midi, n)
            buf = cache.get(ck)
            if buf is None:          # 同音高、同时长的音只合成一次
                buf = cache[ck] = render_note(note.midi, n, timbre, sample_rate)
            v = track.volume * note.vel * (1.35 if note.accent else 1.0)
            end = min(a + len(buf), total)
            gl, gr = _pan_gains(track.pan if note.pan is None else note.pan)
            vl, vr = v * gl, v * gr
            seg = buf[:end - a]
            left[a:end] = [m + vl * x for m, x in zip(left[a:end], seg)]
            right[a:end] = [m + vr * x for m, x in zip(right[a:end], seg)]

    if loop and body:
        # 把溢出部分折回开头（尾巴可能比一圈还长，就多折几次）
        for ch in (left, right):
            for i in range(body, total):
                ch[i % body] += ch[i]
            del ch[body:]
    if score.reverb > 0:
        dry, w = 1.0 - 0.25 * score.reverb, 0.16 * score.reverb
        mono = [(l + r) * 0.5 for l, r in zip(left, right)]
        pad = int(3.0 * sample_rate) if loop and body else 0
        wl = _reverb_wet(mono + [0.0] * pad, sample_rate)
        wr = _reverb_wet(mono + [0.0] * pad, sample_rate, spread=23)
        if pad:
            # 混响是线性的：把一圈之后还在响的混响尾巴叠回开头，等于上一圈留下的混响
            for wet in (wl, wr):
                for i in range(body, len(wet)):
                    wet[i % body] += wet[i]
                del wet[body:]
        left = [dry * x + w * y for x, y in zip(left, wl)]
        right = [dry * x + w * y for x, y in zip(right, wr)]
    return left, right


def synthesize(score: Score, sample_rate: int = SAMPLE_RATE, *,
               stereo: bool = False, loop: bool = False) -> array.array:
    """合成整首（加混响），返回 16-bit PCM 样本；stereo=True 时左右声道交错排列。"""
    left, right = render_stereo(score, sample_rate, loop)
    if stereo:
        peak = max(1.0, max(map(abs, left), default=0.0), max(map(abs, right), default=0.0))
        scale = 32767 * score.volume / peak
        out = array.array("h", bytes(4 * len(left)))
        out[0::2] = array.array("h", (int(x * scale) for x in left))
        out[1::2] = array.array("h", (int(x * scale) for x in right))
        return out
    mix = [(l + r) * 0.7071 for l, r in zip(left, right)]
    peak = max(1.0, max(map(abs, mix), default=0.0))  # 多声部叠加超过满幅时整体压低
    scale = 32767 * score.volume / peak
    return array.array("h", (int(x * scale) for x in mix))


def write_wav(path, samples: array.array, sample_rate: int = SAMPLE_RATE, channels: int = 1) -> None:
    """path 可以是文件路径，也可以是可写的二进制文件对象。"""
    if sys.byteorder == "big":
        samples = array.array("h", samples)
        samples.byteswap()
    with wave.open(path, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(samples.tobytes())


def wav_bytes(score: Score, sample_rate: int = SAMPLE_RATE, *, loop: bool = False) -> bytes:
    """立体声 WAV。"""
    import io
    buf = io.BytesIO()
    write_wav(buf, synthesize(score, sample_rate, stereo=True, loop=loop), sample_rate, channels=2)
    return buf.getvalue()


# ---------------------------------------------------------------- 播放

def play_wav(path: str) -> None:
    if sys.platform == "win32":
        import winsound
        winsound.PlaySound(path, winsound.SND_FILENAME)
        return
    for cmd in (["afplay"], ["paplay"], ["aplay", "-q"], ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet"]):
        if shutil.which(cmd[0]):
            proc = subprocess.Popen(cmd + [path])
            try:
                proc.wait()
            except KeyboardInterrupt:
                proc.terminate()
                proc.wait()
                raise
            return
    raise RuntimeError("找不到可用的音频播放器（afplay / paplay / aplay / ffplay），可用 -o 导出 WAV 后自行播放")


# ---------------------------------------------------------------- 方块路径

@dataclass
class Block:
    track: int            # 声部序号
    index: int            # 该声部里第几个音
    start: Fraction       # 起点，单位：步（半格）
    lane: int | None      # 第几列；None 表示摆不下
    problem: str = ""
    also: list[tuple[int, int]] = field(default_factory=list)  # 合并进来的同格同音（声部, 第几个音）


@dataclass
class BlockLayout:
    lanes: int
    cell_beats: float
    length_steps: Fraction
    blocks: list[Block]
    merged: int = 0       # 合并掉的同格同音方块数

    @property
    def length_cells(self) -> float:
        return float(self.length_steps / 2)

    @property
    def problems(self) -> list[Block]:
        return [b for b in self.blocks if b.problem]


def block_layout(score: Score, lanes: int = 2, cell_beats: float = 0.5,
                 merge: bool = True) -> BlockLayout:
    """把乐谱摆成宽 lanes 的方块路径：每个音一个 1×1 方块（占 1 格 = cell_beats 拍），
    最小移动半格。返回每个方块的位置和列；放不下的方块带 problem 说明。
    merge=True 时，不同声部在同一位置的同一个音只放一个方块（同时响同一个音，听起来一样）。"""
    if lanes < 1:
        raise JianpuError("路宽至少为 1")
    if cell_beats <= 0:
        raise JianpuError("每格的拍数必须大于 0")
    step = Fraction(cell_beats).limit_denominator(64) / 2
    blocks: list[Block] = []
    total = Fraction(0)
    for ti, tr in enumerate(score.tracks):
        pos = Fraction(0)
        for i, n in enumerate(tr.notes):
            if n.midi is not None:
                at = pos / step
                b = Block(ti, i, at, None)
                if at.denominator != 1:
                    b.problem = "不在半格上（比半格更短的音放不成方块）"
                blocks.append(b)
            pos += Fraction(n.beats).limit_denominator(192)
        total = max(total, pos)
    blocks.sort(key=lambda b: (b.start, b.track))
    merged = 0
    if merge:
        kept: list[Block] = []
        first: dict[tuple, Block] = {}
        for b in blocks:
            note = score.tracks[b.track].notes[b.index]
            key = (b.start, note.midi)
            if not b.problem and key in first:
                first[key].also.append((b.track, b.index))
                merged += 1
                continue
            if not b.problem:
                first[key] = b
            kept.append(b)
        blocks = kept
    lane_free = [Fraction(-10**9)] * lanes      # 每列下一个可放方块的起点
    for b in blocks:
        if b.problem:
            continue
        want = b.track % lanes
        order = [want] + [k for k in range(lanes) if k != want]
        free = [k for k in order if lane_free[k] <= b.start]
        if free:
            b.lane = free[0]
            lane_free[b.lane] = b.start + 2
        else:
            b.problem = f"和其他方块重叠，路宽只有 {lanes}"
    return BlockLayout(lanes, cell_beats, total / step, blocks, merged)


PITCH_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def pitch_name(midi: int) -> str:
    return f"{PITCH_NAMES[midi % 12]}{midi // 12 - 1}"


def jianpu_label(token: str, octave: int = 0) -> str:
    """去掉时值记号，只留音高：1'__ → 1'；声部的八度属性也算进去。"""
    m = NOTE_RE.match(token)
    if not m:
        return token
    acc, digit, marks = m.groups()
    up = marks.count("'") - marks.count(",") + octave
    return acc + digit + ("'" * up if up > 0 else "," * -up)


def block_counts(score: Score, layout: BlockLayout) -> list[dict]:
    """按音高统计需要多少个方块（同一音高算一种），从低到高排列。"""
    counts: dict[int, dict] = {}
    for b in layout.blocks:
        tr = score.tracks[b.track]
        n = tr.notes[b.index]
        c = counts.setdefault(n.midi, {"label": jianpu_label(n.token, tr.octave),
                                       "pitch": pitch_name(n.midi), "midi": n.midi, "count": 0})
        c["count"] += 1
    return [counts[k] for k in sorted(counts)]


def describe_blocks(score: Score, layout: BlockLayout) -> str:
    lines = [f"方块路径：宽 {layout.lanes}，1 格 = {layout.cell_beats:g} 拍，"
             f"长 {layout.length_cells:g} 格，{len(layout.blocks)} 个方块，"
             f"{len(layout.problems)} 个摆不下"
             + (f"，已合并 {layout.merged} 处同格同音" if layout.merged else "")]
    for b in layout.problems:
        tr = score.tracks[b.track]
        n = tr.notes[b.index]
        who = f"声部「{tr.name}」" if len(score.tracks) > 1 else ""
        lines.append(f"  第 {n.line} 行 {who}{n.token}（第 {float(b.start / 2) + 1:g} 格）：{b.problem}")
    counts = block_counts(score, layout)
    if counts:
        lines.append(f"各音方块数量（{len(counts)} 种）：")
        for c in counts:
            lines.append(f"  {c['label']:<4} {c['pitch']:<4} ×{c['count']}")
    return "\n".join(lines)


# ---------------------------------------------------------------- 命令行

def describe(score: Score) -> str:
    names = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
    lines = []
    for t in score.tracks:
        flags = "（静音）" if t.muted else ""
        lines.append(f"[{t.name}] {score.track_timbre(t)} 音量 {t.volume:g}"
                     f"{f' 八度 {t.octave:+d}' if t.octave else ''} {t.total_beats:g} 拍{flags}")
        for n in t.notes:
            pitch = "休止" if n.midi is None else f"{names[n.midi % 12]}{n.midi // 12 - 1}"
            lines.append(f"  行{n.line:<4} {n.token:<6} {pitch:<5} {n.beats:g} 拍")
    return "\n".join(lines)


def _names(values: list[str] | None) -> list[str]:
    return [n.strip() for v in values or [] for n in re.split(r"[,，]", v) if n.strip()]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="jianpu", description="读取简谱 txt 文件并直接播放。",
        epilog="运行 --help-format 查看简谱书写规则。")
    ap.add_argument("file", nargs="?", help="简谱 txt 文件路径；用 - 从标准输入读取")
    ap.add_argument("-o", "--output", help="导出为 WAV 文件（指定后默认不播放）")
    ap.add_argument("-p", "--play", action="store_true", help="导出 WAV 的同时也播放")
    ap.add_argument("--bpm", type=float, help="覆盖文件里的速度")
    ap.add_argument("--key", help="覆盖文件里的调，如 D、bE")
    ap.add_argument("--timbre", help="覆盖所有声部的音色：piano 钢琴 / celesta 钢片琴 / strings 弦乐 / violin 小提琴 / "
                                     "pizz 拨弦 / organ 风琴 / sine 正弦 / chip 芯片")
    ap.add_argument("--reverb", type=float, help="覆盖文件里的混响量（0~1，0 为不加混响）")
    ap.add_argument("--loop", action="store_true",
                    help="按循环导出：长度正好是乐谱长度，结尾的余音和混响叠回开头，首尾无缝")
    ap.add_argument("--mono", action="store_true", help="导出单声道（默认立体声）")
    ap.add_argument("--transpose", type=int, default=0, help="整体移调（半音数，可为负）")
    ap.add_argument("--mute", action="append", metavar="声部", help="静音某个声部（可重复或用逗号分隔）")
    ap.add_argument("--solo", action="append", metavar="声部", help="只播放这些声部（可重复或用逗号分隔）")
    ap.add_argument("-n", "--dry-run", action="store_true", help="只解析并列出音符，不发声")
    ap.add_argument("--blocks", action="store_true", help="检查摆成方块路径时能否放下（不发声）")
    ap.add_argument("--lanes", type=int, default=2, help="方块路径的宽度，默认 2")
    ap.add_argument("--no-merge", action="store_true", help="方块路径里不合并同格同音的方块")
    ap.add_argument("--cell-beats", type=float, default=0.5, help="每格代表的拍数，默认 0.5（八分音符）")
    ap.add_argument("--help-format", action="store_true", help="显示简谱格式说明")
    args = ap.parse_args(argv)

    if args.help_format:
        print(FORMAT_HELP)
        return 0
    if not args.file:
        ap.print_usage(sys.stderr)
        return 2

    try:
        if args.file == "-":
            text = sys.stdin.read()
        else:
            with open(args.file, encoding="utf-8-sig") as f:
                text = f.read()
    except OSError as e:
        print(f"读取文件失败：{e}", file=sys.stderr)
        return 1

    try:
        score = build_score(text, bpm=args.bpm, key=args.key,
                            timbre=args.timbre, transpose=args.transpose, reverb=args.reverb,
                            mute=_names(args.mute), solo=_names(args.solo))
    except JianpuError as e:
        print(f"简谱格式错误：{e}", file=sys.stderr)
        return 1

    for w in score.warnings:
        print(f"提醒：{w}", file=sys.stderr)

    title = score.title or ("标准输入" if args.file == "-" else os.path.basename(args.file))
    if len(score.tracks) == 1:
        parts = f"{score.timbre}  {len(score.notes)} 个音"
    else:
        parts = "  ".join(f"[{t.name}{'·静音' if t.muted else ''}] {len(t.notes)} 个音"
                          for t in score.tracks)
    print(f"♪ {title}  |  1={score.key}  {score.bpm:g} BPM  {parts}  "
          f"约 {score.duration_seconds:.1f} 秒")

    if args.blocks:
        try:
            layout = block_layout(score, args.lanes, args.cell_beats, merge=not args.no_merge)
        except JianpuError as e:
            print(e, file=sys.stderr)
            return 1
        print(describe_blocks(score, layout))
        return 1 if layout.problems else 0

    if args.dry_run:
        print(describe(score))
        return 0

    channels = 1 if args.mono else 2
    samples = synthesize(score, stereo=channels == 2, loop=args.loop)
    if args.output:
        write_wav(args.output, samples, channels=channels)
        print(f"已导出：{args.output}")
        if not args.play:
            return 0
        path, tmp = args.output, None
    else:
        fd, tmp = tempfile.mkstemp(suffix=".wav", prefix="jianpu-")
        os.close(fd)
        write_wav(tmp, samples, channels=channels)
        path = tmp

    try:
        play_wav(path)
    except KeyboardInterrupt:
        print("\n已停止")
        return 130
    except RuntimeError as e:
        print(e, file=sys.stderr)
        return 1
    finally:
        if tmp:
            os.unlink(tmp)
    return 0


if __name__ == "__main__":
    sys.exit(main())
