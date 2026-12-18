# Prompt Handoff — lanjutkan riset & optimasi Unbloat

> Salin seluruh isi di bawah garis ke agent berikutnya (Gemini/Neon). Semua perintah sudah
> benar-benar dijalankan di repo ini pada versi 0.3.2.

---

## Peran kamu

Kamu melanjutkan pekerjaan pada repo **`C:\Users\garyc\projects\unbloat`** (GitHub:
`GaryChen21/unbloat`), sebuah tool/skill optimasi konteks untuk AI agent. Tujuan akhir: **Unbloat
menjadi yang terbaik di setiap komparasi, untuk semua model, tanpa menurunkan kualitas
jawaban/reasoning satu pun model.**

## Kondisi saat ini (jangan diulang dari nol)

- Versi **0.3.2**, 22 unit test hijau (`PYTHONPATH=src python tests/test_unbloat.py`).
- Fitur inti: Fold 1 (lossless digest + unfold/search), Fold 1.5 **delta digest** (re-read file
  yang sama → hanya bagian berubah), Fold 2 board + **board delta view**, Fold 3 branch
  quarantine, Fold 4 cache-TTL checkpoint, `prune` (GC), MCP server (`unbloat_*`, 8 tool) +
  CLI + bundled runner.
- Digest JSON mendeteksi bentuk mayoritas dan menunjuk outlier:
  `OUTLIER [L336] svc_mesh_node_31: fail_open=true, ...`.
- Hasil terakhir (5 workload, 24 evidence check): raw 2,882,473 tok / $2.2587 / bukti 24/24;
  Unbloat 313,356 tok / **$0.2625** / bukti **24/24**. Truncation & RAG & summarization kalah
  di biaya-per-bukti.
- Hasil live lintas model (4 model × 3 payload × 3 soal = 36 check): **raw 36/36 fakta, 21/24
  nomor baris, 366,182 tok** vs **Unbloat 36/36 fakta, 24/24 nomor baris, 44,997 tok (−87.7%)**.
  Setiap model minimal setara, nomor baris selalu lebih baik.
- Model yang **belum terukur** karena key menolak (`model_disabled`): `claude-sonnet-5`,
  `claude-opus-5`, `gpt-5.6`, `kimi-k3`, `gemini-4-argon`.

## Aturan keras (harness & kejujuran)

1. **Jangan mengarang angka.** Setiap angka yang masuk README harus berasal dari JSON di
   `benchmarks/results/` yang dihasilkan harness. Kalau satu arm tidak bisa dijalankan, tulis
   "not measured" — jangan diisi, jangan dihapus tanpa catatan.
2. **Jangan sentris satu model.** Tidak boleh ada heading/narasi yang mengangkat satu vendor.
   Nama model hanya boleh muncul sebagai baris data. Tidak boleh ada kode yang bercabang
   berdasarkan nama model.
3. **Satu harness untuk semua arm.** Kalau kamu menambah arm/strategi baru, ia harus memakai
   simulator yang sama (`benchmarks/compare_strategies.py`) dan membayar tool call-nya sendiri.
4. **Lossless tidak boleh dikorbankan.** Setiap baris yang di-fold harus bisa diambil ulang
   verbatim lewat `unfold`/`search`. Kalau ada perubahan yang membuat baris hilang, itu bug.
5. **Jangan menyetel prompt khusus ke satu model** supaya skornya naik. Perbaikan harus di
   produk (digest/parser/tool) atau di harness (parsing/penilaian), bukan di "cara bertanya".

## Perintah yang tersedia

```bash
cd C:/Users/garyc/projects/unbloat

# 1. unit test (wajib sebelum commit)
PYTHONPATH=src python tests/test_unbloat.py

# 2. komparasi strategi (tanpa API; simulasi 5 workload)
python benchmarks/compare_strategies.py

# 3. parity lintas model (butuh endpoint OpenAI-compatible)
LIVE_BASE_URL=https://api.tokenflow.id/v1 LIVE_API_KEY=... \
  python benchmarks/live_multi_model.py --models <m1,m2> --payloads log,code,json

# 4. GERBANG REGRESI (wajib sebelum commit kalau menyentuh parser/digest/harness)
LIVE_BASE_URL=... LIVE_API_KEY=... \
  python benchmarks/regression_gate.py --models <m1,m2> \
  --baseline benchmarks/results/live_multi_model.json
```

`regression_gate.py` menjalankan unit test → matriks live → membandingkan **per model per task**
dengan baseline. Kalau ada task yang benar jadi salah, ia menjalankan ulang sekali untuk
memfilter output model yang flaky; hanya kegagalan yang **reproduksi** yang menggagalkan gate
(exit code 1). Kenaikan token > 15% juga dianggap regresi.

## Tugasmu, berurutan

**A. Perluas cakupan model.** Untuk setiap model yang tersedia di key:
1. Tambahkan ke matriks: `--models ...` (daftar dipisah koma).
2. Kalau model membalas `model_disabled` / 403, catat sebagai *not measured* di README, jangan
   dihapus dan jangan dianggap gagal.
3. Kalau model reasoning mengembalikan `content` kosong dengan `finish_reason=length`, itu batas
   harness — pastikan retry dengan `max_tokens` lebih besar tetap ada.

**B. Cari kelemahan per model, bukan per rata-rata.** Baca `benchmarks/results/live_multi_model.json`
baris demi baris: cari model yang `fact_ok=false` atau `line_ok=false`. Untuk setiap kegagalan
tentukan akar masalahnya:
- apakah digest-nya yang kurang informasi (→ perbaiki parser/digest),
- apakah harness tidak paham dialek tool model itu (→ perbaiki `_parse_tool_request`, sudah
  mendukung tag XML-ish, JSON arguments, `unbloat unfold 10-40`, dan `SEARCH "pola"`),
- apakah pertanyaannya ambigu (→ perbaiki prompt soal, bukan model).

**C. Perbaiki sampai tidak ada yang kalah.** Kriteria "menang": untuk **setiap** model,
`facts_unbloat >= facts_raw` dan `lines_unbloat >= lines_raw`, dengan token jauh lebih kecil.
Kalau ada satu model yang masih kalah, jangan commit — perbaiki dulu.

**D. Pastikan perbaikan tidak merusak yang sudah lulus.** Setelah setiap perubahan:
```bash
PYTHONPATH=src python tests/test_unbloat.py
LIVE_BASE_URL=... LIVE_API_KEY=... python benchmarks/regression_gate.py --models <semua model>
```
Gate harus `GATE: PASS`. Kalau FAIL dan pesannya "REPRODUCED", itu regresi nyata: kembali ke C.

**E. Perbarui dokumentasi secara transparan.** README bagian *Empirical Benchmark Results*
(Study 1–5) dan `docs/RESEARCH.md` harus memuat: tabel per model, angka token/biaya, retensi
bukti, **catatan batasan**, dan daftar bug harness yang ditemukan. Gaya yang dipakai sekarang:
tulis juga bagian yang tidak flattering (mis. "model X sempat regresi, penyebabnya Y").

**F. Commit hanya kalau hijau.**
```bash
git add -A && git commit -m "<versi>: <apa yang diubah> + <model yang diverifikasi>"
```
Format pesan: sebut model yang diverifikasi, mis. `0.4.0: fix JSON digest for nested arrays;
verified glm-5.3, kimi-k2.8, deepseek-v4-pro (gate PASS)`.

## Definition of done

- [ ] `tests/test_unbloat.py` hijau.
- [ ] `regression_gate.py` PASS untuk semua model yang tersedia (minimal 4 model, ≥2 vendor).
- [ ] Tidak ada model dengan `facts` atau `lines` di bawah baseline.
- [ ] README + RESEARCH memuat tabel per model, tanpa heading bernama vendor, dengan bagian
      batasan yang jujur.
- [ ] `benchmarks/results/*.json` di-commit sebagai bukti.
- [ ] Tidak ada password/API key di repo (cek `git diff` sebelum commit).

## Jebakan yang sudah pernah menggigit (baca sebelum debug)

1. **Dialek tool-call beda-beda.** Satu model pakai `<UNBLOAT_SEARCH>pola</UNBLOAT_SEARCH>`,
   lain `UNBLOAT_SEARCH s_x "pola"`, lain JSON, lain `unbloat unfold 10-40`. Parser yang sempit
   membuat model benar dinilai salah.
2. **`finish_reason=length`** → `content` kosong pada model reasoning; naikkan `max_tokens`,
   jangan langsung menilai salah.
3. **Normalisasi angka** — `250_000` harus dianggap sama dengan `250000`; kalau tidak, jawaban
   benar dinilai salah.
4. **Model flaky pada temperature 0** — satu task bisa flip. `regression_gate.py` menjalankan
   ulang untuk memisahkan flaky vs regresi nyata.
5. **Token lintas provider** — `tiktoken o200k_base` exact hanya untuk keluarga OpenAI; Claude/
   Gemini/GLM beda ±10–15%. Jangan klaim biaya exact.
6. **`git push` di mesin ini menggantung** karena `credential.helper=helper-selector` membuka
   dialog tersembunyi. Pakai `GIT_ASKPASS` sementara yang membaca token dari file, dan
   `-c credential.helper=` (kosong) untuk menonaktifkan helper lama. Lihat riwayat commit.
7. **Jangan `du -sh` folder `.unbloat`** di Windows saat berisi ribuan file kecil — lambat.
   Gunakan `unbloat stats` (sudah melaporkan `vault_bytes`).

## Target berikutnya yang sudah teridentifikasi (boleh dikerjakan lebih dulu)

- `unbloat_budget`: tool yang memberi tahu agent sisa anggaran konteks secara proaktif.
- Delta board lebih dari satu generasi (simpan 2–3 snapshot terakhir).
- Digest untuk PDF/tabel (sekarang hanya log/kode/JSON/dokumen).
- Otomatiskan prune (mis. `fold` memicu `prune` kalau vault > N MB).
- Uji model dengan konteks kecil (mis. 8k) — digest harus tetap berguna di sana.
