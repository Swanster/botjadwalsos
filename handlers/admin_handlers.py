# handlers/admin_handlers.py (Versi dengan /statistik)

import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
import io
import csv
import time
from datetime import date, datetime
from collections import defaultdict

from config import ADMIN_ID, GROUP_CHAT_ID, ALLOWED_TOPIC_ID
from core.database import (
    GROUP_NAMES, ACTIVE_GROUP_NAMES, GROUP_LABELS, normalize_group_name,
    get_bulan_dibuka, get_bulan_dibuka_list, buka_bulan_baru, format_tanggal_indonesia, 
    get_jadwal_for_month, tutup_bulan_aktif, get_user_group, 
    get_user_by_telegram_username, set_user_group, get_all_months_status,
    get_all_registered_users, today_wita, get_monthly_limit_for_group, get_daily_limit,
    get_all_users_in_group, get_user_jadwal_for_month
)
from core.google_sheets import get_google_sheets_client, sync_jadwal_to_sheets
from core.telegram_text import escape_markdown

NAMA_BULAN = {
    1: 'Januari', 2: 'Februari', 3: 'Maret', 4: 'April', 5: 'Mei', 6: 'Juni',
    7: 'Juli', 8: 'Agustus', 9: 'September', 10: 'Oktober', 11: 'November', 12: 'Desember'
}
HARI_MAP_ID = {0: 'Senin', 1: 'Selasa', 2: 'Rabu', 3: 'Kamis', 4: 'Jumat', 5: 'Sabtu', 6: 'Minggu'}
EMOJI_HARI = {'Senin':'🌞','Selasa':'📘','Rabu':'📗','Kamis':'📙','Jumat':'📕','Sabtu':'🎉','Minggu':'🛌'}

def register_admin_handlers(bot: telebot.TeleBot):

    def admin_only_private(message):
        if message.from_user.id != ADMIN_ID:
            if message.chat.type == 'private':
                bot.reply_to(message, "❌ Perintah ini hanya untuk Admin.")
            return False
        if message.chat.type != 'private':
            return False
        return True

    def blast_jadwal_dibuka_to_members(tahun, bulan):
        nama_bulan_full = NAMA_BULAN[bulan]
        pesan = (
            f"📢 *Jadwal Standby Dibuka*\n\n"
            f"Periode pengisian jadwal standby untuk bulan *{nama_bulan_full} {tahun}* sudah dibuka.\n\n"
            f"Silakan isi jadwal melalui perintah /start.\n\n"
            f"📌 *Catatan aturan jadwal:*\n"
            f"- Infra Delivery wajib memilih tepat 1 jadwal per bulan saat menyimpan melalui /start.\n"
            f"- Infra Operation mengikuti maksimal hari/bulan yang diatur Admin (default 5).\n"
            f"- MONITORING mengikuti maksimal hari/bulan pada Settings.\n"
            f"- Setiap orang maksimal 1 Sabtu dan 1 Minggu setiap bulan.\n"
            f"- Tukar jadwal harus tipe hari yang sama."
        )
        success_count = 0
        failed_users = []

        for user in get_all_registered_users():
            try:
                bot.send_message(user['user_id'], pesan, parse_mode='Markdown')
                success_count += 1
            except Exception as exc:
                if '429' in str(exc):
                    # Rate limit Telegram: tunggu lalu coba sekali lagi sebelum menyerah.
                    time.sleep(1)
                    try:
                        bot.send_message(user['user_id'], pesan, parse_mode='Markdown')
                        success_count += 1
                        continue
                    except Exception:
                        pass
                username = user.get('telegram_username') or str(user['user_id'])
                failed_users.append(username)
            time.sleep(0.05)

        return success_count, failed_users
    
    @bot.message_handler(commands=['buka_jadwal_bulan'])
    def handle_buka_jadwal_bulan(message):
        # ... (fungsi ini tidak berubah)
        if not admin_only_private(message):
            return

        parts = message.text.split()
        try:
            if len(parts) == 3:
                bulan = int(parts[1]); tahun = int(parts[2])
                if not (1 <= bulan <= 12 and tahun > 2020): raise ValueError("Bulan atau tahun tidak valid.")
            elif len(parts) == 1:
                hari_ini = today_wita(); bulan = hari_ini.month; tahun = hari_ini.year
            else: raise ValueError("Format perintah salah.")
        except (ValueError, IndexError):
            bot.reply_to(message, "Format perintah salah.\nGunakan: `/buka_jadwal_bulan` (untuk bulan ini) atau `/buka_jadwal_bulan <bulan> <tahun>`")
            return

        id_bulan_baru = buka_bulan_baru(tahun, bulan)
        if id_bulan_baru == 'MAX_OPEN':
            bulan_terbuka = get_bulan_dibuka_list()
            daftar_bulan = ', '.join(f"{NAMA_BULAN[b['bulan']]} {b['tahun']}" for b in bulan_terbuka)
            bot.reply_to(message, f"⚠️ Maksimal 2 bulan jadwal bisa dibuka bersamaan.\nSaat ini terbuka: {daftar_bulan}.\nTutup salah satu dulu dengan `/tutup_jadwal_bulan <bulan> <tahun>`.", parse_mode='Markdown')
            return
        if id_bulan_baru is None:
            bot.reply_to(message, f"❌ Gagal. Jadwal untuk bulan {NAMA_BULAN[bulan]} {tahun} sepertinya sudah ada di database.")
            return

        nama_bulan_full = NAMA_BULAN[bulan]
        pesan_pengumuman = (f"📢 *Pengumuman Jadwal Bulanan*\n\nPeriode pengisian jadwal standby untuk bulan *{nama_bulan_full} {tahun}* telah dibuka!\n\nSilakan anggota tim untuk mulai mengisi jadwal dengan mengirim perintah /start.")
        try:
            bot.send_message(chat_id=GROUP_CHAT_ID, text=pesan_pengumuman, parse_mode='Markdown', message_thread_id=ALLOWED_TOPIC_ID)
            success_count, failed_users = blast_jadwal_dibuka_to_members(tahun, bulan)
            reply_text = (
                f"✅ Berhasil! Pengumuman untuk jadwal bulan {nama_bulan_full} {tahun} telah dikirim ke grup.\n\n"
                f"📨 Blast DM member: {success_count} terkirim"
            )
            if failed_users:
                failed_preview = ', '.join(f"@{escape_markdown(username)}" for username in failed_users[:10])
                if len(failed_users) > 10:
                    failed_preview += f", dan {len(failed_users) - 10} lainnya"
                reply_text += f"\n⚠️ Gagal DM: {failed_preview}"
            bot.reply_to(message, reply_text)
        except Exception as e:
            bot.reply_to(message, f"Terjadi kesalahan saat mengirim pengumuman: {e}")
            
    # --- PERINTAH BARU UNTUK MENUTUP JADWAL ---
    @bot.message_handler(commands=['tutup_jadwal_bulan'])
    def handle_tutup_jadwal_bulan(message):
        if not admin_only_private(message):
            return
        
        bulan_terbuka_list = get_bulan_dibuka_list()
        if not bulan_terbuka_list:
            bot.reply_to(message, "Tidak ada jadwal bulan yang sedang dibuka saat ini.")
            return

        parts = message.text.split()
        if len(parts) == 3:
            try:
                bulan = int(parts[1]); tahun = int(parts[2])
                if not (1 <= bulan <= 12 and tahun > 2020): raise ValueError("Bulan atau tahun tidak valid.")
            except (ValueError, IndexError):
                bot.reply_to(message, "Format salah.\nGunakan: `/tutup_jadwal_bulan <bulan> <tahun>`", parse_mode='Markdown')
                return
        elif len(bulan_terbuka_list) == 1:
            tahun, bulan = bulan_terbuka_list[0]['tahun'], bulan_terbuka_list[0]['bulan']
        else:
            daftar_bulan = '\n'.join(f"- {NAMA_BULAN[b['bulan']]} {b['tahun']}" for b in bulan_terbuka_list)
            bot.reply_to(message, f"Ada lebih dari 1 bulan yang terbuka:\n{daftar_bulan}\n\nGunakan: `/tutup_jadwal_bulan <bulan> <tahun>`", parse_mode='Markdown')
            return
        
        # Panggil fungsi database untuk menutup bulan
        baris_diubah = tutup_bulan_aktif(tahun, bulan)
        
        if baris_diubah > 0:
            nama_bulan_full = NAMA_BULAN[bulan]
            bot.reply_to(message, f"✅ Berhasil. Jadwal untuk bulan *{nama_bulan_full} {tahun}* telah ditutup dan tidak bisa diisi lagi.", parse_mode='Markdown')
        else:
            bot.reply_to(message, "Gagal menutup jadwal. Mohon periksa log.")
            

    # --- FUNGSI BARU: /statistik ---
    @bot.message_handler(commands=['statistik'])
    def handle_statistik(message):
        if not admin_only_private(message):
            return
            
        months = get_all_months_status()
        
        # Selalu sertakan bulan sekarang jika belum ada
        today = today_wita()
        if not any(m['tahun'] == today.year and m['bulan'] == today.month for m in months):
            months.insert(0, {'tahun': today.year, 'bulan': today.month, 'status': 'CURRENT'})
        months = months[:2]
            
        if not months:
            send_statistik_for_month(bot, message.chat.id, today.year, today.month, message.message_thread_id)
            return

        if len(months) == 1:
            m = months[0]
            send_statistik_for_month(bot, message.chat.id, m['tahun'], m['bulan'], message.message_thread_id)
            return

        # Tampilkan pilihan bulan
        markup = InlineKeyboardMarkup()
        for m in months:
            nama_bulan_full = NAMA_BULAN[m['bulan']]
            label = f"{nama_bulan_full} {m['tahun']}"
            if m.get('status') == 'DIBUKA': label += " (OPEN)"
            markup.add(InlineKeyboardButton(label, callback_data=f"stats_{m['tahun']}_{m['bulan']}"))
        
        bot.send_message(message.chat.id, "📊 Pilih bulan untuk melihat statistik:", reply_markup=markup, message_thread_id=message.message_thread_id)

    @bot.callback_query_handler(func=lambda call: call.data.startswith('stats_'))
    def handle_stats_callback(call):
        if call.from_user.id != ADMIN_ID:
            bot.answer_callback_query(call.id, "❌ Hanya untuk Admin.", show_alert=True)
            return
            
        parts = call.data.split('_')
        tahun, bulan = int(parts[1]), int(parts[2])
        
        # Hapus pesan keyboard
        try:
            bot.delete_message(call.message.chat.id, call.message.message_id)
        except:
            pass
            
        send_statistik_for_month(bot, call.message.chat.id, tahun, bulan, call.message.message_thread_id)
        bot.answer_callback_query(call.id)

    def send_statistik_for_month(bot, chat_id, tahun, bulan, thread_id=None):
        jadwal_bulan = get_jadwal_for_month(tahun, bulan)
        
        if not jadwal_bulan:
            bot.send_message(chat_id, f"Belum ada data jadwal untuk bulan {NAMA_BULAN[bulan]} {tahun} untuk ditampilkan.", message_thread_id=thread_id)
            return
            
        # Proses data untuk statistik
        rekap_user = defaultdict(int)
        rekap_hari = defaultdict(int)
        
        for jadwal in jadwal_bulan:
            rekap_user[jadwal['username']] += 1
            tgl_obj = datetime.strptime(jadwal['tanggal'], '%Y-%m-%d').date()
            nama_hari = HARI_MAP_ID[tgl_obj.weekday()]
            rekap_hari[nama_hari] += 1
            
        # Urutkan rekap user dari yang paling banyak
        sorted_rekap_user = sorted(rekap_user.items(), key=lambda item: item[1], reverse=True)
        
        # Buat pesan balasan
        pesan = f"📈 *Statistik Jadwal Bulan {NAMA_BULAN[bulan]} {tahun}*\n\n"
        
        pesan += "👤 *Rekap per Pengguna:*\n"
        for nama, jumlah in sorted_rekap_user:
            pesan += f"- {escape_markdown(nama)}: *{jumlah}* kali\n"
            
        pesan += "\n🗓️ *Rekap per Hari:*\n"
        for hari in HARI_MAP_ID.values(): # Loop sesuai urutan Senin-Minggu
            emoji = EMOJI_HARI.get(hari, '•')
            jumlah = rekap_hari.get(hari, 0)
            pesan += f"{emoji} {hari}: *{jumlah}* kali terisi\n"

        bot.send_message(chat_id, pesan, parse_mode='Markdown', message_thread_id=thread_id)
        
    @bot.message_handler(commands=['upload_grup_csv'])
    def handle_upload_csv(message):
        if not admin_only_private(message):
            return
        
        # Minta admin untuk mengirim file
        msg = bot.reply_to(message, "Silakan kirim file `.csv` Anda.\n\n"
                                    "Format kolom harus: `user_id,username,telegram_username,group_name`\n"
                                    "Contoh: `123456,Budi,budisan,INFRA_OPERATION` atau `789012,Susi,susian,INFRA_DELIVERY`\n"
                                    "Catatan: Nilai legacy `INFRA` tetap diterima dan dipetakan ke Infra Operation.")
        bot.register_next_step_handler(msg, process_csv_file)

    def process_csv_file(message):
        if not admin_only_private(message):
            return

        # Cek apakah pesan berisi dokumen dan tipenya adalah csv
        if not message.document or not message.document.file_name.endswith('.csv'):
            bot.reply_to(message, "❌ File tidak valid. Harap kirim file dengan ekstensi `.csv`.")
            return

        try:
            file_info = bot.get_file(message.document.file_id)
            downloaded_file = bot.download_file(file_info.file_path)

            # Decode file dari bytes ke string
            file_content = downloaded_file.decode('utf-8')
            csv_file = io.StringIO(file_content)
            
            # Baca CSV, lewati header
            reader = csv.reader(csv_file)
            next(reader, None) # Lewati baris header
            
            sukses_count = 0
            gagal_count = 0
            
            for row in reader:
                try:
                    # Pastikan format baris benar
                    user_id = int(row[0].strip())
                    username = row[1].strip()
                    telegram_username = row[2].strip().lstrip('@')
                    group_name = normalize_group_name(row[3])
                    
                    if group_name not in ACTIVE_GROUP_NAMES:
                        raise ValueError(f"Grup tidak valid: {group_name}")

                    # Simpan ke database
                    set_user_group(user_id, username, telegram_username, group_name)
                    sukses_count += 1
                except (ValueError, IndexError) as e:
                    print(f"Gagal memproses baris CSV: {row} - Error: {e}")
                    gagal_count += 1
            
            bot.reply_to(message, f"✅ Proses selesai.\n"
                                  f"Berhasil mengimpor: *{sukses_count}* pengguna.\n"
                                  f"Gagal: *{gagal_count}* baris.", parse_mode='Markdown')

        except Exception as e:
            bot.reply_to(message, f"Terjadi error saat memproses file: {e}")

    # =============================================================================
    # COMMAND BARU: /ringkasan_kuota dan /tanggal_penuh
    # =============================================================================
    @bot.message_handler(commands=['ringkasan_kuota'])
    def handle_ringkasan_kuota(message):
        if not admin_only_private(message):
            return

        parts = message.text.split()
        try:
            if len(parts) == 3:
                bulan = int(parts[1]); tahun = int(parts[2])
                if not (1 <= bulan <= 12 and tahun > 2020): raise ValueError
            else:
                hari_ini = today_wita(); bulan = hari_ini.month; tahun = hari_ini.year
        except (ValueError, IndexError):
            bot.reply_to(message, "Format: `/ringkasan_kuota <bulan> <tahun>` atau `/ringkasan_kuota`", parse_mode='Markdown')
            return

        lines = [f"📊 *Ringkasan Kuota — {NAMA_BULAN[bulan]} {tahun}*", ""]
        for group_name in GROUP_NAMES:
            label = GROUP_LABELS.get(group_name, group_name)
            target = get_monthly_limit_for_group(group_name)
            users = get_all_users_in_group(group_name)
            if not users:
                continue
            lines.append(f"*{label}* (target {target} hari/user)")
            for user in users:
                total = len(get_user_jadwal_for_month(user['user_id'], tahun, bulan))
                lines.append(f"- {escape_markdown(user['username'])}: {total}/{target}")
            lines.append("")

        bot.reply_to(message, "\n".join(lines).strip(), parse_mode='Markdown')

    @bot.message_handler(commands=['tanggal_penuh'])
    def handle_tanggal_penuh(message):
        if not admin_only_private(message):
            return

        parts = message.text.split()
        try:
            if len(parts) == 3:
                bulan = int(parts[1]); tahun = int(parts[2])
                if not (1 <= bulan <= 12 and tahun > 2020): raise ValueError
            else:
                hari_ini = today_wita(); bulan = hari_ini.month; tahun = hari_ini.year
        except (ValueError, IndexError):
            bot.reply_to(message, "Format: `/tanggal_penuh <bulan> <tahun>` atau `/tanggal_penuh`", parse_mode='Markdown')
            return

        jadwal_bulan = get_jadwal_for_month(tahun, bulan)
        counts = defaultdict(int)
        for jadwal in jadwal_bulan:
            tanggal = (jadwal or {}).get("tanggal")
            if tanggal:
                counts[tanggal] += 1

        full_dates = sorted(
            tanggal for tanggal, jumlah in counts.items()
            if jumlah >= get_daily_limit(tanggal, 1)
        )

        if not full_dates:
            bot.reply_to(message, f"Tidak ada tanggal penuh pada {NAMA_BULAN[bulan]} {tahun}.")
            return

        lines = [f"🗓️ *Tanggal penuh — {NAMA_BULAN[bulan]} {tahun}*", ""]
        for tanggal in full_dates:
            lines.append(f"- {format_tanggal_indonesia(datetime.strptime(tanggal, '%Y-%m-%d').date())}")
        bot.reply_to(message, "\n".join(lines), parse_mode='Markdown')

    # =============================================================================
    # COMMAND BARU: /export - Sync manual ke Google Sheets
    # =============================================================================
    @bot.message_handler(commands=['export'])
    def handle_export(message):
        """Command untuk manual sync data ke Google Sheets."""
        if not admin_only_private(message):
            return

        client = get_google_sheets_client()

        if not client.is_enabled():
            bot.reply_to(
                message,
                "⚠️ *Google Sheets sync belum aktif!*\n\n"
                "Silakan setup terlebih dahulu:\n"
                "1. Upload file `google_credentials.json`\n"
                "2. Isi `GOOGLE_SHEET_ID` di config.py\n"
                "3. Set `GOOGLE_SHEET_SYNC_ENABLED = True`\n\n"
                "Lihat panduan: `GOOGLE_SHEETS_SETUP.md`",
                parse_mode='Markdown'
            )
            return

        try:
            # Sync semua jadwal (bulan ini)
            today = today_wita()
            jadwal_data = get_jadwal_for_month(today.year, today.month)

            count_jadwal = 0
            for j in jadwal_data:
                date_obj = datetime.strptime(j['tanggal'], '%Y-%m-%d')
                hari_map = {0: 'Senin', 1: 'Selasa', 2: 'Rabu', 3: 'Kamis', 4: 'Jumat', 5: 'Sabtu', 6: 'Minggu'}
                hari = hari_map[date_obj.weekday()]

                sync_jadwal_to_sheets(
                    tanggal=j['tanggal'],
                    hari=hari,
                    username=j.get('telegram_username') or j.get('username'),
                    group=j.get('group_name') or 'UNKNOWN'
                )
                count_jadwal += 1

            bot.reply_to(
                message,
                f"✅ *Export ke Google Sheets Berhasil!*\n\n"
                f"📊 Data yang disinkronkan:\n"
                f"• {count_jadwal} jadwal bulan ini\n\n"
                f"Buka Google Sheets: {client.get_sheet_url()}",
                parse_mode='Markdown'
            )

        except Exception as e:
            bot.reply_to(message, f"❌ Error saat export: {e}")
