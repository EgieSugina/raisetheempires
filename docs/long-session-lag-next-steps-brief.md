# Long-Session Lag — Brief Rekomendasi Lanjutan

> Konteks: game terasa makin lag kalau dimainkan lama. Perbaikan tahap 1 sudah dikerjakan
> (lihat "Sudah Selesai"). Brief ini berisi langkah berikutnya, diurutkan dari dampak terbesar.

---

## Akar Masalah (Ringkas)

Setiap panggilan AMF (`/flashservices/gateway.php`, yaitu setiap aksi pemain) melewati
Flask-Session (`SqlAlchemySessionInterface`). Prosesnya:

1. `SELECT` blob session dari PostgreSQL (seluruh save + backup).
2. Decode msgpack → dict Python.
3. Handler mengubah sebagian kecil data.
4. Encode ulang seluruh save, lalu `UPDATE` blob utuh ke PostgreSQL.

Jadi biaya per aksi **sebanding dengan ukuran save**. Save bertambah besar seiring pemain bermain
(objek world, quest) dan seiring backup bersarang. Di sisi browser, memori WASM Ruffle bertambah
terus dan tidak pernah turun.

Data ukur (save lokal terbesar, `savespack/save.db`):

| Metrik | Nilai |
|---|---|
| Ukuran blob msgpack | 674 KB |
| Ukuran tanpa `backup` | 320 KB (backup = >50% blob) |
| `world.objects` | 1,288 objek / ~414 KB JSON |
| Decode per request (sebelum → sesudah tahap 1) | ~17 ms → 4.7 ms |

## Sudah Selesai (Tahap 1)

- `session_codec.py`: tree walk Python `decode_objects()` hanya dijalankan jika blob berisi
  `BattleContext` (sebelumnya selalu, ~2× biaya decode).
- `save_engine.trim_backup_chain()`: rantai `backup` dibatasi `MAX_BACKUP_DEPTH = 2`. Diterapkan di
  `create_backup()`, `admin_server._backup_save()`, dan saat `initUser` (save lama dipangkas
  otomatis saat login).
- `print()` isi request di `post_gateway` dan emit socket.io debug (`logger.report_*`) dimatikan
  secara default. Bisa dinyalakan via env `VERBOSE_GATEWAY_LOG=1` / `DEBUG_SOCKET_LOGS=1`.

---

## Rekomendasi 1 — Ganti Dev Server Werkzeug di Production (Prioritas Tinggi)

**Masalah:** `empires-server.py` berjalan dengan
`socketio.run(app, ..., allow_unsafe_werkzeug=True)`. Artinya production memakai dev server
Werkzeug: satu proses per pod, thread berebut GIL. Decode/encode save yang berat dari banyak pemain
saling antre.

**Langkah:**
- Tambah `gunicorn` + `gevent` (atau `eventlet`) ke `requirements.txt`. Gunakan versi yang kompatibel
  dengan `flask_socketio==5.5.0` dan Python 3.13 (image `python:3.13-slim`).
- Pisahkan bootstrap di blok `if __name__ == "__main__"` (`init_app`, `db.create_all()`,
  `ensure_account_columns()`, `AssetSkippingSessionInterface`, `ensure_bot_accounts()`) ke fungsi
  `create_app()` / modul `wsgi.py` agar bisa dimuat gunicorn.
- `Dockerfile` CMD →
  `gunicorn -k gevent -w 1 --worker-connections 200 -b 0.0.0.0:5005 wsgi:app`.
  Mulai dengan 1 worker per pod (Flask-SocketIO multi-worker butuh message queue). Skala lewat
  `replicas`, bukan jumlah worker.
- Pastikan `ensure_bot_accounts()` dan `create_all()` aman dijalankan paralel oleh beberapa pod
  (idempotent / lock).

**Risiko:** handler shutdown `signal.signal(...)` dan `threading.Timer` perlu dicek ulang di bawah
gevent (monkey-patching). Uji `/admin/shutdown` lintas pod.

**Verifikasi:** load test singkat (mis. 20 pemain simulasi memanggil `gateway.php` berulang),
bandingkan p95 latency sebelum/sesudah.

## Rekomendasi 2 — Pindahkan Backup Keluar dari Session (Prioritas Tinggi)

**Masalah:** walaupun dibatasi 2 tingkat, `backup` tetap ikut di-load/decode/encode/write di
**setiap** aksi, padahal hanya dipakai oleh Admin/Save Editor untuk restore.

**Langkah:**
- Model baru `SaveBackup(id, session_id, created_at, message, save_version, data LargeBinary)` di
  `auth_engine.py` / `save_engine.py`.
- `create_backup()` dan `admin_server._backup_save()` → `INSERT` ke `save_backups` (data di-encode
  dengan `session_codec.encode_session_dict`), bukan menulis `session["backup"]`.
- Migrasi satu kali: untuk setiap row `sessions`, pindahkan rantai `backup` ke `save_backups` lalu
  hapus key `backup` dari session.
- Admin: daftar backup (`admin_server.py` ~line 317) dan restore membaca dari tabel baru.
  Simpan N backup terakhir per save (mis. 5), hapus yang lebih lama.

**Dampak yang diharapkan:** blob session turun ke ukuran save murni (contoh lokal: 674 KB → ~320 KB,
lebih dari 50% I/O DB per aksi hilang).

## Rekomendasi 3 — Penanganan Memori Ruffle di Browser (Prioritas Menengah)

**Masalah:** memori linear WASM Ruffle hanya bisa bertambah, tidak pernah dikembalikan. Sesi
berjam-jam pasti makin berat di klien. Satu-satunya pemulihan adalah reload.

**Langkah (`templates/ruffle.html`):**
- Turunkan ambang pill "Memori tinggi — Refresh Cepat?" dari `heapMb > 1100` (line ~1050) ke
  sekitar `700`.
- `performance.memory` hanya ada di Chrome. Tambahkan fallback berbasis waktu sesi untuk
  Firefox/Safari (mis. tampilkan saran refresh setelah ~60–90 menit bermain non-stop), tetap bisa
  di-snooze.
- Pertimbangkan default `fps` 24 untuk perangkat dengan `navigator.deviceMemory <= 4`.
- Edukasi pemain (MOTD / drawer): Quality **Low** + **30 FPS** untuk sesi panjang. Refresh aman karena
  progress tersimpan di server.

**Verifikasi:** Chrome DevTools → Memory / Performance monitor selama sesi 30–60 menit. Catat
pertumbuhan JS heap dan FPS sebelum/sesudah.

## Rekomendasi 4 — Ukur Production Sebelum dan Sesudah (Wajib)

Belum ada data production. Kumpulkan sebelum mengerjakan Rekomendasi 1–2 agar dampaknya bisa
dibuktikan.

```bash
# Ukuran blob session terbesar (read-only)
kubectl -n raisetheempires exec deploy/postgres -- psql -U empires raisetheempires \
  -c "select session_id, length(data) from sessions order by 2 desc limit 10"
```

- Blob > 2 MB → hampir pasti karena backup bersarang. Login pemain tersebut sekali, maka tahap 1 akan
  memangkasnya.
- Tambahkan log durasi ringan per `post_gateway` (mis. `X-Response-Time` atau log p95 per menit) agar
  regresi terlihat.
- Pantau `kubectl top pods` untuk CPU/memori `empires-app` selama jam ramai.

---

## Urutan Eksekusi yang Disarankan

1. Rekomendasi 4: ambil baseline production.
2. Deploy tahap 1 (sudah di working tree, belum di-commit).
3. Rekomendasi 2: backup ke tabel terpisah (perubahan data, butuh migrasi + backup DB dulu).
4. Rekomendasi 1: gunicorn + gevent.
5. Rekomendasi 3: tuning Ruffle di klien.
6. Ulangi pengukuran Rekomendasi 4 dan bandingkan.

## Checklist Verifikasi

- [ ] `python -m py_compile` semua file yang diubah.
- [ ] `pytest test/`: tidak ada kegagalan baru (baseline saat ini: 5 test sudah gagal sebelum
      perubahan, yaitu `test_tutorial_response`, `test_init_user`,
      `test_asset_requests_skip_server_side_session`, `test_click_next_state`,
      `test_click_next_state_finish_building`).
- [ ] Round-trip save: decode → encode → decode identik, `BattleContext` tetap utuh.
- [ ] Restore backup dari Admin tetap berfungsi.
- [ ] Uji live: login, bangun, battle, visit bot, dan sesi ≥ 30 menit tanpa lonjakan latency.
