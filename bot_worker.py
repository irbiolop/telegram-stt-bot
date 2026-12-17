#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bot_worker.py — نیروی پردازش ربات روی GitHub Actions
======================================================
ورکر کلادفلر (stt-bot-queue) پیام‌های تلگرام را می‌گیرد و صف می‌کند؛ این جاب
وقتی روشن می‌شود:
  ۱) هر ۳ دقیقه به ورکر heartbeat می‌زند (/task/beat) تا «busy» تازه بماند
  ۲) صف را یکی‌یکی می‌کشد (/task/next) و هر فایل را دانلود/تبدیل/پاسخ می‌دهد
  ۳) وقتی صف خالی شد (چند بار چک) با /task/done خودش را خاموش می‌کند و جاب تمام
نوع‌های تسک: test / stt / link / doc / jozve
تمام منطق تبدیل از bot.py ایمپورت می‌شود تا دقیقاً همان کیفیت رندر باشد.
"""

import os
import io
import sys
import time
import json
import math
import uuid
import shutil
import tempfile
import threading
import traceback
import asyncio

import requests
from telethon import TelegramClient, Button
from telethon.sessions import StringSession

WORKER_URL = os.environ["WORKER_URL"].rstrip("/")
SECRET = os.environ["WORKER_SECRET"]
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ.get("ADMIN_ID", "7433357700"))
FIRST_TASK = (os.environ.get("FIRST_TASK") or "").strip()

POLL_EMPTY = 4        # چند بار پشت‌سرهم صف خالی چک شود قبل از خاموشی
POLL_WAIT = 25        # فاصلهٔ چک‌های صف خالی (ثانیه)
BEAT_EVERY = 180      # فاصلهٔ heartbeat (ثانیه)

import logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-7s | %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("BOT-WORKER")

H = {"X-Worker-Secret": SECRET, "content-type": "application/json"}


def worker_post(path, payload=None, timeout=60):
    return requests.post(f"{WORKER_URL}{path}", headers=H, json=payload or {}, timeout=timeout)


# ---------------- ایمپورت موتور bot.py (بعد از ست‌شدن env) ----------------
log.info("بارگذاری موتور bot.py ...")
import bot as botcore   # noqa: E402  (توابع تبدیل/دانلود/جزوه از همین‌جا می‌آیند)

client = TelegramClient(StringSession(), API_ID, API_HASH, receive_updates=False)
botcore.client = client   # همهٔ توابع botcore (run_jozve، admin_log و...) از این کلاینت استفاده کنند


def admin_log(text: str):
    try:
        asyncio.ensure_future(client.send_message(ADMIN_ID, text, parse_mode=None))
    except Exception:
        pass


def post_result(chat_id: int, title: str, text: str):
    """متن نهایی را در ورکر ذخیره می‌کند تا دکمهٔ جزوه (حتی بعد از خاموشی جاب) کار کند"""
    try:
        r = worker_post("/result", {"chat_id": chat_id, "title": title, "text": text}, timeout=120)
        return (r.json() or {}).get("id")
    except Exception as e:
        log.warning(f"ثبت نتیجه در ورکر ناموفق: {e}")
        return None


class ChatShim:
    """جانشین سبک event برای توابعی که event.reply می‌خواهند"""

    def __init__(self, chat_id: int, sender_id: int = 0):
        self.chat_id = chat_id
        self.sender_id = sender_id

    async def reply(self, text: str, **kw):
        return await client.send_message(self.chat_id, text, parse_mode=None)

    async def get_sender(self):
        raise RuntimeError("no-sender")


async def safe_edit(msg, text: str):
    try:
        await msg.edit(text, parse_mode=None)
    except Exception:
        pass


# =========================================================
#  دانلود مقاوم — ادامه از همان بایتِ قطع (ضد تایم‌اوتِ سرورهای تلگرام)
# =========================================================
DL_REQUEST_SIZE = 512 * 1024   # حجم هر درخواست GetFile (سقف مجاز MTProto)
DL_STALL_LIMIT = 40            # سقف «ادامه از همان نقطه» قبل از تسلیم
DL_DEADLINE = 90 * 60          # سقف کل زمان دانلود (ثانیه) — داخل سقف ۱۲۰ دقیقه‌ای جاب


async def robust_download_media(msg, path: str, progress_callback=None):
    """
    وقتی تلگرام وسط دانلود تایم‌اوت می‌دهد (محدودیت سروری DC — معمولاً بعد
    از چند صد مگابایت دانلود در یک ساعت)، تله‌تون بعد از ۶ تلاش ناموفق کل
    دانلود را می‌کُشد و از صفر باید شروع کرد. این تابع فایل را به‌صورت
    استریمی می‌گیرد و هر بار جریان قطع شد، از همان آفست ادامه می‌دهد.
    """
    doc = getattr(msg, "document", None)
    if doc is None:
        return await msg.download_media(file=path, progress_callback=progress_callback)

    total = int(getattr(doc, "size", 0) or 0)
    if total <= 0:
        return await msg.download_media(file=path, progress_callback=progress_callback)

    t0 = time.time()
    written = 0
    stalls = 0
    log.info(f"🛜 دانلود مقاوم آغاز شد: {total / (1024 * 1024):.0f}MB")
    with open(path, "wb") as f:
        while written < total:
            if time.time() - t0 > DL_DEADLINE:
                raise TimeoutError(
                    f"download exceeded {DL_DEADLINE // 60}min at {written / (1024 * 1024):.0f}MB")
            before = written
            try:
                it = client.iter_download(
                    doc, offset=written, request_size=DL_REQUEST_SIZE, file_size=total)
                async for chunk in it:
                    f.write(chunk)
                    written += len(chunk)
                    if progress_callback:
                        try:
                            progress_callback(written, total)
                        except Exception:
                            pass
            except Exception as e:
                stalls += 1
                if stalls > DL_STALL_LIMIT:
                    raise
                wait = min(15 + 10 * stalls, 90)
                log.warning(
                    f"⏸ قطع جریان در {written / (1024 * 1024):.0f}MB — ادامه از همان نقطه پس از {wait}s "
                    f"(تلاش {stalls}/{DL_STALL_LIMIT}): {type(e).__name__}: {str(e)[:120]}")
                f.flush()
                await asyncio.sleep(wait)
                continue
            if written >= total:
                break
            gained = written - before
            if gained == 0:
                stalls += 1
                if stalls > DL_STALL_LIMIT:
                    raise TimeoutError(f"no progress at {written} bytes")
                wait = min(15 + 10 * stalls, 90)
                log.warning(
                    f"⏸ جریان بدون داده در {written / (1024 * 1024):.0f}MB — ادامه پس از {wait}s "
                    f"({stalls}/{DL_STALL_LIMIT})")
                await asyncio.sleep(wait)
            else:
                stalls = 0
    fsize = os.path.getsize(path)
    if fsize != total:
        raise ValueError(f"دانلود ناقص ماند: {fsize} از {total} بایت")
    log.info(f"✅ دانلود مقاوم کامل شد در {time.time() - t0:.0f}s")
    return path


# =========================================================
#  هستهٔ تبدیل — اقتباس از botcore.process_file (بدون دکمهٔ جزوهٔ داخل چت؛
#  دکمه با res_id ورکر زده می‌شود تا بعد از خاموشی جاب هم کار کند)
# =========================================================
async def process_stt(chat: ChatShim, src_path: str, display_name: str,
                      lang_code: str = "fa-IR", skip_ranges=None):
    chat_id = chat.chat_id
    status = await client.send_message(chat_id, "در حال آماده‌سازی صدا...\n(برای فایل‌های حجیم چند دقیقه زمان می‌برد)", parse_mode=None)
    wav_path = os.path.join(tempfile.mkdtemp(prefix="stt_wav_"), "audio16k.wav")
    try:
        info = await asyncio.to_thread(botcore.convert_to_wav16k, src_path, wav_path)
    except Exception as e:
        log.error(f"خطای ffmpeg: {e}")
        await chat.reply(f"تبدیل صدا ناموفق بود:\n{str(e)[:300]}")
        return ""
    finally:
        try:
            await status.delete()
        except Exception:
            pass

    duration = info["duration"]
    keeps = botcore.compute_keep_segments(duration, skip_ranges)
    if not keeps:
        await chat.reply(
            "همهٔ فایل داخل بازه‌های حذفی قرار گرفت و بخشی برای تبدیل نماند.\n"
            "فایل را دوباره ارسال کنید و بازه‌های حذفی را درست‌تر وارد کنید.")
        return ""
    total_chunks = sum(max(1, math.ceil((b - a) / botcore.CHUNK_SECONDS)) for a, b in keeps)
    skipped_sec = max(0.0, duration - sum(b - a for a, b in keeps))
    lang_name = next((n for c, (cc, n) in botcore.LANGUAGES.items() if cc == lang_code), lang_code)
    log.info(f"📦 {display_name}: طول {botcore.fmt_seconds(duration)} → {total_chunks} قطعه (زبان {lang_code})")
    await chat.reply(
        f"صدا آماده شد؛ مدت آن {botcore.fmt_seconds(duration)} است.\n"
        f"زبان تشخیص گفتار: {lang_name}\n"
        + (f"بخش‌های حذفی: {botcore.fmt_seconds(skipped_sec)} از صدا کنار گذاشته می‌شود.\n" if skipped_sec > 0.5 else "")
        + f"تبدیل در {total_chunks} قطعهٔ {botcore.CHUNK_SECONDS} ثانیه‌ای انجام می‌شود...")

    texts = []
    ok = empty = err = 0
    t0 = time.time()
    last_edit = 0.0
    progress_msg = await client.send_message(chat_id, f"تبدیل آغاز شد...\nقطعه: 0 از {total_chunks}", parse_mode=None)

    import wave as _wave
    with _wave.open(wav_path, "rb") as w:
        rate = w.getframerate()
        frames_per_chunk = rate * botcore.CHUNK_SECONDS
        idx = 0
        for seg_a, seg_b in keeps:
            try:
                w.setpos(int(seg_a * rate))
            except Exception:
                pass
            seg_remaining = int((seg_b - seg_a) * rate)
            seg_off = seg_a
            while seg_remaining > 0:
                n = min(frames_per_chunk, seg_remaining)
                frames = w.readframes(n)
                if not frames:
                    break
                offset_sec = seg_off
                result = await asyncio.to_thread(botcore.send_to_google_api, frames, lang_code)
                if result["success"] and result["text"]:
                    texts.append((offset_sec, result["text"]))
                    ok += 1
                elif result["success"]:
                    empty += 1
                else:
                    err += 1
                    log.warning(f"قطعه {idx + 1}: {result['error']}")
                seg_off += len(frames) / (2.0 * rate)
                seg_remaining -= n
                idx += 1
                now = time.time()
                if now - last_edit >= 20 or idx == total_chunks:
                    last_edit = now
                    pct = idx * 100.0 / max(1, total_chunks)
                    elapsed = now - t0
                    eta = (elapsed / idx) * (total_chunks - idx) if idx else 0
                    await safe_edit(progress_msg,
                                    f"در حال تبدیل... {idx}/{total_chunks} ({pct:.0f}٪)\n"
                                    f"{botcore.fmt_seconds(offset_sec)} از {botcore.fmt_seconds(duration)} — "
                                    f"تقریباً {botcore.fmt_seconds(eta)} باقی مانده")

    try:
        shutil.rmtree(os.path.dirname(wav_path), ignore_errors=True)
    except Exception:
        pass
    try:
        await progress_msg.delete()
    except Exception:
        pass

    clean_text = " ".join(t for _, t in texts).strip()
    stats = (
        f"طول صدا {botcore.fmt_seconds(duration)} • زمان تبدیل {botcore.fmt_seconds(time.time() - t0)} • "
        f"{ok} قطعهٔ موفق" + (f" • {err} قطعه خطا داد" if err else "")
        + (f" • {botcore.fmt_seconds(skipped_sec)} حذف‌شده" if skipped_sec > 0.5 else "")
    )
    log.info(f"🏁 پایان {display_name}: {stats}")

    if not clean_text:
        await chat.reply(
            "متنی تشخیص داده نشد!\n"
            "به احتمال زیاد صدای فایل ضعیف است یا گفتاری در آن وجود ندارد — چند دقیقه دیگر دوباره ارسال کنید.\n"
            + stats)
        return ""

    if len(clean_text) <= botcore.MAX_TEXT_IN_CHAT:
        await client.send_message(chat_id, f"{clean_text}\n\n————————————\n{stats}", parse_mode=None)
    else:
        buf = io.BytesIO(f"متن «{display_name}»\n\n{clean_text}".encode("utf-8"))
        buf.name = f"{botcore.safe_filename(display_name)}.txt"
        preview = clean_text[:900].rsplit(" ", 1)[0] + " …"
        await client.send_message(
            chat_id,
            f"متن بسیار طولانی است ({len(clean_text):,} حرف)؛ فایل کامل آن ارسال شد.\n\n"
            f"بخش آغازین متن:\n{preview}\n\n{stats}",
            parse_mode=None)
        await client.send_file(chat_id, buf, force_document=True, caption=f"متن «{display_name}»")

    return clean_text


async def send_jz_button(chat_id: int, res_id, prefix: str):
    """دکمهٔ جزوه — callback آن به ورکر (webhook) می‌رسد و جاب جدید می‌سازد"""
    if not res_id:
        return
    try:
        await client.send_message(
            chat_id, prefix, parse_mode=None,
            buttons=[[Button.inline("📚 تبدیل به جزوه", f"jz:{res_id}".encode())]])
    except Exception as e:
        log.warning(f"ارسال دکمهٔ جزوه ناموفق: {e}")


# =========================================================
#  هندلر هر نوع تسک
# =========================================================
async def handle_task(t: dict):
    ttype = (t.get("type") or "").lower()
    chat_id = int(t.get("chat_id"))
    chat = ChatShim(chat_id, chat_id)

    if ttype == "test":
        await client.send_message(
            chat_id,
            "سلام از GitHub Actions — زنجیرهٔ «ورکر کلادفلر ← صف ← اکشنز ← تله‌تون» کامل کار می‌کند.\n"
            "از این پس هر فایلی بفرستید روی همین مسیر پردازش می‌شود و دیگر ربات نمی‌خوابد.")
        return

    if ttype == "stt":
        msg_id = t.get("msg_id")
        lang_code = t.get("lang_code") or "fa-IR"
        skip = t.get("skip") or None
        await chat.reply("در حال دریافت فایل از تلگرام...")
        msg = await client.get_messages(chat_id, ids=msg_id)
        if not msg or not getattr(msg, "media", None):
            await chat.reply("پیام فایل پیدا نشد (احتمالاً حذف شده است)؛ لطفاً فایل را دوباره ارسال کنید.")
            return
        file = msg.file
        size_mb = ((file.size or 0) / (1024 * 1024)) if file else 0
        if file is None or size_mb > botcore.MAX_FILE_MB:
            await chat.reply("این فایل قابل دریافت نیست یا حجمش بیش از سقف مجاز است؛ فایل را دوباره ارسال کنید.")
            return
        display_name = file.name or ("voice-message.ogg" if (file.mime_type or "").startswith("audio") else "video.mp4")
        tmp_dir = tempfile.mkdtemp(prefix="stt_dl_")
        src_path = os.path.join(tmp_dir, f"src{file.ext or ''}")
        status = await client.send_message(chat_id, "در حال دریافت فایل... 0٪", parse_mode=None)
        try:
            dl_last = {"t": 0.0}

            def dl_progress(current, total):
                now = time.time()
                if now - dl_last["t"] >= 8 or current >= total:
                    dl_last["t"] = now
                    pct = current * 100.0 / max(1, total)
                    mb = current / (1024 * 1024)
                    asyncio.ensure_future(safe_edit(status, f"در حال دریافت فایل... {pct:.0f}٪ ({mb:.0f}MB)"))

            await robust_download_media(msg, src_path, dl_progress)
            await safe_edit(status, "فایل دریافت شد ✅")
            log.info(f"📥 دانلود شد: {display_name} ({size_mb:.0f}MB)")
            admin_log(f"▶️ تبدیل آغاز شد: «{display_name[:50]}» | زبان: {lang_code} | "
                      f"حذفیات: {len(skip) if skip else 0} بازه | id={chat_id}")
            text = await process_stt(chat, src_path, display_name, lang_code, skip)
            if text:
                res_id = post_result(chat_id, display_name, text)
                await send_jz_button(chat_id, res_id, "برای تبدیل این متن به جزوه، دکمهٔ زیر را بزنید:")
                admin_log(f"✅ تبدیل شد: «{display_name[:50]}»")
        except Exception as e:
            log.exception(f"خطای پردازش {display_name}: {e}")
            await chat.reply(f"خطای غیرمنتظره در پردازش فایل:\n{str(e)[:300]}")
            admin_log(f"⚠️ خطای پردازش «{display_name[:40]}»\n{str(e)[:200]}")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        return

    if ttype == "link":
        raw = t.get("raw") or ""
        lang_code = t.get("lang_code") or "fa-IR"
        skip = t.get("skip") or None
        m = botcore.URL_RE.search(raw) or botcore.BARE_URL_RE.search(raw)
        if not m:
            await chat.reply("لینکی در پیام پیدا نشد؛ لینک را دوباره بفرستید.")
            return
        url = m.group(0).rstrip(".,;:!؟)]}\"'")
        if not url.lower().startswith(("http://", "https://")):
            url = "https://" + url
        await chat.reply("لینک دریافت شد؛ بررسی و دانلود آغاز می‌شود...")
        try:
            probe = await asyncio.to_thread(botcore.url_probe, url)
        except ValueError as e:
            await chat.reply(str(e)[:400])
            return
        except Exception as e:
            await chat.reply(f"دسترسی به این لینک ممکن نشد:\n{str(e)[:250]}")
            admin_log(f"⚠️ خطای پروب لینک\n{url[:120]}\n{str(e)[:150]}")
            return
        kind = probe["kind"]
        size_mb = probe["size"] / (1024 * 1024) if probe["size"] > 0 else 0
        if size_mb > botcore.MAX_FILE_MB:
            await chat.reply(f"حجم فایل {size_mb:.0f} مگابایت است؛ بیش از سقف مجاز ({botcore.MAX_FILE_MB} مگابایت) است.")
            return
        display_name = probe["name"] or ("فایل گوگل‌درایو" if kind == "drive" else "فایل از لینک")
        tmp_dir = tempfile.mkdtemp(prefix="stt_url_")
        token = uuid.uuid4().hex
        status = await client.send_message(chat_id, "در حال دریافت فایل از لینک...", parse_mode=None)
        loop = asyncio.get_running_loop()
        try:
            path, dl_name = await asyncio.to_thread(
                botcore.url_download, url, kind, tmp_dir, status, token, loop)
            if dl_name:
                display_name = dl_name
            await safe_edit(status, "فایل دریافت شد ✅")
            log.info(f"📥 از لینک دانلود شد: {display_name} ({os.path.getsize(path) / (1024 * 1024):.0f}MB)")
            admin_log(f"▶️ تبدیل از لینک ({kind}): «{display_name[:50]}» | id={chat_id}")
            text = await process_stt(chat, path, display_name, lang_code, skip)
            if text:
                res_id = post_result(chat_id, display_name, text)
                await send_jz_button(chat_id, res_id, "برای تبدیل این متن به جزوه، دکمهٔ زیر را بزنید:")
                admin_log(f"✅ تبدیل لینک انجام شد: «{display_name[:50]}»")
        except Exception as e:
            log.exception(f"خطای دانلود لینک: {e}")
            try:
                await safe_edit(status, f"دانلود لینک ناموفق بود:\n{str(e)[:280]}")
            except Exception:
                await chat.reply(f"دانلود لینک ناموفق بود:\n{str(e)[:280]}")
            admin_log(f"⚠️ خطای دانلود لینک\n{url[:120]}\n{str(e)[:200]}")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        return

    if ttype == "doc":
        msg_id = t.get("msg_id")
        await chat.reply("در حال دریافت فایل متنی...")
        msg = await client.get_messages(chat_id, ids=msg_id)
        if not msg or not getattr(msg, "media", None) or not msg.file:
            await chat.reply("فایل پیدا نشد؛ دوباره ارسال کنید.")
            return
        file = msg.file
        size_mb = (file.size or 0) / (1024 * 1024)
        if size_mb > botcore.DOC_MAX_MB:
            await chat.reply(f"حجم فایل {size_mb:.0f} مگابایت است؛ سقف فایل متنی/PDF: {botcore.DOC_MAX_MB} مگابایت.")
            return
        mime = (file.mime_type or "").lower()
        ext = (file.ext or "").lower()
        tmp_dir = tempfile.mkdtemp(prefix="stt_doc_")
        try:
            path = os.path.join(tmp_dir, "doc" + (ext or ".bin"))
            await msg.download_media(file=path)
            await chat.reply("در حال خواندن فایل و استخراج متن...")
            text = await asyncio.to_thread(botcore._extract_doc_text, path, mime)
            text = (text or "").strip()
            note = ""
            if len(text) > botcore.DOC_TEXT_MAX:
                text = text[:botcore.DOC_TEXT_MAX]
                note = f"\n\n(متن بسیار طولانی بود؛ به {botcore.DOC_TEXT_MAX:,} حرف محدود شد.)"
            if len(text.split()) < 30:
                await chat.reply(
                    "از این فایل متنی قابل استخراجی پیدا نشد.\n"
                    "اگر PDF اسکن‌شده است (تصویری است)، متنش با این روش قابل خواندن نیست؛\n"
                    "فایل متنی واقعی (.txt) یا PDF متنی بفرستید.")
                return
            display_name = file.name or ("سند.pdf" if "pdf" in mime else "سند.txt")
            res_id = post_result(chat_id, display_name, text)
            await chat.reply(
                f"متن «{display_name}» استخراج شد ({len(text):,} حرف).{note}\n\nجزوه ساخته شود؟")
            await send_jz_button(chat_id, res_id, "")
            admin_log(f"📄 فایل متنی: «{display_name[:50]}» ({len(text):,} حرف) | id={chat_id}")
        except ValueError as e:
            await chat.reply(str(e)[:300])
        except Exception as e:
            log.exception(f"خطای فایل متنی: {e}")
            await chat.reply(f"خواندن این فایل ممکن نشد:\n{str(e)[:250]}")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        return

    if ttype == "jozve":
        res_id = t.get("res_id") or ""
        try:
            r = worker_post("/result/get", {"id": res_id}, timeout=60)
            data = (r.json() or {}).get("result")
        except Exception as e:
            data = None
            log.warning(f"خواندن نتیجه از ورکر ناموفق: {e}")
        if not data:
            await chat.reply("این متن دیگر در حافظه موجود نیست؛ فایل را دوباره ارسال و دکمه را بزنید.")
            return
        admin_log(f"📚 ساخت جزوه آغاز شد — «{str(data.get('title'))[:40]}» | id={chat_id}")
        await botcore.run_jozve(chat_id, data["text"], data["title"], chat_id)
        return

    await chat.reply(f"نوع تسک ناشناخته: {ttype}")


# =========================================================
#  heartbeat + حلقهٔ اصلی
# =========================================================
_beat_stop = threading.Event()


def _beat_loop():
    while not _beat_stop.wait(BEAT_EVERY):
        try:
            worker_post("/task/beat", timeout=30)
        except Exception:
            pass


async def main():
    await client.start(bot_token=BOT_TOKEN)
    me = await client.get_me()
    log.info(f"کلاینت تله‌تون متصل شد: @{me.username or '?'}")
    threading.Thread(target=_beat_loop, daemon=True).start()

    # تسک اول (از payload dispatch یا ورودی دستی workflow_dispatch)
    if FIRST_TASK and FIRST_TASK not in ("null", ""):
        try:
            first = json.loads(FIRST_TASK)
            if first:
                await handle_task(first)
        except Exception:
            log.error(f"خطا در تسک اول:\n{traceback.format_exc(-2)}")

    empty = 0
    while True:
        try:
            r = worker_post("/task/next", timeout=60)
            d = r.json()
        except Exception as e:
            log.warning(f"خطای ارتباط با ورکر: {e} — ۳۰ ثانیه بعد دوباره")
            time.sleep(30)
            continue
        task = d.get("task")
        if task:
            empty = 0
            log.info(f"گرفتن تسک: {task.get('type')} | باقی صف: {d.get('left')}")
            try:
                await handle_task(task)
            except Exception:
                log.error(f"خطا در تسک:\n{traceback.format_exc(-3)}")
            continue
        empty += 1
        if empty >= POLL_EMPTY:
            _beat_stop.set()
            time.sleep(2)
            try:
                done = worker_post("/task/done", timeout=60).json()
            except Exception as e:
                log.warning(f"خطا در /task/done: {e}")
                _beat_stop.clear()
                empty = 0
                continue
            if done.get("queue_left"):
                empty = 0
                _beat_stop.clear()
                continue
            log.info("صف خالی است — ورکر خاموش می‌شود (پایان جاب اکشنز)")
            admin_log("🟢 صف خالی شد؛ رانندهٔ کلاد خاموش شد تا تسک بعدی دوباره روشن شود.")
            return
        time.sleep(POLL_WAIT)


if __name__ == "__main__":
    while True:
        try:
            client.loop.run_until_complete(main())
            break
        except KeyboardInterrupt:
            break
        except Exception as e:
            log.error(f"خطای کلی: {e} — ۳۰ ثانیه دیگر دوباره")
            time.sleep(30)
