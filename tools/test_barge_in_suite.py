#!/usr/bin/env python3
"""多场景语音打断自动化回归测试套件（Korvo S3 网关实机测试）。

覆盖场景：
  1. aec_duplex_probe        : 全双工 4 槽 TDM + MIC3 硬件回采 + ESP-SR AEC 回声抑制实测
  2. single_turn_no_barge    : 单轮对话（无二次唤醒），验证播音回声不误唤醒且 AEC 正常退出
  3. mid_tts_barge_query     : TTS 播报中途打断并切换新问句（长故事 -> 现在几点了）
  4. mid_tts_barge_mcp       : TTS 播报中途打断并触发只读 MCP 工具调用（长故事 -> 现在有哪些灯开着）
  5. early_barge_waiting     : WAITING_REPLY 阶段早期打断（TTS 尚未开播即二次唤醒）
  6. bare_wake_stop          : 仅说“你好小智”打断闭嘴（无后续指令），验证干净退回待机无死循环
  7. chained_double_barge    : 连续三轮双次打断（长故事 -> 再讲一个长故事 -> 现在几点了）

用法示例：
  python3 tools/test_barge_in_suite.py 192.168.31.121 --token "$GW_TOKEN" --serial /dev/ttyACM0
  python3 tools/test_barge_in_suite.py 192.168.31.121 --token-file local/credentials.md --cases aec_duplex_probe,mid_tts_barge_query
"""
import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import wave

try:
    import serial
except ImportError:
    serial = None


OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
TTS_OPENER = urllib.request.build_opener()


def read_token_from_file(path):
    text = open(path, "r", encoding="utf-8", errors="replace").read()
    m = re.search(r"(?:token|Token|TOKEN)[^\n:：]*[:：]\s*`?([A-Za-z0-9._-]+)`?", text)
    if not m:
        raise ValueError("无法从文件解析 token: %s" % path)
    return m.group(1)


def silence_pcm(seconds):
    return b"\x00\x00" * int(round(16000 * seconds))


def synthesize_zh_pcm(text, cache_dir):
    """使用 Google TTS + GStreamer 生成 16 kHz / 16-bit / mono PCM 并按文本哈希缓存。"""
    os.makedirs(cache_dir, exist_ok=True)
    key = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    wav_path = os.path.join(cache_dir, f"tts_{key}.wav")
    if not os.path.exists(wav_path):
        mp3_path = os.path.join(cache_dir, f"tts_{key}.mp3")
        url = (
            "https://translate.google.com/translate_tts?ie=UTF-8&client=tw-ob&tl=zh-CN&q="
            + urllib.parse.quote(text)
        )
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with TTS_OPENER.open(req, timeout=15) as resp:
            mp3_bytes = resp.read()
        with open(mp3_path, "wb") as f:
            f.write(mp3_bytes)
        cmd = [
            "gst-launch-1.0",
            "-q",
            "filesrc",
            f"location={mp3_path}",
            "!",
            "decodebin",
            "!",
            "audioconvert",
            "!",
            "audioresample",
            "!",
            "audio/x-raw,format=S16LE,rate=16000,channels=1",
            "!",
            "wavenc",
            "!",
            "filesink",
            f"location={wav_path}",
        ]
        subprocess.run(cmd, check=True)
        try:
            os.remove(mp3_path)
        except OSError:
            pass
    with wave.open(wav_path, "rb") as w:
        if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, 16000):
            raise ValueError(f"缓存 WAV 格式不符: {wav_path}")
        return w.readframes(w.getnframes())


def http_get_json(host, token, path, timeout=15):
    req = urllib.request.Request(
        f"http://{host}{path}",
        method="GET",
        headers={"Authorization": "Bearer " + token},
    )
    with OPENER.open(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8", errors="replace"))


def post_wake_test(host, token, pcm, barge_delay_ms=3500):
    url = f"http://{host}/api/wake/test?barge_delay_ms={int(barge_delay_ms)}"
    req = urllib.request.Request(
        url,
        data=pcm,
        method="POST",
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/octet-stream",
        },
    )
    with OPENER.open(req, timeout=30) as resp:
        return resp.status, resp.read().decode("utf-8", errors="replace")


class SerialCapture:
    def __init__(self, port, baud=115200):
        self.port = port
        self.baud = baud
        self.ser = None

    def open(self):
        if not self.port:
            return
        if serial is None:
            raise RuntimeError("需要 pyserial 才能监听串口日志")
        s = serial.Serial()
        s.port = self.port
        s.baudrate = self.baud
        s.timeout = 0.2
        s.dtr = False
        s.rts = False
        s.open()
        self.ser = s
        # 打开 CH343 串口可能触发一次复位，等待设备重新连上 Wi-Fi 并就绪
        t0 = time.time()
        boot_buf = ""
        while time.time() - t0 < 6.0:
            chunk = s.read(s.in_waiting or 1)
            if chunk:
                boot_buf += chunk.decode("utf-8", errors="replace")
                if "gw_cloud: connected" in boot_buf or "Open codec device OK" in boot_buf:
                    time.sleep(0.5)
                    break
        self.drain()

    def drain(self):
        if not self.ser:
            return
        time.sleep(0.2)
        while self.ser.in_waiting:
            self.ser.read(self.ser.in_waiting)
            time.sleep(0.05)

    def read_until(self, marker, timeout_s, verbose=False):
        if not self.ser:
            time.sleep(min(timeout_s, 12.0))
            return ""
        t0 = time.time()
        buf = ""
        while time.time() - t0 < timeout_s:
            chunk = self.ser.read(self.ser.in_waiting or 1)
            if chunk:
                txt = chunk.decode("utf-8", errors="replace")
                buf += txt
                if verbose:
                    sys.stdout.write(txt)
                    sys.stdout.flush()
                if marker in buf:
                    # 再收集一小段尾日志（如 gw_cloud: connected / wake_resume）
                    end_t = time.time() + 1.5
                    while time.time() < end_t:
                        tail = self.ser.read(self.ser.in_waiting or 1)
                        if tail:
                            t = tail.decode("utf-8", errors="replace")
                            buf += t
                            if verbose:
                                sys.stdout.write(t)
                                sys.stdout.flush()
                    break
        return buf

    def close(self):
        if self.ser:
            self.ser.close()
            self.ser = None


def check_no_crash(log):
    bad = [
        "assert failed",
        "Guru Meditation",
        "stack overflow",
        "Rebooting...",
        "duplex RX release failed",
        "duplex TX release failed",
        "TTS worker did not finish",
        "mclk/bclk ratio",
    ]
    hits = [b for b in bad if b in log]
    return hits


def run_case_aec_duplex_probe(host, token, ser, _cache, _verbose):
    ser.drain()
    status, data = http_get_json(host, token, "/api/audio/aec", timeout=20)
    log = ser.read_until("Open codec device OK", timeout_s=3.0, verbose=_verbose) if ser.ser else ""
    crashes = check_no_crash(log)
    in_msq = data.get("aec_in_msq", 0)
    out_msq = max(data.get("aec_out_msq", 0), 1)
    atten_db = 10.0 * math.log10(in_msq / out_msq) if in_msq > 0 else 0.0
    q_ref = data.get("quiet_msq", [0, 0, 0, 0])[1]
    p_ref = data.get("play_msq", [0, 0, 0, 0])[1]
    eff_rate = data.get("eff_rate", 0)
    avg_us = data.get("aec_avg_us", 0)
    checks = {
        "http_200": status == 200 and data.get("ok") is True,
        "aec_ok": data.get("aec_ok") is True,
        "mic3_loopback_active": p_ref > max(q_ref * 10, 1000),
        "echo_atten_ge_10db": atten_db >= 10.0,
        "rate_16k": 14500 <= eff_rate <= 17500,
        "cpu_under_15ms": 0 < avg_us < 15000,
        "no_crash": not crashes,
    }
    ok = all(checks.values())
    detail = (
        f"ref_ch={data.get('ref_ch')} mic3_msq={q_ref:.0f}->{p_ref:.0f} "
        f"aec={in_msq:.0f}->{out_msq:.0f} ({atten_db:.1f}dB) "
        f"avg_us={avg_us:.0f} rate={eff_rate:.0f} int_delta={data.get('int_delta')}"
    )
    return ok, detail, checks


def run_wake_case(host, token, ser, pcm, barge_delay_ms, timeout_s, validator, verbose):
    ser.drain()
    status, body = post_wake_test(host, token, pcm, barge_delay_ms=barge_delay_ms)
    if status != 200:
        return False, f"HTTP {status}: {body}", {"http_200": False}
    log = ser.read_until("local wake/reply/cloud complete", timeout_s=timeout_s, verbose=verbose)
    crashes = check_no_crash(log)
    checks, detail = validator(log)
    checks["no_crash"] = not crashes
    if crashes:
        detail += f" CRASH={crashes}"
    return all(checks.values()), detail, checks


def run_case_single_turn_no_barge(host, token, ser, cache, verbose):
    u1 = synthesize_zh_pcm("你好小智，现在几点了", cache)
    pcm = silence_pcm(0.4) + u1 + silence_pcm(1.0)

    def validate(log):
        stt = re.findall(r"gw_voice_ws: stt: (.+)", log)
        aec_line = re.search(r"duplex aec: ([^\r\n]+)", log)
        aec_reduced = False
        if aec_line:
            m_in = re.search(r"in_msq=(\d+)", aec_line.group(1))
            m_out = re.search(r"out_msq=(\d+)", aec_line.group(1))
            if m_in and m_out:
                in_v, out_v = int(m_in.group(1)), int(m_out.group(1))
                aec_reduced = in_v > 500 and out_v * 4 < in_v
        checks = {
            "detections_1": "detections=1" in log,
            "barge_mic_ready": "barge-in channels ready=1" in log,
            "tts_played": "gw_voice_ws: tts: start" in log and "gw_voice_ws: tts: stop" in log,
            "live_aec_attenuated": aec_reduced,
            "no_false_barge_in": "detected=0" in log and "barge-in wake word detected" not in log,
            "completed": "local wake/reply/cloud complete" in log,
        }
        detail = f"stt={stt} aec=({aec_line.group(1) if aec_line else 'none'})"
        return checks, detail

    return run_wake_case(host, token, ser, pcm, 3500, 28, validate, verbose)


def run_case_mid_tts_barge_query(host, token, ser, cache, verbose):
    u1 = synthesize_zh_pcm("你好小智，给我讲一个长故事", cache)
    u2 = synthesize_zh_pcm("你好小智，现在几点了", cache)
    pcm = silence_pcm(0.4) + u1 + silence_pcm(1.0) + u2 + silence_pcm(1.0)

    def validate(log):
        stt = re.findall(r"gw_voice_ws: stt: (.+)", log)
        checks = {
            "detections_2": "detections=2" in log,
            "turn1_tts_started": "gw_voice_ws: tts: start" in log,
            "barge_detected": "barge-in wake word detected" in log,
            "cancelled_old": "barge-in: cancelling old TTS/session" in log,
            "turn2_stt_time": any("几点" in s or "时间" in s for s in stt),
            "completed": "local wake/reply/cloud complete" in log,
        }
        return checks, f"stt={stt}"

    return run_wake_case(host, token, ser, pcm, 3500, 40, validate, verbose)


def run_case_mid_tts_barge_mcp(host, token, ser, cache, verbose):
    u1 = synthesize_zh_pcm("你好小智，给我讲一个长故事", cache)
    u2 = synthesize_zh_pcm("你好小智，现在有哪些灯开着", cache)
    pcm = silence_pcm(0.4) + u1 + silence_pcm(1.0) + u2 + silence_pcm(1.0)

    def validate(log):
        stt = re.findall(r"gw_voice_ws: stt: (.+)", log)
        checks = {
            "detections_2": "detections=2" in log,
            "barge_detected": "barge-in wake word detected" in log,
            "cancelled_old": "barge-in: cancelling old TTS/session" in log,
            "mcp_tool_called": "mcp reply method=tools/call" in log,
            "completed": "local wake/reply/cloud complete" in log,
        }
        return checks, f"stt={stt}"

    return run_wake_case(host, token, ser, pcm, 3500, 45, validate, verbose)


def run_case_early_barge_waiting(host, token, ser, cache, verbose):
    u1 = synthesize_zh_pcm("你好小智，给我讲一个长故事", cache)
    u2 = synthesize_zh_pcm("你好小智，现在几点了", cache)
    pcm = silence_pcm(0.4) + u1 + silence_pcm(1.0) + u2 + silence_pcm(1.0)

    def validate(log):
        stt = re.findall(r"gw_voice_ws: stt: (.+)", log)
        checks = {
            "detections_2": "detections=2" in log,
            "barge_detected": "barge-in wake word detected" in log,
            "cancelled_early": "barge-in: cancelling old TTS/session" in log,
            "turn2_stt_time": any("几点" in s or "时间" in s for s in stt),
            "completed": "local wake/reply/cloud complete" in log,
        }
        return checks, f"stt={stt}"

    # barge_delay_ms=100 -> 二次唤醒在 WAITING_REPLY 阶段触发（TTS 尚未开始）
    return run_wake_case(host, token, ser, pcm, 100, 40, validate, verbose)


def run_case_bare_wake_stop(host, token, ser, cache, verbose):
    u1 = synthesize_zh_pcm("你好小智，给我讲一个长故事", cache)
    u2 = synthesize_zh_pcm("你好小智", cache)
    pcm = silence_pcm(0.4) + u1 + silence_pcm(1.0) + u2 + silence_pcm(1.5)

    def validate(log):
        stt = re.findall(r"gw_voice_ws: stt: (.+)", log)
        checks = {
            "detections_2": "detections=2" in log,
            "barge_detected": "barge-in wake word detected" in log,
            "cancelled_old": "barge-in: cancelling old TTS/session" in log,
            "turn2_exited_cleanly": "file test: cloud session 2" in log,
            "completed_no_loop": "local wake/reply/cloud complete" in log,
        }
        return checks, f"stt={stt}"

    return run_wake_case(host, token, ser, pcm, 3500, 45, validate, verbose)


def run_case_chained_double_barge(host, token, ser, cache, verbose):
    u1 = synthesize_zh_pcm("你好小智，给我讲一个长故事", cache)
    u2 = synthesize_zh_pcm("你好小智，再给我讲一个长故事", cache)
    u3 = synthesize_zh_pcm("你好小智，现在几点了", cache)
    pcm = silence_pcm(0.3) + u1 + silence_pcm(0.8) + u2 + silence_pcm(0.8) + u3 + silence_pcm(0.8)

    def validate(log):
        stt = re.findall(r"gw_voice_ws: stt: (.+)", log)
        barge_hits = log.count("barge-in wake word detected")
        cancels = log.count("barge-in: cancelling old TTS/session")
        checks = {
            "detections_3": "detections=3" in log,
            "two_barge_hits": barge_hits >= 2,
            "two_cancels": cancels >= 2,
            "turn3_ran": "file test: cloud session 3" in log,
            "turn3_stt_time": any("几点" in s or "时间" in s for s in stt),
            "completed": "local wake/reply/cloud complete" in log,
        }
        return checks, f"barge_hits={barge_hits} cancels={cancels} stt={stt}"

    return run_wake_case(host, token, ser, pcm, 3000, 65, validate, verbose)


CASES = [
    ("aec_duplex_probe", run_case_aec_duplex_probe),
    ("single_turn_no_barge", run_case_single_turn_no_barge),
    ("mid_tts_barge_query", run_case_mid_tts_barge_query),
    ("mid_tts_barge_mcp", run_case_mid_tts_barge_mcp),
    ("early_barge_waiting", run_case_early_barge_waiting),
    ("bare_wake_stop", run_case_bare_wake_stop),
    ("chained_double_barge", run_case_chained_double_barge),
]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("host", help="网关 IP，例如 192.168.31.121")
    parser.add_argument("--token", help="网关 Bearer token")
    parser.add_argument("--token-file", help="从本地凭据文件读取 token（不会打印）")
    parser.add_argument("--serial", default="/dev/ttyACM0", help="串口设备（默认 /dev/ttyACM0）")
    parser.add_argument("--cases", default="", help="逗号分隔的用例名；留空运行全部用例")
    parser.add_argument("--cache-dir", default=os.path.join(tempfile.gettempdir(), "espgw_barge_tts_cache"))
    parser.add_argument("--verbose", action="store_true", help="实时打印串口日志")
    args = parser.parse_args()

    token = args.token or (read_token_from_file(args.token_file) if args.token_file else None)
    if not token:
        parser.error("必须提供 --token 或 --token-file")

    selected = [c.strip() for c in args.cases.split(",") if c.strip()] if args.cases else [n for n, _ in CASES]
    case_map = dict(CASES)
    for name in selected:
        if name not in case_map:
            parser.error(f"未知用例: {name}（可选: {', '.join(case_map)}）")

    ser = SerialCapture(args.serial)
    ser.open()
    try:
        # 确认网关可达
        status, info = http_get_json(args.host, token, "/api/info", timeout=5)
        print(f"目标网关 {args.host}: {info.get('project')} v{info.get('version')} (HTTP {status})")
        results = []
        for idx, name in enumerate(selected, 1):
            print(f"\n[{idx}/{len(selected)}] 运行用例: {name} ...", flush=True)
            t0 = time.time()
            try:
                ok, detail, checks = case_map[name](args.host, token, ser, args.cache_dir, args.verbose)
            except Exception as exc:
                ok, detail, checks = False, f"EXCEPTION: {exc}", {}
            dt = time.time() - t0
            mark = "PASS" if ok else "FAIL"
            print(f"  -> {mark} ({dt:.1f}s): {detail}")
            if not ok:
                failed = [k for k, v in checks.items() if not v]
                print(f"     失败项: {failed}")
            results.append((name, ok, dt, detail))
            # 用例间隔，确保 MQTT 与待机唤醒完全恢复
            time.sleep(2.5)
    finally:
        ser.close()

    passed = sum(1 for _, ok, _, _ in results if ok)
    print("\n================ 测试汇总 ================")
    for name, ok, dt, detail in results:
        print(f"[{'PASS' if ok else 'FAIL'}] {name:24s} ({dt:4.1f}s)  {detail}")
    print(f"总计: {passed}/{len(results)} 通过")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
