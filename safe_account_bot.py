"""Telegram account-inventory bot (no credential or session-cookie collection).

Environment:
    TELEGRAM_BOT_TOKEN
    SUPABASE_URL
    SUPABASE_SERVICE_ROLE_KEY  (server-side only)
    PORT (optional, default 8080)

Install: pip install python-telegram-bot>=22,<23 httpx>=0.27 openpyxl>=3.1
Use the SQL in supabase_schema.sql before starting.
"""

import asyncio
import logging
import os
import re
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from typing import Any

import httpx
from openpyxl import Workbook
from telegram import ReplyKeyboardMarkup, Update
from telegram.ext import (
    Application, ApplicationBuilder, CommandHandler, ContextTypes,
    ConversationHandler, MessageHandler, filters,
)

LOG = logging.getLogger(__name__)
BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '').strip()
SUPABASE_URL = os.getenv('SUPABASE_URL', '').strip().rstrip('/')
SUPABASE_KEY = os.getenv('SUPABASE_SERVICE_ROLE_KEY', '').strip()
HOST = os.getenv('KEEP_ALIVE_HOST', '0.0.0.0')
PORT = int(os.getenv('PORT', '8080'))

ADD, DELETE = range(2)
ADD_BTN, LIST_BTN, FILE_BTN, DELETE_BTN = 'Add Account', 'List Accounts', 'Get File', 'Delete Account'
KEYBOARD = ReplyKeyboardMarkup([[ADD_BTN, LIST_BTN], [FILE_BTN, DELETE_BTN]], resize_keyboard=True)
EXPORT_LOCKS: dict[int, asyncio.Lock] = {}


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        payload = b'OK'
        self.send_response(200)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt: str, *args: Any) -> None:
        pass


def start_health_server() -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((HOST, PORT), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def headers(prefer: str = 'return=representation') -> dict[str, str]:
    return {
        'apikey': SUPABASE_KEY,
        'Authorization': f'Bearer {SUPABASE_KEY}',
        'Content-Type': 'application/json',
        'Prefer': prefer,
    }


async def db_request(method: str, path: str, *, params=None, data=None, prefer='return=representation') -> Any:
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.request(
            method, f'{SUPABASE_URL}/rest/v1/{path}',
            headers=headers(prefer), params=params, json=data,
        )
        resp.raise_for_status()
        if resp.content:
            return resp.json()
        return None


async def save_account(user_id: int, label: str, account_ref: str) -> None:
    await db_request(
        'POST', 'account_inventory',
        params={'on_conflict': 'tg_user_id,account_ref'},
        data={
            'tg_user_id': user_id,
            'label': label,
            'account_ref': account_ref,
            'updated_at': datetime.now(timezone.utc).isoformat(),
        },
        prefer='resolution=merge-duplicates,return=minimal',
    )


async def list_accounts(user_id: int) -> list[dict[str, Any]]:
    # Paginate to avoid silently losing rows at the server's response limit.
    items: list[dict[str, Any]] = []
    offset = 0
    while True:
        batch = await db_request('GET', 'account_inventory', params={
            'tg_user_id': f'eq.{user_id}',
            'select': 'id,label,account_ref,updated_at',
            'order': 'id.asc',
            'limit': '500',
            'offset': str(offset),
        })
        if not isinstance(batch, list):
            raise RuntimeError('Unexpected database response')
        items.extend(batch)
        if len(batch) < 500:
            return items
        offset += 500


async def delete_rows(user_id: int, row_ids: list[int]) -> None:
    # Always scope mutation to the Telegram user, never delete all their rows implicitly.
    for start in range(0, len(row_ids), 100):
        ids = row_ids[start:start + 100]
        if ids:
            await db_request('DELETE', 'account_inventory', params={
                'tg_user_id': f'eq.{user_id}',
                'id': 'in.(' + ','.join(map(str, ids)) + ')',
            }, prefer='return=minimal')


def escaped_excel_cell(value: Any) -> str:
    # Protect spreadsheet clients against CSV/Excel formula injection.
    text = str(value if value is not None else '')
    if text.lstrip().startswith(('=', '+', '-', '@')):
        return "'" + text
    return text


def create_workbook(rows: list[dict[str, Any]]) -> BytesIO:
    wb = Workbook()
    ws = wb.active
    ws.title = 'Account Inventory'
    ws.append(['Account Reference', 'Label', 'Updated (UTC)'])
    for r in rows:
        ws.append([
            escaped_excel_cell(r['account_ref']),
            escaped_excel_cell(r['label']),
            escaped_excel_cell(r.get('updated_at', '')),
        ])
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions
    for col, width in [('A', 36), ('B', 36), ('C', 28)]:
        ws.column_dimensions[col].width = width
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        await update.message.reply_text(
            'Account Inventory ready. This bot stores account references and labels, not passwords or session cookies.\n'
            'Use /cancel to leave a form.', reply_markup=KEYBOARD,
        )


async def begin_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text(
        'Send: account reference | label\nExample: my-profile-123 | Personal profile\n'
        'Do not send passwords, OTPs, or cookies.', reply_markup=KEYBOARD,
    )
    return ADD


async def submit_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    raw = (update.message.text or '').strip()
    if '|' not in raw:
        await update.message.reply_text('Use: account reference | label (or /cancel)')
        return ADD
    ref, label = (v.strip() for v in raw.split('|', 1))
    if not ref or not label or len(ref) > 160 or len(label) > 160:
        await update.message.reply_text('Both fields are required and must be 160 characters or fewer.')
        return ADD
    try:
        await save_account(update.effective_user.id, label, ref)
        await update.message.reply_text('Account reference saved.', reply_markup=KEYBOARD)
    except httpx.HTTPError:
        LOG.exception('Database write failed')
        await update.message.reply_text('Could not save the record. Check database configuration.', reply_markup=KEYBOARD)
    return ConversationHandler.END


async def show_accounts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        rows = await list_accounts(update.effective_user.id)
        if not rows:
            await update.message.reply_text('No saved records.', reply_markup=KEYBOARD)
            return
        lines = [f'{r["id"]}: {r["label"]} ({r["account_ref"]})' for r in rows]
        text = '\n'.join(lines)
        if len(text) > 3500:
            text = text[:3400] + '\n…More records available in Get File.'
        await update.message.reply_text(text, reply_markup=KEYBOARD)
    except httpx.HTTPError:
        LOG.exception('Database read failed')
        await update.message.reply_text('Could not read records.', reply_markup=KEYBOARD)


async def begin_delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text('Send the numeric row ID shown in List Accounts.', reply_markup=KEYBOARD)
    return DELETE


async def submit_delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    raw = (update.message.text or '').strip()
    if not re.fullmatch(r'[1-9][0-9]*', raw):
        await update.message.reply_text('Enter a numeric row ID or /cancel.')
        return DELETE
    try:
        await delete_rows(update.effective_user.id, [int(raw)])
        await update.message.reply_text('Delete request completed.', reply_markup=KEYBOARD)
    except httpx.HTTPError:
        LOG.exception('Database delete failed')
        await update.message.reply_text('Could not delete the record.', reply_markup=KEYBOARD)
    return ConversationHandler.END


async def export_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    lock = EXPORT_LOCKS.setdefault(user_id, asyncio.Lock())
    async with lock:
        try:
            rows = await list_accounts(user_id)
            if not rows:
                await update.message.reply_text('No saved records to export.', reply_markup=KEYBOARD)
                return
            excel = create_workbook(rows)
            await update.message.reply_document(
                document=excel,
                filename=f'account_inventory_{user_id}.xlsx',
                caption=f'{len(rows)} account records exported. Export does not automatically delete records.',
                reply_markup=KEYBOARD,
            )
        except httpx.HTTPError:
            LOG.exception('Export database read failed')
            await update.message.reply_text('Unable to retrieve the records.', reply_markup=KEYBOARD)
        except Exception:
            LOG.exception('Export failed')
            await update.message.reply_text('Unable to create or send the file.', reply_markup=KEYBOARD)


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text('Cancelled.', reply_markup=KEYBOARD)
    return ConversationHandler.END


def main() -> None:
    if not BOT_TOKEN or not SUPABASE_URL or not SUPABASE_KEY:
        raise RuntimeError('Set TELEGRAM_BOT_TOKEN, SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY')
    logging.basicConfig(level=logging.INFO)
    server = start_health_server()
    try:
        app: Application = ApplicationBuilder().token(BOT_TOKEN).concurrent_updates(False).build()
        app.add_handler(CommandHandler('start', start))
        app.add_handler(ConversationHandler(
            entry_points=[
                MessageHandler(filters.Regex(f'^{re.escape(ADD_BTN)}$'), begin_add),
                MessageHandler(filters.Regex(f'^{re.escape(DELETE_BTN)}$'), begin_delete),
            ],
            states={
                ADD: [MessageHandler(filters.TEXT & ~filters.COMMAND, submit_add)],
                DELETE: [MessageHandler(filters.TEXT & ~filters.COMMAND, submit_delete)],
            },
            fallbacks=[CommandHandler('cancel', cancel)],
            per_user=True, per_chat=True,
        ))
        app.add_handler(MessageHandler(filters.Regex(f'^{re.escape(LIST_BTN)}$'), show_accounts))
        app.add_handler(MessageHandler(filters.Regex(f'^{re.escape(FILE_BTN)}$'), export_file))
        app.run_polling()
    finally:
        server.shutdown()
        server.server_close()


if __name__ == '__main__':
    main()
