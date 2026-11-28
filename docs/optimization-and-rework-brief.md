# Browser-Only Optimization, Feature Activation & Admin Service Separation Brief

> Scope: **Tanpa Install Klien** (browser-only Ruffle `0.9.0-nightly.2026.11.28`), backend bug/feature hardening, dan pemisahan layanan Admin (`admin_server.py` / `empires-admin`) dari service gameplay (`empires-server.py` / `empires-app`).

---

## Ringkasan Masalah Saat Ini

1. **Beban Memori & FPS di Browser (Ruffle WASM)**:
   - Island bot saat ini menyalin mentah `Steele-island.json` (`1,401` objek, `314` jalan) dan `TheDevs-island.json` (`1,703` objek), padahal **~93%** isinya adalah dekorasi statis & pepohonan (`bricks_beige`, `Shrub Green`, trees/rocks). Saat player visit/invade bot, Ruffle harus menginstansiasi ribuan display object & bitmap cache sekaligus.
   - `animationCullZoom="0.3"` di `gameSettings_with_fixes.xml` membuat `1,510` animasi tetap berjalan di default zoom `0.5`.
   - `templates/ruffle.html` menumpuk beberapa `backdrop-filter: blur(...)` di atas canvas WebGPU/Canvas 100% viewport, menjalankan loop `requestAnimationFrame` + timer polling terus-menerus, menduplikasi prefetch 13 SWF yang sebagian besar sudah ada di `<postload>`, menempelkan script eksternal Ko-fi CDN, membiarkan elemen MOTD `#loading_game` tetap di DOM, dan mem-poll `/admin/status.json` tiap 10 detik.
2. **Beban DB & Coupling di `empires-app` (Gameplay Pods)**:
   - Setiap polling `GET /admin/status.json`, `GET /chat/messages.json`, dan `GET /friends/list.json` melewati `SqlAlchemySessionInterface` karena path tersebut tidak masuk `ASSET_PATH_PREFIXES`, memicu deserialisasi dan re-write blob session multi-MB ke PostgreSQL secara berkala meski player sedang idle.
   - Endpoint admin (`/admin`, `/admin/users.json`, `/admin/users/<id>/edit|gift`, `/admin/bots*`) menjalankan `get_saves()` (full table scan + decode seluruh row `sessions`) dan dijalankan di pod yang sama dengan AMF gateway (`post_gateway`).
   - `/admin/bots*` belum terlindungi di `ADMIN_EXACT_PATHS`/`ADMIN_PREFIXES`, sementara `/admin/shutdown` masih menggunakan variabel global in-process (`_shutdown_at`, `_shutdown_timer`) yang tidak sinkron antar replica pod.
3. **Bug Kritis & Fitur Game Setengah Aktif**:
   - **Serializer mismatch**: `save_engine.store_session()` dan `bot_engine.ensure_bot_accounts()` memakai `pickle.dumps`/`pickle.loads`, sedangkan `empires-server.py` memakai `MsgSpecSerializer` (`msgspec.msgpack`) untuk `decode_save()`.
   - **`purchase_energy_refill_response()`** mengisi `energy` ke `energyMax` *sebelum* menghitung selisih biaya cash (sehingga selalu gratis 0 cash) dan tidak menyinkronkan `world.resources.energy`.
   - **`apply_consumable_direct_impact()`** (`battle_engine.py:1105,1136`) terbalik memeriksa `if ally:` alih-alih `if not ally:`, plus `live_index.index(targeted_unit)` berisiko `ValueError` jika target sudah mati saat chip damage.
   - **`UserService.initUser`** gagal mengirim response envelope pada `InvalidSaveException` (menggeser index batch AMF AS3), **`buy_item()`** selalu menambah `+1` alih-alih `amount`, **`use_item_response()`** duplikat dengan `dummy_response()` dan rawan `KeyError`, serta banyak `[save] = [...]` tanpa guard (rawan HTTP 500).
   - Puluhan setter & mekanik aman yang langsung memetakan field save/quest (`PVPService.immunityStart/Extend`, `UserService.setTitanName`, `setCurrentCampaign`, `doFavQuest`, `doSeenQuestNotification`, `setTag`, `unlockResource`, `setSurvivalModeToaster`, `WorldService.openDialog`, `startMayhemEvent`, `stopMayhemEvent`, `buyExpansion`, `buyQuestTask`, dll.) masih jatuh ke `dummy_response()` atau belum memotong biaya/memicu progres quest.

---

## Bagian 1 — Perbaikan Bug Kritis & Aktivasi Fitur Aman

### 1.1 Perbaikan Bug Kritis (Zero-Regression Priority)
| Komponen | Lokasi | Perbaikan |
|---|---|---|
| Shared Session Codec | `session_codec.py` (baru), `save_engine.py`, `bot_engine.py`, `empires-server.py` | Satukan `MsgSpecSerializer` patch (`BattleContext` encode/decode) di `session_codec.py`. Gunakan `encode_session_data()` / `decode_session_data()` (dengan fallback `pickle.loads` hanya untuk migrasi baca legacy) di `store_session()`, `bot_engine.py`, `empires-server.py`, dan `admin_server.py`. |
| Energy Refill | `empires-server.py` (`purchase_energy_refill_response`) | Hitung cost sebelum mengisi `energy = energyMax`, validasi/potong `cash`, dan sinkronkan `world["resources"]["energy"]`. |
| Consumable Kill Sync | `battle_engine.py` (`apply_consumable_direct_impact`) | Balik kondisi `if not ally:` agar kill reward & quest `battleKill` hanya diberikan saat unit musuh terbunuh; lindungi `live_index` jika target sudah 0 strength. |
| AMF Batch & Shop | `empires-server.py` (`post_gateway`, `buy_item`, `buy_items_response`, `use_item_response`) | Kembalikan error/fallback envelope valid pada `InvalidSaveException` di `initUser`; perbaiki `buy_item` memakai `amount`; pertahankan `meta` di `buy_items_response`; hapus route duplikat `UserService.useItem` (line 2059) & tambah guard eksistensi + cleanup key 0. |
| 500 Guards & Suspension | `empires-server.py`, `battle_engine.py`, `quest_engine.py`, `game_settings.py` | Ganti `[save] = [...]` unchecked dengan helper aman (kembalikan `None`/error ringan tanpa HTTP 500); guard `KeyError`/`IndexError` di `unlock_expansion`, `matches_requirement`, `assign_consumable_response`, `ai_best_attack`; cek `acc.is_suspended` di `post_gateway`. |

### 1.2 Aktivasi Fitur Game Aman (Tanpa Risiko SWF Desync)
- **`PVPService.immunityStart` & `PVPService.immunityExtend`**: Aktifkan pencatatan `world["pvp"]["immunity"]` sesuai durasi/tipe paket, potong biaya cash/resource bila tersedia, dan panggil `quest_engine.progress_action("startImmunity")`. Sudah dibaca langsung oleh `bot_engine._has_active_immunity()`.
- **Persistent State Setters (`UserService`)**: Aktifkan `setTitanName`, `setCurrentCampaign`, `doFavQuest` (`starredQuests`), `doSeenQuestNotification` (`seenQuests`), `setTag` (`tags`), `setCommandoAnimationDone`, `setEnergiserAnimationDone`, `setSurvivalModeToaster`, dan `unlockResource`.
- **World & Quest Hooks (`WorldService`, `quest_engine.py`, `state_machine.py`)**:
  - Aktifkan `WorldService.startMayhemEvent` & perbaiki `stopMayhemEvent` agar mengupdate `player["m_mayhemEvents"]`.
  - Hubungkan `WorldService.openDialog` serta aksi `clear` & `move` di `perform_world_response` ke `quest_engine.progress_action(...)`.
  - Tambahkan refund coin pada `WorldService.sell` dan `sellRoad`, dukung ore keys (`aluminum`, `copper`, `gold`, `iron`, `uranium`) di `quest_engine.do_rewards` & `state_machine.do_costs`, serta hitung player saves di `quest_engine.prepopulate_task` (`neighborsAdded`).
- **Fitur Social/Legacy/Complex (`dummy_response()` yang sengaja dipertahankan sementara)**:
  - Endpoint Zynga/FB telemetry (`ZlingshotService`, `DataServicesService.getPromoData`, `WatchToEarn`, `CrossPromoService`, dll.) tetap stubbed aman.
  - Endpoint multipemain kompleks tanpa skema AMF terverifikasi (`ClansService.*`, `DeathMatchService.*`, `DominationModeService.*`) dicatat jelas statusnya di dokumentasi agar tidak memicu AS3 crash.

---

## Bagian 2 — Optimasi Performa Browser-Only ("Tanpa Install Klien")

1. **Streamlined High-Density Bot Islands (`bot_engine.py`, bump `bot_layout_v4`)**:
   - Gunakan struktur padat bertema endgame (~50–75 bangunan militer, Surveillance/Defense Towers, Research Labs, Energy/Resource hubs, serta puluhan unit darat, udara, dan laut tier tertinggi) dengan **seluruh ekspansi terbuka (`FULL_EXPANSIONS`) dan 0 objek dekoratif/batu/pohon/jalan pengisi**.
   - Memangkas jumlah objek island bot dari **1,401–1,703 objek** menjadi **~70 objek** (~95% pengurangan payload & display-list Ruffle), menghilangkan lag/memory spike saat visit/invade bot tanpa mengurangi tingkat ancaman endgame.
   - Optimasi lookup item di `game_settings.py`: bangun indeks dict `O(1)` (`_ITEMS_BY_NAME`, `_ITEMS_BY_CODE`) saat startup menggantikan linear scan berulang atas 3,995 item.
2. **Tuning Engine XML (`assets/29oct2012/gameSettings_with_fixes.xml`)**:
   - Naikkan `animationCullZoom` dari `"0.3"` menjadi `"0.55"` sehingga animasi sprite idle tidak dirender terus-menerus pada zoom default (`0.5`), dan langsung aktif kembali saat pemain zoom-in (`1.0`).
3. **SWF Serving & Read-Only Session Optimization (`empires-server.py`)**:
   - Tambah endpoint player HUD ringan **`GET /api/status.json`** di `empires-app` (tanpa `count_sessions()`, tanpa `get_saves()`, cukup membaca session aktif + cache singkat `ServerControl.shutdown_at` dari PostgreSQL).
   - Lewatkan read-only endpoints (`GET /api/status.json`, `GET /chat/messages.json`, `GET /friends/list.json`, `GET /tickets/mine.json`) pada `AssetSkippingSessionInterface.save_session()` agar Flask-Session **tidak menulis ulang blob session multi-MB ke DB setiap beberapa detik** saat player bermain/idle.
   - Tambahkan dukungan header `ETag` / `304 Not Modified` untuk `/files/.../ZGame.*.swf` yang di-patch oleh `swf_patch.py` dan batasi ukuran cache `_patched_swf_cache`.
4. **Ruffle HTML & JS Cleanup (`templates/ruffle.html`, `templates/js/empires.js`, `templates/js/flash.js`)**:
   - Hapus `backdrop-filter: blur(...)` dari overlay (`#drawer`, `#drawer-backdrop`, `#ticket-modal`, `#friends-modal`, `#loading_card`) dan beri `visibility: hidden` saat drawer tertutup agar browser tidak memaksa offscreen compositor pass di atas WebGPU/Canvas.
   - Tambahkan opsi **20 FPS** dan **24 FPS** pada `#fps-toggle` untuk perangkat low-end, selain `30 / 60 / 120`.
   - Hapus prefetcher duplikat 13 SWF di `ruffle.html` (yang memicu lonjakan memori awal padahal `<postload>` sudah memuat aset inti) dan hapus script eksternal `ko-fi.com`.
   - Hapus node `#loading_game` dari DOM saat `inner_onGameLoaded()` dipanggil (membebaskan memori gambar MOTD), serta hilangkan pesan palsu `'Flash is not enabled.'` di `flash.js`.
   - Ubah polling HUD dari `/admin/status.json` ke `/api/status.json`, lazy-load `/friends/list.json` hanya saat modal Friends dibuka, gunakan incremental diff (`since_id`) di chat alih-alih reset `innerHTML`, dan ganti `requestAnimationFrame` permanen dengan sampling periodik ringan setiap 4 detik.

---

## Bagian 3 — Pemisahan Service Admin (`empires-admin`) & Rework UI

### 3.1 Pemisahan Service & Kubernetes Topology
- **Service Gameplay (`empires-app`, port `5005`)**:
  - Fokus penuh melayani `/` (`ruffle.html`), asset & SWF, `/flashservices/gateway.php` (AMF), auth/login, chat/friends/tickets player, `/api/status.json`, dan `/healthz`.
  - Seluruh route berat yang melakukan `get_saves()` full-table scan untuk UI admin (`/admin`, `/admin/users*`, `/admin/bots*`, `/admin/tickets*`, `/admin/drop-gift`, `/admin/shutdown*`) dipindahkan ke `admin_server.py`.
  - Untuk backward-compatibility jika trafik eksternal tetap masuk ke `empires-app`, sediakan opsi env `ADMIN_SERVICE_URL` sebagai fallback proxy tipis atau pisahkan langsung via `HTTPRoute` di `infra/k8s/deployment.yaml` (`PathPrefix: /admin` dan `/save-editor` -> `empires-admin:80`).
- **Service Admin (`admin_server.py` -> Deployment `empires-admin`, port `5006`)**:
  - Berjalan sebagai pod terpisah (resource terisolasi: `150m` CPU / `512Mi` RAM), terhubung ke PostgreSQL yang sama (`DATABASE_URL`), memakai `session_codec.py` dan `SECRET_KEY` yang identik.
  - **Perlindungan menyeluruh**: Semua route `/admin*` dan debug tools terlindungi role `admin` (termasuk `/admin/bots*` yang sebelumnya lolos).
  - **Koordinasi Shutdown & Config Lintas-Pod (`ServerControl` DB model)**:
    - `admin_server.py` menulis `shutdown_at` ke tabel `server_control` di PostgreSQL.
    - `empires-app` membaca `server_control` secara berkala (cache 2–3 detik per worker) untuk menampilkan banner countdown ke seluruh pemain melalui `/api/status.json` dan mengeksekusi graceful stop saat waktunya habis.

### 3.2 Rework Console Admin (`templates/admin.html`)
Mendesain ulang halaman admin menjadi panel operasional modern berbasis tab (cepat, jelas, bebas cluttered forms):
1. **Overview & Server Control**: Kartu metrik cepat (Total Accounts, Saved Sessions, Open Tickets, Active Bots, Shutdown Timer), status koneksi `empires-app` & database, kontrol Shutdown terjadwal + Cancel.
2. **Players & Save Manager**: Tabel pemain dengan pencarian live (`username`, `island_name`, `uid`), pagination, status (Admin/Player/Suspended), level/cash/coins/resources/energy, serta modal/drawer Edit Save (termasuk opsi quick cash/resources/level/reset island/password), Quick Gift, Suspend/Role toggle, dan Delete.
3. **Aggressive Bots Console**: Status 5 bot endgame (`bot_viper`, `bot_kodiak`, `bot_valkyrie`, `bot_obsidian`, `bot_hydra`), toggle Enable/Disable, tombol Trigger Invasion Wave + tampilkan layout version (`bot_layout_v4`).
4. **Gift Drops & Broadcast**: Form pembuatan Gift Drop ke global chat & pengumuman sistem.
5. **Support Tickets**: Filter status (`All` / `Open` / `Replied`), baca detail tiket & balas langsung.
6. **Runtime Log & Diagnostics**: Log audit aksi admin real-time, tautan kembali ke game (`/`) dan Save Editor (`/save-editor`).

---

## Checklist Verifikasi Sebelum Deploy
- [ ] `python -m py_compile` lulus pada semua file Python baru & modifikasi.
- [ ] Uji unit & integrasi (`.venv/bin/python`) untuk `session_codec.py`, `battle_engine.py`, `quest_engine.py`, `bot_engine.py`, endpoint gameplay `empires-server.py`, dan endpoint admin `admin_server.py`.
- [ ] `node --check` / syntax validation untuk seluruh JS inline & eksternal (`empires.js`, `flash.js`, `session.js`).
- [ ] Build image `raisetheempires:prod`, import ke `transcode-1`, apply `infra/k8s/deployment.yaml`, verifikasi seluruh pod `empires-app`, `empires-admin`, `postgres`, `cloudflared` sehat, dan uji live HTTP ke `https://empireandallies.tsukimi.my/` & `/admin`.
