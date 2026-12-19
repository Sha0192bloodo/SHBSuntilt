import os
import uuid
import threading
import subprocess
from pathlib import Path
from flask import Flask, render_template, request, jsonify, send_from_directory
import yt_dlp
import whisper
from deep_translator import GoogleTranslator

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024 * 1024  # 2GB max upload

BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"
OUTPUT_DIR = BASE_DIR / "outputs"
UPLOAD_DIR.mkdir(exist_ok=True)
OUTPUT_DIR.mkdir(exist_ok=True)

jobs = {}
whisper_model = None
model_lock = threading.Lock()


def get_whisper_model(model_size="tiny"):
    global whisper_model
    with model_lock:
        if whisper_model is None:
            whisper_model = whisper.load_model(model_size)
    return whisper_model


def format_timestamp(seconds: float) -> str:
    millis = int((seconds - int(seconds)) * 1000)
    seconds = int(seconds)
    mins, secs = divmod(seconds, 60)
    hours, mins = divmod(mins, 60)
    return f"{hours:02d}:{mins:02d}:{secs:02d},{millis:03d}"


def translate_batch_to_kurdish(texts: list[str], target_lang: str = "ckb", batch_size: int = 25) -> list[str]:
    if not texts:
        return []
    translator = GoogleTranslator(source="auto", target=target_lang)
    results = []
    delimiter = "\n|||\n"

    for i in range(0, len(texts), batch_size):
        chunk = [t.strip() if t.strip() else " " for t in texts[i:i + batch_size]]
        joined = delimiter.join(chunk)
        try:
            translated_joined = translator.translate(joined)
            parts = translated_joined.split("|||")
            if len(parts) == len(chunk):
                results.extend([p.strip() for p in parts])
            else:
                for t in chunk:
                    try:
                        results.append(translator.translate(t) or t)
                    except Exception:
                        results.append(t)
        except Exception:
            results.extend(chunk)
    return results


def generate_srt(segments, target_lang="ckb", job_id=None):
    total = len(segments)
    raw_texts = [seg.get("text", "").strip() for seg in segments]

    if job_id:
        jobs[job_id]["message"] = f"وەرگێڕانی خێرای {total} ڕستە بە کۆمەڵ بۆ سەر زمانی کوردی..."
        jobs[job_id]["progress"] = 55

    translated_texts = translate_batch_to_kurdish(raw_texts, target_lang=target_lang, batch_size=25)

    srt_lines = []
    for i, (seg, ku_text) in enumerate(zip(segments, translated_texts), start=1):
        start = format_timestamp(seg["start"])
        end = format_timestamp(seg["end"])
        srt_lines.append(f"{i}")
        srt_lines.append(f"{start} --> {end}")
        srt_lines.append(ku_text)
        srt_lines.append("")

    if job_id:
        jobs[job_id]["progress"] = 75
    return "\n".join(srt_lines)


def ffmpeg_escape_path(path_str: str) -> str:
    p = str(Path(path_str).resolve()).replace("\\", "/")
    p = p.replace(":", r"\:")
    p = p.replace("'", r"\'")
    return p


def download_youtube_video(url: str, output_path: Path) -> Path:
    ydl_opts = {
        "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "outtmpl": str(output_path),
        "merge_output_format": "mp4",
        "quiet": True,
        "no_warnings": True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.download([url])
    return output_path


def process_video_job(
    job_id,
    input_mode,
    video_path,
    youtube_url,
    logo_path,
    logo_width,
    logo_x,
    logo_y,
    logo_opacity,
    font_size,
    font_color,
    sub_bg,
    whisper_size,
    target_lang,
):
    try:
        job_dir = UPLOAD_DIR / job_id
        job_dir.mkdir(exist_ok=True)

        if input_mode == "youtube":
            jobs[job_id]["status"] = "downloading"
            jobs[job_id]["progress"] = 10
            jobs[job_id]["message"] = "داگرتنی ڤیدیۆ لە یوتوب..."
            video_path = job_dir / "input_video.mp4"
            download_youtube_video(youtube_url, video_path)
        else:
            jobs[job_id]["progress"] = 15
            jobs[job_id]["message"] = "ئامادەکردنی ڤیدیۆ ئەپڵۆدکراوەکە..."

        if not video_path or not video_path.exists():
            raise FileNotFoundError("فایلی ڤیدیۆکە نەدۆزرایەوە.")

        jobs[job_id]["status"] = "transcribing"
        jobs[job_id]["progress"] = 25
        jobs[job_id]["message"] = "دەرهێنانی دەنگ و ناسینەوەی قسەکان بە خێرایی (Whisper AI)..."
        model = get_whisper_model(whisper_size)
        result = model.transcribe(str(video_path), fp16=False)
        segments = result.get("segments", [])

        if not segments:
            raise ValueError("هیچ دەنگ یان قسەیەک لەناو ڤیدیۆکەدا نەدۆزرایەوە بۆ ژێرنووسکردن.")

        jobs[job_id]["status"] = "translating"
        jobs[job_id]["progress"] = 45
        srt_content = generate_srt(segments, target_lang=target_lang, job_id=job_id)
        srt_path = OUTPUT_DIR / f"{job_id}_kurdish.srt"
        srt_path.write_text(srt_content, encoding="utf-8")

        jobs[job_id]["status"] = "rendering"
        jobs[job_id]["progress"] = 80
        jobs[job_id]["message"] = "لکاندنی خێرای ژێرنووس و لۆگۆ (FFmpeg Ultrafast)..."

        output_video = OUTPUT_DIR / f"{job_id}_subtitled_shablod.mp4"
        escaped_srt = ffmpeg_escape_path(str(srt_path))

        hex_c = font_color.lstrip("#")
        if len(hex_c) == 6:
            r, g, b = hex_c[0:2], hex_c[2:4], hex_c[4:6]
            ass_color = f"&H00{b}{g}{r}"
        else:
            ass_color = "&H00FFFFFF"

        if sub_bg == "yes":
            sub_style = (
                f"FontName=Noto Sans Arabic,FontSize={font_size},"
                f"PrimaryColour={ass_color},OutlineColour=&H00000000,"
                f"BackColour=&H80000000,BorderStyle=3,Outline=2,Shadow=0,"
                f"MarginV=28,Alignment=2"
            )
        else:
            sub_style = (
                f"FontName=Noto Sans Arabic,FontSize={font_size},"
                f"PrimaryColour={ass_color},OutlineColour=&H00000000,"
                f"BackColour=&H00000000,BorderStyle=1,Outline=2,Shadow=1,"
                f"MarginV=28,Alignment=2"
            )

        cmd = ["ffmpeg", "-y", "-i", str(video_path)]

        if logo_path and logo_path.exists():
            cmd.extend(["-i", str(logo_path)])
            opacity_val = max(0.1, min(1.0, logo_opacity))
            filter_complex = (
                f"[1:v]scale={logo_width}:-1,format=rgba,"
                f"colorchannelmixer=aa={opacity_val}[logo];"
                f"[0:v][logo]overlay={logo_x}:{logo_y}[with_logo];"
                f"[with_logo]subtitles='{escaped_srt}':force_style='{sub_style}'[vout]"
            )
            cmd.extend([
                "-filter_complex", filter_complex,
                "-map", "[vout]",
                "-map", "0:a?",
                "-c:v", "libx264",
                "-preset", "ultrafast",
                "-crf", "23",
                "-c:a", "copy",
                str(output_video),
            ])
        else:
            vf_filter = f"subtitles='{escaped_srt}':force_style='{sub_style}'"
            cmd.extend([
                "-vf", vf_filter,
                "-c:v", "libx264",
                "-preset", "ultrafast",
                "-crf", "23",
                "-c:a", "copy",
                str(output_video),
            ])

        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(f"هەڵە لە پرۆسەی FFmpeg: {proc.stderr[-500:]}")

        jobs[job_id]["status"] = "done"
        jobs[job_id]["progress"] = 100
        jobs[job_id]["message"] = "تەواو بوو! ڤیدیۆکەت بە ژێرنووسی کوردی و لۆگۆ ئامادەیە."
        jobs[job_id]["video_url"] = f"/download/{output_video.name}"
        jobs[job_id]["srt_url"] = f"/download/{srt_path.name}"

    except Exception as e:
        jobs[job_id]["status"] = "error"
        jobs[job_id]["progress"] = 0
        jobs[job_id]["message"] = f"هەڵە ڕوویدا: {str(e)}"


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/process", methods=["POST"])
def process():
    job_id = uuid.uuid4().hex[:10]
    job_dir = UPLOAD_DIR / job_id
    job_dir.mkdir(exist_ok=True)

    input_mode = request.form.get("input_mode", "upload")
    youtube_url = request.form.get("youtube_url", "").strip()
    whisper_size = request.form.get("whisper_size", "tiny")
    target_lang = request.form.get("target_lang", "ckb")

    logo_width = int(request.form.get("logo_width", 140))
    logo_x = int(request.form.get("logo_x", 24))
    logo_y = int(request.form.get("logo_y", 24))
    logo_opacity = float(request.form.get("logo_opacity", 0.9))

    font_size = int(request.form.get("font_size", 22))
    font_color = request.form.get("font_color", "#FFFFFF")
    sub_bg = request.form.get("sub_bg", "yes")

    video_path = None
    if input_mode == "upload":
        if "video_file" not in request.files or request.files["video_file"].filename == "":
            return jsonify({"error": "تکایە فایلێکی ڤیدیۆ هەڵبژێرە."}), 400
        vfile = request.files["video_file"]
        ext = Path(vfile.filename).suffix or ".mp4"
        video_path = job_dir / f"uploaded_video{ext}"
        vfile.save(str(video_path))
    else:
        if not youtube_url or not ("youtube.com" in youtube_url or "youtu.be" in youtube_url):
            return jsonify({"error": "تکایە لینکێکی دروستی یوتوب دابنێ."}), 400

    logo_path = None
    if "logo_file" in request.files and request.files["logo_file"].filename != "":
        lfile = request.files["logo_file"]
        lext = Path(lfile.filename).suffix or ".png"
        logo_path = job_dir / f"logo{lext}"
        lfile.save(str(logo_path))

    jobs[job_id] = {
        "status": "starting",
        "progress": 5,
        "message": "دەستپێکردنی پرۆسەکە...",
        "video_url": None,
        "srt_url": None,
    }

    thread = threading.Thread(
        target=process_video_job,
        args=(
            job_id,
            input_mode,
            video_path,
            youtube_url,
            logo_path,
            logo_width,
            logo_x,
            logo_y,
            logo_opacity,
            font_size,
            font_color,
            sub_bg,
            whisper_size,
            target_lang,
        ),
        daemon=True,
    )
    thread.start()

    return jsonify({"job_id": job_id})


@app.route("/status/<job_id>")
def status(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    return jsonify(job)


@app.route("/download/<filename>")
def download(filename):
    return send_from_directory(OUTPUT_DIR, filename, as_attachment=True)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 7860))
    app.run(debug=False, host="0.0.0.0", port=port)
