# Laporan Akhir Tahap 4 — Code Visuals, Centralized Timeline & Final QC

Dokumen ini menutup Tahap 4 sekaligus *Final Integration Acceptance*. Semua angka di
bawah berasal dari eksekusi nyata di workspace ini (Python 3.12.3, FFmpeg 7.0.2), bukan
estimasi.

## 1. Ringkasan

Tahap 4 menambahkan satu lapisan produksi di antara *footage discovery* dan
*rendering*: adegan yang tidak mendapat footage asli yang lolos verifikasi kini
mendapat visual informatif yang dibuat kode, terdokumentasi, dan diberi penanda
"illustrative". Seluruh elemen produksi (footage, visual kode, VO, subtitle, musik,
SFX, transisi, durasi scene) diproyeksikan ke satu `timeline.json`, dan QC akhir
menghasilkan contact sheet + ringkasan mesin yang bisa diperiksa manusia.

Prinsip yang dijaga:

- Footage asli yang tersedia dan lolos verifikasi **tidak** diganti animasi.
- Visual kode tidak pernah dipresentasikan sebagai rekaman arsip.
- Verifikasi visual dan gerbang lisensi tetap berjalan; tidak ada env var yang
  melewatinya.
- Rendering deterministik: input identik → frame identik, tanpa state antar-frame.

## 2. Arsitektur sebelum dan sesudah

### Sebelum (akhir Tahap 3)

```
script → plan → footage discovery + lisensi + verifikasi visual
       → VO + subtitle + musik + SFX
       → render tiap scene → concat → QC (durasi, CTA, frame hitam, loudness)
```

Adegan tanpa footage yang lolos verifikasi menghentikan seluruh stage
(`Scene N could not obtain verified relevant footage`), dan tidak ada representasi
terpusat atas seluruh elemen waktu, sehingga retime satu scene hanya bisa diperiksa
secara manual.

### Sesudah (Tahap 4)

```
script → plan → footage discovery + lisensi + verifikasi visual
       → (scene tanpa footage: visual_status="unavailable")
       → visual_fallback: klasifikasi kebutuhan → skor tipe visual (prioritas 1–5)
       → code_visuals: spesifikasi + dokumentasi + disclosure
       → VO + subtitle + musik + SFX
       → render footage / render kode (Pillow RGB → FFmpeg libx264)
       → timeline.json (video, code_visual, vo, subtitles, music, sfx, transitions)
       → QC: contact sheet + key frames + decode/silence/container/timeline checks
       → documentary.mp4 + qc_report.json + visual_plan.json
```

Lapisan baru:

| Modul | Tanggung jawab |
| --- | --- |
| `code_visuals.py` | 9 komponen visual deterministik, rasterisasi Pillow, encode FFmpeg, dokumentasi, contact sheet, `COMPONENT_VERSION` |
| `visual_fallback.py` | Klasifikasi kebutuhan visual, skor prioritas 1–5, pembuatan spesifikasi, dokumentasi, ringkasan rencana |
| `timeline.py` | Timeline terpusat, retime per scene, resync, validasi, simpan/muat JSON |
| `qc.py` (diperluas) | Contact sheet periodik + frame aksi, decode check, analisis silence, container/metadata, konsistensi timeline, gerbang disclosure |
| `main.py` (diperluas) | `render_code_visual_scene`, isolasi scene gagal, integrasi fallback & timeline, guard `ensure_every_scene_has_a_visual_source` |

## 3. Daftar file yang berubah

Baru:

- `code_visuals.py` (1.344 baris)
- `visual_fallback.py` (626 baris)
- `timeline.py` (440 baris)
- `test_mm8_code_visuals.py` (274 baris, 20 test)
- `test_mm8_timeline.py` (273 baris, 18 test)
- `test_mm8_final_qc.py` (213 baris, 13 test)
- `test_mm8_recovery.py` (178 baris, 9 test)
- `TAHAP4_FINAL_REPORT.md`

Diubah:

- `main.py` (+184 baris): konfigurasi baru, isolasi scene gagal, `ensure_every_scene_has_a_visual_source`, `render_code_visual_scene`, integrasi fallback/timeline/QC, alasan kegagalan scene menyertakan penolakan lisensi.
- `qc.py` (+432 baris): 12 pemeriksaan baru, contact sheet, key frame sheet, decode/silence/container, `qc_version: "tahap4"`.
- `script_cta.py`: CTA Indonesia (`ikuti`, `komentar`) kini dikenali; sebelumnya produksi berbahasa Indonesia selalu gagal di gerbang CTA.
- `tools/local_e2e.py`: `E2E_CODE_VISUAL_SCENES`, `timeline.json`, QC dengan timeline/fps, fixture berisi CTA.
- `requirements.txt`: `Pillow>=10.0.0`.
- `.github/workflows/render.yml`: daftar `required` mencakup tiga modul baru.
- `README.md`: bagian "MM8 Tahap 4".
- `test_mm5_adaptive_crop.py`, `test_mm7_production_reliability.py`: kontrak *fail-closed* lama dipatok eksplisit dengan `ENABLE_CODE_VISUALS=False`, plus test isolasi scene baru.

## 4. Fitur baru dan perbaikan

1. **Sembilan komponen visual** yang menerima data terstruktur, parameter, dan durasi:
   `timeline`, `map`, `mechanism`, `explainer`, `stat_chart`, `before_after`,
   `infographic`, `simulation`, `process`.
2. **Prioritas fallback** 1 footage asli → 2 arsip/dokumentasi → 3 visualisasi data →
   4 animasi explainer → 5 rekonstruksi berlabel. Tier ≥ 3 selalu
   `illustrative=True` dengan disclaimer di layar dan di dokumentasi.
3. **Rendering deterministik**: seed dasar tetap (`20261129`, ditambah indeks scene
   untuk variasi yang tetap), posisi dihitung dari timestamp/nomor frame,
   `frame_digest` stabil, tidak ada state tersembunyi.
   `render_frame(i)` untuk frame tunggal menghasilkan piksel yang sama dengan frame
   ke-i pada render video.
4. **Dokumentasi per visual**: jenis, tujuan, data sumber + kutipan narasi, parameter
   render, versi komponen, timestamp/durasi, script pembuat, status sintetis, dan
   disclosure. `documentation_errors()` menolak visual yang dokumentasinya tidak
   lengkap sebelum dirender.
5. **Timeline terpusat** dengan `retime_scene`/`resync`: mengubah durasi satu scene
   menggeser scene setelahnya dan memperbarui track VO/subtitle/musik/SFX/transisi;
   `validate_timeline` melaporkan tumpang tindih, celah, dan akhir track yang tidak
   cocok.
6. **QC akhir**: contact sheet periodik (interval 1,5 s) + key frame, analisis luma
   mean/spread, rasio frame duplikat, decode penuh (`-f null`), deteksi silence,
   codec/pix_fmt/SAR/fps, durasi video vs audio vs timeline, serta gerbang
   dokumentasi/disclosure visual kode.
7. **Perbaikan**: bug ASS centisecond (0,50 s terbaca 0,05 s), `NameError` pada
   `run_qc` lama, CTA bahasa Indonesia, dan false positive "frame hitam" pada desain
   gelap (kini butuh mean < 8 **dan** spread < 2,5).

## 5. Hasil pengujian

Full regression (`python -m unittest discover`): **Ran 321 tests — OK**
(260 test lama + 61 test baru; tidak ada test yang dilewati).

| Suite | Jumlah | Status |
| --- | --- | --- |
| 260 test lama (MM1–MM7) | 260 | OK |
| `test_mm8_code_visuals` | 20 | OK |
| `test_mm8_timeline` | 18 | OK |
| `test_mm8_final_qc` | 13 | OK |
| `test_mm8_recovery` | 9 | OK |
| `test_mm7_production_reliability` (isolasi lisensi baru) | 1 | OK |

Cakupan skenario yang diminta:

- **Dokumenter footage dominan** — semua scene punya footage; fallback tidak
  menyentuh apa pun (`test_only_failed_scenes_receive_a_generated_visual`).
- **Dokumenter dengan beberapa visualisasi** — 2–5 scene mendapat visual kode
  (smoke test di bawah).
- **Produksi tanpa arsip** — semua scene `unavailable` → seluruhnya visual kode
  terdokumentasi, tanpa error (test component + recovery).

### Smoke test tanpa kuota produksi

`tools/local_e2e.py` menjalankan pipeline nyata (VO Edge TTS, caption ASS, musik,
SFX, concat, QC) dengan footage sintetis dan `E2E_CODE_VISUAL_SCENES=2,5`:

- 8 scene, 2 di antaranya code visual (`infographic` untuk scene 2 dan 5, tier 3
  `data_visualization`) → `documentary.mp4` **89,25 s**, 1080×1920, 30 fps.
- `timeline.json`: 8 scene, durasi 89,24 s, 0 masalah; track video berisi 6 item
  footage dan 2 item `code_visual`.
- `visual_plan.json`: ringkasan 8 scene (6 footage, 2 data visualization), masing-masing
  visual membawa dokumentasi lengkap: tujuan, kutipan narasi, parameter render
  (1080×1920, 30 fps, seed, durasi, safe area), komponen + versi, serta disclosure.
- QC: **status pass**, 27 pemeriksaan, 1 warn (`picture_changes_across_the_cut`,
  wajar untuk klip sintetis statis dengan rasio duplikat 0,603).
  - `frame_review`: 59 sampel, 0 frame gelap, mean luma 71,2, spread 45,5.
  - `container`: h264 / aac / yuv420p / SAR 1:1 / video 89,233 s vs audio 89,253 s.
  - Artefak: `output/qc_contact_sheet.jpg`, `output/qc_key_frames.jpg`,
    `qc_report.json`.

## 6. Simulasi kegagalan dan recovery

| Skenario | Perilaku yang terverifikasi |
| --- | --- |
| Kandidat footage hanya gagal lisensi | Kandidat **tidak diunduh**, scene ditandai `visual_status="unavailable"` dengan alasan berisi hitungan penolakan lisensi; run lanjut dan fallback menyiapkan visual berlabel. Diuji di `test_unconfirmed_licence_scene_is_isolated_not_substituted`. |
| Verifikasi visual menolak kandidat | Sama seperti di atas: tidak ada footage subsitusi; scene diisolasi, bukan menghasilkan video kosong. `test_landscape_candidate_is_rejected_when_post_crop_verification_fails` (mode ketat) tetap lulus. |
| Scene tidak punya visual yang diizinkan (rekonstruksi dimatikan) | `ensure_every_scene_has_a_visual_source` menghentikan run **sebelum** render dengan daftar nomor scene; tidak ada output setengah jadi. |
| Visual kode dimatikan (`ENABLE_CODE_VISUALS=false`) | Perilaku lama dipertahankan: `fetch_footage` melempar `RuntimeError` (fail-closed). |
| Resume produksi | `plan_fallbacks` dan `build_timeline` idempoten: spesifikasi (hash) dan timeline identik pada rebuild; timeline yang disimpan lalu dimuat sama dengan yang dibangun ulang. |
| Retime scene lalu resync | Durasi total ikut bergeser (9 s → 11 s), `validate_timeline` bersih, track `code_visual` tetap utuh. |
| QC false positive (frame gelap) | Run pertama gagal (`no_black_or_empty_frames` pada infografik gelap); pemeriksaan diperbaiki memakai spread, palette dicerahkan, run berikutnya pass. |

## 7. Masalah yang belum terselesaikan

1. **Tidak ada run discovery live** di environment ini (tanpa kuota/credential).
   Isolasi scene dan fallback diverifikasi lewat unit test dengan provider di-mock,
   bukan lewat pencarian internet nyata.
2. `picture_changes_across_the_cut` memberi **warn** pada klip sintetis statis
   (rasio duplikat 0,619). Untuk footage nyata pemeriksaan ini tidak menggagalkan
   render; ambangnya sengaja longgar agar split-screen dan grafis statis tidak
   diblokir.
3. Judul visual kode diambil dari `visual_query`/narasi scene. Pada fixture berbahasa
   Indonesia, judul dari query masih berbahasa Inggris; produksi default (`en`)
   konsisten. Bisa diperbaiki dengan peta judul per bahasa bila diperlukan.
4. Contact sheet menyisakan 1–2 tile kosong di baris terakhir bila jumlah sampel
   bukan kelipatan jumlah kolom.
5. `Pillow` adalah dependency baru (satu-satunya). Workflow menginstal
   `requirements.txt`, jadi tidak perlu langkah tambahan, tetapi image runner harus
   bisa memasang wheel Pillow (tersedia untuk CPython 3.12 di runner standar).

## 8. Konfigurasi tambahan yang benar-benar diperlukan

Tidak ada secret baru. Semua perilaku baru punya default aman:

| Variabel | Default | Keterangan |
| --- | --- | --- |
| `ENABLE_CODE_VISUALS` | `true` | `false` mengembalikan kontrak lama: scene tanpa footage menggagalkan run |
| `ALLOW_RECONSTRUCTION_VISUALS` | `true` | `false` melarang ilustrasi rekonstruksi (tier 5); scene tanpa visual yang diizinkan menghentikan run sebelum render |
| `QC_SAMPLE_INTERVAL_SECONDS` | `1.5` | interval sampel contact sheet (0,5–3,0) |

Yang perlu dilakukan saat deploy: pastikan `Pillow` terpasang (workflow sudah
menginstal `requirements.txt`) dan tiga modul baru ikut dalam daftar `required`
workflow (sudah diperbarui).

## 9. Definisi selesai — status

| Kriteria | Status |
| --- | --- |
| Semua modul bekerja melalui alur produksi konsisten | Ya — smoke test 8 scene end-to-end |
| Fitur lama tetap berfungsi | Ya — 260 test lama lulus, dua di antaranya dipatok ke mode `ENABLE_CODE_VISUALS=false` |
| Provider mengikuti batas/policy | Ya — quota-aware routing dan budget discovery tidak diubah |
| Pencarian multi-sumber | Ya — urutan sumber tidak diubah, tidak ada ketergantungan baru pada satu layanan |
| Lisensi & verifikasi visual tidak bisa dilewati | Ya — tidak ada flag bypass; test baru membuktikan kandidat tak berlisensi tidak diunduh |
| Kegagalan per scene tidak merusak scene lain | Ya — scene diisolasi; kegagalan yang tidak bisa ditutup menghentikan run sebelum render |
| Resume tanpa duplikasi | Ya — spesifikasi & timeline idempoten, segmen yang ada dipakai ulang oleh alur resumable Tahap 3 |
| Rendering menghasilkan output valid | Ya — QC pass: decode penuh, container valid, durasi video/audio/timeline cocok |
| Log/laporan tanpa credential | Ya — plan dan timeline hanya menyimpan fingerprint/hitungan, bukan nilai kunci |
| Seluruh test kritis lulus | Ya — 321 test OK |
