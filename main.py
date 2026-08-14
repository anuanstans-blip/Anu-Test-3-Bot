import os
import logging
import re
import json
import asyncio
from dotenv import load_dotenv

import firebase_admin
from firebase_admin import credentials, db

from fastapi import FastAPI, Request
import uvicorn

from telegram import Update, ReplyKeyboardMarkup, InlineKeyboardButton, InlineKeyboardMarkup, CopyTextButton
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters
)

# ---------------------------------------------------------
# 1. Environment & Configuration Setup
# ---------------------------------------------------------
load_dotenv()
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
FIREBASE_KEY = os.getenv("FIREBASE_KEY_PATH", "firebase_key.json")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

REQUIRED_CHANNEL = -1004360371933  # Your private channel ID
PRIVATE_CHANNEL_LINK = "https://t.me/+lBxStthVL9JmMDY0"

if not BOT_TOKEN:
    raise ValueError("❌ TELEGRAM_BOT_TOKEN is missing in your .env file!")

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)

# Bulletproof Firebase Initialization Fix
if not firebase_admin._apps:
    firebase_json_env = os.getenv("FIREBASE_KEY_JSON")
    database_url = 'https://anstansnumberbot-default-rtdb.firebaseio.com/'
    
    try:
        if firebase_json_env:
            cleaned_json = firebase_json_env.strip()
            # Strip surrounding quotes if pasted with them
            if (cleaned_json.startswith("'") and cleaned_json.endswith("'")) or \
               (cleaned_json.startswith('"') and cleaned_json.endswith('"')):
                cleaned_json = cleaned_json[1:-1].strip()
            
            # Handle literal escaped newlines common in cloud environment variable panels
            if '\\n' in cleaned_json and '\n' not in cleaned_json:
                cleaned_json = cleaned_json.replace('\\n', '\n')
            
            cred_dict = json.loads(cleaned_json)
            cred = credentials.Certificate(cred_dict)
            firebase_admin.initialize_app(cred, {'databaseURL': database_url})
            logging.info("Firebase Realtime Database connected successfully via FIREBASE_KEY_JSON environment variable.")
        elif os.path.exists(FIREBASE_KEY):
            cred = credentials.Certificate(FIREBASE_KEY)
            firebase_admin.initialize_app(cred, {'databaseURL': database_url})
            logging.info("Firebase Realtime Database connected successfully from local file.")
        else:
            logging.error("❌ CRITICAL: No Firebase credentials found via FIREBASE_KEY_JSON or file path!")
    except Exception as e:
        logging.error(f"❌ Failed to initialize Firebase app: {e}", exc_info=True)

app = FastAPI(title="SMS OTP Router & Telegram Bot")
telegram_app = ApplicationBuilder().token(BOT_TOKEN).build()


# ---------------------------------------------------------
# Helper: Check Subscription Status
# ---------------------------------------------------------
async def check_subscription(user_id: int, context: ContextTypes.DEFAULT_TYPE) -> bool:
    if ADMIN_ID != 0 and user_id == ADMIN_ID:
        return True

    try:
        channel_member = await context.bot.get_chat_member(chat_id=REQUIRED_CHANNEL, user_id=user_id)
        is_in_channel = channel_member.status in ["member", "creator", "administrator"]
        return is_in_channel
    except Exception as e:
        logging.error(f"Error checking subscription for user {user_id}: {e}")
        return False


# ---------------------------------------------------------
# 2. Database & User Tracking Helper Functions
# ---------------------------------------------------------
def register_user(user_id: int, username: str, first_name: str):
    try:
        ref = db.reference(f'users/{user_id}')
        ref.set({
            'user_id': user_id,
            'username': username or "",
            'first_name': first_name or ""
        })
    except Exception as e:
        logging.error(f"Error saving user {user_id}: {e}")

def get_all_users() -> list:
    try:
        ref = db.reference('users')
        snapshot = ref.get()
        if snapshot:
            return list(snapshot.keys())
    except Exception as e:
        logging.error(f"Error fetching users for broadcast: {e}")
    return []

def get_active_number_details(user_id: int) -> dict | None:
    try:
        ref = db.reference(f'active_rentals/{user_id}')
        return ref.get()
    except Exception as e:
        logging.error(f"Error fetching active rental details: {e}")
        return None

def remove_previous_active_number(user_id: int):
    try:
        ref = db.reference(f'active_rentals/{user_id}')
        if ref.get():
            ref.delete()
    except Exception as e:
        logging.error(f"Error removing active rental: {e}")

def set_active_number(user_id: int, phones: list, order_id: str, service: str, country: str):
    try:
        ref = db.reference(f'active_rentals/{user_id}')
        ref.set({
            'phones': phones,
            'order_id': order_id,
            'service': service,
            'country': country
        })
    except Exception as e:
        logging.error(f"Error setting active rental: {e}")

def find_user_by_phone(sms_text: str) -> tuple[str | None, str | None, dict | None]:
    try:
        ref = db.reference('active_rentals')
        snapshot = ref.get()
        if snapshot:
            for user_id, data in snapshot.items():
                phones = data.get('phones', [])
                if isinstance(data.get('phone'), str):
                    phones = [data.get('phone')]
                
                for assigned_phone in phones:
                    clean_assigned = re.sub(r'\D', '', assigned_phone)
                    clean_sms = re.sub(r'\D', '', sms_text)
                    
                    if clean_assigned and (assigned_phone in sms_text or clean_assigned in clean_sms):
                        return str(user_id), assigned_phone, data
                    
                    if len(clean_assigned) >= 8:
                        prefix = clean_assigned[:3]
                        suffix = clean_assigned[-4:]
                        masked_pattern = f"{prefix}.*{suffix}"
                        
                        if re.search(masked_pattern, sms_text) or (prefix in sms_text and suffix in sms_text):
                            return str(user_id), assigned_phone, data
                            
    except Exception as e:
        logging.error(f"Error searching active rental by phone: {e}")
    return None, None, None


# ---------------------------------------------------------
# 3. Pool & Stock Helper Functions
# ---------------------------------------------------------
def add_numbers_to_pool(numbers_list: list, service: str, country: str) -> int:
    added_count = 0
    try:
        ref = db.reference('number_pool')
        for num in numbers_list:
            clean_num = num.strip()
            if clean_num:
                ref.push({
                    'phone': clean_num,
                    'service': service,
                    'country': country,
                    'status': 'available'
                })
                added_count += 1
    except Exception as e:
        logging.error(f"Error adding numbers to pool: {e}")
    return added_count

def get_available_countries_stock() -> dict:
    country_counts = {}
    try:
        ref = db.reference('number_pool')
        snapshot = ref.get()
        if snapshot:
            for key, val in snapshot.items():
                if val.get('status') == 'available':
                    cntry = val.get('country', 'US')
                    country_counts[cntry] = country_counts.get(cntry, 0) + 1
    except Exception as e:
        logging.error(f"Error fetching country stock: {e}")
    return country_counts

def get_available_services_stock(country: str) -> dict:
    service_counts = {}
    try:
        ref = db.reference('number_pool')
        snapshot = ref.get()
        if snapshot:
            for key, val in snapshot.items():
                if val.get('status') == 'available' and val.get('country') == country:
                    svc = val.get('service', 'General')
                    service_counts[svc] = service_counts.get(svc, 0) + 1
    except Exception as e:
        logging.error(f"Error fetching service stock: {e}")
    return service_counts

def get_all_existing_combinations() -> list[tuple[str, str]]:
    combos = set()
    try:
        ref = db.reference('number_pool')
        snapshot = ref.get()
        if snapshot:
            for key, val in snapshot.items():
                if val.get('status') == 'available':
                    cntry = val.get('country', 'Unknown')
                    svc = val.get('service', 'General')
                    combos.add((cntry, svc))
    except Exception as e:
        logging.error(f"Error fetching existing combinations: {e}")
    return sorted(list(combos))

def get_next_number_from_pool(service: str, country: str) -> str | None:
    try:
        ref = db.reference('number_pool')
        snapshot = ref.get()
        if snapshot:
            for key, val in snapshot.items():
                if val.get('status') == 'available' and val.get('country') == country and val.get('service') == service:
                    ref.child(key).delete()
                    return val.get('phone')
    except Exception as e:
        logging.error(f"Error pulling number from pool: {e}")
    return None

def get_pool_stock_count() -> int:
    try:
        ref = db.reference('number_pool')
        snapshot = ref.get()
        return len(snapshot) if snapshot else 0
    except Exception:
        return 0

def delete_stock_combination(country: str, service: str) -> int:
    try:
        ref = db.reference('number_pool')
        snapshot = ref.get()
        deleted_count = 0
        if snapshot:
            for key, val in snapshot.items():
                if val.get('country') == country and val.get('service') == service:
                    ref.child(key).delete()
                    deleted_count += 1
        return deleted_count
    except Exception as e:
        logging.error(f"Error deleting stock combination: {e}")
        return 0


# ---------------------------------------------------------
# 4. Telegram Bot Handlers (Unified Message Core)
# ---------------------------------------------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return
    user_id = user.id

    register_user(user_id, user.username, user.first_name)

    is_subscribed = await check_subscription(user_id, context)
    if not is_subscribed:
        keyboard = [
            [InlineKeyboardButton("📢 Join Channel", url=PRIVATE_CHANNEL_LINK)],
            [InlineKeyboardButton("🔄 Verify Joined", callback_data="check_sub")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)

        await update.message.reply_text(
            "❌ **Access Denied!**\n\nYou must join our official **Channel** to use this bot.",
            reply_markup=reply_markup,
            parse_mode="Markdown"
        )
        return

    welcome_text = (
        f"👑 Welcome, **{user.first_name}**!\n\n"
        "✨ **Welcome to Premium Free SMS Verification** ✨\n"
        "⚡ Fast, reliable, and 100% free numbers!\n\n"
        "💎 Choose an option from the menu below:"
    )
    reply_keyboard = [
        ["📱 Get Number", "🔍 Search Range"],
        ["📊 TRAFFIC", "🔐 2FA ONLINE"],
        ["🎁 Refer", "👤 My Profile"],
        ["💬 Support"]
    ]
    await update.message.reply_text(
        text=welcome_text,
        parse_mode="Markdown",
        reply_markup=ReplyKeyboardMarkup(reply_keyboard, resize_keyboard=True)
    )

async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if ADMIN_ID != 0 and user_id != ADMIN_ID:
        await update.message.reply_text("⛔ **Access Denied:** You are not an authorized admin.")
        return

    stock = get_pool_stock_count()
    admin_text = (
        "⚙️ **Admin Control Panel**\n\n"
        f"📦 **Current Pool Stock:** `{stock}` numbers available\n\n"
        "Select an administrative action below:"
    )
    keyboard = [
        [InlineKeyboardButton("📁 Upload .txt Numbers", callback_data="admin_upload_info")],
        [InlineKeyboardButton("📢 Broadcast Message", callback_data="admin_broadcast_prompt")],
        [InlineKeyboardButton("📊 View Stock Status", callback_data="admin_stock")],
        [InlineKeyboardButton("🗑️ Delete Specific Stock", callback_data="admin_delete_select")],
        [InlineKeyboardButton("🔄 Refresh Panel", callback_data="admin_refresh")]
    ]
    await update.message.reply_text(
        text=admin_text,
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if ADMIN_ID != 0 and user_id != ADMIN_ID:
        return

    document = update.message.document
    if not document.file_name.endswith('.txt'):
        await update.message.reply_text("❌ Please upload a `.txt` file containing phone numbers line by line.")
        return

    file = await context.bot.get_file(document.file_id, read_timeout=30)
    content = await file.download_as_bytearray()
    numbers = content.decode('utf-8', errors='ignore').splitlines()

    context.user_data['pending_numbers'] = numbers
    existing_combos = get_all_existing_combinations()
    
    keyboard = []
    if existing_combos:
        keyboard.append([InlineKeyboardButton("📂 Add to Existing Stock (Country/Service)", callback_data="add_mode:existing")])
    keyboard.append([InlineKeyboardButton("➕ Create New Country/Service", callback_data="add_mode:new")])

    await update.message.reply_text(
        f"📄 Received `{len(numbers)}` numbers from file.\n\n"
        "How would you like to add these numbers?",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

async def handle_incoming_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if not message or not message.text:
        return

    text = message.text

    if update.effective_chat.type == "private" and update.effective_user:
        user_id = update.effective_user.id
        user = update.effective_user

        if ADMIN_ID == 0 or user_id != ADMIN_ID:
            register_user(user_id, user.username, user.first_name)

        if not (ADMIN_ID != 0 and user_id == ADMIN_ID):
            is_subscribed = await check_subscription(user_id, context)
            if not is_subscribed:
                await message.reply_text("❌ **Access Denied!** You must join our channel first. Type /start to verify.", parse_mode="Markdown")
                return

        if ADMIN_ID == 0 or user_id == ADMIN_ID:
            if context.user_data.get('awaiting_broadcast'):
                context.user_data['awaiting_broadcast'] = False
                users = get_all_users()
                
                status_msg = await message.reply_text(f"🚀 Starting broadcast to `{len(users)}` users...")
                success_count = 0
                fail_count = 0

                for uid in users:
                    try:
                        await context.bot.send_message(chat_id=int(uid), text=text, parse_mode="Markdown")
                        success_count += 1
                        await asyncio.sleep(0.1)
                    except Exception as e:
                        fail_count += 1
                        logging.error(f"Failed to send broadcast to {uid}: {e}")

                await status_msg.edit_text(
                    f"✅ **Broadcast Completed!**\n\n"
                    f"📤 Successfully sent: `{success_count}`\n"
                    f"❌ Failed / Blocked: `{fail_count}`",
                    parse_mode="Markdown"
                )
                return

            if context.user_data.get('awaiting_custom_service'):
                custom_service = text.strip()
                context.user_data['pending_service'] = custom_service
                context.user_data['awaiting_custom_service'] = False

                keyboard = [
                    [InlineKeyboardButton("🇴🇲 Oman", callback_data="add_cntry:Oman")],
                    [InlineKeyboardButton("🇪🇹 Ethiopia", callback_data="add_cntry:Ethiopia")],
                    [InlineKeyboardButton("🇺🇸 USA", callback_data="add_cntry:USA"), InlineKeyboardButton("🇬🇧 UK", callback_data="add_cntry:UK")],
                    [InlineKeyboardButton("✍️ Custom Country", callback_data="add_cntry:MANUAL")]
                ]
                await message.reply_text(
                    f"✅ Service set to: **{custom_service}**\n\n"
                    "**Step 2:** Select the **Country** for these numbers:",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup(keyboard)
                )
                return

            elif context.user_data.get('awaiting_custom_country'):
                custom_country = text.strip()
                context.user_data['awaiting_custom_country'] = False
                service = context.user_data.get('pending_service', 'General')
                numbers = context.user_data.get('pending_numbers', [])

                added = add_numbers_to_pool(numbers, service=service, country=custom_country)
                context.user_data.pop('pending_numbers', None)
                context.user_data.pop('pending_service', None)

                await message.reply_text(
                    f"🎉 Uploaded `{added}` numbers to DB!\n• Service: `{service}`\n• Country: `{custom_country}`",
                    parse_mode="Markdown"
                )
                return

        cleaned_text = text.replace("📱 ", "").replace("🔍 ", "").replace("📊 ", "").replace("🔐 ", "").replace("🎁 ", "").replace("👤 ", "").replace("💬 ", "").strip()

        if cleaned_text in ["Get Number", "Search Range", "TRAFFIC", "2FA ONLINE", "Refer", "My Profile", "Support"]:
            if cleaned_text == "Get Number":
                stock = get_available_countries_stock()
                if not stock:
                    await message.reply_text("⚠️ **Stock Exhausted!** Check back soon! ⏳", parse_mode="Markdown")
                    return

                keyboard = []
                row = []
                for cntry, count in stock.items():
                    label = f"🌍 {cntry} 🔥 {count}"
                    row.append(InlineKeyboardButton(label, callback_data=f"get_cntry:{cntry}"))
                    if len(row) == 2:
                        keyboard.append(row)
                        row = []
                if row:
                    keyboard.append(row)

                await message.reply_text("🌍 **Available Stock**\nSelect country:", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(keyboard))

            elif cleaned_text == "Search Range":
                await message.reply_text("🔍 **Search Range**\nSend starting digits to check availability.", parse_mode="Markdown")

            elif cleaned_text == "TRAFFIC":
                stock = get_pool_stock_count()
                await message.reply_text(f"📊 **Live System Traffic**\n\n⚡ **Pool Stock:** `{stock}` numbers\n🟢 **Status:** Online & Routing Active", parse_mode="Markdown")

            elif cleaned_text == "2FA ONLINE":
                await message.reply_text("🔐 **2FA Bypass Active**\nYour active numbers catch codes automatically.", parse_mode="Markdown")

            elif cleaned_text == "Refer":
                bot_username = (await context.bot.get_me()).username
                await message.reply_text(f"🎁 **Referral Link:**\n`https://t.me/{bot_username}?start={user_id}`", parse_mode="Markdown")

            elif cleaned_text == "My Profile":
                active_info = get_active_number_details(user_id)
                if active_info:
                    phones = active_info.get('phones', [active_info.get('phone')] if active_info.get('phone') else [])
                    phones_str = ", ".join([f"`{p}`" for p in phones])
                    active_str = f"{phones_str} ({active_info.get('service')})"
                else:
                    active_str = "*None*"
                await message.reply_text(f"👤 **User Profile**\n\n🆔 **User ID:** `{user_id}`\n👤 **Name:** {user.first_name}\n📱 **Active Invoices:** {active_str}", parse_mode="Markdown")

            elif cleaned_text == "Support":
                keyboard = [[InlineKeyboardButton("💬 Contact Support (@anstans)", url="https://t.me/anstans")]]
                await message.reply_text("🧑‍💻 **Support:** Click below to message admin directly:", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(keyboard))
            return

    target_user_id, phone_matched, rental_data = find_user_by_phone(text)

    if target_user_id and rental_data:
        code_match = re.search(r'(?:code|pin|otp|is your)[:\s#]*(\d{4,8})', text, re.IGNORECASE)
        if not code_match:
            code_match = re.search(r'#\s*(\d{4,8})\b', text)
        
        extracted_code = code_match.group(1) if code_match else "See Full SMS Below"

        order_id = rental_data.get('order_id', 'N/A')
        service = rental_data.get('service', 'General')
        country = rental_data.get('country', 'Unknown')

        invoice_msg = (
            f"📄 **INVOICE / OTP NOTIFICATION**\n\n"
            f"🆔 **Order ID:** `{order_id}`\n"
            f"🌐 **Country:** `{country}`\n"
            f"📲 **Service:** `{service}`\n"
            f"📞 **Phone Number:** `{phone_matched}`\n"
            f"🔑 **OTP Code:** `{extracted_code}`\n\n"
            f"💬 **Full Message Content:**\n`{text}`"
        )
        await context.bot.send_message(
            chat_id=int(target_user_id),
            text=invoice_msg,
            parse_mode="Markdown"
        )

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data
    user_id = update.effective_user.id
    
    if data == "check_sub":
        is_subscribed = await check_subscription(user_id, context)
        if is_subscribed:
            await query.answer("✅ Verification Successful!", show_alert=False)
            try:
                await query.message.delete()
            except Exception:
                pass
            
            user = update.effective_user
            register_user(user.id, user.username, user.first_name)
            
            welcome_text = (
                f"👑 Welcome, **{user.first_name}**!\n\n"
                "✨ **Welcome to Premium Free SMS Verification** ✨\n"
                "⚡ Fast, reliable, and 100% free numbers!\n\n"
                "💎 Choose an option from the menu below:"
            )
            reply_keyboard = [
                ["📱 Get Number", "🔍 Search Range"],
                ["📊 TRAFFIC", "🔐 2FA ONLINE"],
                ["🎁 Refer", "👤 My Profile"],
                ["💬 Support"]
            ]
            await context.bot.send_message(
                chat_id=user_id,
                text=welcome_text,
                parse_mode="Markdown",
                reply_markup=ReplyKeyboardMarkup(reply_keyboard, resize_keyboard=True)
            )
        else:
            await query.answer("❌ You haven't joined the channel yet! Please join the channel first.", show_alert=True)
        return

    await query.answer()

    if data == "admin_broadcast_prompt":
        context.user_data['awaiting_broadcast'] = True
        keyboard = [[InlineKeyboardButton("❌ Cancel", callback_data="admin_refresh")]]
        await query.edit_message_text(
            "📢 **Broadcast Mode Activated**\n\n"
            "Send the message (text, markdown format supported) that you want to push to **all registered users**.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

    elif data.startswith("get_cntry:"):
        country = data.split(":")[1]
        context.user_data['user_selected_country'] = country
        svc_stock = get_available_services_stock(country)
        
        if not svc_stock:
            await query.edit_message_text(f"⚠️ **Out of Stock!** No numbers available for country `{country}`.")
            return

        service_icons = {"Telegram": "✈️ Telegram", "WhatsApp": "💬 WhatsApp", "Facebook": "📘 Facebook", "Instagram": "📸 Instagram"}
        keyboard = []
        row = []
        for service, count in svc_stock.items():
            label = f"{service_icons.get(service, f'⚡ {service}')} ({count})"
            row.append(InlineKeyboardButton(label, callback_data=f"get_svc:{service}"))
            if len(row) == 2:
                keyboard.append(row)
                row = []
        if row:
            keyboard.append(row)

        await query.edit_message_text(f"🌍 **Country Selected:** `{country}`\n📲 **Now Select Service Button:**", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(keyboard))

    elif data.startswith("get_svc:"):
        service = data.split(":")[1]
        country = context.user_data.get('user_selected_country', 'Oman')

        remove_previous_active_number(user_id)
        phone1 = get_next_number_from_pool(service=service, country=country)
        phone2 = get_next_number_from_pool(service=service, country=country)

        if not phone1:
            await query.edit_message_text(f"⚠️ Number for **{service} ({country})** was just claimed by another user!")
            return

        active_phones = [p for p in [phone1, phone2] if p]
        order_id = f"txt_{user_id}_{os.urandom(2).hex()}"
        set_active_number(user_id, active_phones, order_id, service=service, country=country)

        keyboard = [
            [InlineKeyboardButton(f"📱 {service}", callback_data="none")],
            [InlineKeyboardButton(text=f"🌍 {phone1}", copy_text=CopyTextButton(text=phone1))],
        ]
        if phone2:
            keyboard.append([InlineKeyboardButton(text=f"🌍 {phone2}", copy_text=CopyTextButton(text=phone2))])
        
        keyboard.extend([
            [
                InlineKeyboardButton("Change Number", callback_data="change_number"),
                InlineKeyboardButton("OTP Group", url="https://t.me/anunumberbots")
            ],
            [InlineKeyboardButton("Close", callback_data="close_message")]
        ])

        await query.edit_message_text(
            text=(
                "✅ **Number Found!**\n\n"
                "👇 Click the button below to copy your number:"
            ),
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

    elif data == "change_number":
        active_info = get_active_number_details(user_id)
        country = active_info.get('country') if active_info else context.user_data.get('user_selected_country', 'Oman')
        service = active_info.get('service') if active_info else context.user_data.get('user_selected_service', 'Telegram')

        remove_previous_active_number(user_id)
        phone1 = get_next_number_from_pool(service=service, country=country)
        phone2 = get_next_number_from_pool(service=service, country=country)

        if not phone1:
            await query.edit_message_text(f"⚠️ No more numbers available for service!")
            return

        active_phones = [p for p in [phone1, phone2] if p]
        order_id = f"txt_{user_id}_{os.urandom(2).hex()}"
        set_active_number(user_id, active_phones, order_id, service=service, country=country)

        keyboard = [
            [InlineKeyboardButton(f"📱 {service}", callback_data="none")],
            [InlineKeyboardButton(text=f"🌍 {phone1}", copy_text=CopyTextButton(text=phone1))],
        ]
        if phone2:
            keyboard.append([InlineKeyboardButton(text=f"🌍 {phone2}", copy_text=CopyTextButton(text=phone2))])
        
        keyboard.extend([
            [
                InlineKeyboardButton("Change Number", callback_data="change_number"),
                InlineKeyboardButton("OTP Group", url="https://t.me/anunumberbots")
            ],
            [InlineKeyboardButton("Close", callback_data="close_message")]
        ])

        await query.edit_message_text(
            text=(
                "✅ **Number Found!**\n\n"
                "👇 Click the button below to copy your number:"
            ),
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

    elif data == "close_message":
        try:
            await query.message.delete()
        except Exception:
            await query.edit_message_text("Closed.")

    elif data == "add_mode:existing":
        existing_combos = get_all_existing_combinations()
        keyboard = []
        for cntry, svc in existing_combos:
            label = f"🌐 {cntry} | 📲 {svc}"
            cb_data = f"add_exist:{cntry}|{svc}"
            keyboard.append([InlineKeyboardButton(label, callback_data=cb_data)])
        
        keyboard.append([InlineKeyboardButton("🔙 Back", callback_data="add_mode:back")])
        await query.edit_message_text(
            "📂 **Select Existing Country & Service Stock:**",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

    elif data == "add_mode:new":
        keyboard = [
            [InlineKeyboardButton("✈️ Telegram", callback_data="add_svc:Telegram"), InlineKeyboardButton("💬 WhatsApp", callback_data="add_svc:WhatsApp")],
            [InlineKeyboardButton("📘 Facebook", callback_data="add_svc:Facebook"), InlineKeyboardButton("📸 Instagram", callback_data="add_svc:Instagram")],
            [InlineKeyboardButton("✍️ Custom Service", callback_data="add_svc:MANUAL")]
        ]
        await query.edit_message_text(
            "**Step 1:** Select the **Service** for these new numbers:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

    elif data == "add_mode:back":
        keyboard = [
            [InlineKeyboardButton("📂 Add to Existing Stock (Country/Service)", callback_data="add_mode:existing")],
            [InlineKeyboardButton("➕ Create New Country/Service", callback_data="add_mode:new")]
        ]
        await query.edit_message_text(
            "How would you like to add these numbers?",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

    elif data.startswith("add_exist:"):
        parts = data.split(":", 1)[1]
        cntry, svc = parts.split("|", 1)
        numbers = context.user_data.get('pending_numbers', [])

        added = add_numbers_to_pool(numbers, service=svc, country=cntry)
        context.user_data.pop('pending_numbers', None)

        await query.edit_message_text(
            f"🎉 Added `{added}` numbers to existing stock!\n• Country: `{cntry}`\n• Service: `{svc}`",
            parse_mode="Markdown"
        )

    elif data.startswith("add_svc:"):
        service = data.split(":")[1]
        if service == "MANUAL":
            context.user_data['awaiting_custom_service'] = True
            await query.edit_message_text("✍️ **Type Custom Service Name in Chat:**", parse_mode="Markdown")
            return

        context.user_data['pending_service'] = service
        keyboard = [
            [InlineKeyboardButton("🇴🇲 Oman", callback_data="add_cntry:Oman")],
            [InlineKeyboardButton("🇪🇹 Ethiopia", callback_data="add_cntry:Ethiopia")],
            [InlineKeyboardButton("🇺🇸 USA", callback_data="add_cntry:USA"), InlineKeyboardButton("🇬🇧 UK", callback_data="add_cntry:UK")],
            [InlineKeyboardButton("✍️ Custom Country", callback_data="add_cntry:MANUAL")]
        ]
        await query.edit_message_text(f"✅ Service: **{service}**\nSelect Country:", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(keyboard))

    elif data.startswith("add_cntry:"):
        country = data.split(":")[1]
        if country == "MANUAL":
            context.user_data['awaiting_custom_country'] = True
            await query.edit_message_text("✍️ **Type Custom Country Name in Chat:**", parse_mode="Markdown")
            return

        service = context.user_data.get('pending_service', 'General')
        numbers = context.user_data.get('pending_numbers', [])

        added = add_numbers_to_pool(numbers, service=service, country=country)
        context.user_data.pop('pending_numbers', None)
        context.user_data.pop('pending_service', None)

        await query.edit_message_text(f"🎉 Uploaded `{added}` numbers to DB!\n• Service: `{service}`\n• Country: `{country}`", parse_mode="Markdown")

    elif data == "admin_upload_info":
        await query.edit_message_text("📁 Upload your `.txt` file directly into this chat to add numbers.", parse_mode="Markdown")

    elif data in ["admin_stock", "admin_refresh"]:
        stock = get_pool_stock_count()
        keyboard = [
            [InlineKeyboardButton("📁 Upload .txt Numbers", callback_data="admin_upload_info")],
            [InlineKeyboardButton("📢 Broadcast Message", callback_data="admin_broadcast_prompt")],
            [InlineKeyboardButton("📊 View Stock Status", callback_data="admin_stock")],
            [InlineKeyboardButton("🗑️ Delete Specific Stock", callback_data="admin_delete_select")],
            [InlineKeyboardButton("🔄 Refresh Panel", callback_data="admin_refresh")]
        ]
        await query.edit_message_text(
            f"⚙️ **Admin Control Panel**\n\n📦 **Current Pool Stock:** `{stock}` numbers available\n\nSelect an administrative action below:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

    elif data == "admin_delete_select":
        existing_combos = get_all_existing_combinations()
        if not existing_combos:
            await query.edit_message_text("⚠️ No stock available to delete!")
            return

        keyboard = []
        for cntry, svc in existing_combos:
            label = f"🗑️ {cntry} | {svc}"
            cb_data = f"del_combo:{cntry}|{svc}"
            keyboard.append([InlineKeyboardButton(label, callback_data=cb_data)])

        keyboard.append([InlineKeyboardButton("🔙 Back to Admin Menu", callback_data="admin_refresh")])
        await query.edit_message_text(
            "🗑️ **Select Country & Service Stock to Delete:**",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

    elif data.startswith("del_combo:"):
        parts = data.split(":", 1)[1]
        cntry, svc = parts.split("|", 1)
        
        context.user_data['del_country'] = cntry
        context.user_data['del_service'] = svc

        keyboard = [
            [InlineKeyboardButton("⚠️ Yes, Delete This Stock", callback_data="del_confirm_safe")],
            [InlineKeyboardButton("❌ Cancel", callback_data="admin_delete_select")]
        ]
        await query.edit_message_text(
            f"⚠️ **Are you sure you want to delete all numbers for:**\n• Country: `{cntry}`\n• Service: `{svc}`?\n\nThis action cannot be undone.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

    elif data == "del_confirm_safe":
        cntry = context.user_data.get('del_country')
        svc = context.user_data.get('del_service')
        
        if not cntry or not svc:
            await query.edit_message_text("⚠️ Session expired. Please try again.")
            return

        deleted_count = delete_stock_combination(cntry, svc)

        context.user_data.pop('del_country', None)
        context.user_data.pop('del_service', None)

        stock = get_pool_stock_count()
        keyboard = [
            [InlineKeyboardButton("📁 Upload .txt Numbers", callback_data="admin_upload_info")],
            [InlineKeyboardButton("📢 Broadcast Message", callback_data="admin_broadcast_prompt")],
            [InlineKeyboardButton("📊 View Stock Status", callback_data="admin_stock")],
            [InlineKeyboardButton("🗑️ Delete Specific Stock", callback_data="admin_delete_select")],
            [InlineKeyboardButton("🔄 Refresh Panel", callback_data="admin_refresh")]
        ]
        await query.edit_message_text(
            f"🗑️ **Deleted `{deleted_count}` numbers** for `{cntry}` / `{svc}`!\n\n⚙️ **Admin Control Panel**\n\n📦 **Current Pool Stock:** `{stock}` numbers available\n\nSelect an administrative action below:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )


# Register Handlers
telegram_app.add_handler(CommandHandler("start", start))
telegram_app.add_handler(CommandHandler("admin", admin_command))
telegram_app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
telegram_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_incoming_message))
telegram_app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST & filters.TEXT, handle_incoming_message))
telegram_app.add_handler(CallbackQueryHandler(button_handler))


# ---------------------------------------------------------
# 5. FastAPI Webhook Route
# ---------------------------------------------------------
@app.post("/webhook/sms-received")
async def receive_sms_webhook(request: Request):
    try:
        data = await request.json()
        phone_number = data.get("phone")
        otp_code = data.get("code")
        full_message = data.get("message", "")

        target_user_id, matched_phone, rental_data = find_user_by_phone(full_message or phone_number or "")
        if target_user_id and rental_data:
            code_match = re.search(r'(?:code|pin|otp|is your)[:\s#]*(\d{4,8})', full_message or "", re.IGNORECASE)
            if not code_match:
                code_match = re.search(r'#\s*(\d{4,8})\b', full_message or "")
            final_otp = code_match.group(1) if code_match else (otp_code or "See Full SMS Below")

            order_id = rental_data.get('order_id', 'N/A')
            service = rental_data.get('service', 'General')
            country = rental_data.get('country', 'Unknown')

            invoice_msg = (
                f"📄 **INVOICE / OTP NOTIFICATION**\n\n"
                f"🆔 **Order ID:** `{order_id}`\n"
                f"🌐 **Country:** `{country}`\n"
                f"📲 **Service:** `{service}`\n"
                f"📞 **Phone Number:** `{matched_phone or phone_number}`\n"
                f"🔑 **OTP Code:** `{final_otp}`\n\n"
                f"💬 **Full Message Content:**\n`{full_message}`"
            )
            await telegram_app.bot.send_message(chat_id=int(target_user_id), text=invoice_msg, parse_mode="Markdown")
            return {"status": "success"}

        return {"status": "ignored"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ---------------------------------------------------------
# 6. Startup & Execution
# ---------------------------------------------------------
async def main():
    await telegram_app.initialize()
    await telegram_app.start()
    
    await telegram_app.updater.start_polling(
        allowed_updates=["message", "channel_post", "callback_query", "edited_message", "edited_channel_post"],
        drop_pending_updates=True
    )
    
    config = uvicorn.Config(app, host="0.0.0.0", port=int(os.getenv("PORT", 10000)), log_level="info")
    server = uvicorn.Server(config)
    await server.serve()

if __name__ == "__main__":
    print("🤖 Starting FastAPI & Telegram Bot concurrently...")
    asyncio.run(main())
