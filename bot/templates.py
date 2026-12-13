# Custom Animated Emoji
EMOJI_FIREWORKS = '🎆'
EMOJI_DISNEY_LOGO = '🔵'
EMOJI_QUESTION = '⁉️'
EMOJI_BOOK = '📖'

TEXT_START = (
    f"{EMOJI_FIREWORKS} <b>SELAMAT DATANG di Disney+ Auto Setup Bot</b>\n\n"
    f"Gunakan bot ini untuk mengelola akun {EMOJI_DISNEY_LOGO} <b>Disney+</b> secara otomatis — "
    "ganti password, kick perangkat, dan sign out semua device dengan cepat & mudah.\n\n"
    f"{EMOJI_QUESTION} <b>Cara pakai?</b>\n"
    "Minta <b>kode akses</b> dari admin, lalu pilih fitur di bawah dan masukkan data sesuai format.\n\n"
    f"{EMOJI_BOOK} <b>MENU UTAMA:</b>\n"
    "Pilih fitur yang ingin digunakan:"
)

TEXT_CHPASS_ONLY = (
    "MODE DIPILIH:\n"
    "🔒 <b>Change Password Only</b>\n\n"
    "✒️ Kirim data dengan format:\n"
    "<code>email|kode_akses</code> — password otomatis\n"
    "<code>email|kode_akses|passwordbaru</code> — password custom\n\n"
    "✅ Contoh:\n"
    "<code>pider@example.com|A3KN7X</code>\n"
    "<code>pider@example.com|A3KN7X|MyPass123</code>"
)

TEXT_CHPASS_SIGNOUT = (
    "MODE DIPILIH:\n"
    "🔒 <b>Change Password + 💻 Signout All Devices</b>\n\n"
    "✒️ Kirim data dengan format:\n"
    "<code>email|kode_akses</code> — password otomatis\n"
    "<code>email|kode_akses|passwordbaru</code> — password custom\n\n"
    "✅ Contoh:\n"
    "<code>pider@example.com|A3KN7X</code>\n"
    "<code>pider@example.com|A3KN7X|MyPass123</code>"
)

TEXT_LOOKUP_KICK = (
    "MODE DIPILIH:\n"
    "🔍 <b>Lookup / 💻 Kick Device</b>\n\n"
    "✒️ Kirim data dengan format:\n"
    "<code>email|password|kode_akses</code>\n\n"
    "✅ Contoh:\n"
    "<code>pider@example.com|P4ssw0rd|A3KN7X</code>"
)

TEXT_AUTO_LOGIN_TV = (
    "MODE DIPILIH:\n"
    "📺 <b>Auto Login TV</b>\n\n"
    "✒️ Kirim data dengan format:\n"
    "<code>email|password|kode_akses|kode_tv</code>\n\n"
    "📺 Kode TV = 8 karakter yang muncul di layar TV\n"
    "(contoh: ABCD1234 atau ABCD-1234)\n\n"
    "✅ Contoh:\n"
    "<code>john@example.com|P4ssw0rd|A3KN7X|ABCD1234</code>"
)

TEXT_CREATE_PROFILES_PIN = (
    "MODE DIPILIH:\n"
    "⚡️ <b>Create All Profiles + 🔑 PIN</b>\n\n"
    "✒️ Kirim data dengan format:\n"
    "<code>email|password|kode_akses</code>\n\n"
    "ℹ️ Semua profil yang ada sekarang akan dihapus &amp; dibersihkan, "
    "lalu dibuat ulang jadi <b>7 profil baru</b> (Profile 0 s/d Profile 6) "
    "dengan <b>PIN acak unik</b> tiap profil. Daftar Profil &amp; PIN dikirim balik.\n\n"
    "✅ Contoh:\n"
    "<code>john@example.com|P4ssw0rd|A3KN7X</code>"
)

TEXT_CREATE_PROFILES_NO_PIN = (
    "MODE DIPILIH:\n"
    "⚡️ <b>Create All Profiles (No PIN)</b>\n\n"
    "✒️ Kirim data dengan format:\n"
    "<code>email|password|kode_akses</code>\n\n"
    "ℹ️ Semua profil yang ada sekarang akan dihapus &amp; dibersihkan, "
    "lalu dibuat ulang jadi <b>6 profil baru</b> (Profile 1 s/d Profile 6) "
    "tanpa PIN (profil utama dibiarkan apa adanya). Lebih cepat karena tidak butuh OTP.\n\n"
    "✅ Contoh:\n"
    "<code>john@example.com|P4ssw0rd|A3KN7X</code>"
)