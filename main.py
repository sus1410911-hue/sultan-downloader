
import os
import re
import json
import asyncio
import tempfile
import logging
import subprocess
import base64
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

# ================= CONFIG =================

TOKEN = "".join(os.environ.get("BOT_TOKEN", "").split())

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

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)

log = logging.getLogger("sultan")


# ================= URL SECURITY =================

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
        "metadata.google.internal",
    ):
        raise ValueError("Local URL not allowed")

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


def instagram_shortcode(url):

    parsed = urlparse(url)

    parts = [
        item for item in parsed.path.split("/")
        if item
    ]

    for index, part in enumerate(parts[:-1]):

        if part in ("reel", "reels", "p", "tv"):
            return parts[index + 1]

    raise RuntimeError(
        "Instagram shortcode not found"
    )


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


# ================= FILE HELPERS =================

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


def get_media_urls(item):

    results = []

    if item.get("video_versions"):

        versions = item["video_versions"]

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
                results.append(
                    (media_url, ".mp4")
                )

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
            results.append(
                (media_url, ".jpg")
            )

    if not results:

        media_url = item.get("display_url")

        if media_url:
            results.append(
                (media_url, ".jpg")
            )

    return results[:1]


# ================= INSTAGRAM GRAPHQL =================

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

    try:

        match = re.search(
            r'<script[^>]+id="__eqmc"[^>]*>(.*?)</script>',
            html,
            re.DOTALL,
        )

        if match:

            data = json.loads(match.group(1))

            if data.get("l"):
                return data["l"]

    except Exception:
        pass

    raise RuntimeError(
        "Instagram did not provide an LSD token"
    )


def find_media_payload(data):

    found = []

    def walk(obj, depth=0):

        if depth > 30:
            return

        if isinstance(obj, dict):

            if (
                "xig_polaris_media" in obj
                and isinstance(
                    obj["xig_polaris_media"],
                    dict,
                )
            ):

                found.append(
                    obj["xig_polaris_media"]
                )

            for value in obj.values():
                walk(value, depth + 1)

        elif isinstance(obj, list):

            for value in obj:
                walk(value, depth + 1)

    walk(data)

    return found[0] if found else None


def instagram_download(url, folder):

    shortcode = instagram_shortcode(url)

    media_id = shortcode_to_media_id(shortcode)

    log.info(
        "Instagram GraphQL started for %s",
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

    # 1. Initialize anonymous web session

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

    csrf = session.cookies.get("csrftoken")

    if not csrf:
        log.warning(
            "Instagram homepage did not set csrftoken"
        )

    # 2. Request public logged-out media query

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
        "X-CSRFToken": csrf or "",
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

    try:
        data = response.json()

    except Exception:
        raise RuntimeError(
            "Instagram GraphQL returned invalid JSON"
        )

    media = (
        data.get("data", {})
        .get("xig_polaris_media")
    )

    product = (
        media.get("if_not_gated_logged_out")
        if isinstance(media, dict)
        else None
    )

    # 3. If GraphQL returned no media, inspect the public page

    if not isinstance(product, dict):

        log.warning(
            "GraphQL returned no media; trying page JSON"
        )

        page = session.get(
            url,
            headers={
                **headers,
                "Referer": "https://www.instagram.com/",
            },
            allow_redirects=True,
        )

        log.info(
            "Instagram post page HTTP %s final_url=%s",
            page.status_code,
            page.url,
        )

        page.raise_for_status()

        if "/accounts/login" in str(page.url):
            raise RuntimeError(
                "Instagram redirected anonymous visitor to login"
            )

        embedded = []

        script_pattern = re.compile(
            r'<script\b[^>]*\bdata-sjs[^>]*>(.*?)</script>',
            re.DOTALL,
        )

        for script in script_pattern.findall(page.text):

            try:
                embedded.append(
                    json.loads(script)
                )

            except Exception:
                continue

        for entry in embedded:

            candidate = find_media_payload(entry)

            if candidate:

                media = candidate

                product = candidate.get(
                    "if_not_gated_logged_out"
                )

                if isinstance(product, dict):
                    break

    if not isinstance(product, dict):

        raise RuntimeError(
            "Instagram returned no public media. "
            "The post may be gated or the server may be blocked."
        )

    # 4. Extract video, image or carousel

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

    # 5. Download media files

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
                    chunk_size=1024 * 256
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

    session.close()

    if not files:
        raise RuntimeError(
            "Instagram returned no downloadable files"
        )

    log.info(
        "Instagram download succeeded: %s files",
        len(files),
    )

    return files


# ================= YT-DLP =================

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
        raise RuntimeError(
            "yt-dlp returned no files"
        )

    return files


# ================= GALLERY-DL =================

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


# ================= COBALT =================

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

        elif data.get("status") in (
            "tunnel",
            "redirect",
        ):

            urls = [data.get("url")]

        else:

            raise RuntimeError(
                "Cobalt: " + str(data)
            )

        files = []

        for index, media_url in enumerate(urls):

            if not media_url:
                continue

            async with client.stream(
                "GET",
                media_url,
            ) as stream:

                stream.raise_for_status()

                target = (
                    Path(folder)
                    / f"cobalt_{index}.bin"
                )

                size = 0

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
            raise RuntimeError(
                "Cobalt returned no files"
            )

        return files


# ================= SMART ROUTER =================

def download_media(url, root):

    engines = []

    if is_instagram_url(url):

        engines.append(
            ("Instagram GraphQL", instagram_download)
        )

        # yt-dlp is a separate fallback.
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

        folder = str(Path(root) / name.replace(" ", "_"))

        os.makedirs(folder, exist_ok=True)

        try:

            log.info(
                "Trying engine: %s",
                name,
            )

            files = engine(url, folder)

            if files:
                return files, name

        except Exception as error:

            message = (
                f"{name}: {type(error).__name__}: {error}"
            )

            errors.append(message)

            log.warning(message)

    raise RuntimeError(
        " | ".join(errors)
    )


# ================= TELEGRAM =================

async def start(update, context):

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
                    ".m4v",
                ):

                    await update.message.reply_video(
                        video=media,
                        read_timeout=120,
                        write_timeout=120,
                    )

                elif ext in (
                    ".jpg",
                    ".jpeg",
                    ".png",
                ):

                    await update.message.reply_photo(
                        photo=media,
                    )

                else:

                    await update.message.reply_document(
                        document=media,
                        read_timeout=120,
                        write_timeout=120,
                    )

            sent += 1

        except Exception:

            log.exception(
                "Telegram media send failed"
            )

            failed += 1

    return sent, failed


# ================= LINK HANDLER =================

async def handle_link(update, context):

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

            message = f"✅ تم إرسال {sent} ملف"

            if failed:
                message += (
                    f"\n⚠️ تعذر إرسال {failed} ملفات"
                )

            await status.edit_text(message)

    except Exception as error:

        log.exception(
            "Download failed: %s",
            error,
        )

        await status.edit_text(
            "❌ تعذر تحميل الرابط.\n"
            "سجلات Railway تحتوي على سبب الفشل التفصيلي."
        )


# ================= ERROR HANDLER =================

async def error_handler(update, context):

    log.exception(
        "Telegram application error",
        exc_info=context.error,
    )


# ================= MAIN =================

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
        "Sultan Downloader started"
    )

    app.run_polling(
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()
