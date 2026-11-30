
import os
import asyncio
import tempfile
from pathlib import Path

import yt_dlp
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

TOKEN = os.environ["BOT_TOKEN"]
MAX_SIZE = 49 * 1024 * 1024


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "أهلاً بك في Sultan Downloader 🎬\n\n"
        "أرسل رابط فيديو متاح للتنزيل وسأحاول تحميله لك."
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
        raise Exception("لم يتم العثور على ملف الفيديو")

    file = max(files, key=lambda p: p.stat().st_size)

    if file.stat().st_size > MAX_SIZE:
        raise Exception("حجم الفيديو أكبر من حد الإرسال")

    return file


async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    url = update.message.text.strip()

    if not url.startswith(("https://", "http://")):
        await update.message.reply_text("أرسل رابطاً صحيحاً من فضلك.")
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

    except Exception:
        await status.edit_text(
            "تعذر تحميل هذا الرابط.\n"
            "قد يكون المحتوى خاصاً أو محمياً أو غير مدعوم، "
            "أو أن حجمه يتجاوز الحد المسموح."
        )


def main():
    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_link)
    )

    print("Sultan Downloader is running")
    app.run_polling()


if __name__ == "__main__":
    main()
