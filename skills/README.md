# Project skills

Skill set kurasi yang ditanam di repo ini (2026-12-04, atas perintah user:
"semua skill yang bisa membantu project gue dimasukin ke repo — bukan skill
sembarangan"). Setiap skill adalah dokumen instruksi (`SKILL.md`) dengan
pekerjaan nyata di pipeline ini. Versi kerja asisten ada di workspace
`~/workspace/custom-skills/`; salinan di sini membuat proyek membawa sendiri
pengetahuan operasionalnya.

## Indeks

### Skill proyek inti

| Skill | Guna | Kapan dipakai |
|---|---|---|
| `auto_documentary_pipeline` | Peta tahap pipeline + invariant proyek | Setiap kali menyentuh repo ini |
| `auto_documentary_research_factcheck` | Riset topik + fact-check per klaim | Fase A (`mm20_script.py`), tahap research/fact-check |
| `auto_documentary_footage_license` | Pencarian footage + disiplin lisensi | Tahap footage search & verifikasi lisensi |
| `auto_documentary_edit_caption_qc` | Editing, caption, gate QC | `editor.py`, `reference_style.py`, `qc.py` |
| `auto_documentary_provider_resilience` | Routing provider per kapabilitas & kuota | Kegagalan/kuota provider teks & vision |
| `auto_documentary_run_report` | Melaporkan hasil run dari artifact, bukan dari log | Setelah run GitHub Actions selesai |

### Skill gap (ditulis baru 2026-12-04 dari pelajaran proyek)

| Skill | Guna | Kapan dipakai |
|---|---|---|
| `auto_documentary_visual_audit` | Audit frame-by-frame video jadi vs narasi; QC "pass" tidak pernah cukup | Setelah setiap render Fase B / full |
| `auto_documentary_footage_query_craft` | Strategi query per kalimat: tangga subjek → Latin → aksi → jenis shot | Footage generik / tak relevan / gagal verifikasi |
| `auto_documentary_audio_post` | Loudness Reels (−14 LUFS), ducking, bed musik per MOOD, SFX seperlunya | Mengubah mix, musik, atau rantai audio render |
| `auto_documentary_color_grading` | Shot matching antar-sumber campuran + grade aman (lantai bayangan MM18) | Mengubah filter grade / penanganan warna klip |
| `auto_documentary_ytdlp_ops` | Operasional adapter YouTube CC (yt-dlp): format, cooldown, gerbang lisensi | Sumber YouTube gagal / terblokir / diubah |

### Skill studio (adaptasi)

| Skill | Guna | Kapan dipakai |
|---|---|---|
| `documentary_studio_orchestration` | Orkestrasi dokumenter end-to-end free-first | Produksi di luar alur dua fase repo ini |
| `video_transcript_editing` | Edit video berbasis transkrip (EDL + FFmpeg) | Mengedit footage yang sudah ada lewat percakapan |
| `motion_sound_and_shorts` | Motion graphics, sound design, turunan shorts | Kerja motion/sound/shorts |

## Catatan kurasi

- Hanya skill dengan pekerjaan terbukti di proyek ini yang masuk. Skill
  coding generik (workflow, testing, security review) dan skill dokumen
  umum sengaja **tidak** ditanam: mereka alat kerja asisten, bukan
  pengetahuan proyek, dan menanamnya hanya menambal repo dengan dokumen
  yang tidak pernah dibaca pipeline.
- Skill eksternal baru masuk hanya lewat audit + adaptasi sebagai
  instruksi — tidak pernah bulk-install, tidak pernah menjalankan
  script/hook dari luar. Ini pola yang dipakai sejak pemasangan skill
  2026-12-02.
- Dua sumber distilasi sudah tertanam jejaknya di kode dan disebut di
  komentar `editor.py` / `reference_style.py`: **ultimate-video-editing**
  dan **claude-shorts** (salinan sumbernya ada di workspace
  `~/workspace/skill-library/sources/`). Aturan editing hasil distilasinya
  hidup di `motion_sound_and_shorts` dan `auto_documentary_edit_caption_qc`.
