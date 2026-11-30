
import os
import asyncio
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

TOKEN = os.environ.get("BOT_TOKEN", "")
TOKEN = "".join(TOKEN.split())

MAX_SIZE = 49 * 1024 * 1024


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "أهلاً بك في Sultan Downloader 🎬\n\n"
        "أرسل رابط فيديو متاح للتنزيل."
    )


def download_video(url, folder):
    options = {
        "format": "best[ext=mp4]/best",
        "outtmpl": str(Path(folder) / "%(id)s.%(ext)s"),
        "noplaylist": True,
        "max_filesize": MAX_SIZE,
        "merge_output_format": "mp4",
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
    }

    with yt_dlp.YoutubeDL(options) as ydl:
        ydl.download([url])

    files = [
        p for p in Path(folder).iterdir()
        if p.is_file() and not p.name.endswith(".part")
    ]

    if not files:
        raise RuntimeError("لم يتم العثور على ملف الفيديو")

    file = max(files, key=lambda p: p.stat().st_size)

    if file.stat().st_size > MAX_SIZE:
        raise RuntimeError("حجم الفيديو أكبر من الحد المسموح")

    return file


async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    url = update.message.text.strip()
    parsed = urlparse(url)

    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        await update.message.reply_text("أرسل رابطاً صحيحاً.")
        return

    status = await update.message.reply_text("⏳ جاري معالجة الرابط...")

    try:
        with tempfile.TemporaryDirectory() as folder:
            file = await asyncio.to_thread(download_video, url, folder)

            await status.edit_text("✅ تم التحميل، جاري الإرسال...")

            with open(file, "rb") as video:
                if file.suffix.lower() == ".mp4":
                    await update.message.reply_video(video=video)
                else:
                    await update.message.reply_document(document=video)

        await status.delete()

    except Exception as error:
        print(f"Download error: {type(error).__name__}: {error}")
        await status.edit_text(
            "تعذر تحميل هذا المقطع. قد يكون الرابط غير مدعوم "
            "أو المحتوى محمياً أو حجم الملف كبيراً."
        )


def main():
    if not TOKEN:
        raise RuntimeError("BOT_TOKEN is missing or empty")

    if "\n" in TOKEN or "\r" in TOKEN:
        raise RuntimeError("BOT_TOKEN contains a newline")

    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_link)
    )

    print("Sultan Downloader is starting")
    app.run_polling()


if __name__ == "__main__":
    main()
