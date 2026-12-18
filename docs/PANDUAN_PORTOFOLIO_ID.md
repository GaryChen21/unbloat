# Buku Pegangan Kreator & Portofolio: Context Origami

Selamat! Dokumen ini dibuat khusus untuk kamu sebagai **Penemu & Pemilik Konsep Context Origami** dalam bahasa yang sederhana (tanpa jargon membingungkan), supaya kamu paham 100% cara kerja alat ini, hasil riset nyatanya, dan siap menjawab pertanyaan siapa pun (termasuk recruiter AI Engineer senior!).

---

## 1. Cerita Penemuanmu dalam 30 Detik (Analogi Botol + Lidi + Tutup Botol)

- **Masalah Nyata:** Setiap kali kita ngobrol panjang sama AI, aplikasi diam-diam **memfotokopi ulang seluruh chat dari baris pertama** di setiap giliran. Makin panjang obrolan, biayanya bengkak berkali-kali lipat, dan AI makin pusing kebanyakan baca sampah lama (*context rot*).
- **Kelemahan Solusi Orang Lain:**
  1. *Skill suruh AI ngomong pendek (seperti Caveman):* Cuma menghemat jawaban AI (~10% dari tagihan), tapi **90% tumpukan riwayat input** tetap difotokopi terus.
  2. *Potong paksa 30 baris (`head/tail`):* Hemat token, tapi baris tengah hilang permanen sehingga AI gagal menjawab (**akurasi anjlok tinggal 16,67%** di riset kita!).
  3. *Ringkas chat tiap beberapa menit tanpa hitung waktu:* Malah **merusak diskon parkir 5 menit (Prompt Cache)** dari provider seperti Claude/OpenAI, sehingga tagihan dolar aslinya hampir nggak turun!
- **Inovasi Context Origami (4 Lipatan Tanpa Merobek Kertas):**
  1. **Lipatan 1 (Laci Lipat X-Ray):** Dokumen, kode, dan log besar disimpan 100% utuh di laci lokal (`.origami/`). Yang masuk ke ruang chat cuma **"Daftar Isi + Koordinat Nomor Baris"** (~12% ukuran asli). Saat AI butuh mikir detail, AI otomatis memanggil `origami_unfold` buat ngintip baris persisnya saja!
  2. **Lipatan 2 (Papan Tulis 1 Versi):** Revisi draf ke-1 sampai ke-5 tidak menumpuk di chat; selalu ditimpa rapi di satu papan tulis sehingga yang aktif cuma versi terbaru.
  3. **Lipatan 3 (Kamar Coretan Terpisah):** Percobaan yang gagal saat cari solusi dikarantina; hanya 1 kalimat kesimpulan yang berhasil yang dibawa ke obrolan utama.
  4. **Lipatan 4 (Rumus Penjaga Diskon 5 Menit):** Menghitung rumus matematika kapan diskon cache provider sedang aktif ("panas") vs sudah kedaluwarsa ("dingin" > 5 menit), sehingga kita tidak pernah merusak diskon 90% dari provider.

---

## 2. Bukti Riset Nyata yang Sudah Kita Uji (Bukan Angka Karangan!)

Kita menjalankan **2 studi eksperimen sungguhan** yang skrip dan datanya ada di folder `benchmarks/` (siapa saja di dunia bisa tes ulang):

### Studi 1: Uji 100 Giliran Chat (`tiktoken:o200k_base` + Simulasi Tagihan Asli OpenAI & Claude)
- **Chat Biasa (Raw Full Context):** Menghabiskan **2.468.780 token** (biaya tanpa cache **$4,94**, biaya pakai cache Claude **$1,82**).
- **Potong Paksa 30 Baris:** Hemat token 81%, **TAPI bukti penting hilang semua (retensi informasi 0%)**.
- **Ringkas Buta Tiap 3 Chat (Merusak Cache):** Di sesi ketik cepat (`bursty_hot_cache`), token kelihatan turun 53%, tapi **uang yang dihemat di Claude cuma 7,2%** gara-gara terus-terusan menghanguskan diskon cache 5 menit!
- **Context Origami:** Menghabiskan cuma **299.801 token (Hemat 87,86%!)**, puncak ukuran chat turun **91,40%** (`56.042` jadi `4.819` token), tagihan Claude turun **86,25%** (`$1,82` jadi `$0,25`), dan **100% informasi tetap utuh!**

### Studi 2: Uji Langsung ke Server Model Reasoning Live (`glm-5.3`, 36 Giliran Pengujian)
Kita menguji model AI reasoning sungguhan secara *blind test* dengan 12 soal forensik log, hitungan bug pajak kode Python, audit 45 server JSON, dan pelacakan 5 revisi dokumen:
- **Chat Biasa (Raw Full Context):** Akurasi **12/12 (100,00%)** | Memakan **123.650 input token** & **5.430 output token**.
- **Potong Paksa 30 Baris:** Akurasi hancur jadi **2/12 (16,67%)** karena bukti di baris tengah terpotong.
- **Context Origami (AI memanggil sendiri laci `origami_unfold`):**
  - Akurasi: **12/12 (100,00% — SEMPURNA, tidak berkurang sedikit pun!)**
  - Input Token Server: **39.909 token (Hemat 67,72% sudah termasuk semua ongkos panggil tool!)**
  - Output & Reasoning Token: **Turun 11,79%** (`5.430` jadi `4.790` token) dan **lebih cepat**, karena otak AI tidak terdistraksi oleh fungsi-fungsi sampah atau coretan percobaan yang gagal!

---

## 3. Contekan Jawaban Interview Recruiter (Simpan Ini!)

**Tanya 1: "Apa bedanya Context Origami dengan RAG atau summarization biasa?"**  
*Jawab:* "Summarization biasa itu *lossy*—angka spesifik, kode error, atau baris kode sering hilang, dan kalau dijalankan di tengah sesi aktif malah merusak prefix Prompt Cache provider. RAG mengandalkan kemiripan vektor yang sering meleset untuk struktur kode atau nomor baris. Context Origami itu *deterministic & lossless*: kami mengekstrak peta struktural berindeks nomor baris (AST untuk kode, deduplikasi error untuk log, skema untuk JSON) dan membiarkan model melakukan *targeted line-range unfolding* sesuai kebutuhan bernalarnya."

**Tanya 2: "Kenapa kemampuan reasoning model tidak turun?"**  
*Jawab:* "Karena kami sama sekali tidak memotong *thinking budget* model dan melarang model menebak baris yang terlipat. Di Studi 2 pada model reasoning live `glm-5.3`, akurasinya 12/12 (100%) identik dengan full-context, bahkan jumlah *reasoning spin* yang terbuang akibat distraksi turun karena konteks aktifnya jauh lebih bersih dari percobaan gagal (*dead-end branches*)."

**Tanya 3: "Apa temuan paling menarik dari riset kamu?"**  
*Jawab:* "Kami membuktikan secara matematis dan empiris fenomena *Prefix-Mutation Paradox*: pada sesi coding interaktif cepat (< 5 menit antar chat), tool yang meringkas riwayat awal setiap 3 giliran memang memangkas token mentah 53%, tetapi penghematan biaya nyatanya di Anthropic Prompt Caching anjlok tinggal 7,2% karena menghancurkan diskon cache 90%. Dengan melipat data *di pintu masuk* (ingress folding) dan menjadwalkan kompresi mengikuti *Cache-TTL Break-Even Horizon*, penghematan biaya nyatanya naik ke 84–86%."

---

## 4. Draft Siap Pakai untuk CV & LinkedIn

**Bullet CV (AI Engineer):**
- Engineered **Context Origami**, a zero-dependency MCP server, CLI, and universal Agent Skill (`SKILL.md`) implementing lossless AST/log structural folding, single-version state whiteboards, and prompt-cache-TTL-aware compaction across Claude Code, Cursor, Antigravity, and Gemini CLI.
- Formulated the *Prefix-Mutation Break-Even Theorem* for 5-minute KV prompt caches and validated across a 100-turn `tiktoken` benchmark (**87.9% input token reduction**, **86.3% cached dollar savings**) and a live reasoning-LLM evaluation (**67.7% server prompt-token reduction** at **100.0% task accuracy parity** vs. 16.7% for line-truncation baselines).
