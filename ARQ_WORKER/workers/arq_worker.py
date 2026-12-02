from tasks import (
    handle_whatsapp_update, handle_facebook_update, handle_telegram_update, 
    notify_telegram_payment_request, notify_whatsapp_payment_confirmed,
    run_worker_loop, process_stream_message, process_daily_disbursement_message, process_invoice_reminder_message
    )

from COMMON.redis import redis_settings, redis_client
import asyncio
from COMMON.logger_config import *

import os



async def startup(ctx):
    logger.info("🚀 STARTUP CALLED")
    await ctx['redis'].ping()

    # Launch the workers (Reusing the same loop function!)
    asyncio.create_task(run_worker_loop("telegram:setup", "setup_workers", "telegram:setup:results", process_stream_message))
    asyncio.create_task(run_worker_loop("telegram:daily_disbursement", "disbursement_workers", "telegram:disbursement:results", process_daily_disbursement_message))
    asyncio.create_task(run_worker_loop("telegram:invoice_reminders", "invoice_reminder_workers", "telegram:invoices:results", process_invoice_reminder_message))

    # Create consumer groups safely
    streams = [
        ("telegram:setup", "setup_workers"),
        ("telegram:daily_disbursement", "disbursement_workers"),
        ("telegram:invoice_reminders", "invoice_reminder_workers"),
    ]
    for s_name, g_name in streams:
        try:
            await redis_client.xgroup_create(name=s_name, groupname=g_name, id="0", mkstream=True)
        except Exception as e:
            if "BUSYGROUP" not in str(e): raise



    # # Browser
    # try:
    #     browser = await start_browser()
    #     tab = await browser.start()

    #     ctx["browser"] = browser
    #     ctx["telegram_tab"] = tab

    #     await ctx['telegram_tab'].go_to("https://web.telegram.org/a/", timeout=120)

    #     print("✅ Telegram loaded")

    # except Exception as e:
    #     print(f"❌ Browser session error: {e}")


# async def start_browser():
#     options = ChromiumOptions()

#     session_folder = os.path.abspath(
#         r"C:\Users\Admin\Music\async_Telegram_restaurant\PYDOLL_TELEGRAM_WEB_AUTOMATION\web_automation\telegram_persistent_profile"
#     )
#     os.makedirs(session_folder, exist_ok=True)

#     options.binary_location = r"C:\Users\Admin\AppData\Local\Google\Chrome\Application\chrome.exe"
#     options.add_argument(f"--user-data-dir={session_folder}")

#     return Chrome(options=options)


class WorkerSettings:
    functions = [
                handle_whatsapp_update, handle_telegram_update, 
                notify_telegram_payment_request, notify_whatsapp_payment_confirmed,
                handle_facebook_update
            ]

    # ✅ This is the missing piece - register the startup function
    on_startup = startup  # <-- ADD THIS


    # ARQ will: parse the URL, extract host, port, db, password
    # configure connection automatically
    redis_settings = redis_settings

    # 🔥 Production tuning
    max_jobs = 50              # concurrency
    
    # “How many jobs can run at the same time?”
    job_timeout = 60           # seconds
    
    # 👉 How long ARQ stores job results in Redis
    keep_result = 10         # 1 hour
    max_tries = 5              # retries
    queue_name = "restaurant_jobs"  # queue name

    # ✅ Add this to debug
    def __init__(self):
        logger.info("🔧 WorkerSettings initialized")
        logger.info(f"   on_startup = {self.on_startup}")
