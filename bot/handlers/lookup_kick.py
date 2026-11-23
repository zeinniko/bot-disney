import asyncio
import time
from aiogram import Router, types, F
from aiogram.fsm.context import FSMContext
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from playwright.async_api import async_playwright
from config.settings import HEADLESS_MODE
from bot.states import MenuState
from services.disney_service import login_disney
from services.imap_service import fetch_disney_otp
from bot.keyboards import get_main_menu_button
from database.db import log_activity

router = Router()

# Tempat menyimpan objek browser aktif agar tidak langsung close
ACTIVE_BROWSER_SESSIONS: dict[int, dict] = {}
BROWSER_SEMAPHORE = asyncio.Semaphore(2)  # Batasi maksimal 2 proses login bersamaan
SESSION_TTL_SECONDS = 180  # Otomatis tutup browser jika user diam > 3 menit


async def block_heavy_resources(route):
    if route.request.resource_type in ["image", "media", "font"]:
        await route.abort()
    elif any(domain in route.request.url for domain in [
        "google-analytics.com", "googletagmanager.com", "doubleclick.net",
        "facebook.net", "bam.nr-data.net", "sentry.io", "conviva.com"
    ]):
        await route.abort()
    else:
        await route.continue_()


# =========================================================================
# HELPER: MENGATUR TEKS DAFTAR PERANGKAT & INLINE KEYBOARD
# =========================================================================
def build_device_view(devices: list, selected_indices: set) -> tuple[str, InlineKeyboardMarkup]:
    formatted_text = "💻 **DAFTAR PERANGKAT TERHUBUNG:**\n\n"
    
    for d in devices:
        idx = d["index"]
        is_current = d["is_current"]
        dev_type = d["type"]
        loc = d["location"]
        t_info = d["time"]

        is_selected = idx in selected_indices

        if is_current:
            formatted_text += f"✅ {idx}. **CURRENT DEVICE** - {dev_type} - {loc} *(Perangkat ini)*\n"
        else:
            prefix = "☑️" if is_selected else "◽️"
            formatted_text += f"{prefix} {idx}. {dev_type} - {loc} — `{t_info}`\n"

    total_selected = len(selected_indices)
    formatted_text += f"\n— **{total_selected} dipilih**\nPilih nomor perangkat yang ingin di-kick:"

    keyboard = []
    row = []

    for d in devices:
        idx = d["index"]
        is_current = d["is_current"]

        if is_current:
            btn = InlineKeyboardButton(text=f"🚫 {idx} (Current)", callback_data="ignore_current")
        else:
            if idx in selected_indices:
                btn = InlineKeyboardButton(text=f"✅ {idx}", callback_data=f"toggle_dev_{idx}", style="success")
            else:
                btn = InlineKeyboardButton(text=f"🔘 {idx}", callback_data=f"toggle_dev_{idx}")

        row.append(btn)
        if len(row) == 3:
            keyboard.append(row)
            row = []

    if row:
        keyboard.append(row)

    if total_selected > 0:
        kick_selected_btn = InlineKeyboardButton(
            text=f"🔴 Kick Selected ({total_selected})", 
            callback_data="action_kick_selected",
            style="success"
        )
    else:
        kick_selected_btn = InlineKeyboardButton(
            text="⚪️ Kick Selected (0)", 
            callback_data="ignore_empty_selected"
        )

    kick_all_btn = InlineKeyboardButton(text="🔵 Kick All Devices", callback_data="action_kick_all", style="primary")
    cancel_btn = InlineKeyboardButton(text="❌ Cancel", callback_data="action_cancel_lookup", style="danger")

    keyboard.append([kick_all_btn])
    keyboard.append([kick_selected_btn])
    keyboard.append([cancel_btn])

    return formatted_text, InlineKeyboardMarkup(inline_keyboard=keyboard)


def render_code_block(log_list: list) -> str:
    truncated_logs = log_list[-10:]
    content = "\n".join(truncated_logs)
    return f"```\n{content}\n```"


async def close_session(chat_id: int):
    """Menutup browser dengan aman dan membatalkan timer auto-close jika ada"""
    sess = ACTIVE_BROWSER_SESSIONS.pop(chat_id, None)
    if not sess:
        return

    timeout_task = sess.get("timeout_task")
    if timeout_task and not timeout_task.done():
        timeout_task.cancel()

    for key, method in [("page", "close"), ("context", "close"), ("browser", "close"), ("pw", "stop")]:
        obj = sess.get(key)
        if obj:
            try:
                await getattr(obj, method)()
            except Exception:
                pass


def schedule_session_timeout(chat_id: int, delay: int = SESSION_TTL_SECONDS):
    """Mencegah browser menggantung di RAM VPS jika user tidak menekan tombol apapun"""
    sess = ACTIVE_BROWSER_SESSIONS.get(chat_id)
    if not sess:
        return

    old_task = sess.get("timeout_task")
    if old_task and not old_task.done():
        old_task.cancel()

    async def _auto_cleanup():
        try:
            await asyncio.sleep(delay)
            await close_session(chat_id)
        except asyncio.CancelledError:
            pass

    sess["timeout_task"] = asyncio.create_task(_auto_cleanup())


async def fetch_devices_from_page(page) -> list:
    """Membaca semua daftar device sekaligus dalam 1x eksekusi JS (jauh lebih cepat)"""
    try:
        await page.wait_for_selector('[data-testid^="device-details-"]', state="attached", timeout=15000)
    except Exception:
        return []

    return await page.evaluate("""() => {
        const cards = document.querySelectorAll('[data-testid^="device-details-"]');
        return Array.from(cards).map((card, i) => {
            const isCurrent = card.querySelector('[data-testid="current-device-label"]') !== null;
            const typeEl = card.querySelector('[data-testid="device-type"] span');
            const locEl = card.querySelector('[data-testid="device-location"] span');
            const loggedNow = card.querySelector('[data-testid="profile-logged-in-now"]');
            const dateEl = card.querySelector('[data-testid="device-profile-date"]');

            let timeInfo = "Unknown";
            if (loggedNow) timeInfo = "logged in now";
            else if (dateEl) timeInfo = dateEl.innerText.trim();

            return {
                index: i + 1,
                is_current: isCurrent,
                type: typeEl ? typeEl.innerText.trim() : "Unknown Device",
                location: locEl ? locEl.innerText.trim() : "Unknown Location",
                time: timeInfo
            };
        });
    }""")


async def handle_otp_if_required(page, email: str, progress_cb=None) -> bool:
    """Handling otomatis jika Disney+ meminta OTP setelah klik Log Out"""
    otp_container_selector = '[data-testid="otp-container"]'
    try:
        if await page.locator(otp_container_selector).is_visible(timeout=2500):
            if progress_cb:
                await progress_cb("📩 Disney meminta verifikasi OTP email...")

            request_time = time.time() - 10
            otp_code = await fetch_disney_otp(email=email, max_wait_seconds=60, since_time=request_time)

            if not otp_code or len(otp_code) < 6:
                if progress_cb:
                    await progress_cb("❌ Gagal mendapatkan OTP dari IMAP!")
                return False

            if progress_cb:
                await progress_cb(f"🔑 Mengisi OTP ({otp_code})...")

            for i in range(6):
                await page.locator(f'[data-testid="digit-{i}"]').fill(otp_code[i])

            continue_btn = page.locator('button[data-testid="continue-btn"]')
            if await continue_btn.is_visible():
                await continue_btn.click(force=True)
                await page.locator(otp_container_selector).wait_for(state="hidden", timeout=8000)

            return True
    except Exception:
        pass
    return True


# =========================================================================
# 1. RECEIVE INPUT EMAIL|PASSWORD|ACCESS_CODE & START PROCESS
# =========================================================================
@router.message(MenuState.lookup_kick)
async def handle_input_lookup_kick(message: types.Message, state: FSMContext):
    raw_data = message.text.strip()
    parts = [p.strip() for p in raw_data.split("|")]

    if len(parts) < 3:
        await message.answer(
            "⚠ Format salah. Gunakan format:\n<code>email|password|kode_akses</code>", 
            parse_mode="HTML",
            reply_markup=get_main_menu_button()
        )
        return

    email, password, access_code = parts[0], parts[1], parts[2]
    chat_id = message.chat.id

    await close_session(chat_id)

    logs = []
    if BROWSER_SEMAPHORE.locked():
        logs.append("⏳ Server sedang memproses antrean lain, harap tunggu...")
    else:
        logs.append("🚀 Memulai...")

    status_msg = await message.answer(render_code_block(logs), parse_mode="Markdown")

    async def append_progress(step_text: str):
        logs.append(step_text)
        try:
            await status_msg.edit_text(render_code_block(logs), parse_mode="Markdown")
        except Exception:
            pass

    async with BROWSER_SEMAPHORE:
        try:
            pw = await async_playwright().start()
            browser = await pw.chromium.launch(
                headless=HEADLESS_MODE,
                channel="chrome",
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--disable-software-rasterizer",
                    "--disable-extensions",
                    "--disable-background-networking",
                    "--disable-background-timer-throttling",
                    "--disable-renderer-backgrounding",
                    "--disable-sync",
                    "--metrics-recording-only",
                    "--no-first-run",
                    "--mute-audio",
                    "--window-size=1280,720",
                ]
            )
            context = await browser.new_context(
                locale="id-ID",
                timezone_id="Asia/Jakarta",
                viewport={"width": 1280, "height": 720}
            )
            await context.route("**/*", block_heavy_resources)
            page = await context.new_page()

            ACTIVE_BROWSER_SESSIONS[chat_id] = {
                "pw": pw,
                "browser": browser,
                "context": context,
                "page": page,
                "email": email,
                "password": password
            }
            schedule_session_timeout(chat_id)

            tg_user_info = {
                "id": message.from_user.id,
                "username": message.from_user.username,
                "full_name": message.from_user.full_name
            }
            login_res = await login_disney(
                page, context, email, password,
                progress_cb=append_progress,
                is_chpass=False,
                telegram_user=tg_user_info
            )
            if login_res["status"] != "success":
                logs.append(f"❌ Gagal: {login_res.get('message')}")
                await status_msg.edit_text(
                    render_code_block(logs), 
                    parse_mode="Markdown",
                    reply_markup=get_main_menu_button()
                )
                await log_activity(chat_id, "LOOKUP_DEVICES", email, "FAILED", login_res.get('message'))
                await close_session(chat_id)
                return

            # Lewati layar pilih profil jika muncul (tunggu maksimal 2.5 detik saja)
            profile_selector = '[data-testid="profile-item"], .profile-avatar, [data-testid="profile-avatar"], button[aria-label*="Profile"]'
            try:
                profile_elem = page.locator(profile_selector).first
                if await profile_elem.is_visible(timeout=2500):
                    await profile_elem.click(force=True)
                    await page.wait_for_timeout(1200)
            except Exception:
                pass

            await append_progress("📱 Membuka daftar perangkat...")
            await page.goto("https://www.disneyplus.com/en-gb/identity/manage-devices", wait_until="domcontentloaded", timeout=30000)

            # Langsung tunggu selector device tanpa hardcode wait_for_timeout(3000)
            devices = await fetch_devices_from_page(page)
            if chat_id in ACTIVE_BROWSER_SESSIONS:
                ACTIVE_BROWSER_SESSIONS[chat_id]["devices"] = devices
                schedule_session_timeout(chat_id)  # Reset timer 3 menit saat daftar tampil

            await append_progress(f"📋 Ditemukan {len(devices)} perangkat.")
            await state.update_data(email=email, password=password, selected_indices=set(), logs=logs)

            device_text, reply_markup = build_device_view(devices, set())
            full_message = f"{render_code_block(logs)}\n\n{device_text}"

            await status_msg.edit_text(full_message, parse_mode="Markdown", reply_markup=reply_markup)

        except Exception as e:
            logs.append(f"❌ Gagal: {str(e)}")
            await status_msg.edit_text(
                render_code_block(logs), 
                parse_mode="Markdown",
                reply_markup=get_main_menu_button()
            )
            await close_session(chat_id)


# =========================================================================
# 2. TOGGLE SELEKSI NOMOR DEVICE
# =========================================================================
@router.callback_query(F.data.startswith("toggle_dev_"))
async def handle_toggle_device(callback: types.CallbackQuery, state: FSMContext):
    try:
        await callback.answer()
    except Exception:
        pass

    chat_id = callback.message.chat.id
    sess = ACTIVE_BROWSER_SESSIONS.get(chat_id)
    if not sess:
        await callback.message.edit_text(
            "❌ Sesi telah expired. Silakan masukkan perintah lookup ulang.",
            reply_markup=get_main_menu_button()
        )
        return

    schedule_session_timeout(chat_id)  # Perpanjang masa aktif sesi setiap user klik tombol

    data = await state.get_data()
    selected_indices = set(data.get("selected_indices", []))
    logs = data.get("logs", [])

    dev_idx = int(callback.data.split("_")[-1])
    if dev_idx in selected_indices:
        selected_indices.remove(dev_idx)
    else:
        selected_indices.add(dev_idx)

    await state.update_data(selected_indices=selected_indices)

    device_text, reply_markup = build_device_view(sess["devices"], selected_indices)
    full_message = f"{render_code_block(logs)}\n\n{device_text}"

    try:
        await callback.message.edit_text(full_message, parse_mode="Markdown", reply_markup=reply_markup)
    except Exception:
        pass


# =========================================================================
# 3. KICK SELECTED & KICK ALL
# =========================================================================
@router.callback_query(F.data.in_({"action_kick_all", "action_kick_selected"}))
async def handle_execute_kick(callback: types.CallbackQuery, state: FSMContext):
    try:
        await callback.answer()
    except Exception:
        pass

    chat_id = callback.message.chat.id
    sess = ACTIVE_BROWSER_SESSIONS.get(chat_id)

    if not sess:
        await callback.message.edit_text(
            "❌ Sesi browser telah kadaluarsa. Silakan masukkan perintah lookup ulang.",
            reply_markup=get_main_menu_button()
        )
        return

    schedule_session_timeout(chat_id)

    data = await state.get_data()
    logs = data.get("logs", [])
    action_type = callback.data

    if action_type == "action_kick_all":
        all_non_current_indices = {d["index"] for d in sess["devices"] if not d["is_current"]}
        await state.update_data(selected_indices=all_non_current_indices)

        device_text, reply_markup = build_device_view(sess["devices"], all_non_current_indices)
        full_message = f"{render_code_block(logs)}\n\n{device_text}"

        try:
            await callback.message.edit_text(full_message, parse_mode="Markdown", reply_markup=reply_markup)
        except Exception:
            pass
        return

    page = sess["page"]
    email = sess["email"]
    initial_devices = sess["devices"]
    selected_indices = list(data.get("selected_indices", []))
    kicked_list = []

    async def update_kick_progress(step_text: str, is_new: bool = False):
        if is_new or not logs:
            logs.append(step_text)
        else:
            logs[-1] = step_text
            
        try:
            await callback.message.edit_text(render_code_block(logs), parse_mode="Markdown")
        except Exception:
            pass

    try:
        sorted_targets = sorted(selected_indices, reverse=True)
        total_targets = len(sorted_targets)

        for i, target_idx in enumerate(sorted_targets, 1):
            await update_kick_progress(f"⏳ Mengeluarkan perangkat... ({i}/{total_targets})", is_new=(i == 1))

            dev_info = next((d for d in initial_devices if d["index"] == target_idx), None)
            
            # Cari index kartu yang cocok langsung via JS agar tidak bolak-balik IPC
            matched_dom_idx = await page.evaluate("""(target) => {
                const cards = Array.from(document.querySelectorAll('[data-testid^="device-details-"]'));
                if (target.type && target.location) {
                    const idx = cards.findIndex(c => {
                        const t = c.querySelector('[data-testid="device-type"] span')?.innerText.trim() || "";
                        const l = c.querySelector('[data-testid="device-location"] span')?.innerText.trim() || "";
                        return t === target.type && l === target.location;
                    });
                    if (idx !== -1) return idx;
                }
                return target.fallbackIdx < cards.length ? target.fallbackIdx : -1;
            }""", {
                "type": dev_info["type"] if dev_info else "",
                "location": dev_info["location"] if dev_info else "",
                "fallbackIdx": target_idx - 1
            })

            if matched_dom_idx != -1:
                remove_btn = page.locator('[data-testid^="device-details-"]').nth(matched_dom_idx).locator('[data-testid="remove-btn"]')
                if await remove_btn.count() > 0:
                    await remove_btn.click(force=True)

                    # Tunggu modal muncul & langsung klik konfirmasi tanpa jeda kaku
                    confirm_btn = page.locator('button[data-testid="modal-primary-button"]')
                    try:
                        await confirm_btn.wait_for(state="visible", timeout=3500)
                        await confirm_btn.click(force=True)
                        await confirm_btn.wait_for(state="hidden", timeout=4000)
                    except Exception:
                        pass

                    await handle_otp_if_required(page, email, update_kick_progress)

                    if dev_info:
                        kicked_list.append(dev_info)

        await update_kick_progress("✅ Selesai!")

        await page.wait_for_timeout(800)
        remaining_devices = await fetch_devices_from_page(page)

        report = "Selesai (Kick Device)\n\n"
        report += f" Email: {sess['email']}\n"
        report += f" Password: {sess['password']}\n"
        report += f" Devices kicked: {len(kicked_list)}/{len(selected_indices)}\n\n"

        if kicked_list:
            report += "Kicked:\n"
            for k in kicked_list:
                report += f"   {k['type']} - {k['location']} — {k['time']}\n"
            report += "\n"

        report += "Masih terhubung:\n"
        for r in remaining_devices:
            if r["is_current"]:
                report += f"   CURRENT DEVICE - {r['type']} - {r['location']}\n"
            else:
                report += f"   {r['type']} - {r['location']} — {r['time']}\n"
        await callback.message.edit_text(
            f"```\n{report}\n```", 
            parse_mode="Markdown",
            reply_markup=get_main_menu_button()
        )
        await log_activity(
            telegram_id=chat_id,
            action="KICK_DEVICES",
            email=sess['email'],
            status="SUCCESS",
            details=f"Kicked {len(kicked_list)} devices"
        )
    except Exception as e:
        logs.append(f"❌ Gagal: {str(e)}")
        await callback.message.edit_text(
            render_code_block(logs), 
            parse_mode="Markdown",
            reply_markup=get_main_menu_button()
        )
        await log_activity(chat_id, "KICK_DEVICES", sess.get('email', ''), "FAILED", str(e))
    finally:
        await close_session(chat_id)
        await state.clear()


# =========================================================================
# 4. CANCEL & IGNORING
# =========================================================================
@router.callback_query(F.data == "action_cancel_lookup")
async def handle_cancel_lookup(callback: types.CallbackQuery, state: FSMContext):
    chat_id = callback.message.chat.id
    await close_session(chat_id)
    await state.clear()
    await callback.message.edit_text(
        "❌ Proses Lookup Device dibatalkan.",
        reply_markup=get_main_menu_button()
    )

@router.callback_query(F.data == "ignore_current")
async def handle_ignore_current(callback: types.CallbackQuery):
    await callback.answer("⚠️ Current device tidak dapat dipilih/di-kick!", show_alert=True)

@router.callback_query(F.data == "ignore_empty_selected")
async def handle_ignore_empty(callback: types.CallbackQuery):
    await callback.answer("⚠️ Pilih setidaknya 1 nomor perangkat terlebih dahulu!", show_alert=True)