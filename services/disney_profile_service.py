import asyncio
import random
import re
from datetime import date
from typing import Callable, Awaitable, Optional, Dict

from playwright.async_api import async_playwright

from config.settings import HEADLESS_MODE
from database.db import log_activity
from services.disney_service import (
    login_disney,
    BROWSER_SEMAPHORE,
)

# Urutan tingkatan usia untuk memicu validasi otomatis seluruh jenis Content Rating Disney+
# (Mencakup 21+/18, 17+/15, 13+/12, 7+/PG, SU/U, + cadangan slot ke-6)
MAX_DISNEY_PROFILES = 7

CONTENT_AGE_TIERS = [
    {"age": 25, "fallback_rating": "21+"},
    {"age": 19, "fallback_rating": "17+"},
    {"age": 15, "fallback_rating": "13+"},
    {"age": 10, "fallback_rating": "7+"},
    {"age": 5,  "fallback_rating": "SU"},
    {"age": 22, "fallback_rating": "18+"},
]


def calculate_birthdate_for_age(age_years: int, placeholder: str = "MM/DD/YYYY") -> str:
    """
    Menghitung tanggal lahir berdasarkan target usia dan menyesuaikan format
    dengan placeholder input (#profileDOB), misal MM/DD/YYYY atau DD/MM/YYYY.
    """
    today = date.today()
    birth_year = today.year - age_years
    birth_month = 6
    birth_day = 15

    fmt = (placeholder or "MM/DD/YYYY").strip().upper()
    if fmt.startswith("DD"):
        return f"{birth_day:02d}/{birth_month:02d}/{birth_year}"
    if fmt.startswith("YYYY"):
        return f"{birth_year}/{birth_month:02d}/{birth_day:02d}"
    return f"{birth_month:02d}/{birth_day:02d}/{birth_year}"


def generate_unique_pins(count: int) -> list[str]:
    """Menghasilkan N PIN 4-digit acak yang unik dan tidak mudah ditebak."""
    blacklist = {
        "0000", "1111", "2222", "3333", "4444",
        "5555", "6666", "7777", "8888", "9999",
        "1234", "4321", "1122", "1212", "2580",
    }
    pins: list[str] = []
    while len(pins) < count:
        candidate = f"{random.randint(0, 9999):04d}"
        if candidate not in blacklist and candidate not in pins:
            pins.append(candidate)
    return pins


def _get_profiles_url(page, suffix: str = "/profiles/select") -> str:
    """
    Membangun URL halaman profil sesuai origin & locale aktif pada sesi browser
    (misal https://www.disneyplus.com/id-id/profiles/select atau /en-gb/profiles/select).
    """
    match = re.match(r"^(https://[^/]+(?:/[a-z]{2}-[a-z]{2})?)", page.url or "", re.IGNORECASE)
    base = match.group(1) if match else "https://www.disneyplus.com"
    return f"{base}{suffix}"


async def _read_picker_value(locator) -> str:
    """Membaca teks/value elemen secara aman baik untuk <input> maupun <button>."""
    try:
        tag = await locator.evaluate("el => el.tagName.toLowerCase()")
        if tag in ("input", "textarea", "select"):
            return (await locator.input_value()).strip()
        return (await locator.inner_text()).strip().splitlines()[0].strip()
    except Exception:
        return ""


async def _wait_for_profile_screen(page, timeout: int = 25000) -> bool:
    """Menunggu hingga halaman 'Who's Watching?', 'Edit Profiles', atau layar PIN tampil."""
    try:
        await page.wait_for_selector(
            '[data-testid="select-profile"], [data-testid="choose-profile-title"], [data-testid="enter-pin-title"]',
            state="visible",
            timeout=timeout,
        )
        return True
    except Exception:
        return False


async def _submit_account_password_prompt(page, password: str, progress_cb=None) -> bool:
    """Selesaikan verifikasi password Disney+ pada modal maupun halaman penuh.

    Selain prompt password biasa, Disney+ terkadang menampilkan halaman
    "We need to confirm you're you" setelah beberapa profil dibuat. Pada
    halaman itu jangan menekan Send/passcode. Pilih tombol
    ``data-testid=enter-password-button`` terlebih dahulu, lalu isi password
    akun pada form yang muncul.

    Kotak PIN profil juga memakai input type=password, sehingga input PIN
    ``maxlength=1`` tidak pernah diperlakukan sebagai password akun.
    """
    if not password:
        if progress_cb:
            await progress_cb("❌ Password akun kosong; verifikasi tidak dapat dilakukan.")
        return False

    deadline = asyncio.get_running_loop().time() + 50
    saw_password_ui = False
    clicked_password_instead = False

    dialog_selector = (
        '[data-testid="dialog-content"], '
        '[data-testid="dialog-content-overlay"] [role="dialog"], '
        '[role="dialog"]'
    )
    password_input_selector = (
        'input[type="password"][placeholder*="password" i], '
        'input[type="password"][name*="password" i], '
        'input[type="password"][id*="password" i], '
        'input[type="password"][autocomplete="current-password"]'
    )
    submit_selector = (
        'form button[type="submit"], '
        'form input[type="submit"], '
        'button[type="submit"], '
        'button:has-text("Continue"), '
        'button:has-text("Confirm"), '
        'button:has-text("Log in")'
    )

    while asyncio.get_running_loop().time() < deadline:
        clicked_this_round = False

        for frame in list(page.frames):
            try:
                if frame.is_detached():
                    continue

                # PRIORITAS 0: halaman verifikasi identitas yang meminta
                # pilihan metode. Pilih password, bukan Send untuk passcode.
                enter_password_buttons = frame.locator(
                    'button[data-testid="enter-password-button"]'
                )
                for idx in range(await enter_password_buttons.count()):
                    candidate_button = enter_password_buttons.nth(idx)
                    if await candidate_button.is_visible():
                        saw_password_ui = True
                        if progress_cb:
                            await progress_cb(
                                "🛡️ Disney+ meminta konfirmasi identitas. Memilih 'Enter password instead'..."
                            )
                        await candidate_button.click(force=True)
                        clicked_password_instead = True
                        clicked_this_round = True
                        await asyncio.sleep(0.5)
                        break

                if clicked_this_round:
                    break

                # PRIORITAS 1: modal password. Cari input yang terlihat saja;
                # jangan gunakan elemen tersembunyi versi desktop/mobile.
                dialogs = frame.locator(dialog_selector)
                password_dialog = None
                for idx in range(await dialogs.count()):
                    candidate = dialogs.nth(idx)
                    if not await candidate.is_visible():
                        continue
                    try:
                        dialog_text = (await candidate.inner_text()).lower()
                    except Exception:
                        dialog_text = ""
                    if "password" in dialog_text and (
                        "enter" in dialog_text or "please" in dialog_text
                    ):
                        password_dialog = candidate
                        break

                if password_dialog is not None:
                    saw_password_ui = True
                    candidates = password_dialog.locator(
                        'input[type="password"]:not([maxlength="1"])'
                    )
                    pass_input = None
                    for idx in range(await candidates.count()):
                        candidate = candidates.nth(idx)
                        if await candidate.is_visible():
                            pass_input = candidate
                            break
                    if pass_input is None:
                        await asyncio.sleep(0.2)
                        continue

                    if progress_cb:
                        await progress_cb("🔐 Mengisi password akun pada dialog verifikasi...")
                    await pass_input.fill(password)

                    form = pass_input.locator("xpath=ancestor::form[1]")
                    submit = await _find_visible_locator(
                        page,
                        'form button[type="submit"], form input[type="submit"], '
                        'button[type="submit"], button:has-text("Continue"), '
                        'button:has-text("Confirm"), button:has-text("Log in")'
                    )
                    # Batasi ke form/dialog yang benar jika locator global tidak
                    # berada di dalam dialog yang meminta password.
                    if submit is None:
                        submit_candidates = password_dialog.locator(submit_selector)
                        for j in range(await submit_candidates.count()):
                            candidate = submit_candidates.nth(j)
                            if await candidate.is_visible():
                                submit = candidate
                                break
                    else:
                        try:
                            belongs_to_dialog = await submit.evaluate(
                                "(el, dialog) => dialog.contains(el)",
                                await password_dialog.element_handle()
                            )
                        except Exception:
                            belongs_to_dialog = False
                        if not belongs_to_dialog:
                            submit = None
                        if submit is None:
                            submit_candidates = password_dialog.locator(submit_selector)
                            for j in range(await submit_candidates.count()):
                                candidate = submit_candidates.nth(j)
                                if await candidate.is_visible():
                                    submit = candidate
                                    break

                    if submit is None:
                        if progress_cb:
                            await progress_cb("❌ Tombol Continue/Confirm tidak ditemukan pada dialog password.")
                        return False

                    await submit.click(force=True)
                    try:
                        await password_dialog.wait_for(state="hidden", timeout=20000)
                        await page.wait_for_timeout(500)
                        return True
                    except Exception:
                        try:
                            dialog_after = (await password_dialog.inner_text()).lower()
                        except Exception:
                            dialog_after = ""
                        if any(msg in dialog_after for msg in (
                            "incorrect", "doesn't match", "does not match",
                            "try again", "wrong password", "invalid password",
                        )):
                            if progress_cb:
                                await progress_cb("❌ Password akun ditolak oleh Disney+.")
                            return False
                        if progress_cb:
                            await progress_cb(
                                "❌ Dialog password masih terbuka setelah Continue. Periksa password atau pesan validasi Disney+."
                            )
                        return False

                # PRIORITAS 2: form password satu halaman penuh.
                # Pilih field visible dan jangan menyentuh input PIN maxlength=1.
                input_candidates = frame.locator(password_input_selector)
                pass_input = None
                for idx in range(await input_candidates.count()):
                    candidate = input_candidates.nth(idx)
                    if await candidate.is_visible():
                        pass_input = candidate
                        break

                # Fallback untuk form Disney Account yang kadang tidak memberi
                # placeholder/name/autocomplete konsisten. Fallback hanya
                # digunakan pada halaman yang jelas meminta password.
                if pass_input is None:
                    try:
                        body_text = (await frame.locator("body").inner_text()).lower()
                    except Exception:
                        body_text = ""
                    password_context = any(marker in body_text for marker in (
                        "enter your password", "enter password", "confirm your password",
                        "confirm your identity", "we need to confirm",
                    ))
                    if password_context:
                        generic_candidates = frame.locator(
                            'form input[type="password"]:not([maxlength="1"])'
                        )
                        for idx in range(await generic_candidates.count()):
                            candidate = generic_candidates.nth(idx)
                            if await candidate.is_visible():
                                pass_input = candidate
                                break

                if pass_input is None:
                    continue

                saw_password_ui = True
                if progress_cb:
                    if clicked_password_instead:
                        await progress_cb("🔐 Mengisi password akun untuk menyelesaikan konfirmasi identitas...")
                    else:
                        await progress_cb("🔐 Mengisi password akun...")
                await pass_input.fill(password)

                form = pass_input.locator("xpath=ancestor::form[1]")
                submit = None
                submit_candidates = form.locator(submit_selector)
                for idx in range(await submit_candidates.count()):
                    candidate = submit_candidates.nth(idx)
                    if await candidate.is_visible():
                        submit = candidate
                        break

                if submit is None:
                    # Pada sejumlah layout, tombol berada di luar form input.
                    for selector in (
                        'button[type="submit"]', 'button:has-text("Continue")',
                        'button:has-text("Confirm")', 'button:has-text("Log in")'
                    ):
                        candidates = frame.locator(selector)
                        for idx in range(await candidates.count()):
                            candidate = candidates.nth(idx)
                            if await candidate.is_visible():
                                submit = candidate
                                break
                        if submit is not None:
                            break

                if submit is None:
                    if progress_cb:
                        await progress_cb("❌ Tombol Continue/Confirm tidak ditemukan pada form password.")
                    return False

                await submit.click(force=True)
                try:
                    await pass_input.wait_for(state="hidden", timeout=20000)
                    await page.wait_for_timeout(500)
                    return True
                except Exception:
                    try:
                        after_text = (await frame.locator("body").inner_text()).lower()
                    except Exception:
                        after_text = ""
                    if any(msg in after_text for msg in (
                        "incorrect password", "password is incorrect", "wrong password",
                        "password doesn't match", "try again"
                    )):
                        if progress_cb:
                            await progress_cb("❌ Password akun ditolak oleh Disney+.")
                        return False
                    if progress_cb:
                        await progress_cb("❌ Form password masih terbuka setelah Continue/Confirm.")
                    return False

            except Exception:
                # Frame dapat berubah atau dilepas ketika tombol memicu navigasi.
                continue

        if clicked_this_round:
            # Setelah 'Enter password instead', tunggu form password muncul,
            # kemudian iterasi berikutnya akan mengisi form tersebut.
            await asyncio.sleep(0.35)
            continue

        await asyncio.sleep(0.25)

    # Tidak ada prompt password: caller mungkin memang sudah lolos verifikasi.
    # Jika halaman konfirmasi identitas sempat terdeteksi, jangan lanjut diam-diam.
    return not saw_password_ui


async def _fill_pin_boxes(page, pin_code: str) -> bool:
    """Isi empat digit PIN menggunakan selector yang ditampilkan Disney+."""
    boxes = page.locator(
        '[data-testid="pin-entry"] input[inputmode="numeric"][maxlength="1"], '
        '[data-testid="pin-input"] input[inputmode="numeric"][maxlength="1"]'
    )
    try:
        await boxes.first.wait_for(state="visible", timeout=7000)
        if await boxes.count() < 4:
            return False
        for idx, digit in enumerate(pin_code):
            box = boxes.nth(idx)
            await box.fill(digit)
            if (await box.input_value()).strip() != digit:
                await box.click()
                await page.keyboard.type(digit, delay=40)
            await box.dispatch_event("input")
            await box.dispatch_event("change")
        return True
    except Exception:
        return False


async def _find_visible_locator(page, selector: str):
    """Cari elemen visible dari semua frame dan semua hasil selector.

    UI Disney+ terkadang merender versi desktop/mobile sekaligus. Elemen
    pertama bisa tersembunyi, sementara duplikat berikutnya yang aktif.
    Mengambil .first saja dapat membuat layar detail tanpa PIN salah dikenali.
    """
    try:
        for frame in list(page.frames):
            try:
                if frame.is_detached():
                    continue
                matches = frame.locator(selector)
                count = await matches.count()
                for index in range(count):
                    candidate = matches.nth(index)
                    try:
                        if await candidate.is_visible():
                            return candidate
                    except Exception:
                        continue
            except Exception:
                continue
    except Exception:
        pass
    return None


async def _recover_pin_for_delete(page, password: str, progress_cb=None) -> bool:
    """Buka detail profil; pulihkan akses hanya jika layar PIN benar-benar tampil.

    Profil tanpa PIN langsung membuka detail dan seharusnya menampilkan
    tombol Delete Profile. Profil ber-PIN menampilkan Enter your Profile PIN;
    hanya pada kondisi kedua inilah Forgot your PIN dan verifikasi password
    akun dijalankan.
    """
    # Tunggu transisi selesai dan periksa elemen yang BENAR-BENAR terlihat.
    # Detail didahulukan agar elemen PIN tersembunyi/stale tidak memicu recovery.
    deadline = asyncio.get_running_loop().time() + 15
    screen_state = "unknown"
    while asyncio.get_running_loop().time() < deadline:
        screen_state = await _get_profile_view_state(page)
        if screen_state == "detail":
            if progress_cb:
                await progress_cb("📂 Profil tidak memakai PIN; halaman detail langsung terbuka. Melanjutkan ke Delete Profile...")
            return True
        if screen_state == "pin":
            break
        if page.is_closed():
            return False
        await asyncio.sleep(0.2)

    if screen_state != "pin":
        if progress_cb:
            await progress_cb(
                f"⚠️ Setelah memilih profil, halaman detail maupun PIN tidak terdeteksi (status: {screen_state}; URL: {page.url})."
            )
        return False

    forgot = await _find_visible_locator(page, 'a[data-testid="pin-entry-forgot-pin"]')
    if forgot is None:
        if progress_cb:
            await progress_cb("⚠️ Layar PIN tampil tetapi tautan Forgot your PIN? tidak ditemukan.")
        return False

    old_url = page.url
    if progress_cb:
        await progress_cb("🔓 Profil terkunci PIN; membuka Forgot your PIN?...")
    await forgot.click(force=True)
    await page.wait_for_timeout(900)

    if not await _submit_account_password_prompt(page, password, progress_cb=progress_cb):
        if progress_cb:
            await progress_cb("❌ Verifikasi password akun gagal atau belum selesai.")
        return False

    await page.wait_for_timeout(900)
    checkbox = await _find_visible_locator(
        page, 'input[data-testid="manage-pin-checkbox"], #manage-pin-checkbox'
    )
    pin_page = "/profile-pin" in (page.url or "") or checkbox is not None

    # Setelah Forgot PIN, selesaikan halaman Profile PIN sesuai UI aktual.
    if pin_page:
        if checkbox is None:
            pin_ready = await _fill_pin_boxes(page, "1234")
        else:
            try:
                if not await checkbox.is_checked():
                    await checkbox.click(force=True)
                    await page.wait_for_timeout(300)
            except Exception:
                pass
            pin_ready = await _fill_pin_boxes(page, "1234")

        if not pin_ready:
            if progress_cb:
                await progress_cb("❌ Form pengaturan PIN tidak tampil seperti yang diharapkan.")
            return False

        save_pin = await _find_visible_locator(page, 'button[data-testid="set-pin-button"]')
        if save_pin is None:
            if progress_cb:
                await progress_cb("❌ Tombol simpan Profile PIN tidak ditemukan.")
            return False
        if progress_cb:
            await progress_cb("🔐 Menyimpan PIN sementara 1234 untuk membuka detail profil...")
        await save_pin.click(force=True)
        try:
            await page.wait_for_url(lambda u: "/profile-pin" not in u, timeout=15000)
        except Exception:
            await page.wait_for_timeout(1200)

    # Setelah recovery, pastikan benar-benar di halaman detail.
    detail_deadline = asyncio.get_running_loop().time() + 15
    while asyncio.get_running_loop().time() < detail_deadline:
        if await _get_profile_view_state(page) == "detail":
            return True
        await asyncio.sleep(0.2)

    if progress_cb:
        await progress_cb(
            f"⚠️ Belum berhasil membuka detail profil setelah recovery PIN (URL: {page.url or old_url})."
        )
    return False


async def _resolve_pin_and_open_profile_detail(page, password: str, progress_cb=None) -> bool:
    """Kompatibilitas nama helper lama; sekarang memakai pemulihan PIN sementara."""
    await page.wait_for_timeout(500)
    return await _recover_pin_for_delete(page, password, progress_cb=progress_cb)

async def _delete_current_detail_profile_if_possible(page, progress_cb=None) -> bool:
    """Hapus profil aktif dan normalkan redirect setelah penghapusan.

    Setelah profil terakhir yang dapat dihapus dihapus, Disney+ kadang tidak
    menampilkan Who's Watching. Disney+ langsung meminta PIN profil utama.
    Pada kondisi itu tekan Cancel di header agar kembali ke Select Profile.

    False hanya berarti tombol Delete Profile memang tidak tersedia. Jika tombol
    ada tetapi dialog/konfirmasi gagal, exception dinaikkan agar profil tidak
    keliru ditandai sebagai profil yang tidak bisa dihapus.
    """
    delete_btn = await _find_visible_locator(page, '[data-testid="delete-profile-button"]')
    if delete_btn is None:
        return False

    await delete_btn.scroll_into_view_if_needed()
    await delete_btn.click(force=True)

    confirm_btn = await _find_visible_locator(
        page, 'button[data-testid="delete-profile-dialog-confirm-button"]'
    )
    if confirm_btn is None:
        raise RuntimeError("Dialog konfirmasi Delete Profile tidak muncul.")
    await confirm_btn.click(force=True)

    # Setelah hapus, Disney+ dapat menuju picker ATAU langsung ke PIN main profile.
    try:
        await page.wait_for_selector(
            '[data-testid="choose-profile-title"], '
            'button[data-testid="edit-profiles-button"], '
            '[data-testid="enter-pin-title"]',
            state="visible",
            timeout=20000,
        )
    except Exception as exc:
        raise RuntimeError(
            "Penghapusan dikonfirmasi, tetapi halaman tidak kembali ke Select Profile "
            "dan tidak menampilkan PIN profil utama."
        ) from exc

    # Jika tinggal main profile, Disney+ menampilkan layar PIN utama. Jangan
    # menjalankan Forgot PIN di sini: Cancel header adalah jalur kembali ke picker.
    pin_title = await _find_visible_locator(page, '[data-testid="enter-pin-title"]')
    if pin_title is not None:
        if progress_cb:
            await progress_cb(
                "🔐 Profil tambahan terakhir terhapus. Disney+ meminta PIN profil utama; "
                "menekan Cancel di header untuk kembali ke Select Profile..."
            )
        dismissed = await _dismiss_initial_single_profile_pin(page, progress_cb=progress_cb)
        if not dismissed:
            raise RuntimeError(
                "Layar PIN profil utama tampil setelah penghapusan, tetapi tidak berhasil ditutup dengan Cancel."
            )

    # Pastikan daftar pemilih benar-benar terlihat sebelum cleanup menghitung ulang.
    if not await _is_profile_picker_visible(page):
        try:
            await page.wait_for_selector(
                '[data-testid="choose-profile-title"], '
                'button[data-testid="edit-profiles-button"]',
                state="visible",
                timeout=12000,
            )
        except Exception as exc:
            raise RuntimeError(
                "Cancel setelah penghapusan tidak mengembalikan halaman ke Select Profile."
            ) from exc

    await page.wait_for_timeout(400)
    if progress_cb:
        await progress_cb("✅ Profil berhasil dihapus; halaman Select Profile siap dihitung ulang.")
    return True


async def _is_profile_picker_visible(page) -> bool:
    """True bila Disney+ sudah kembali ke layar pemilihan profil."""
    try:
        title = page.locator('[data-testid="choose-profile-title"]').first
        if await title.is_visible():
            return True
        picker = page.locator('[data-testid="select-profile"]').first
        if await picker.is_visible():
            # Saat berada di Who's Watching, header menyediakan Edit Profiles.
            edit_button = page.locator('button[data-testid="edit-profiles-button"]').first
            return await edit_button.is_visible()
    except Exception:
        return False
    return False


async def _return_to_picker_after_unremovable_profile(page, progress_cb=None) -> None:
    """Kembali ke Select Profile dengan Cancel header; fallback hanya jika perlu.

    Disney+ bisa langsung mengembalikan UI ke picker saat profil tertentu tidak
    dapat diedit. Jika masih berada di layar profil, tekan Cancel pada header.
    """
    if await _is_profile_picker_visible(page):
        return

    # Utamakan selector header Cancel yang teramati pada halaman PIN, lalu
    # fallback ke tombol Cancel generik yang berada di header/nav.
    cancel_selectors = [
        'header button[data-testid="cancel-create-pin-button"]',
        'header button[data-testid="cancel-button"]',
        'header button[data-testid="cancel-profile-edit-button"]',
        'header button[aria-label="Cancel" i]',
        'header button:has-text("Cancel")',
        'nav button[aria-label="Cancel" i]',
        'nav button:has-text("Cancel")',
    ]
    for selector in cancel_selectors:
        try:
            cancel = page.locator(selector).first
            if await cancel.is_visible():
                if progress_cb:
                    await progress_cb("↩️ Profil tidak menyediakan Delete Profile. Menekan Cancel pada header untuk kembali ke Select Profile...")
                await cancel.click(force=True)
                try:
                    await page.wait_for_function(
                        "() => !!document.querySelector('[data-testid=\"choose-profile-title\"]')",
                        timeout=12000,
                    )
                except Exception:
                    pass
                if await _is_profile_picker_visible(page):
                    await page.wait_for_timeout(350)
                    return
        except Exception:
            continue

    # Beberapa versi halaman editor memakai navigasi history, bukan tombol
    # Cancel yang memiliki test id. Coba kembali satu langkah terlebih dahulu.
    try:
        await page.go_back(wait_until="domcontentloaded", timeout=10000)
        await page.wait_for_timeout(400)
        if await _is_profile_picker_visible(page):
            if progress_cb:
                await progress_cb("↩️ Kembali ke Select Profile melalui navigasi halaman.")
            return
    except Exception:
        pass

    # Last-resort fallback agar cleanup dapat melanjutkan; jangan gunakan ini
    # selama Cancel header / browser back masih dapat dipakai.
    if progress_cb:
        await progress_cb("⚠️ Tombol Cancel header tidak tersedia; mengembalikan halaman ke Select Profile.")
    await page.goto(_get_profiles_url(page, "/profiles/select"), wait_until="domcontentloaded")
    await page.wait_for_selector('[data-testid="choose-profile-title"]', state="visible", timeout=15000)


async def _get_profile_view_state(page) -> str:
    """Bedakan detail langsung (tanpa PIN), layar PIN, dan halaman picker."""
    if page.is_closed():
        return "closed"

    # Indikator paling kuat: detail profil memiliki input nama dan/atau tombol
    # Delete Profile. Periksa semua duplikat responsive, bukan hanya .first.
    detail_marker = await _find_visible_locator(
        page,
        'a[data-testid="delete-profile-button"], '
        'input[data-testid="profile-name-input"], input#profileName',
    )
    if detail_marker is not None:
        return "detail"

    # Hanya layar PIN aktif yang dapat mengarahkan flow ke Forgot your PIN.
    pin_marker = await _find_visible_locator(
        page,
        'h1[data-testid="enter-pin-title"], '
        '[data-testid="pin-entry"] input[maxlength="1"], '
        '[data-testid="pin-entry"] input[inputmode="numeric"]',
    )
    if pin_marker is not None:
        return "pin"

    header_btn = await _find_visible_locator(page, 'button[data-testid="edit-profiles-button"]')
    if header_btn is not None:
        try:
            header_label = (await header_btn.inner_text()).strip().lower()
        except Exception:
            header_label = ""
        if "done" in header_label:
            return "edit_grid"
        if "edit" in header_label:
            return "select"

    title = await _find_visible_locator(page, '[data-testid="choose-profile-title"]')
    if title is not None:
        try:
            title_text = (await title.inner_text()).strip().lower()
        except Exception:
            title_text = ""
        if "who's watching" in title_text or "who is watching" in title_text:
            return "select"
        if "edit profile" in title_text:
            return "edit_grid"

    return "unknown"


async def _wait_for_selected_profile_state(
    page,
    previous_url: str,
    timeout_ms: int = 20000,
) -> str:
    """Tunggu hasil klik kartu; profil tanpa PIN harus dikenali sebagai detail."""
    deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
    stable_picker_seen_at = None
    stable_grid_seen_at = None

    while asyncio.get_running_loop().time() < deadline:
        if page.is_closed():
            return "closed"

        state = await _get_profile_view_state(page)
        # Detail dicek sebelum PIN oleh _get_profile_view_state; halaman profil
        # tanpa PIN langsung masuk ke branch ini tanpa menunggu Forgot PIN.
        if state in ("detail", "pin"):
            return state

        current_url = page.url or ""
        now = asyncio.get_running_loop().time()
        if state == "select":
            stable_grid_seen_at = None
            if current_url != previous_url:
                return "picker"
            if stable_picker_seen_at is None:
                stable_picker_seen_at = now
            elif now - stable_picker_seen_at >= 1.0:
                return "picker"
        elif state == "edit_grid":
            stable_picker_seen_at = None
            if stable_grid_seen_at is None:
                stable_grid_seen_at = now
            elif now - stable_grid_seen_at >= 10.0:
                # Bila klik benar-benar tidak membuka detail dan tetap di grid
                # setelah masa transisi, tandai sebagai profil yang tidak dapat
                # dibuka/dihapus, bukan memulai recovery PIN.
                return "picker"
        else:
            stable_picker_seen_at = None
            stable_grid_seen_at = None

        await asyncio.sleep(0.2)

    final_state = await _get_profile_view_state(page)
    if final_state in ("detail", "pin"):
        return final_state
    if final_state in ("edit_grid", "select"):
        return "picker"
    return "unknown"


async def _dismiss_initial_single_profile_pin(page, progress_cb=None) -> bool:
    """Tutup layar PIN main profile memakai Cancel di header.

    Dipakai saat login langsung membuka PIN (akun tinggal satu profil) dan
    saat penghapusan profil tambahan membuat Disney+ mengarahkan ke PIN utama.
    Ini BUKAN recovery PIN profil terpilih; recovery tersebut tetap memakai
    Forgot your PIN? dan verifikasi password akun.
    """
    pin_title = await _find_visible_locator(page, '[data-testid="enter-pin-title"]')
    if pin_title is None:
        return False

    cancel_btn = await _find_visible_locator(
        page, 'header button[data-testid="cancel-create-pin-button"]'
    )
    if cancel_btn is None:
        raise RuntimeError(
            "Layar PIN profil utama tampil, tetapi tombol Cancel header "
            "(data-testid=cancel-create-pin-button) tidak ditemukan."
        )

    if progress_cb:
        await progress_cb(
            "↩️ Layar PIN profil utama terdeteksi. Menekan Cancel di header "
            "untuk kembali ke Select Profile..."
        )
    await cancel_btn.click(force=True)
    try:
        await page.wait_for_selector(
            '[data-testid="choose-profile-title"], '
            'button[data-testid="edit-profiles-button"]',
            state="visible",
            timeout=15000,
        )
    except Exception as exc:
        raise RuntimeError(
            "Tombol Cancel pada PIN profil utama sudah ditekan, tetapi Select Profile tidak tampil."
        ) from exc
    await page.wait_for_timeout(400)
    return True


async def _ensure_edit_profiles_mode(page, progress_cb=None) -> None:
    """Masuk ke halaman Edit Profile dari Who's Watching jika belum aktif."""
    header_btn = page.locator('button[data-testid="edit-profiles-button"]').first
    await header_btn.wait_for(state="visible", timeout=12000)
    label = (await header_btn.inner_text()).strip().lower()

    if "edit" in label:
        if progress_cb:
            await progress_cb("🖊️ Membuka mode Edit Profiles dari halaman Who's Watching...")
        await header_btn.click(force=True)
        await page.wait_for_timeout(600)
    elif "done" not in label:
        raise RuntimeError(f"Status tombol header Edit Profiles tidak dikenali: {label!r}")

    await page.wait_for_selector(
        'div[role="list"] div[role="listitem"] button[aria-label^="Edit "]',
        state="visible",
        timeout=12000,
    )


async def _read_edit_profile_cards(page) -> list[tuple[str, int]]:
    """Ambil daftar nama profil dari kartu pada halaman Edit Profile."""
    items = page.locator('div[role="list"] div[role="listitem"]')
    count = await items.count()
    cards: list[tuple[str, int]] = []
    for idx in range(count):
        item = items.nth(idx)
        edit_btn = item.locator('button[aria-label^="Edit "]').first
        if not await edit_btn.is_visible():
            continue
        name_el = item.locator('h4').first
        name = (await name_el.inner_text()).strip() if await name_el.is_visible() else ""
        if not name:
            aria = (await edit_btn.get_attribute('aria-label')) or ""
            name = re.sub(r"^Edit |'s profile\.?$", "", aria).strip() or f"Profile_{idx + 1}"
        cards.append((name, idx))
    return cards

async def _rename_primary_if_needed_on_detail(
    page,
    password: str,
    current_name: str,
    use_pin: bool,
    progress_cb=None,
) -> str:
    """
    Jika mode No PIN dan nama profil utama bekas run sebelumnya berawalan 'Profile '
    (misal 'Profile 21+'), ubah ke 'Main' di halaman detail agar tidak bentrok
    ('Profile name is already taken') saat membuat profil baru.
    """
    name_input = page.locator('input[data-testid="profile-name-input"], #profileName').first
    actual_name = current_name
    if await name_input.is_visible():
        val = (await name_input.input_value()).strip()
        if val:
            actual_name = val

    if use_pin or not actual_name.lower().startswith("profile "):
        return actual_name

    if not await name_input.is_visible():
        return actual_name

    if progress_cb:
        await progress_cb(f"✏️ Mengganti nama profil utama ({actual_name} -> Main)...")

    await name_input.click()
    await name_input.fill("Main")
    await name_input.dispatch_event("input")
    await name_input.dispatch_event("change")

    save_btn = page.locator(
        'button[data-testid="edit-profile-save-button"], button[data-testid="add-profile-save-button"], button[type="submit"]'
    ).first
    if await save_btn.is_visible():
        await save_btn.click(force=True)
        await page.wait_for_timeout(1200)
        await _submit_account_password_prompt(page, password, progress_cb=progress_cb)
        return "Main"

    return actual_name


async def _cleanup_all_profiles_first(
    page,
    password: str,
    use_pin: bool,
    progress_cb=None,
) -> Dict:
    """Hapus semua profil yang bisa dihapus, dimulai dari kartu paling akhir.

    Urutan kerja:
    1) Bereskan PIN awal setelah login dengan Cancel header.
    2) Masuk Edit Profiles dan baca semua kartu.
    3) Periksa kartu dari indeks terakhir ke pertama.
    4) Jika profil memiliki PIN, pulihkan PIN lalu periksa Delete Profile.
    5) Jika Delete Profile tidak tersedia / situs menutup editor, tandai profil
       tersebut sebagai tidak dapat dihapus, tekan Cancel header (jika masih
       di halaman profil), lalu lanjut ke kartu sebelumnya.
    6) Pembuatan profil baru baru dimulai setelah seluruh kartu yang tersisa
       sudah diperiksa dan tidak ada profil lain yang bisa dihapus.

    Return berisi nama profil utama, nama yang tersisa, dan jumlah yang dihapus.
    """
    deleted_count = 0
    checked_names: set[str] = set()
    primary_profile_name: Optional[str] = None
    primary_index: Optional[int] = None
    max_iterations = 60

    await _wait_for_profile_screen(page, timeout=20000)
    await _dismiss_initial_single_profile_pin(page, progress_cb=progress_cb)
    await _ensure_edit_profiles_mode(page, progress_cb=progress_cb)

    initial_cards = await _read_edit_profile_cards(page)
    if not initial_cards:
        raise RuntimeError("Tidak ada kartu profil yang terdeteksi pada halaman Edit Profiles.")
    initial_count = len(initial_cards)
    if progress_cb:
        await progress_cb(
            f"🔎 Terdeteksi {initial_count} profil pada validasi awal."
        )

    # Aturan khusus akun yang hanya memiliki satu profil:
    # itu adalah profil utama (primary) dan memang tidak menyediakan Delete Profile.
    # Jangan masuk ke loop pemeriksaan/penghapusan; keluar dari mode Edit Profiles
    # lalu lanjut ke tahap pembuatan enam profil baru.
    if initial_count == 1:
        primary_profile_name = initial_cards[0][0]
        if progress_cb:
            await progress_cb(
                f"🛡️ Hanya ada satu profil ('{primary_profile_name}'). "
                "Dianggap sebagai profil utama dan tidak akan dihapus. "
                "Cleanup dilewati; lanjut membuat enam profil baru."
            )

        done_btn = page.locator('button[data-testid="edit-profiles-button"]').first
        if not await done_btn.is_visible():
            raise RuntimeError(
                "Satu profil terdeteksi, tetapi tombol Done pada header Edit Profiles tidak ditemukan."
            )
        done_label = (await done_btn.inner_text()).strip().lower()
        if "done" not in done_label:
            raise RuntimeError(
                f"Satu profil terdeteksi, tetapi halaman tidak berada dalam mode Edit Profiles: {done_label!r}"
            )
        await done_btn.click(force=True)
        await page.wait_for_selector(
            '[data-testid="choose-profile-title"], button[data-testid="edit-profiles-button"]',
            state="visible",
            timeout=15000,
        )
        await page.wait_for_timeout(350)

        return {
            "primary_name": primary_profile_name,
            "remaining_names": [primary_profile_name],
            "remaining_count": 1,
            "deleted_count": 0,
            "cleanup_skipped": True,
        }

    if progress_cb:
        await progress_cb(
            f"🧹 Ada {initial_count} profil. Cleanup akan memeriksa dari profil paling akhir ke paling awal."
        )

    for iteration in range(max_iterations):
        # Setiap penghapusan mengubah urutan/index list, jadi ambil DOM terkini.
        if not await _is_profile_picker_visible(page):
            await _return_to_picker_after_unremovable_profile(page, progress_cb=progress_cb)
        await _ensure_edit_profiles_mode(page, progress_cb=progress_cb)
        cards = await _read_edit_profile_cards(page)
        if not cards:
            raise RuntimeError("Daftar profil tidak ditemukan setelah kembali ke Edit Profiles.")

        # Setelah penghapusan profil tambahan terakhir, Disney+ dapat kembali
        # lewat layar PIN main profile (yang ditutup dengan Cancel header).
        # Validasi ulang dilakukan di sini: satu kartu tersisa berarti hanya
        # Main Profile yang ada, sehingga cleanup selesai tanpa mengeditnya.
        if len(cards) == 1:
            primary_profile_name = cards[0][0]
            checked_names.add(primary_profile_name.casefold())
            if progress_cb:
                await progress_cb(
                    f"🛡️ Validasi ulang: hanya tersisa satu profil utama "
                    f"('{primary_profile_name}'). Tidak perlu dihapus; cleanup selesai "
                    "dan proses akan lanjut ke pembuatan profil baru."
                )
            break

        # Mulai dari yang terakhir. Lewati hanya profil yang sudah diperiksa dan
        # terbukti tidak dapat dihapus; nama dipakai karena index berubah setelah delete.
        candidate = next(
            (entry for entry in reversed(cards) if entry[0].casefold() not in checked_names),
            None,
        )
        if candidate is None:
            # Semua profil yang tersisa sudah diperiksa dan tidak ada yang bisa
            # dihapus lagi. Ini adalah kondisi akhir cleanup yang diminta user.
            remaining_names = [name for name, _ in cards]
            if progress_cb:
                await progress_cb(
                    f"🧹 Tidak ada profil lain yang bisa dihapus. Tersisa {len(cards)} profil: "
                    + ", ".join(remaining_names)
                )
            break

        selected_name, selected_index = candidate
        items = page.locator('div[role="list"] div[role="listitem"]')
        selected_item = items.nth(selected_index)
        selected_button = selected_item.locator('button[aria-label^="Edit "]').first
        if not await selected_button.is_visible():
            # DOM mungkin berubah di antara pembacaan kartu dan klik; refresh loop.
            await page.wait_for_timeout(250)
            continue

        if progress_cb:
            await progress_cb(
                f"🧭 Memeriksa profil ke-{selected_index + 1} '{selected_name}' "
                f"({len(cards)} profil tersisa; urutan dari akhir)..."
            )
        previous_url = page.url or ""
        await selected_button.click(force=True)
        state = await _wait_for_selected_profile_state(
            page, previous_url=previous_url, timeout_ms=25000
        )

        # Pada beberapa profil, Disney+ langsung menutup editor/kembali ke picker.
        # Ini bukan kegagalan seluruh cleanup: tandai profil ini dan lanjut.
        if state == "picker":
            checked_names.add(selected_name.casefold())
            if primary_index is None or selected_index < primary_index:
                primary_index = selected_index
                primary_profile_name = selected_name
            if progress_cb:
                await progress_cb(
                    f"🛡️ Editor profil '{selected_name}' langsung kembali/tertutup; dianggap tidak dapat dihapus. Melanjutkan ke profil sebelumnya..."
                )
            continue

        if state in ("unknown", "unchanged", "closed"):
            # Jangan menandai layar edit yang masih sama sebagai non-deletable.
            # Bisa jadi klik tidak terproses atau ada overlay yang menghalangi.
            raise RuntimeError(
                f"Setelah memilih profil '{selected_name}', halaman tidak berpindah ke PIN, detail profil, atau Select Profile (status: {state})."
            )

        if state == "pin":
            # PIN di halaman profil terpilih; ini berbeda dengan PIN awal login.
            # Pemulihan akun wajib berhasil sebelum mengecek Delete Profile.
            if not await _recover_pin_for_delete(page, password, progress_cb=progress_cb):
                raise RuntimeError(
                    f"Tidak dapat menyelesaikan pemulihan PIN untuk profil '{selected_name}'."
                )

        # Jika sudah di detail tanpa PIN, atau detail terbuka setelah pemulihan PIN.
        deleted = await _delete_current_detail_profile_if_possible(page, progress_cb=progress_cb)
        if deleted:
            deleted_count += 1
            if progress_cb:
                await progress_cb(
                    f"✅ Profil '{selected_name}' berhasil dihapus ({deleted_count} profil telah dihapus). "
                    "Daftar akan dihitung ulang dari profil terakhir."
                )
            # Confirm dialog returns to Select Profile. Berikutnya hitung ulang.
            await page.wait_for_selector(
                '[data-testid="choose-profile-title"], '
                'button[data-testid="edit-profiles-button"]',
                state="visible",
                timeout=15000,
            )
            continue

        # Tombol Delete tidak ada: profil ini tidak dapat dihapus. Jangan
        # mengulang kartu ini, dan jangan mengakhiri cleanup sebelum seluruh
        # profil lain diperiksa.
        checked_names.add(selected_name.casefold())
        if primary_index is None or selected_index < primary_index:
            primary_index = selected_index
            primary_profile_name = selected_name

        # Hanya rename kandidat paling awal yang berpotensi merupakan profil
        # utama; tidak mengubah nama profil non-utama yang kebetulan protected.
        if selected_index == 0 and not use_pin:
            primary_profile_name = await _rename_primary_if_needed_on_detail(
                page, password, selected_name, use_pin, progress_cb=progress_cb
            )
            if primary_profile_name and primary_profile_name.casefold() != selected_name.casefold():
                checked_names.discard(selected_name.casefold())
                checked_names.add(primary_profile_name.casefold())

        if progress_cb:
            await progress_cb(
                f"🛡️ Profil '{selected_name}' tidak memiliki tombol Delete Profile. "
                "Menekan Cancel/kembali ke Select Profile lalu memeriksa profil sebelumnya..."
            )
        await _return_to_picker_after_unremovable_profile(page, progress_cb=progress_cb)

    else:
        raise RuntimeError("Batas iterasi cleanup tercapai; proses dihentikan untuk mencegah loop tak berujung.")

    # Refresh terakhir: semua profil tersisa harus termasuk profil yang sudah
    # diperiksa (protected) agar benar-benar tidak ada kandidat delete yang terlewat.
    await _ensure_edit_profiles_mode(page, progress_cb=progress_cb)
    remaining_cards = await _read_edit_profile_cards(page)
    if not remaining_cards:
        raise RuntimeError("Tidak dapat membaca profil tersisa setelah cleanup.")
    remaining_names = [name for name, _ in remaining_cards]
    untested = [name for name in remaining_names if name.casefold() not in checked_names]
    if untested:
        raise RuntimeError(
            "Cleanup belum memeriksa semua profil yang tersisa: " + ", ".join(untested)
        )

    if primary_profile_name is None:
        # Fallback nama utama jika seluruh profil yang tersisa telah dicek
        # dan tidak ada Delete Profile; pilih kartu pertama yang masih ada.
        primary_profile_name = remaining_names[0]

    # Keluar dari mode edit dengan menekan Done pada header.
    done_btn = page.locator('button[data-testid="edit-profiles-button"]').first
    if await done_btn.is_visible() and "done" in (await done_btn.inner_text()).strip().lower():
        await done_btn.click(force=True)
        await page.wait_for_selector('[data-testid="choose-profile-title"]', state="visible", timeout=15000)
    else:
        await _return_to_picker_after_unremovable_profile(page, progress_cb=progress_cb)

    if progress_cb:
        await progress_cb(
            f"🧹 Cleanup selesai: {deleted_count} profil dihapus; "
            f"{len(remaining_names)} profil tersisa dan sudah dipastikan tidak ada lagi yang bisa dihapus."
        )

    return {
        "primary_name": primary_profile_name,
        "remaining_names": remaining_names,
        "remaining_count": len(remaining_names),
        "deleted_count": deleted_count,
    }


async def _skip_optional_create_profile_pin(page, progress_cb=None) -> bool:
    """Lewati penawaran PIN setelah profil baru dibuat (khusus mode No PIN).

    Pada halaman ini Disney+ menampilkan tombol:
    button[data-testid="create-pin-cancel-button"] dengan label "Not Now".
    Ini berbeda dari Cancel header pada PIN awal login dan berbeda pula dari
    Forgot your PIN pada profil lama yang terkunci.
    """
    not_now = page.locator('button[data-testid="create-pin-cancel-button"]').first

    try:
        await not_now.wait_for(state="visible", timeout=8000)
    except Exception:
        # Bila Disney+ tidak menampilkan penawaran PIN pada varian UI ini,
        # lanjut hanya jika halaman profil sudah kembali tersedia.
        if await _wait_for_profile_screen(page, timeout=3000):
            return False

        # Jika halaman masih menunjukkan form pengaturan PIN tetapi tombol
        # Not Now tidak ada, hentikan dengan pesan spesifik agar tidak macet
        # menunggu Select Profile atau tanpa sengaja memasang PIN.
        pin_setup = page.locator(
            'button[data-testid="set-pin-button"], '
            '[data-testid="pin-entry"]'
        ).first
        try:
            if await pin_setup.is_visible():
                raise RuntimeError(
                    "Halaman pengaturan PIN profil baru tampil, tetapi tombol "
                    "Not Now (data-testid=create-pin-cancel-button) tidak ditemukan."
                )
        except RuntimeError:
            raise
        except Exception:
            pass
        return False

    label = (await not_now.inner_text()).strip().lower()
    if "not now" not in label:
        raise RuntimeError(
            "Tombol create-pin-cancel-button ditemukan tetapi labelnya bukan 'Not Now'."
        )

    if progress_cb:
        await progress_cb("⏭️ Mode No PIN: memilih Not Now untuk melewati pembuatan PIN profil...")

    await not_now.click(force=True)
    try:
        await not_now.wait_for(state="hidden", timeout=15000)
    except Exception:
        # Setelah klik navigasi bisa mengganti seluruh dokumen/frame.
        pass

    if not await _wait_for_profile_screen(page, timeout=20000):
        raise RuntimeError(
            "Tombol Not Now sudah ditekan, tetapi halaman Select Profile tidak muncul."
        )

    await page.wait_for_timeout(500)
    if progress_cb:
        await progress_cb("✅ Penawaran PIN dilewati; profil baru dibuat tanpa PIN.")
    return True


async def _handle_parental_consent_for_profile(
    page,
    age_years: int,
    content_label: str,
    progress_cb=None,
) -> bool:
    """
    Periksa setiap profil tanpa membatasi jenis Content Rating.
    Disney+ dapat meminta persetujuan orang tua pada rating PG maupun rating lain.
    Jika halaman consent benar-benar muncul, pilih Agree sesuai instruksi
    pemilik akun yang merupakan orang tua/wali.
    """
    consent_selector = '[data-testid="parental-consent-content"]'
    consent = None
    deadline = asyncio.get_running_loop().time() + 8
    while asyncio.get_running_loop().time() < deadline:
        consent = await _find_visible_locator(page, consent_selector)
        if consent is not None:
            break
        await asyncio.sleep(0.25)

    if consent is None:
        return False

    agree = await _find_visible_locator(
        page, 'button[data-testid="agree-button"]'
    )
    if agree is None:
        raise RuntimeError(
            "Halaman parental consent terdeteksi, tetapi tombol Agree tidak ditemukan."
        )

    if progress_cb:
        await progress_cb(
            f"👨‍👩‍👧 Consent orang tua terdeteksi untuk Content Rating {content_label} "
            "pada profil ini. Melanjutkan dengan pilihan Agree sesuai instruksi pemilik akun/wali."
        )

    await agree.click(force=True)
    try:
        await page.wait_for_function(
            "() => !document.querySelector('[data-testid=\"parental-consent-content\"]')",
            timeout=20000,
        )
    except Exception:
        # Beberapa layout merender consent di frame atau mengganti dokumen.
        await page.wait_for_timeout(1200)
        if await _find_visible_locator(page, consent_selector) is not None:
            raise RuntimeError(
                "Tombol Agree sudah ditekan, tetapi halaman parental consent masih tampil."
            )

    if progress_cb:
        await progress_cb("✅ Persetujuan orang tua selesai; melanjutkan pembuatan profil.")
    return True


async def _create_single_profile(
    page,
    password: str,
    age_years: int,
    preferred_rating: Optional[str] = None,
    is_junior: bool = False,
    used_names_lower: Optional[set[str]] = None,
    progress_cb=None,
    skip_create_pin_prompt: bool = False,
) -> tuple[Dict, list[str]]:
    """
    Membuat 1 profil baru setelah seluruh profil lama dibersihkan:
    - Klik Add Profile -> Skip avatar -> Isi Birthdate (auto-detect MM/DD/YYYY vs DD/MM/YYYY)
    - Validasi/pilih Content Rating -> Format nama 'Profile $content' (atau 'Profile Junior')
    - Aktifkan Junior Mode jika is_junior=True -> Save -> Verifikasi password jika muncul.
    """
    if used_names_lower is None:
        used_names_lower = set()

    await _wait_for_profile_screen(page, timeout=20000)

    # 1. Klik tombol Add Profile
    add_btn = page.locator('button[aria-label="Add Profile"]').first
    await add_btn.wait_for(state="visible", timeout=15000)
    await add_btn.click(force=True)
    await page.wait_for_timeout(1200)

    # 2. Skip pemilihan Avatar agar otomatis random
    skip_btn = page.locator(
        'div[data-testid="header_label_slot"] button:has-text("Skip"), button:has-text("Skip")'
    ).first
    try:
        await skip_btn.wait_for(state="visible", timeout=8000)
        await skip_btn.click(force=True)
        await page.wait_for_timeout(1000)
    except Exception:
        pass

    # 3. Tunggu form Create Profile tampil
    form = page.locator('form[data-testid="create-add-profile-form"]').first
    await form.wait_for(state="visible", timeout=15000)

    name_input = page.locator('input[data-testid="profile-name-input"], #profileName').first
    dob_input = page.locator('input[data-testid="dob-input"], #profileDOB').first
    rating_input = page.locator('[data-testid="content-rating-picker"], #contentRating-input').first

    # 4. Deteksi format tanggal lahir dari placeholder & ketik Birthdate
    dob_placeholder = await dob_input.get_attribute("placeholder") or "MM/DD/YYYY"
    dob_str = calculate_birthdate_for_age(age_years, dob_placeholder)

    await dob_input.click()
    await dob_input.fill("")
    for ch in dob_str:
        await page.keyboard.type(ch, delay=35)
    await dob_input.dispatch_event("input")
    await dob_input.dispatch_event("change")
    await dob_input.blur()
    await page.wait_for_timeout(1000)

    # 5. Baca daftar opsi Content Rating & pilih sesuai target
    discovered_ratings: list[str] = []
    auto_rating = await _read_picker_value(rating_input) if await rating_input.is_visible() else ""

    if await rating_input.is_visible():
        try:
            await rating_input.click(force=True)
            await page.wait_for_timeout(500)
            options = page.locator('#contentRating-listbox [role="option"], [role="listbox"] [role="option"]')
            opt_count = await options.count()
            for idx in range(opt_count):
                opt_text = (await options.nth(idx).inner_text()).strip().splitlines()[0].strip()
                if opt_text and opt_text not in discovered_ratings:
                    discovered_ratings.append(opt_text)

            if preferred_rating and not is_junior:
                for idx in range(opt_count):
                    opt_el = options.nth(idx)
                    opt_text = (await opt_el.inner_text()).strip().splitlines()[0].strip()
                    if opt_text.lower() == preferred_rating.lower():
                        await opt_el.click(force=True)
                        await page.wait_for_timeout(400)
                        break
                else:
                    await page.keyboard.press("Escape")
            else:
                await page.keyboard.press("Escape")
        except Exception:
            pass

    final_rating = await _read_picker_value(rating_input) if await rating_input.is_visible() else ""
    if not final_rating:
        final_rating = preferred_rating or auto_rating or "17+"

    # 6. Aktifkan Junior Mode jika slot Junior
    if is_junior:
        junior_switch = page.locator('button[data-testid="kids-profile-toggle-switch"]').first
        if await junior_switch.is_visible():
            if (await junior_switch.get_attribute("aria-checked")) != "true":
                await junior_switch.click(force=True)
                await page.wait_for_timeout(500)

    # 7. Tentukan nama unik ("Profile $content")
    content_label = "Junior" if is_junior else final_rating
    base_name = f"Profile {content_label}"
    profile_name = base_name
    suffix = 2
    while profile_name.lower() in used_names_lower:
        profile_name = f"{base_name} {suffix}"
        suffix += 1

    if progress_cb:
        await progress_cb(f"➕ Membuat {profile_name} (DOB: {dob_str})...")

    save_btn = page.locator('button[data-testid="add-profile-save-button"]').first
    await save_btn.wait_for(state="visible", timeout=10000)

    # Isi nama & klik Save (auto-retry suffix jika muncul 'Profile name is already taken')
    for attempt in range(1, 5):
        await name_input.click()
        await name_input.fill(profile_name)
        await name_input.dispatch_event("input")
        await name_input.dispatch_event("change")
        await page.wait_for_timeout(400)

        await save_btn.click(force=True)
        await page.wait_for_timeout(1500)

        taken_err = page.locator('text=/already taken/i').first
        if await taken_err.is_visible():
            used_names_lower.add(profile_name.lower())
            profile_name = f"{base_name} {attempt + 1}"
            continue
        break

    used_names_lower.add(profile_name.lower())

    # 8. Validasi Password akun setelah Save jika diminta
    if not await _submit_account_password_prompt(page, password, progress_cb=progress_cb):
        raise RuntimeError(f"Verifikasi password gagal setelah menyimpan {profile_name}.")

    # Periksa consent pada setiap Content Rating; jika Disney+ memintanya,
    # setujui otomatis sesuai instruksi pemilik akun/orang tua/wali.
    await _handle_parental_consent_for_profile(
        page=page,
        age_years=age_years,
        content_label=content_label,
        progress_cb=progress_cb,
    )

    # Dalam mode No PIN, Disney+ dapat menampilkan halaman opsional
    # "Need a PIN to access this profile?" setelah pemilihan content rating.
    # Tekan tombol Not Now yang memiliki test id khusus, lalu tunggu kembali
    # ke layar pemilihan profil sebelum membuat profil berikutnya.
    if skip_create_pin_prompt:
        await _skip_optional_create_profile_pin(page, progress_cb=progress_cb)

    if not await _wait_for_profile_screen(page, timeout=25000):
        raise RuntimeError(
            f"Setelah menyimpan {profile_name}, halaman pemilihan profil tidak tampil."
        )

    return {
        "name": profile_name,
        "content": content_label,
        "dob": dob_str,
        "is_junior": is_junior,
        "pin": None,
    }, discovered_ratings


async def _configure_primary_profile(
    page,
    password: str,
    current_name: str,
    new_name: str,
    age_years: int,
    progress_cb=None,
) -> Dict:
    """
    Mengubah nama & rating profil utama (digunakan pada mode +PIN agar ke-7 profil
    seragam menggunakan format 'Profile $content').
    """
    await _wait_for_profile_screen(page, timeout=15000)

    edit_header_btn = page.locator('button[data-testid="edit-profiles-button"]').first
    if await edit_header_btn.is_visible():
        if "edit" in (await edit_header_btn.inner_text()).strip().lower():
            await edit_header_btn.click(force=True)
            await page.wait_for_timeout(1200)

    prof_btn = page.locator(f'button[aria-label="Edit {current_name}\'s profile."]').first
    if not await prof_btn.is_visible():
        prof_btn = page.locator('div[role="list"] div[role="listitem"] button[aria-label^="Edit "]').first

    await prof_btn.click(force=True)
    await page.wait_for_timeout(1000)
    await _resolve_pin_and_open_profile_detail(page, password, progress_cb=progress_cb)

    name_input = page.locator('input[data-testid="profile-name-input"], #profileName').first
    await name_input.wait_for(state="visible", timeout=10000)
    await name_input.click()
    await name_input.fill(new_name)
    await name_input.dispatch_event("input")
    await name_input.dispatch_event("change")

    dob_input = page.locator('input[data-testid="dob-input"], #profileDOB').first
    dob_str = ""
    if await dob_input.is_visible():
        dob_placeholder = await dob_input.get_attribute("placeholder") or "MM/DD/YYYY"
        dob_str = calculate_birthdate_for_age(age_years, dob_placeholder)
        await dob_input.click()
        await dob_input.fill("")
        for ch in dob_str:
            await page.keyboard.type(ch, delay=35)
        await dob_input.dispatch_event("input")
        await dob_input.dispatch_event("change")

    save_btn = page.locator(
        'button[data-testid="edit-profile-save-button"], button[data-testid="add-profile-save-button"], button[type="submit"]'
    ).first
    await save_btn.click(force=True)
    await page.wait_for_timeout(1200)
    if not await _submit_account_password_prompt(page, password, progress_cb=progress_cb):
        raise RuntimeError("Verifikasi password gagal setelah mengubah profil utama.")
    await _wait_for_profile_screen(page, timeout=20000)

    content_label = new_name.replace("Profile ", "", 1)
    return {
        "name": new_name,
        "content": content_label,
        "dob": dob_str,
        "is_junior": False,
        "pin": None,
    }


async def _set_profile_pin(page, profile_name: str, pin_code: str, password: str, progress_cb=None) -> bool:
    """
    Memasang PIN 4-digit pada profil melalui halaman Edit Profile -> Profile PIN:
    - Centang input[data-testid="manage-pin-checkbox"]
    - Isi 4 kolom di [data-testid="pin-input"]
    - Klik button[data-testid="set-pin-button"]
    """
    try:
        await _wait_for_profile_screen(page, timeout=15000)

        edit_header_btn = page.locator('button[data-testid="edit-profiles-button"]').first
        if await edit_header_btn.is_visible():
            if "edit" in (await edit_header_btn.inner_text()).strip().lower():
                await edit_header_btn.click(force=True)
                await page.wait_for_timeout(1200)

        prof_btn = page.locator(f'button[aria-label="Edit {profile_name}\'s profile."]').first
        await prof_btn.wait_for(state="visible", timeout=10000)
        await prof_btn.click(force=True)
        await page.wait_for_timeout(1200)

        # Buka menu Profile PIN di halaman detail profil
        pin_menu = page.locator(
            'a[href*="/profile-pin"], [data-testid*="profile-pin"], '
            'button:has-text("Profile PIN"), a:has-text("Profile PIN")'
        ).first
        await pin_menu.wait_for(state="visible", timeout=10000)
        await pin_menu.click(force=True)
        await page.wait_for_timeout(1200)

        # Verifikasi password akun di dalam iframe jika diminta
        await _submit_account_password_prompt(page, password, progress_cb=progress_cb)
        await page.wait_for_timeout(1000)

        # Pastikan checkbox manage-pin-checkbox tercentang (checked)
        checkbox = page.locator('input[data-testid="manage-pin-checkbox"], #manage-pin-checkbox').first
        await checkbox.wait_for(state="visible", timeout=10000)
        if not await checkbox.is_checked():
            await checkbox.click(force=True)
            await page.wait_for_timeout(400)
            if not await checkbox.is_checked():
                await checkbox.locator("..").click(force=True)
                await page.wait_for_timeout(400)

        # Isi 4 kotak digit PIN di dalam [data-testid="pin-input"]
        pin_boxes = page.locator('[data-testid="pin-input"] input[inputmode="numeric"][maxlength="1"]')
        await pin_boxes.first.wait_for(state="visible", timeout=10000)
        for idx in range(4):
            box = pin_boxes.nth(idx)
            await box.click()
            await box.fill("")
            await page.keyboard.type(pin_code[idx], delay=40)
            if (await box.input_value()) != pin_code[idx]:
                await box.fill(pin_code[idx])
            await box.dispatch_event("input")
            await box.dispatch_event("change")
            await asyncio.sleep(0.08)

        await page.wait_for_timeout(400)

        # Klik tombol Save (data-testid="set-pin-button")
        save_pin_btn = page.locator('button[data-testid="set-pin-button"]').first
        await save_pin_btn.wait_for(state="visible", timeout=10000)
        await save_pin_btn.click(force=True)
        await page.wait_for_timeout(1800)

        # Pastikan kembali ke halaman pemilihan profil
        if "/profiles/select" not in page.url:
            await page.goto(_get_profiles_url(page, "/profiles/select"), wait_until="domcontentloaded")
        await _wait_for_profile_screen(page, timeout=15000)
        return True
    except Exception as e:
        if progress_cb:
            await progress_cb(f"⚠️ Gagal memasang PIN untuk {profile_name}: {str(e)}")
        await page.goto(_get_profiles_url(page, "/profiles/select"), wait_until="domcontentloaded")
        return False


async def create_all_profiles_disney(
    email: str,
    password: str,
    use_pin: bool = False,
    progress_cb: Callable[[str], Awaitable[None]] = None,
    telegram_user: Optional[Dict] = None,
) -> Dict:
    """
    Service utama: periksa profil dari kartu paling akhir ke paling awal,
    hapus semua profil yang bisa dihapus, lalu buat profil baru sesuai slot akun
    yang benar-benar tersedia dan pilihan user:
    - use_pin=False : Profil utama dibiarkan seperti semula; membuat 5 profil content + 1 Junior tanpa PIN.
    - use_pin=True  : Mengatur profil utama + 5 profil content + 1 Junior (total 7 profil) dengan PIN acak unik.
    """
    tg_id = telegram_user.get("id") if telegram_user else None

    async def progress(msg: str):
        if progress_cb:
            await progress_cb(msg)

    pw = None
    browser = None
    context = None
    page = None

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
                ],
            )
            context = await browser.new_context(
                locale="en-GB",
                timezone_id="Asia/Jakarta",
                viewport={"width": 1366, "height": 768},
            )
            page = await context.new_page()

            # 1. Login ke Disney+ dan berhenti di layar profil / direct PIN
            login_res = await login_disney(
                page=page,
                context=context,
                email=email,
                password=password,
                progress_cb=progress,
                is_chpass=False,
                telegram_user=telegram_user,
                auto_select_profile=False,
            )
            if login_res.get("status") != "success":
                return login_res

            # 2. TAHAP 1: Validasi jumlah profil terlebih dahulu.
            # Jika hanya satu, profil itu dipertahankan sebagai primary dan cleanup dilewati.
            await progress("🔎 Tahap 1: Memvalidasi jumlah profil sebelum cleanup...")
            cleanup_result = await _cleanup_all_profiles_first(
                page=page,
                password=password,
                use_pin=use_pin,
                progress_cb=progress,
            )
            primary_name = cleanup_result.get("primary_name")
            remaining_count = int(cleanup_result.get("remaining_count", 0))
            available_slots = max(0, MAX_DISNEY_PROFILES - remaining_count)

            if not primary_name:
                raise RuntimeError("Profil utama tidak ditemukan setelah cleanup; proses pembuatan dihentikan.")
            if available_slots <= 0:
                raise RuntimeError(
                    f"Cleanup selesai: {remaining_count} profil tersisa dan tidak ada yang bisa dihapus, "
                    f"tetapi kapasitas {MAX_DISNEY_PROFILES} profil sudah penuh. Tidak ada slot untuk profil baru."
                )

            # Batasi jumlah profil baru dengan slot yang benar-benar tersedia.
            # Rencana tetap maksimal 6 profil baru, tetapi tidak memaksa melewati limit akun.
            target_new_profiles = min(6, available_slots)
            if cleanup_result.get("cleanup_skipped") and remaining_count == 1:
                # Kondisi eksplisit yang diminta: satu primary profile -> buat enam profil baru.
                target_new_profiles = 6
                await progress(
                    f"📊 Validasi awal menemukan hanya satu profil utama ('{primary_name}'). "
                    "Profil dipertahankan; enam profil baru akan dibuat."
                )
            else:
                await progress(
                    f"📊 Tersisa {remaining_count} profil yang tidak dapat dihapus; "
                    f"tersedia {available_slots} slot. Akan dibuat {target_new_profiles} profil baru."
                )

            created_profiles: list[Dict] = []
            used_names_lower: set[str] = set()
            discovered_ratings: list[str] = []

            # 3. TAHAP 2: Buat profil baru sesuai keinginan user
            await progress("🚀 Tahap 2: Membuat profil baru...")

            if use_pin:
                # MODE + PIN: Total 7 profil (1 Profil Utama + 6 Profil Baru) ber-PIN unik
                primary_tier = CONTENT_AGE_TIERS[0]
                primary_target_name = f"Profile {primary_tier['fallback_rating']}"
                used_names_lower.add(primary_target_name.lower())

                if not primary_name:
                    raise RuntimeError("Profil utama tidak terdeteksi setelah pembersihan; pembuatan mode PIN dibatalkan.")
                if primary_name:
                    await progress(f"✏️ Menyesuaikan profil utama ({primary_name} -> {primary_target_name})...")
                    primary_info = await _configure_primary_profile(
                        page=page,
                        password=password,
                        current_name=primary_name,
                        new_name=primary_target_name,
                        age_years=primary_tier["age"],
                        progress_cb=progress,
                    )
                    created_profiles.append(primary_info)

                # Slot setelah profil utama: lima tier konten, lalu Junior.
                creation_plan = [(CONTENT_AGE_TIERS[idx], False) for idx in range(1, 6)] + [(None, True)]
                for plan_idx, (tier, is_junior) in enumerate(creation_plan[:target_new_profiles], start=1):
                    if is_junior:
                        junior_info, _ = await _create_single_profile(
                            page=page,
                            password=password,
                            age_years=5,
                            is_junior=True,
                            used_names_lower=used_names_lower,
                            progress_cb=progress,
                        )
                        created_profiles.append(junior_info)
                        continue

                    target_rating = (
                        discovered_ratings[plan_idx % len(discovered_ratings)]
                        if discovered_ratings
                        else tier["fallback_rating"]
                    )
                    prof_info, ratings = await _create_single_profile(
                        page=page,
                        password=password,
                        age_years=tier["age"],
                        preferred_rating=target_rating,
                        is_junior=False,
                        used_names_lower=used_names_lower,
                        progress_cb=progress,
                    )
                    if ratings and not discovered_ratings:
                        discovered_ratings = ratings
                    created_profiles.append(prof_info)

                # Pasang PIN acak unik untuk setiap profil
                unique_pins = generate_unique_pins(len(created_profiles))
                await progress("🔑 Memasang PIN acak unik pada semua profil...")
                for prof, pin_code in zip(created_profiles, unique_pins):
                    await progress(f"🔒 Memasang PIN {pin_code} pada {prof['name']}...")
                    pin_ok = await _set_profile_pin(
                        page=page,
                        profile_name=prof["name"],
                        pin_code=pin_code,
                        password=password,
                        progress_cb=progress,
                    )
                    prof["pin"] = pin_code if pin_ok else "Gagal"

            else:
                # MODE NO PIN: Profil utama dibiarkan bebas PIN, buat 6 profil baru tanpa PIN
                if primary_name:
                    used_names_lower.add(primary_name.lower())

                creation_plan = [(CONTENT_AGE_TIERS[idx], False) for idx in range(5)] + [(None, True)]
                for plan_idx, (tier, is_junior) in enumerate(creation_plan[:target_new_profiles]):
                    if is_junior:
                        junior_info, _ = await _create_single_profile(
                            page=page,
                            password=password,
                            age_years=5,
                            is_junior=True,
                            used_names_lower=used_names_lower,
                            progress_cb=progress,
                            skip_create_pin_prompt=True,
                        )
                        created_profiles.append(junior_info)
                        continue

                    target_rating = (
                        discovered_ratings[plan_idx % len(discovered_ratings)]
                        if discovered_ratings
                        else tier["fallback_rating"]
                    )
                    prof_info, ratings = await _create_single_profile(
                        page=page,
                        password=password,
                        age_years=tier["age"],
                        preferred_rating=target_rating,
                        is_junior=False,
                        used_names_lower=used_names_lower,
                        progress_cb=progress,
                        skip_create_pin_prompt=True,
                    )
                    if ratings and not discovered_ratings:
                        discovered_ratings = ratings
                    created_profiles.append(prof_info)

            await progress(f"✅ Selesai! {len(created_profiles)} profil berhasil disiapkan.")

            if tg_id:
                mode_label = "CREATE_ALL_PROFILES_PIN" if use_pin else "CREATE_ALL_PROFILES_NO_PIN"
                await log_activity(
                    tg_id,
                    mode_label,
                    email,
                    "SUCCESS",
                    f"Berhasil membuat {len(created_profiles)} profil.",
                )

            return {
                "status": "success",
                "message": f"Berhasil membuat {len(created_profiles)} profil.",
                "profiles": created_profiles,
            }

        except asyncio.CancelledError:
            if tg_id:
                mode_label = "CREATE_ALL_PROFILES_PIN" if use_pin else "CREATE_ALL_PROFILES_NO_PIN"
                await log_activity(tg_id, mode_label, email, "CANCELLED", "Dihentikan oleh pengguna.")
            raise

        except Exception as e:
            err_msg = str(e)
            await progress(f"❌ Gagal membuat profil: {err_msg}")
            if tg_id:
                mode_label = "CREATE_ALL_PROFILES_PIN" if use_pin else "CREATE_ALL_PROFILES_NO_PIN"
                await log_activity(tg_id, mode_label, email, "FAILED", err_msg)
            return {"status": "error", "message": f"Gagal membuat profil: {err_msg}"}

        finally:
            for obj, method in [(page, "close"), (context, "close"), (browser, "close"), (pw, "stop")]:
                if obj:
                    try:
                        await getattr(obj, method)()
                    except Exception:
                        pass