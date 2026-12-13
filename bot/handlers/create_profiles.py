import asyncio
import html
from typing import Dict

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

# Sesuaikan path import di bawah ini dengan struktur folder proyek Anda
from bot.keyboards import (
    get_cancel_keyboard,
    get_main_menu_button,
    get_stop_keyboard,
)
from bot.states import MenuState
from bot.templates import (
    TEXT_CREATE_PROFILES_NO_PIN,
    TEXT_CREATE_PROFILES_PIN,
)
from services.disney_profile_service import create_all_profiles_disney
from utils.process_manager import clear_process, is_process_active, start_process
import database.db as db

router = Router()

# Menyimpan task aktif per chat_id agar bisa dihentikan lewat tombol Stop Proses
ACTIVE_PROFILE_TASKS: Dict[int, asyncio.Task] = {}


async def _validate_access_code(code: str, telegram_id: int) -> tuple[bool, str]:
    """
    Memvalidasi & memakai kode akses dari database.
    """
    for fn_name in ("verify_and_use_access_code", "use_access_code", "validate_access_code", "check_access_code"):
        fn = getattr(db, fn_name, None)
        if callable(fn):
            res = await fn(code, telegram_id) if fn.__code__.co_argcount >= 2 else await fn(code)
            if isinstance(res, tuple):
                return bool(res[0]), str(res[1])
            if isinstance(res, dict):
                return bool(res.get("valid") or res.get("status") == "success"), str(res.get("message", ""))
            return bool(res), "" if res else "Kode akses tidak valid atau sudah habis."
    return True, ""


# =====================================================================
# 1. CALLBACK PILIH MENU
# =====================================================================

@router.callback_query(F.data == "btn_create_profiles_pin")
async def on_select_create_profiles_pin(callback: CallbackQuery, state: FSMContext):
    await state.set_state(MenuState.create_profiles_pin)
    await callback.message.edit_text(
        text=TEXT_CREATE_PROFILES_PIN,
        reply_markup=get_cancel_keyboard(),
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data == "btn_create_profiles_no_pin")
async def on_select_create_profiles_no_pin(callback: CallbackQuery, state: FSMContext):
    await state.set_state(MenuState.create_profiles_no_pin)
    await callback.message.edit_text(
        text=TEXT_CREATE_PROFILES_NO_PIN,
        reply_markup=get_cancel_keyboard(),
        parse_mode="HTML",
    )
    await callback.answer()


# =====================================================================
# 2. CALLBACK STOP PROSES KHUSUS TASK CREATE PROFILES
# =====================================================================

@router.callback_query(
    F.data.startswith("btn_stop_"),
    lambda c: c.message is not None and c.message.chat.id in ACTIVE_PROFILE_TASKS,
)
async def on_stop_create_profiles(callback: CallbackQuery):
    chat_id = callback.message.chat.id
    clear_process(chat_id)
    task = ACTIVE_PROFILE_TASKS.get(chat_id)
    if task and not task.done():
        task.cancel()
        await callback.answer("🛑 Menghentikan proses pembuatan profil...", show_alert=False)
    else:
        await callback.answer("Tidak ada proses yang sedang berjalan.", show_alert=False)


# =====================================================================
# 3. HANDLER INPUT DATA (email|password|kode_akses)
# =====================================================================

@router.message(MenuState.create_profiles_pin)
async def handle_create_profiles_pin(message: Message, state: FSMContext):
    await _process_create_profiles_request(message, state, use_pin=True)


@router.message(MenuState.create_profiles_no_pin)
async def handle_create_profiles_no_pin(message: Message, state: FSMContext):
    await _process_create_profiles_request(message, state, use_pin=False)


async def _process_create_profiles_request(
    message: Message,
    state: FSMContext,
    use_pin: bool,
):
    chat_id = message.chat.id
    raw_text = (message.text or "").strip()

    # Cegah duplikasi eksekusi di chat yang sama
    existing_task = ACTIVE_PROFILE_TASKS.get(chat_id)
    if existing_task and not existing_task.done():
        await message.reply(
            "⚠️ Masih ada proses pembuatan profil yang sedang berjalan di chat ini. "
            "Tunggu selesai atau tekan tombol <b>Stop Proses</b>.",
            parse_mode="HTML",
        )
        return

    # Validasi format: email|password|kode_akses
    parts = [p.strip() for p in raw_text.split("|")]
    if len(parts) != 3 or not parts[0] or not parts[1] or not parts[2] or "@" not in parts[0]:
        await message.reply(
            "❌ <b>Format salah!</b>\n\n"
            "Gunakan format:\n"
            "<code>email|password|kode_akses</code>\n\n"
            "✅ Contoh:\n"
            "<code>john@example.com|P4ssw0rd|A3KN7X</code>",
            reply_markup=get_cancel_keyboard(),
            parse_mode="HTML",
        )
        return

    email, password, kode_akses = parts

    # Cek kode akses di database
    is_valid, code_msg = await _validate_access_code(kode_akses, message.from_user.id)
    if not is_valid:
        await message.answer(
            f"❌ <b>Kode Akses Ditolak</b>\n{html.escape(code_msg or 'Kode akses tidak valid.')}",
            reply_markup=get_cancel_keyboard(),
            parse_mode="HTML",
        )
        return

    # Reset FSM state agar input berikutnya tidak terproses ulang
    await state.clear()
    start_process(chat_id)

    executed_steps: list[str] = []
    mode_title = "Create All Profiles + PIN" if use_pin else "Create All Profiles (No PIN)"

    status_msg = await message.answer(
        f"<pre>⏳ Memulai proses {html.escape(mode_title)}…</pre>",
        reply_markup=get_stop_keyboard(chat_id),
        parse_mode="HTML",
    )

    async def update_status(step_text: str):
        if not is_process_active(chat_id):
            raise asyncio.CancelledError("Proses dihentikan oleh pengguna.")

        clean_step = (step_text or "").strip()
        if not clean_step:
            return
        if executed_steps and executed_steps[-1] == clean_step:
            return

        executed_steps.append(clean_step)
        steps_joined = html.escape("\n".join(executed_steps[-18:]))
        report_text = f"<pre>{steps_joined}</pre>"
        try:
            await status_msg.edit_text(
                text=report_text,
                reply_markup=get_stop_keyboard(chat_id),
                parse_mode="HTML",
            )
        except TelegramBadRequest:
            pass
        except Exception:
            pass

    telegram_user = {
        "id": message.from_user.id,
        "username": message.from_user.username,
        "full_name": message.from_user.full_name,
    }

    async def run_job():
        try:
            result = await create_all_profiles_disney(
                email=email,
                password=password,
                use_pin=use_pin,
                progress_cb=update_status,
                telegram_user=telegram_user,
            )

            if not is_process_active(chat_id):
                raise asyncio.CancelledError("Proses dihentikan oleh pengguna.")

            if result.get("status") == "success":
                profiles = result.get("profiles", [])
                lines = [
                    f"🎉 <b>Berhasil ({html.escape(mode_title)})</b>",
                    f"Email: <code>{html.escape(email)}</code>",
                    f"Password: <code>{html.escape(password)}</code>",
                    f"Total Profil: <b>{len(profiles)} profil</b>\n",
                    "📋 <b>Daftar Profil:</b>",
                ]

                copy_rows: list[str] = []
                for idx, prof in enumerate(profiles, start=1):
                    raw_name = str(prof.get("name", f"Profile {idx}"))
                    raw_content = str(prof.get("content", "-"))
                    raw_pin = prof.get("pin")

                    p_name = html.escape(raw_name)
                    p_content = html.escape(raw_content)

                    if use_pin and raw_pin:
                        p_pin = html.escape(str(raw_pin))
                        lines.append(f"{idx}. <code>{p_name}</code> ({p_content}) — PIN: <code>{p_pin}</code>")
                        copy_rows.append(f"{raw_name} | PIN: {raw_pin}")
                    else:
                        lines.append(f"{idx}. <code>{p_name}</code> (Rating: {p_content})")
                        copy_rows.append(f"{raw_name} ({raw_content})")

                if copy_rows:
                    lines.append("\n📄 <b>Salin Semua:</b>")
                    lines.append(f"<pre>{html.escape(chr(10).join(copy_rows))}</pre>")

                await status_msg.edit_text(
                    text="\n".join(lines),
                    reply_markup=get_main_menu_button(),
                    parse_mode="HTML",
                )
            else:
                safe_err = html.escape(str(result.get("message", "Terjadi kesalahan tidak diketahui.")))
                fail_text = (
                    f"❌ <b>Gagal ({html.escape(mode_title)})</b>\n"
                    f"Email: <code>{html.escape(email)}</code>\n"
                    f"Error: <code>{safe_err}</code>"
                )
                await status_msg.edit_text(
                    text=fail_text,
                    reply_markup=get_main_menu_button(),
                    parse_mode="HTML",
                )

        except asyncio.CancelledError:
            cancel_text = (
                f"❌ <b>Proses Terhenti / Dibatalkan</b>\n"
                f"Email: <code>{html.escape(email)}</code>\n"
                f"Keterangan: <code>Proses dihentikan oleh pengguna.</code>"
            )
            try:
                await status_msg.edit_text(
                    text=cancel_text,
                    reply_markup=get_main_menu_button(),
                    parse_mode="HTML",
                )
            except Exception:
                pass
            raise

        except Exception as exc:
            safe_reason = html.escape(str(exc))
            fail_text = (
                f"❌ <b>Proses Terhenti / Gagal</b>\n"
                f"Email: <code>{html.escape(email)}</code>\n"
                f"Keterangan: <code>{safe_reason}</code>"
            )
            try:
                await status_msg.edit_text(
                    text=fail_text,
                    reply_markup=get_main_menu_button(),
                    parse_mode="HTML",
                )
            except Exception:
                pass

        finally:
            clear_process(chat_id)
            ACTIVE_PROFILE_TASKS.pop(chat_id, None)

    task = asyncio.create_task(run_job())
    ACTIVE_PROFILE_TASKS[chat_id] = task