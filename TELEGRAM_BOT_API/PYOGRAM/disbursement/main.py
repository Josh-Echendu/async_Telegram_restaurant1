from ..config_file import *
from pyrogram.enums import ParseMode

async def setup_daily_restaurant_disbursement(
    restaurant_name: str,
    owner_username: str,
    bank_name: str,
    account_number: str,
    transfer_total: str,
    platform_fee: str,
    net_amount: str
):
    # --- FORMAT THE TELEGRAM MESSAGE (STRICTLY TRANSFER) ---
    text = (
        f"🏦 **Daily Transfer Settlement Successful**\n\n"
        f"Hello **{restaurant_name}**,\n"
        f"Your daily bank transfer settlement has been processed. "
        f"Funds will reflect in your **{bank_name}** account (**{account_number}**) shortly.\n\n"
        
        f"📊 **TRANSFER SUMMARY**\n"
        f"———————————————\n"
        f"💵 **Transfer Collected:** ₦{transfer_total}\n"
        f"📉 **Platform Fee (1%):** -₦{platform_fee}\n"
        f"✅ **Net Disbursed to Bank:** **₦{net_amount}**\n\n"
        
        f"Thank you for using our platform."
    )

    # Pyrogram will resolve the @username automatically
    await app.send_message(
        chat_id=owner_username,
        text=text,
        parse_mode=ParseMode.MARKDOWN
    )
    
    return True # Return something to indicate success