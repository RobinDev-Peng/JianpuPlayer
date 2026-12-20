#!/usr/bin/env python3
"""简谱播放器的网页界面：在本机起一个小服务，浏览器里编辑、预览并播放简谱。

    python3 jianpu_ui.py            # 启动并自动打开浏览器
    python3 jianpu_ui.py --port 9000 --no-browser
    python3 jianpu_ui.py --host 0.0.0.0 --no-browser   # 部署到服务器，让别的机器也能访问
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import jianpu

HERE = os.path.dirname(os.path.abspath(__file__))
UI_FILE = os.path.join(HERE, "ui", "index.html")
EXAMPLES_DIR = os.path.join(HERE, "examples")
MAX_BODY = 1 << 20  # 1 MiB 足够任何简谱
NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def load_examples() -> list[dict]:
    out = []
    if os.path.isdir(EXAMPLES_DIR):
        for name in sorted(os.listdir(EXAMPLES_DIR)):
            if name.endswith(".txt"):
                with open(os.path.join(EXAMPLES_DIR, name), encoding="utf-8-sig") as f:
                    out.append({"name": name[:-4], "text": f.read()})
    return out


def score_from_request(data: dict) -> jianpu.Score:
    def num(key, cast):
        v = data.get(key)
        if v in (None, ""):
            return None
        try:
            return cast(v)
        except (TypeError, ValueError):
            raise jianpu.JianpuError(f"{key} 的值 {v!r} 不是数字") from None

    return jianpu.build_score(
        str(data.get("text", "")),
        bpm=num("bpm", float),
        key=(data.get("key") or None),
        timbre=(data.get("timbre") or None),
        transpose=num("transpose", int) or 0,
        reverb=num("reverb", float),
        mute=[str(n) for n in data.get("mute") or [] if isinstance(n, str)],
    )


def score_to_json(score: jianpu.Score) -> dict:
    sec_per_beat = 60.0 / score.bpm
    tracks = []
    for tr in score.tracks:
        t = 0.0
        notes = []
        for n in tr.notes:
            notes.append({
                "token": n.token, "line": n.line, "col": n.col,
                "beats": n.beats, "dashes": n.dashes, "bar": n.bar_after,
                "midi": n.midi, "vel": round(n.vel, 3), "mark": n.mark,
                "accent": n.accent, "staccato": n.staccato,
                "pan": round(tr.pan if n.pan is None else n.pan, 3),
                "pitch": None if n.midi is None else f"{NOTE_NAMES[n.midi % 12]}{n.midi // 12 - 1}",
                "start": t * sec_per_beat, "end": (t + n.beats) * sec_per_beat,
            })
            t += n.beats
        tracks.append({
            "name": tr.name, "timbre": score.track_timbre(tr), "volume": tr.volume,
            "octave": tr.octave, "pan": tr.pan, "declared": tr.declared, "muted": tr.muted, "notes": notes,
        })
    return {
        "title": score.title, "key": score.key, "bpm": score.bpm,
        "beatsPerBar": score.beats_per_bar, "timbre": score.timbre,
        "volume": score.volume, "reverb": score.reverb, "duration": score.duration_seconds,
        "tracks": tracks, "warnings": score.warnings,
    }


def blocks_to_json(score: jianpu.Score, spec) -> dict:
    """spec = {"lanes": 2, "cellBeats": 0.5, "merge": true}；start 的单位是步（半格）。"""
    try:
        lanes = int(spec.get("lanes", 2))
        cell = float(spec.get("cellBeats", 0.5))
    except (AttributeError, TypeError, ValueError):
        raise jianpu.JianpuError("方块设置不是数字") from None
    if not 1 <= lanes <= 16:
        raise jianpu.JianpuError("路宽要在 1~16 之间")
    layout = jianpu.block_layout(score, lanes, cell, merge=bool(spec.get("merge", True)))
    return {
        "lanes": layout.lanes, "cellBeats": layout.cell_beats,
        "lengthSteps": float(layout.length_steps), "lengthCells": layout.length_cells,
        "count": len(layout.blocks), "problems": len(layout.problems), "merged": layout.merged,
        "counts": jianpu.block_counts(score, layout),
        "items": [{"t": b.track, "i": b.index, "start": float(b.start),
                   "lane": b.lane, "problem": b.problem,
                   "also": [{"t": t, "i": i} for t, i in b.also]} for b in layout.blocks],
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "JianpuUI/1.0"

    def log_message(self, fmt, *args):  # 安静一点，只记错误
        if args and str(args[1]).startswith(("4", "5")):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, status, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, status=HTTPStatus.OK):
        self._send(status, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def _read_json(self) -> dict | None:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            self._json({"error": "内容太大"}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            return None
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(data, dict):
                raise ValueError
            return data
        except ValueError:
            self._json({"error": "请求不是合法的 JSON"}, HTTPStatus.BAD_REQUEST)
            return None

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            with open(UI_FILE, "rb") as f:
                self._send(HTTPStatus.OK, f.read(), "text/html; charset=utf-8")
        elif path == "/api/examples":
            self._json(load_examples())
        elif path == "/api/format":
            self._json({"text": jianpu.FORMAT_HELP})
        else:
            self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)

    def do_HEAD(self):
        self.send_response(HTTPStatus.OK if self.path.split("?", 1)[0] in ("/", "/index.html") else HTTPStatus.NOT_FOUND)
        self.end_headers()

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path not in ("/api/parse", "/api/render"):
            self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            return
        data = self._read_json()
        if data is None:
            return
        try:
            self._handle_post(path, data)
        except Exception as e:  # 意外错误也要回一个响应，否则浏览器只会显示 Failed to fetch
            sys.stderr.write(f"{path} 出错：{e!r}\n")
            self._json({"error": f"服务器内部错误：{e}"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _handle_post(self, path, data):
        try:
            score = score_from_request(data)
            result = None
            if path == "/api/parse":
                result = score_to_json(score)
                if data.get("blocks"):
                    result["blocks"] = blocks_to_json(score, data["blocks"])
        except jianpu.JianpuError as e:
            self._json({"error": str(e)}, HTTPStatus.UNPROCESSABLE_ENTITY)
            return
        if result is not None:
            self._json(result)
        else:
            self._send(HTTPStatus.OK, jianpu.wav_bytes(score, loop=bool(data.get("loop"))), "audio/wav")


def pick_port(preferred: int) -> int:
    for port in [preferred] + list(range(preferred + 1, preferred + 20)):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError("找不到可用端口")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="简谱播放器网页界面")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT") or 8765),
                    help="端口，被占用时自动往后找（默认 8765，或环境变量 PORT）")
    ap.add_argument("--host", default=os.environ.get("HOST") or "127.0.0.1",
                    help="监听地址：默认 127.0.0.1 只允许本机访问；部署到服务器或容器里用 0.0.0.0（或环境变量 HOST）")
    ap.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    args = ap.parse_args(argv)

    # 由外部（如预览工具）通过 PORT 指定时严格使用该端口，否则被占用就往后找
    port = args.port if os.environ.get("PORT") else pick_port(args.port)
    httpd = ThreadingHTTPServer((args.host, port), Handler)
    url = f"http://{'127.0.0.1' if args.host in ('0.0.0.0', '::', '') else args.host}:{port}/"
    print(f"简谱播放器已启动：{url}  （Ctrl+C 退出）", flush=True)
    if args.host in ("0.0.0.0", "::", ""):
        print(f"正在监听所有网卡，其他机器用 http://<这台机器的地址>:{port}/ 访问", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
