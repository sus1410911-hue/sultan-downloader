
import os
import re
import asyncio
import tempfile
import subprocess
import logging

from pathlib import Path
from urllib.parse import urlparse
from ipaddress import ip_address

import httpx
import yt_dlp

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ---------------- CONFIG ----------------

TOKEN = "".join(os.environ.get("BOT_TOKEN", "").split())

COBALT_URL = os.environ.get(
    "COBALT_API_URL", ""
).strip().rstrip("/")

COBALT_KEY = os.environ.get(
    "COBALT_API_KEY", ""
).strip()

MAX_SIZE = 49 * 1024 * 1024
MAX_FILES = 10
TIMEOUT = 180

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s"
)

log = logging.getLogger("sultan")


# ---------------- SECURITY ----------------

def validate_url(url):
    url = url.strip()
    parsed = urlparse(url)

    if parsed.scheme not in ("http", "https"):
        raise ValueError("Invalid URL scheme")

    host = parsed.hostname

    if not host:
        raise ValueError("Missing hostname")

    if host.lower() in (
        "localhost",
        "metadata.google.internal"
    ):
        raise ValueError("Local URLs are not allowed")

    try:
        address = ip_address(host)

        if not address.is_global:
            raise ValueError("Private IP not allowed")

    except ValueError as error:
        if "not allowed" in str(error):
            raise

    return url


def is_instagram_url(url):
    host = (urlparse(url).hostname or "").lower()

    return (
        host == "instagram.com"
        or host.endswith(".instagram.com")
    )


def safe_files(folder):
    result = []

    for path in Path(folder).rglob("*"):

        if not path.is_file():
            continue

        if path.suffix.lower() in (
            ".part",
            ".ytdl",
            ".tmp",
            ".json",
            ".txt"
        ):
            continue

        if path.stat().st_size == 0:
            continue

        if path.stat().st_size > MAX_SIZE:
            continue

        result.append(path)

    return sorted(
        result,
        key=lambda item: item.stat().st_size,
        reverse=True
    )[:MAX_FILES]


# ---------------- INSTAGRAM ENGINE ----------------

def instagram_download(url, folder):

    from parth_dl import download

    log.info("Instagram: trying parth-dl")

    result = download(
        url,
        output_path=str(Path(folder)),
        quality="best"
    )

    if isinstance(result, str):
        result = [result]

    files = []

    if isinstance(result, (list, tuple)):
        for item in result:

            path = Path(item)

            if (
                path.is_file()
                and 0 < path.stat().st_size <= MAX_SIZE
            ):
                files.append(path)

    if not files:
        files = safe_files(folder)

    if not files:
        raise RuntimeError(
            "parth-dl returned no downloadable files"
        )

    log.info(
        "parth-dl succeeded: %s files",
        len(files)
    )

    return files


# ---------------- COBALT ENGINE ----------------

async def cobalt_download(url, folder):

    if not COBALT_URL:
        raise RuntimeError("Cobalt API is not configured")

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "SultanDownloader/1.0",
    }

    if COBALT_KEY:
        headers["Authorization"] = f"Api-Key {COBALT_KEY}"

    async with httpx.AsyncClient(
        timeout=TIMEOUT,
        follow_redirects=True
    ) as client:

        response = await client.post(
            COBALT_URL + "/",
            headers=headers,
            json={
                "url": url,
                "videoQuality": "1080",
                "filenameStyle": "basic",
                "downloadMode": "auto",
                "localProcessing": "disabled",
            },
        )

        response.raise_for_status()
        data = response.json()

        if data.get("status") == "picker":

            items = data.get("picker", [])[:MAX_FILES]

            urls = [
                item.get("url")
                for item in items
                if item.get("url")
            ]

        elif data.get("status") in ("tunnel", "redirect"):

            urls = [data.get("url")]

        else:
            raise RuntimeError(
                "Cobalt error: " + str(data.get("error", data))
            )

        files = []

        for index, media_url in enumerate(urls):

            if not media_url:
                continue

            parsed = urlparse(media_url)

            if parsed.scheme not in ("http", "https"):
                continue

            async with client.stream(
                "GET",
                media_url,
                headers={
                    "User-Agent": "SultanDownloader/1.0"
                },
            ) as stream:

                stream.raise_for_status()

                content_length = stream.headers.get(
                    "content-length"
                )

                if (
                    content_length
                    and int(content_length) > MAX_SIZE
                ):
                    continue

                content_type = stream.headers.get(
                    "content-type", ""
                ).split(";")[0].lower()

                extension = {
                    "video/mp4": ".mp4",
                    "image/jpeg": ".jpg",
                    "image/png": ".png",
                    "image/webp": ".webp",
                    "image/gif": ".gif",
                    "audio/mpeg": ".mp3",
                    "audio/mp4": ".m4a",
                }.get(content_type, ".bin")

                target = (
                    Path(folder) /
                    f"cobalt_{index}{extension}"
                )

                size = 0

                with open(target, "wb") as output:

                    async for chunk in stream.aiter_bytes():

                        size += len(chunk)

                        if size > MAX_SIZE:
                            raise RuntimeError(
                                "File exceeds size limit"
                            )

                        output.write(chunk)

                if target.exists() and target.stat().st_size:
                    files.append(target)

        if not files:
            raise RuntimeError(
                "Cobalt returned no files"
            )

        return files


# ---------------- YT-DLP ENGINE ----------------

def ytdlp_download(url, folder):

    options = {
        "format": "best[ext=mp4]/best",
        "outtmpl": str(
            Path(folder) / "%(id)s.%(ext)s"
        ),
        "noplaylist": True,
        "playlistend": 1,
        "max_filesize": MAX_SIZE,
        "quiet": True,
        "no_warnings": False,
        "retries": 3,
        "fragment_retries": 5,
        "socket_timeout": 45,
        "restrictfilenames": True,
        "extractor_retries": 2,
    }

    log.info(
        "Starting yt-dlp version: %s",
        yt_dlp.version.__version__
    )

    with yt_dlp.YoutubeDL(options) as downloader:

        info = downloader.extract_info(
            url,
            download=True
        )

        if not info:
            raise RuntimeError(
                "No media information returned"
            )

    files = safe_files(folder)

    if not files:
        raise RuntimeError(
            "yt-dlp extracted no media files"
        )

    log.info(
        "yt-dlp downloaded %s file(s)",
        len(files)
    )

    return files


# ---------------- GALLERY-DL ENGINE ----------------

def gallery_download(url, folder):

    command = [
        "gallery-dl",
        "--destination",
        folder,
        "--range",
        "1-10",
        url,
    ]

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
    )

    files = safe_files(folder)

    if not files:

        raise RuntimeError(
            (
                result.stderr
                or result.stdout
                or "gallery-dl returned no files"
            )[-1500:]
        )

    return files


# ---------------- SMART ROUTER ----------------

def download_media(url, root):

    engines = []

    if is_instagram_url(url):

        engines.append(
            ("parth-dl", instagram_download)
        )

    engines.extend([
        ("yt-dlp", ytdlp_download),
        ("gallery-dl", gallery_download),
    ])

    errors = []

    for name, engine in engines:

        folder = str(Path(root) / name)

        os.makedirs(folder, exist_ok=True)

        try:

            files = engine(url, folder)

            if files:
                log.info("%s succeeded", name)
                return files, name

        except Exception as error:

            message = (
                f"{name}: {type(error).__name__}: {error}"
            )

            errors.append(message)
            log.warning(message)

    raise RuntimeError(" | ".join(errors))


# ---------------- TELEGRAM ----------------

async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    await update.message.reply_text(
        "أهلاً بك في Sultan Downloader 🎬\n\n"
        "أرسل رابط فيديو أو صورة أو ألبوم "
        "من منصة مدعومة.\n\n"
        "سأختار محرك التنزيل المناسب تلقائياً."
    )


async def send_media(update, files):

    sent = 0
    failed = 0

    for path in files[:MAX_FILES]:

        try:

            with open(path, "rb") as media:

                ext = path.suffix.lower()

                if ext in (
                    ".mp4",
                    ".mov",
                    ".m4v"
                ):

                    await update.message.reply_video(
                        video=media,
                        read_timeout=120,
                        write_timeout=120,
                    )

                elif ext in (
                    ".jpg",
                    ".jpeg",
                    ".png"
                ):

                    await update.message.reply_photo(
                        photo=media
                    )

                else:

                    await update.message.reply_document(
                        document=media,
                        read_timeout=120,
                        write_timeout=120,
                    )

            sent += 1

        except Exception as error:

            log.exception(
                "Telegram send failed: %s",
                error
            )

            failed += 1

    return sent, failed


# ---------------- HANDLE LINKS ----------------

async def handle_link(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    url = update.message.text.strip()

    try:
        url = validate_url(url)

    except Exception:

        await update.message.reply_text(
            "الرابط غير صالح."
        )

        return

    status = await update.message.reply_text(
        "🔎 أفحص الرابط وأختار محرك التنزيل..."
    )

    try:

        with tempfile.TemporaryDirectory() as root:

            files = []
            engine = ""

            if COBALT_URL:

                try:

                    files = await cobalt_download(
                        url,
                        root
                    )

                    engine = "Cobalt"

                except Exception as error:

                    log.warning(
                        "Cobalt failed: %s",
                        error
                    )

            if not files:

                files, engine = await asyncio.to_thread(
                    download_media,
                    url,
                    root
                )

            await status.edit_text(
                f"✅ نجح التحميل بواسطة {engine}\n"
                f"📦 عدد الملفات: {len(files)}\n"
                "جاري الإرسال..."
            )

            sent, failed = await send_media(
                update,
                files
            )

            if sent == 0:
                raise RuntimeError(
                    "No files could be sent"
                )

            message = (
                f"✅ تم إرسال {sent} ملف"
            )

            if failed:
                message += (
                    f"\n⚠️ تعذر إرسال {failed} ملفات"
                )

            await status.edit_text(message)

    except Exception as error:

        log.exception(
            "Download failed: %s",
            error
        )

        await status.edit_text(
            "❌ تعذر تحميل الرابط.\n"
            "سجلات Railway تحتوي على سبب الفشل التفصيلي."
        )


# ---------------- MAIN ----------------

def main():

    if not TOKEN:
        raise RuntimeError(
            "BOT_TOKEN is missing"
        )

    app = (
        Application.builder()
        .token(TOKEN)
        .build()
    )

    app.add_handler(
        CommandHandler("start", start)
    )

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            handle_link
        )
    )

    log.info(
        "Sultan Downloader started"
    )

    app.run_polling()


if __name__ == "__main__":
    main()
