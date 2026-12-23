
import os
import re
import time
import asyncio
import logging

import psycopg2

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.constants import ChatType, ParseMode
from telegram.error import RetryAfter, BadRequest, TimedOut, NetworkError
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# =========================================================
# LOGGING & CONFIG
# =========================================================

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

log = logging.getLogger("neet-timer-bot")

TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

if not TOKEN:
    raise RuntimeError("BOT_TOKEN is missing")

if not ADMIN_ID:
    raise RuntimeError("ADMIN_ID is missing")

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is missing. Add PostgreSQL first.")

timer_tasks = {}


# =========================================================
# POSTGRESQL DATABASE
# =========================================================

def db_connect():
    return psycopg2.connect(
        DATABASE_URL,
        sslmode="require",
        connect_timeout=10,
    )


def run_db(fn, *args, retries=3):
    last_err = None

    for attempt in range(retries):
        conn = None

        try:
            conn = db_connect()
            result = fn(conn, *args)
            conn.commit()
            return result

        except Exception as e:
            last_err = e
            log.warning(
                "DB retry %s/%s: %s",
                attempt + 1,
                retries,
                e,
            )
            time.sleep(1)

        finally:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass

    raise last_err


def _init_db(conn):
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS timers (
                chat_id BIGINT PRIMARY KEY,
                message_id BIGINT NOT NULL,
                end_time DOUBLE PRECISION NOT NULL
            )
        """)


def _save_timer(conn, chat_id, message_id, end_time):
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO timers (chat_id, message_id, end_time)
            VALUES (%s, %s, %s)
            ON CONFLICT (chat_id)
            DO UPDATE SET
                message_id = EXCLUDED.message_id,
                end_time = EXCLUDED.end_time
            """,
            (chat_id, message_id, end_time),
        )


def _get_timer(conn, chat_id):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT message_id, end_time FROM timers WHERE chat_id = %s",
            (chat_id,),
        )
        row = cur.fetchone()

        if not row:
            return None

        return {
            "message_id": row[0],
            "end_time": row[1],
        }


def _get_all_timers(conn):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT chat_id, message_id, end_time FROM timers"
        )
        return cur.fetchall()


def _delete_timer(conn, chat_id):
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM timers WHERE chat_id = %s",
            (chat_id,),
        )


def init_db():
    run_db(_init_db)
    log.info("PostgreSQL Database initialized")


def save_timer(chat_id, message_id, end_time):
    run_db(_save_timer, chat_id, message_id, end_time)


def get_timer(chat_id):
    return run_db(_get_timer, chat_id)


def get_all_timers():
    return run_db(_get_all_timers)


def delete_timer(chat_id):
    run_db(_delete_timer, chat_id)


# =========================================================
# OWNER & ADMIN CHECKS
# =========================================================

async def is_owner(update: Update):
    user = update.effective_user
    return bool(user and user.id == ADMIN_ID)


async def bot_is_admin(update, context):
    chat = update.effective_chat

    if not chat:
        return False

    try:
        member = await context.bot.get_chat_member(
            chat_id=chat.id,
            user_id=context.bot.id,
        )

        return member.status in ("administrator", "creator")

    except Exception as e:
        log.warning("Admin check error [%s]: %s", chat.id, e)
        return False


# =========================================================
# TIMER FORMAT & PARSER
# =========================================================

def format_time(seconds):
    seconds = max(0, int(seconds))

    days = seconds // 86400
    seconds %= 86400

    hours = seconds // 3600
    seconds %= 3600

    minutes = seconds // 60
    seconds %= 60

    return (
        f"🔵 <b>{days}𝗗</b>   "
        f"🟣 <b>{hours:02d}𝗛</b>\n"
        f"🟢 <b>{minutes:02d}𝗠</b>   "
        f"🔴 <b>{seconds:02d}𝗦</b>\n\n"
        f"━━━━━━━━━━━━━━\n"
        f"🎯 <b>𝗡𝗘𝗘𝗧 𝟮𝟬𝟮𝟳 𝗖𝗢𝗨𝗡𝗧𝗗𝗢𝗪𝗡</b>\n"
        f"📅 <b>𝗘𝘅𝗽𝗲𝗰𝘁𝗲𝗱: 𝟮 𝗠𝗮𝘆 𝟮𝟬𝟮𝟳</b>\n"
        f"━━━━━━━━━━━━━━"
    )


def time_up_text():
    return (
        "━━━━━━━━━━━━━━\n"
        "     🚀 <b>𝗧𝗜𝗠𝗘'𝗦 𝗨𝗣!</b>\n"
        "━━━━━━━━━━━━━━"
    )


def parse_duration(text):
    if not text:
        return None

    pattern = r"(\d+)\s*(d|h|m|s)"
    matches = re.findall(pattern, text.lower())

    if not matches:
        return None

    total = 0

    for value, unit in matches:
        value = int(value)

        if unit == "d":
            total += value * 86400
        elif unit == "h":
            total += value * 3600
        elif unit == "m":
            total += value * 60
        elif unit == "s":
            total += value

    return total if total > 0 else None


# =========================================================
# TASK MANAGEMENT
# =========================================================

async def cancel_task(chat_id):
    task = timer_tasks.pop(chat_id, None)

    if task and not task.done():
        task.cancel()

        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass


def start_timer_task(application, chat_id, message_id, end_time):
    existing = timer_tasks.get(chat_id)

    if existing and not existing.done():
        return

    task = asyncio.create_task(
        timer_loop(
            application,
            chat_id,
            message_id,
            end_time,
        )
    )

    timer_tasks[chat_id] = task


# =========================================================
# TIMER LOOP
# =========================================================

async def timer_loop(application, chat_id, message_id, end_time):

    try:
        while True:

            remaining = int(end_time - time.time())

            if remaining <= 0:
                break

            try:
                await application.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=format_time(remaining),
                    parse_mode=ParseMode.HTML,
                )

            except RetryAfter as e:
                wait_sec = int(e.retry_after) + 2

                log.warning(
                    "FloodWait [%s]: sleeping %ss",
                    chat_id,
                    wait_sec,
                )

                await asyncio.sleep(wait_sec)
                continue

            except BadRequest as e:
                error = str(e).lower()

                if "message is not modified" in error:
                    pass

                elif (
                    "message to edit not found" in error
                    or "message can't be edited" in error
                    or "chat not found" in error
                    or "channel_private" in error
                ):
                    log.warning(
                        "Permanent error [%s]: %s",
                        chat_id,
                        e,
                    )

                    await asyncio.to_thread(
                        delete_timer,
                        chat_id,
                    )
                    return

                else:
                    log.warning(
                        "BadRequest [%s]: %s",
                        chat_id,
                        e,
                    )

            except (TimedOut, NetworkError) as e:
                log.warning(
                    "Network glitch [%s]: %s",
                    chat_id,
                    e,
                )

                await asyncio.sleep(5)
                continue

            except Exception as e:
                log.error(
                    "Unexpected edit error [%s]: %s",
                    chat_id,
                    e,
                )

                await asyncio.sleep(5)
                continue

            if remaining > 3600:
                sleep_time = 15
            elif remaining > 30:
                sleep_time = 5
            else:
                sleep_time = 1

            await asyncio.sleep(
                min(sleep_time, remaining)
            )

        # TIME UP

        try:
            await application.bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=time_up_text(),
                parse_mode=ParseMode.HTML,
            )

        except Exception as e:
            log.warning(
                "Time-up edit error [%s]: %s",
                chat_id,
                e,
            )

        await asyncio.to_thread(
            delete_timer,
            chat_id,
        )

        log.info("Timer finished: %s", chat_id)

    except asyncio.CancelledError:
        raise

    except Exception as e:
        log.exception(
            "Timer loop crashed [%s]: %s",
            chat_id,
            e,
        )

    finally:
        timer_tasks.pop(chat_id, None)


# =========================================================
# WATCHDOG
# =========================================================

async def watchdog_loop(application):

    while True:

        try:
            await asyncio.sleep(120)

            rows = await asyncio.to_thread(get_all_timers)

            for chat_id, message_id, end_time in rows:

                task = timer_tasks.get(chat_id)

                if not task or task.done():

                    log.warning(
                        "Watchdog restarting timer: %s",
                        chat_id,
                    )

                    start_timer_task(
                        application,
                        chat_id,
                        message_id,
                        end_time,
                    )

        except asyncio.CancelledError:
            break

        except Exception as e:
            log.error("Watchdog error: %s", e)


# =========================================================
# CREATE TIMER
# =========================================================

async def create_timer(update, context, chat_id, args):

    duration_text = " ".join(args)
    duration = parse_duration(duration_text)

    if not duration:

        target = update.message or update.channel_post

        if target:
            await target.reply_text(
                "❌ <b>Invalid timer.</b>\n\n"
                "Examples:\n"
                "<code>/timer 136d</code>\n"
                "<code>/timer 136d 18h 58m</code>\n"
                "<code>/timer 2h 30m</code>",
                parse_mode=ParseMode.HTML,
            )

        return

    await cancel_task(chat_id)

    old_timer = await asyncio.to_thread(
        get_timer,
        chat_id,
    )

    if old_timer:

        try:
            await context.bot.unpin_chat_message(
                chat_id=chat_id,
                message_id=old_timer["message_id"],
            )
        except Exception:
            pass

    await asyncio.to_thread(
        delete_timer,
        chat_id,
    )

    end_time = time.time() + duration

    message = await context.bot.send_message(
        chat_id=chat_id,
        text=format_time(duration),
        parse_mode=ParseMode.HTML,
    )

    try:
        await context.bot.pin_chat_message(
            chat_id=chat_id,
            message_id=message.message_id,
            disable_notification=True,
        )

    except Exception as e:
        log.warning("Pin error [%s]: %s", chat_id, e)

    await asyncio.to_thread(
        save_timer,
        chat_id,
        message.message_id,
        end_time,
    )

    start_timer_task(
        context.application,
        chat_id,
        message.message_id,
        end_time,
    )

    log.info("Timer started: %s", chat_id)


# =========================================================
# START COMMAND
# =========================================================

async def start(update, context):

    if not update.message:
        return

    text = (
        "🎯 <b>𝗦𝗨𝗠𝗜𝗧'𝗦 𝗡𝗘𝗘𝗧 𝗖𝗢𝗨𝗡𝗧𝗗𝗢𝗪𝗡</b>\n\n"
        "━━━━━━━━━━━━━━\n\n"
        "⏳ <b>𝗡𝗘𝗘𝗧 𝟮𝟬𝟮𝟳 𝗟𝗜𝗩𝗘 𝗖𝗢𝗨𝗡𝗧𝗗𝗢𝗪𝗡</b>\n\n"
        "📌 <code>/timer 136d</code>\n"
        "📌 <code>/timer 136d 18h 58m</code>\n"
        "⏹ <code>/stoptimer</code>\n"
        "📊 <code>/active</code>\n\n"
        "━━━━━━━━━━━━━━\n\n"
        "👥 <b>𝗪𝗮𝗻𝘁 𝘁𝗵𝗶𝘀 𝗶𝗻 𝘆𝗼𝘂𝗿 𝗴𝗿𝗼𝘂𝗽?</b>\n"
        "📩 <b>𝗖𝗼𝗻𝘁𝗮𝗰𝘁:</b> <b>@HeySumit</b>\n\n"
        "━━━━━━━━━━━━━━"
    )

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "🔴 𝗔𝗗𝗗 𝗠𝗘 𝗧𝗢 𝗚𝗥𝗢𝗨𝗣",
                url="https://t.me/NEET_TIMERS_BOT?startgroup=true",
            )
        ]
    ])

    await update.message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=keyboard,
    )


# =========================================================
# ACTIVE TIMERS
# =========================================================

async def active_timers_command(update, context):

    if not update.message or not await is_owner(update):
        return

    rows = await asyncio.to_thread(get_all_timers)

    if not rows:
        await update.message.reply_text(
            "ℹ️ Koi active timer nahi chal raha hai."
        )
        return

    lines = [
        f"📊 <b>Active Timers ({len(rows)}):</b>\n"
    ]

    for chat_id, msg_id, end_time in rows:

        rem = max(
            0,
            int(end_time - time.time()),
        )

        days = rem // 86400
        hours = (rem % 86400) // 3600

        task = timer_tasks.get(chat_id)

        running = (
            "✅"
            if task and not task.done()
            else "🔄"
        )

        lines.append(
            f"{running} <code>{chat_id}</code> — "
            f"<b>{days}d {hours}h</b> left"
        )

    await update.message.reply_text(
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
    )


# =========================================================
# TIMER COMMAND
# =========================================================

async def timer_command(update, context):

    chat = update.effective_chat

    if not chat:
        return

    if not await is_owner(update):

        if update.message:
            await update.message.reply_text(
                "❌ <b>Only the bot owner can use this command.</b>",
                parse_mode=ParseMode.HTML,
            )

        return

    if chat.type in (
        ChatType.GROUP,
        ChatType.SUPERGROUP,
    ):

        if not await bot_is_admin(update, context):

            await update.message.reply_text(
                "❌ <b>Please make me an admin first.</b>",
                parse_mode=ParseMode.HTML,
            )

            return

    elif chat.type != ChatType.PRIVATE:
        return

    await create_timer(
        update,
        context,
        chat.id,
        context.args,
    )


# =========================================================
# CHANNEL COMMAND HANDLER
# =========================================================

async def channel_command_handler(update, context):

    post = update.channel_post

    if not post:
        return

    text = (
        post.text or post.caption or ""
    ).strip()

    if not text:
        return

    parts = text.split()

    command = parts[0].split("@")[0].lower()
    args = parts[1:]

    chat = update.effective_chat

    if not chat:
        return

    if not await bot_is_admin(update, context):

        log.warning(
            "Bot is not admin: %s",
            chat.id,
        )

        return

    if command == "/timer":

        await create_timer(
            update,
            context,
            chat.id,
            args,
        )

    elif command == "/stoptimer":

        await stop_timer(update, context)


# =========================================================
# STOP TIMER
# =========================================================

async def stop_timer(update, context):

    chat = update.effective_chat

    if not chat:
        return

    if update.channel_post:

        if not await bot_is_admin(update, context):
            return

    else:

        if not await is_owner(update):

            if update.message:
                await update.message.reply_text(
                    "❌ <b>Only the bot owner can stop the timer.</b>",
                    parse_mode=ParseMode.HTML,
                )

            return

        if chat.type in (
            ChatType.GROUP,
            ChatType.SUPERGROUP,
        ):

            if not await bot_is_admin(update, context):

                await update.message.reply_text(
                    "❌ <b>Please make me an admin first.</b>",
                    parse_mode=ParseMode.HTML,
                )

                return

    timer = await asyncio.to_thread(
        get_timer,
        chat.id,
    )

    if not timer:

        target = update.message or update.channel_post

        if target:
            await target.reply_text(
                "ℹ️ <b>No active timer found.</b>",
                parse_mode=ParseMode.HTML,
            )

        return

    await cancel_task(chat.id)

    await asyncio.to_thread(
        delete_timer,
        chat.id,
    )

    try:
        await context.bot.unpin_chat_message(
            chat_id=chat.id,
            message_id=timer["message_id"],
        )

    except Exception:
        pass

    target = update.message or update.channel_post

    if target:

        try:
            await target.reply_text(
                "⏹ <b>Timer stopped.</b>",
                parse_mode=ParseMode.HTML,
            )

        except Exception as e:
            log.warning(
                "Stop reply error: %s",
                e,
            )


# =========================================================
# RESTORE TIMERS
# =========================================================

async def restore_timers(application):

    rows = await asyncio.to_thread(
        get_all_timers
    )

    log.info(
        "Found %s saved timer(s)",
        len(rows),
    )

    for chat_id, message_id, end_time in rows:

        remaining = int(
            end_time - time.time()
        )

        if remaining <= 0:

            await asyncio.to_thread(
                delete_timer,
                chat_id,
            )

            try:
                await application.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=time_up_text(),
                    parse_mode=ParseMode.HTML,
                )

            except Exception:
                pass

            continue

        start_timer_task(
            application,
            chat_id,
            message_id,
            end_time,
        )

        log.info(
            "Restored timer: %s",
            chat_id,
        )

        await asyncio.sleep(0.5)


# =========================================================
# POST INIT
# =========================================================

async def post_init(application):

    await asyncio.to_thread(init_db)

    await restore_timers(application)

    application.bot_data["watchdog_task"] = (
        asyncio.create_task(
            watchdog_loop(application)
        )
    )


# =========================================================
# POST SHUTDOWN
# =========================================================

async def post_shutdown(application):

    watchdog = application.bot_data.get(
        "watchdog_task"
    )

    if watchdog and not watchdog.done():

        watchdog.cancel()

        try:
            await watchdog
        except asyncio.CancelledError:
            pass

    tasks = list(timer_tasks.values())

    for task in tasks:
        if not task.done():
            task.cancel()

    if tasks:
        await asyncio.gather(
            *tasks,
            return_exceptions=True,
        )

    timer_tasks.clear()


# =========================================================
# MAIN
# =========================================================

def main():

    # Explicit event loop for Python 3.15
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    application = (
        Application.builder()
        .token(TOKEN)
        .read_timeout(30)
        .write_timeout(30)
        .connect_timeout(30)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    application.add_handler(
        CommandHandler("start", start)
    )

    application.add_handler(
        CommandHandler("timer", timer_command)
    )

    application.add_handler(
        CommandHandler("stoptimer", stop_timer)
    )

    application.add_handler(
        CommandHandler("active", active_timers_command)
    )

    application.add_handler(
        MessageHandler(
            filters.UpdateType.CHANNEL_POST,
            channel_command_handler,
        )
    )

    log.info("NEET TIMER BOT STARTED")

    try:

        application.run_polling(
            allowed_updates=Update.ALL_TYPES,
            drop_pending_updates=False,
        )

    finally:

        if not loop.is_closed():

            pending = asyncio.all_tasks(loop)

            for task in pending:
                task.cancel()

            if pending:
                loop.run_until_complete(
                    asyncio.gather(
                        *pending,
                        return_exceptions=True,
                    )
                )

            loop.close()


if __name__ == "__main__":
    main()
