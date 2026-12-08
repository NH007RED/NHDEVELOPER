#!/usr/bin/env python3
# NH Video AI — GitHub Actions Cloud Render Pipeline
# Hybrid Baby (Leda via Gemini TTS) + Free Edge-TTS fallback + Playwright 30FPS + FFmpeg MP4
import asyncio, base64, json, os, struct, subprocess, sys
from pathlib import Path

WIDTH = int(os.environ.get("NH_VIDEO_WIDTH", "1920"))
HEIGHT = int(os.environ.get("NH_VIDEO_HEIGHT", "1080"))
VOICE_ID = os.environ.get("NH_VOICE_ID", "baby_leda").strip().lower()
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
FPS = 30

WORK = Path(".").resolve()
DIST = WORK / "dist"
AUDIO_DIR = WORK / "_nh_audio"
DIST.mkdir(parents=True, exist_ok=True)
AUDIO_DIR.mkdir(parents=True, exist_ok=True)


def write_wav_from_pcm(pcm_bytes: bytes, out_wav: Path, sample_rate: int = 24000):
    num_channels = 1
    bits_per_sample = 16
    byte_rate = sample_rate * num_channels * bits_per_sample // 8
    block_align = num_channels * bits_per_sample // 8
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + len(pcm_bytes), b"WAVE",
        b"fmt ", 16, 1, num_channels, sample_rate, byte_rate, block_align, bits_per_sample,
        b"data", len(pcm_bytes),
    )
    out_wav.write_bytes(header + pcm_bytes)


def try_gemini_leda_tts(text: str, out_mp3: Path) -> bool:
    if not GEMINI_KEY:
        return False
    try:
        import requests
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash-preview-tts:generateContent?key={GEMINI_KEY}"
        payload = {
            "contents": [{"parts": [{"text": f"Speak warmly and clearly in natural Hindi-English: {text}"}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": "Leda"}}},
            },
        }
        r = requests.post(url, json=payload, timeout=45)
        if r.status_code != 200:
            print(f"[TTS] Gemini Leda HTTP {r.status_code} — falling back to Edge-TTS")
            return False
        data = r.json()
        parts = data["candidates"][0]["content"]["parts"]
        b64 = parts[0]["inlineData"]["data"]
        pcm = base64.b64decode(b64)
        tmp_wav = out_mp3.with_suffix(".wav")
        write_wav_from_pcm(pcm, tmp_wav)
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(tmp_wav), "-ar", "44100", "-ac", "1", "-b:a", "192k", str(out_mp3)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        tmp_wav.unlink(missing_ok=True)
        return out_mp3.is_file() and out_mp3.stat().st_size > 1000
    except Exception as e:
        print(f"[TTS] Gemini Leda error ({e}) — falling back to Edge-TTS")
        return False


async def generate_edge_tts(text: str, voice_name: str, out_mp3: Path):
    import edge_tts
    comm = edge_tts.Communicate(text, voice_name)
    await comm.save(str(out_mp3))


def probe_duration(path: Path) -> float:
    out = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
    ]).decode().strip()
    return max(1.5, float(out))


def make_silence_mp3(out_mp3: Path, duration: float = 4.0):
    subprocess.run([
        "ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
        "-t", f"{duration:.2f}", "-q:a", "4", str(out_mp3),
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


async def build_audio_track(scenes: list):
    edge_voice = {
        "baby_leda": "hi-IN-SwaraNeural",
        "swara": "hi-IN-SwaraNeural",
        "madhur": "hi-IN-MadhurNeural",
        "aria": "en-US-AriaNeural",
    }.get(VOICE_ID, "hi-IN-SwaraNeural")

    durations = []
    audio_files = []
    for idx, sc in enumerate(scenes):
        txt = str(sc.get("text", "")).strip()
        hint = float(sc.get("duration_hint", 5.0))
        mp3 = AUDIO_DIR / f"scene_{idx:03d}.mp3"
        if not txt:
            make_silence_mp3(mp3, hint)
        else:
            ok = False
            if VOICE_ID == "baby_leda":
                ok = try_gemini_leda_tts(txt, mp3)
            if not ok:
                try:
                    await generate_edge_tts(txt, edge_voice, mp3)
                    ok = mp3.is_file() and mp3.stat().st_size > 500
                except Exception as e:
                    print(f"[TTS] Edge-TTS error on scene {idx}: {e}")
            if not ok:
                make_silence_mp3(mp3, hint)
        dur = probe_duration(mp3)
        durations.append(round(dur, 3))
        audio_files.append(mp3)
        print(f"[AUDIO] Scene {idx+1}: {dur:.2f}s ({mp3.name})")

    concat_txt = AUDIO_DIR / "concat.txt"
    concat_txt.write_text("\n".join(f"file '{p.as_posix()}'" for p in audio_files), encoding="utf-8")
    merged_audio = AUDIO_DIR / "full_voiceover.mp3"
    subprocess.run([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt),
        "-ar", "44100", "-ac", "2", "-b:a", "192k", str(merged_audio),
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return durations, merged_audio


def render_html_canvas(durations: list, merged_audio: Path, out_mp4: Path):
    from playwright.sync_api import sync_playwright
    total_sec = sum(durations)
    total_frames = max(30, int(round(total_sec * FPS)))
    html_file = WORK / "index.html"
    assert html_file.is_file(), "index.html not found in repository root!"

    ffmpeg_cmd = [
        "ffmpeg", "-y",
        "-f", "image2pipe", "-vcodec", "mjpeg", "-r", str(FPS), "-i", "-",
        "-i", str(merged_audio),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart",
        str(out_mp4),
    ]
    proc = subprocess.Popen(ffmpeg_cmd, stdin=subprocess.PIPE)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-gpu-sandbox"])
        page = browser.new_page(viewport={"width": WIDTH, "height": HEIGHT})
        page.goto(html_file.as_uri(), wait_until="networkidle")
        page.evaluate("(durs) => { window.__NH_DURATIONS = durs; }", durations)
        has_render_fn = page.evaluate("() => typeof window.renderFrame === 'function'")
        print(f"[RENDER] Starting {total_frames} frames ({total_sec:.1f}s @ {FPS}fps, {WIDTH}x{HEIGHT}), deterministic={has_render_fn}")

        for f in range(total_frames):
            t_sec = f / float(FPS)
            if has_render_fn:
                page.evaluate("(t) => window.renderFrame(t)", t_sec)
            else:
                page.wait_for_timeout(int(1000 / FPS))
            jpg_bytes = page.screenshot(type="jpeg", quality=92)
            proc.stdin.write(jpg_bytes)
            if f % (FPS * 5) == 0:
                print(f"[RENDER] Progress: {int(f * 100 / total_frames)}% ({f}/{total_frames})")

        browser.close()

    proc.stdin.close()
    ret = proc.wait()
    if ret != 0:
        raise RuntimeError(f"FFmpeg exited with code {ret}")
    print(f"[DONE] Rendered {out_mp4} ({out_mp4.stat().st_size:,} bytes)")


def main():
    if (WORK / "render.py").is_file() and not (WORK / "index.html").is_file():
        subprocess.run([sys.executable, "render.py"], check=True)
        return

    scenes_path = WORK / "scenes.json"
    if scenes_path.is_file():
        scenes = json.loads(scenes_path.read_text(encoding="utf-8"))
        if isinstance(scenes, dict) and "scenes" in scenes:
            scenes = scenes["scenes"]
    else:
        scenes = [{"id": 1, "text": "Welcome to NH Video AI.", "duration_hint": 6.0}]

    durations, merged_audio = asyncio.run(build_audio_track(scenes))
    render_html_canvas(durations, merged_audio, DIST / "final_video.mp4")


if __name__ == "__main__":
    main()
