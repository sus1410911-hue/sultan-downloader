
import os
import re
import json
import asyncio
import tempfile
import logging
import subprocess
from pathlib import Path
from urllib.parse import urlparse, urlencode
from ipaddress import ip_address

import httpx
import yt_dlp
from curl_cffi import requests as curl_requests

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ==================================================
# CONFIGURATION
# ==================================================

TOKEN = "".join(os.environ.get("BOT_TOKEN", "").split())

# حساب Telegram المسموح له فقط
OWNER_ID = 857670412

COBALT_URL = os.environ.get(
    "COBALT_API_URL", ""
).strip().rstrip("/")

COBALT_KEY = os.environ.get(
    "COBALT_API_KEY", ""
).strip()

MAX_SIZE = 49 * 1024 * 1024
MAX_FILES = 10
TIMEOUT = 120

INSTAGRAM_APP_ID = "936619743392459"
INSTAGRAM_DOC_ID = "27130156389949648"

INSTAGRAM_ALPHABET = (
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "abcdefghijklmnopqrstuvwxyz"
    "0123456789-_"
)

SUPPORTED_DOMAINS = (
    "instagram.com",
    "tiktok.com",
    "vm.tiktok.com",
    "vt.tiktok.com",
    "youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
    "twitter.com",
    "x.com",
    "facebook.com",
    "fb.watch",
    "snapchat.com",
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)

log = logging.getLogger("sultan")


# ==================================================
# OWNER SECURITY
# ==================================================

def is_owner(update: Update) -> bool:
    user = update.effective_user

    return bool(
        user
        and user.id == OWNER_ID
    )


async def reject_non_owner(update: Update):
    """
    لا نرد على المستخدمين الآخرين.
    لا نكشف لهم أي معلومات عن البوت.
    """
    if not is_owner(update):
        log.warning(
            "Blocked unauthorized Telegram user"
        )
        return True

    return False


# ==================================================
# URL VALIDATION
# ==================================================

def validate_url(url: str) -> str:
    url = url.strip()

    parsed = urlparse(url)

    if parsed.scheme not in ("http", "https"):
        raise ValueError("Invalid URL scheme")

    host = (parsed.hostname or "").lower()

    if not host:
        raise ValueError("Missing hostname")

    if host in ("localhost", "metadata.google.internal"):
        raise ValueError("Local URL not allowed")

    try:
        address = ip_address(host)

        if not address.is_global:
            raise ValueError("Private IP not allowed")

    except ValueError as error:
        if "not allowed" in str(error):
            raise

    allowed = any(
        host == domain or host.endswith("." + domain)
        for domain in SUPPORTED_DOMAINS
    )

    if not allowed:
        raise ValueError("Unsupported website")

    return url


def is_instagram_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()

    return (
        host == "instagram.com"
        or host.endswith(".instagram.com")
    )


# ==================================================
# FILE HELPERS
# ==================================================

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
            ".txt",
        ):
            continue

        size = path.stat().st_size

        if size <= 0 or size > MAX_SIZE:
            continue

        result.append(path)

    return sorted(
        result,
        key=lambda item: item.stat().st_size,
        reverse=True,
    )[:MAX_FILES]


# ==================================================
# INSTAGRAM HELPERS
# ==================================================

def instagram_shortcode(url):
    parsed = urlparse(url)

    parts = [
        item for item in parsed.path.split("/")
        if item
    ]

    for index, part in enumerate(parts[:-1]):
        if part in ("reel", "reels", "p", "tv"):
            return parts[index + 1]

    raise RuntimeError("Instagram shortcode not found")


def shortcode_to_media_id(shortcode):
    value = 0

    for char in shortcode:
        if char not in INSTAGRAM_ALPHABET:
            raise ValueError("Invalid shortcode")

        value = (
            value * 64
            + INSTAGRAM_ALPHABET.index(char)
        )

    return str(value)


def extract_lsd_token(html):
    patterns = [
        r'"LSD"\s*,\s*\[\s*\]\s*,\s*\{\s*"token"\s*:\s*"([^"]+)"',
        r'"lsd"\s*:\s*"([^"]+)"',
    ]

    for pattern in patterns:
        match = re.search(
            pattern,
            html,
            re.IGNORECASE,
        )

        if match:
            return match.group(1)

    raise RuntimeError(
        "Instagram did not provide an LSD token"
    )


def get_media_urls(item):
    results = []

    versions = item.get("video_versions") or []

    if versions:
        versions = sorted(
            versions,
            key=lambda x: (
                (x.get("width") or 0)
                * (x.get("height") or 0)
            ),
            reverse=True,
        )

        for version in versions:
            media_url = version.get("url")

            if media_url:
                results.append((media_url, ".mp4"))

        if results:
            return results[:1]

    image_data = item.get("image_versions2") or {}

    candidates = image_data.get("candidates") or []

    candidates = sorted(
        candidates,
        key=lambda x: (
            (x.get("width") or 0)
            * (x.get("height") or 0)
        ),
        reverse=True,
    )

    for candidate in candidates:
        media_url = candidate.get("url")

        if media_url:
            results.append((media_url, ".jpg"))

    if not results and item.get("display_url"):
        results.append(
            (item["display_url"], ".jpg")
        )

    return results[:1]


def instagram_download(url, folder):
    shortcode = instagram_shortcode(url)
    media_id = shortcode_to_media_id(shortcode)

    log.info(
        "Instagram download started: %s",
        shortcode,
    )

    session = curl_requests.Session(
        impersonate="chrome",
        timeout=TIMEOUT,
    )

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": (
            "text/html,application/xhtml+xml,"
            "application/xml;q=0.9,*/*;q=0.8"
        ),
    }

    try:
        home = session.get(
            "https://www.instagram.com/",
            headers=headers,
            allow_redirects=True,
        )

        log.info(
            "Instagram homepage HTTP %s",
            home.status_code,
        )

        home.raise_for_status()

        lsd = extract_lsd_token(home.text)
        csrf = session.cookies.get("csrftoken") or ""

        graphql_headers = {
            **headers,
            "Accept": "*/*",
            "Origin": "https://www.instagram.com",
            "Referer": url,
            "X-IG-App-ID": INSTAGRAM_APP_ID,
            "X-FB-Friendly-Name": (
                "PolarisLoggedOutDesktopWWWPostRootContentQuery"
            ),
            "X-FB-LSD": lsd,
            "X-CSRFToken": csrf,
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type": (
                "application/x-www-form-urlencoded"
            ),
        }

        variables = json.dumps(
            {"media_id": media_id},
            separators=(",", ":"),
        )

        payload = {
            "lsd": lsd,
            "fb_api_caller_class": "RelayModern",
            "fb_api_req_friendly_name": (
                "PolarisLoggedOutDesktopWWWPostRootContentQuery"
            ),
            "server_timestamps": "true",
            "variables": variables,
            "doc_id": INSTAGRAM_DOC_ID,
        }

        response = session.post(
            "https://www.instagram.com/api/graphql",
            headers=graphql_headers,
            data=urlencode(payload),
            allow_redirects=True,
        )

        log.info(
            "Instagram GraphQL HTTP %s",
            response.status_code,
        )

        response.raise_for_status()

        data = response.json()

        media = (
            data.get("data", {})
            .get("xig_polaris_media")
        )

        product = (
            media.get("if_not_gated_logged_out")
            if isinstance(media, dict)
            else None
        )

        if not isinstance(product, dict):
            raise RuntimeError(
                "Instagram did not return public media. "
                "The post may require login or the query may have changed."
            )

        items = product.get("carousel_media")

        if not isinstance(items, list) or not items:
            items = [product]

        downloads = []

        for item in items[:MAX_FILES]:
            downloads.extend(
                get_media_urls(item)
            )

        if not downloads:
            raise RuntimeError(
                "Instagram media URLs were not found"
            )

        files = []

        for index, (media_url, extension) in enumerate(
            downloads[:MAX_FILES],
            start=1,
        ):
            if not media_url.startswith("https://"):
                continue

            target = (
                Path(folder)
                / f"instagram_{index}{extension}"
            )

            with session.get(
                media_url,
                headers={
                    "User-Agent": headers["User-Agent"],
                    "Referer": "https://www.instagram.com/",
                },
                stream=True,
                allow_redirects=True,
            ) as media_response:

                media_response.raise_for_status()

                size = 0

                with open(target, "wb") as output:
                    for chunk in media_response.iter_content(
                        chunk_size=256 * 1024
                    ):
                        if not chunk:
                            continue

                        size += len(chunk)

                        if size > MAX_SIZE:
                            raise RuntimeError(
                                "Instagram file exceeds Telegram limit"
                            )

                        output.write(chunk)

            if target.exists() and target.stat().st_size:
                files.append(target)

        if not files:
            raise RuntimeError(
                "Instagram returned no downloadable files"
            )

        log.info(
            "Instagram download succeeded: %s files",
            len(files),
        )

        return files

    finally:
        session.close()


# ==================================================
# YT-DLP
# ==================================================

def ytdlp_download(url, folder):
    options = {
        "format": "best[ext=mp4]/best",
        "outtmpl": str(
            Path(folder) / "%(id)s.%(ext)s"
        ),
        "noplaylist": True,
        "playlistend": MAX_FILES,
        "max_filesize": MAX_SIZE,
        "quiet": True,
        "no_warnings": True,
        "retries": 2,
        "fragment_retries": 3,
        "socket_timeout": 30,
        "restrictfilenames": True,
    }

    with yt_dlp.YoutubeDL(options) as downloader:
        downloader.download([url])

    files = safe_files(folder)

    if not files:
        raise RuntimeError("yt-dlp returned no files")

    return files


# ==================================================
# GALLERY-DL
# ==================================================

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
                or "gallery-dl returned no files"
            )[-1500:]
        )

    return files


# ==================================================
# COBALT
# ==================================================

async def cobalt_download(url, folder):
    if not COBALT_URL:
        raise RuntimeError("Cobalt is not configured")

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

    if COBALT_KEY:
        headers["Authorization"] = (
            f"Api-Key {COBALT_KEY}"
        )

    async with httpx.AsyncClient(
        timeout=TIMEOUT,
        follow_redirects=True,
    ) as client:

        response = await client.post(
            COBALT_URL + "/",
            headers=headers,
            json={
                "url": url,
                "videoQuality": "1080",
                "filenameStyle": "basic",
                "downloadMode": "auto",
            },
        )

        response.raise_for_status()
        data = response.json()

        if data.get("status") == "picker":
            urls = [
                item.get("url")
                for item in data.get("picker", [])[:MAX_FILES]
                if item.get("url")
            ]

        elif data.get("status") in ("tunnel", "redirect"):
            urls = [data.get("url")]

        else:
            raise RuntimeError(
                "Cobalt: " + str(data)
            )

        files = []

        for index, media_url in enumerate(urls):
            if not media_url:
                continue

            target = (
                Path(folder)
                / f"cobalt_{index}.bin"
            )

            size = 0

            async with client.stream(
                "GET",
                media_url,
            ) as stream:

                stream.raise_for_status()

                with open(target, "wb") as output:
                    async for chunk in stream.aiter_bytes():
                        size += len(chunk)

                        if size > MAX_SIZE:
                            raise RuntimeError(
                                "Cobalt file exceeds size limit"
                            )

                        output.write(chunk)

            if target.exists() and target.stat().st_size:
                files.append(target)

        if not files:
            raise RuntimeError("Cobalt returned no files")

        return files


# ==================================================
# SMART DOWNLOAD ROUTER
# ==================================================

def download_media(url, root):
    engines = []

    if is_instagram_url(url):
        engines.append(
            ("Instagram GraphQL", instagram_download)
        )

        engines.append(
            ("yt-dlp", ytdlp_download)
        )

    else:
        engines.extend([
            ("yt-dlp", ytdlp_download),
            ("gallery-dl", gallery_download),
        ])

    errors = []

    for name, engine in engines:
        folder = str(
            Path(root) / name.replace(" ", "_")
        )

        os.makedirs(folder, exist_ok=True)

        try:
            log.info("Trying engine: %s", name)

            files = engine(url, folder)

            if files:
                return files, name

        except Exception as error:
            message = (
                f"{name}: {type(error).__name__}: {error}"
            )

            errors.append(message)
            log.warning(message)

    raise RuntimeError(" | ".join(errors))


# ==================================================
# TELEGRAM COMMANDS
# ==================================================

async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    if await reject_non_owner(update):
        return

    await update.effective_message.reply_text(
        "أهلاً بك في Sultan Downloader 🎬\n\n"
        "البوت خاص بك.\n"
        "أرسل رابط فيديو أو صورة أو ألبوم "
        "من منصة مدعومة."
    )


# ==================================================
# SEND MEDIA
# ==================================================

async def send_media(update, files):
    sent = 0
    failed = 0

    for path in files[:MAX_FILES]:
        try:
            with open(path, "rb") as media:
                ext = path.suffix.lower()

                if ext in (".mp4", ".mov", ".m4v", ".webm"):
                    await update.effective_message.reply_video(
                        video=media,
                        read_timeout=120,
                        write_timeout=120,
                    )

                elif ext in (".jpg", ".jpeg", ".png", ".webp"):
                    await update.effective_message.reply_photo(
                        photo=media,
                    )

                else:
                    await update.effective_message.reply_document(
                        document=media,
                        read_timeout=120,
                        write_timeout=120,
                    )

            sent += 1

        except Exception:
            log.exception("Telegram media send failed")
            failed += 1

    return sent, failed


# ==================================================
# LINK HANDLER
# ==================================================

async def handle_link(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    # الحماية الأساسية: لا تنزيل لأي شخص غير المالك
    if await reject_non_owner(update):
        return

    message = update.effective_message

    if not message or not message.text:
        return

    url = message.text.strip()

    try:
        url = validate_url(url)

    except Exception:
        await message.reply_text(
            "الرابط غير صالح أو المنصة غير مدعومة."
        )
        return

    status = await message.reply_text(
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
                        root,
                    )

                    engine = "Cobalt"

                except Exception as error:
                    log.warning(
                        "Cobalt failed: %s",
                        error,
                    )

            if not files:
                files, engine = await asyncio.to_thread(
                    download_media,
                    url,
                    root,
                )

            await status.edit_text(
                f"✅ نجح التحميل بواسطة {engine}\n"
                f"📦 عدد الملفات: {len(files)}\n"
                "جاري الإرسال..."
            )

            sent, failed = await send_media(
                update,
                files,
            )

            if sent == 0:
                raise RuntimeError(
                    "No files could be sent"
                )

            result = f"✅ تم إرسال {sent} ملف"

            if failed:
                result += (
                    f"\n⚠️ تعذر إرسال {failed} ملفات"
                )

            await status.edit_text(result)

    except Exception as error:
        log.exception(
            "Download failed: %s",
            error,
        )

        await status.edit_text(
            "❌ تعذر تحميل الرابط.\n"
            "راجع سجلات Railway لمعرفة السبب."
        )


# ==================================================
# ERROR HANDLER
# ==================================================

async def error_handler(update, context):
    log.error(
        "Telegram application error",
        exc_info=context.error,
    )


# ==================================================
# MAIN
# ==================================================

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
            handle_link,
        )
    )

    app.add_error_handler(error_handler)

    log.info(
        "Sultan Downloader started. Owner ID: %s",
        OWNER_ID,
    )

    app.run_polling(
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()
