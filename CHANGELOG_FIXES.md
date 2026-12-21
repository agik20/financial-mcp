# Changelog Perbaikan (Verified Fixes)

Terbaru di atas, terlama di bawah.

### Fix #39 — F-014/P-007: Propagasi capability_warnings untuk partial guard di analytics tools

| | |
|---|---|
| Tanggal | 2026-12-21 |
| File | `financial_mcp/tools/analytics.py`, `tests/test_analytics.py` |
| Masalah | Gap F-014: `get_spending_by_category` dan `get_financial_summary` sudah menerima guard `partial` (P-007 sudah ada), tapi guard tersebut tidak di-propagasi ke response — caller LLM tidak tahu operasi berjalan dalam mode parsial. Akibat: hasil yang tidak lengkap disajikan seolah-olah lengkap, tanpa peringatan. |
| Akar | P-007 menambahkan guard check di analytics, tapi hanya handling `guard is not None` untuk `unsupported`. Guard `partial` (non-None, status=`partial`) jatuh ke branch `partial_guard = guard` tanpa code yang merge `capability_warnings` ke response dict. Branch `if partial_guard is not None:` di response tidak ada saat P-007 ditulis. |
| Fix | Tambah `if partial_guard is not None:` block di kedua tool analytics: `get_spending_by_category` (post-`result.sort` line) dan `get_financial_summary` (post-`top_categories` assembly line). Block ini meng-add `capability_warnings: {status, missing_capabilities, message}` ke response JSON. 3 test baru di `TestPartialCapabilityPropagation` dan `TestUnsupportedCapabilityPropagation` di `test_analytics.py`. |
| Verifikasi | `pytest -q` → **764 passed, 0 failed**. `mypy financial_mcp/` → 0 error, 25 source files. `test_get_spending_by_category_partial_guard`, `test_get_financial_summary_partial_guard`, `test_get_spending_by_category_unsupported` — 3 test baru, semua PASSED. |
| Pelajaran | Setiap guard yang mengembalikan dict `partial` harus di-handle di SEMUA tool, bukan hanya `unsupported`. Saat menambahkan guard ke tool baru, selalu tambahkan cabang `if partial_guard is not None:` di response assembly. |
| Log Keyword | F-014, P-007, capability_warnings, partial guard, analytics, get_spending_by_category, get_financial_summary, 764 passed |
| Deploy | — (lokal, belum commit/push) |

### Fix #38 — Stabilization sprint: P-005 + P-007 + P-006 (row_index di ID, guard analytics, type hint)

| | |
|---|---|
| Tanggal | 2026-12-21 |
| File | `financial_mcp/schema/normalizer.py`, `financial_mcp/tools/analytics.py`, `financial_mcp/tools/transactions.py`, `financial_mcp/tools/capability_guard.py`, `tests/test_analytics.py` |
| Masalah | P-005: `generate_transaction_id` menerima `row_index` tapi tidak memasukkan ke hash → dataset tanpa source_id dengan konten duplikat menghasilkan ID yang sama (2414 row, 2396 unique ID). P-007: guard `check_tool_capability` hanya ada di `transactions.py`; `analytics.py` tanpa guard → `get_financial_summary` dan `get_spending_by_category` bisa query alias global tanpa validasi. P-006: `check_tool_capability` signature `dataset_id: Optional[str]` — `None` dan `""` tidak bisa dibedakan; `None` di-None-check (`if not dataset_id`) sama dengan `""`. |
| Akar | P-005: payload hash hanya `dataset_id + sorted(row_content)` — `row_index` parameter diterima tapi diabaikan. P-007: guard ditambahkan ke `transactions.py` sebagai P-004/M-007, tapi `analytics.py` tidak di-cover. P-006: type hint belum disesuaikan. |
| Fix | (P-005) `generate_transaction_id`: payload hash sekarang `[dataset_id, str(row_index)] + sorted(content)` — ID berbeda per posisi baris. (P-007) `analytics.py`: tambah guard di `get_financial_summary` dan `get_spending_by_category` (pattern sama dengan `transactions.py`); tambah `check_prompt_capability` di `monthly_report`, `spending_analysis`, `cashflow_check`; tambah `dataset_id: str = ""` di 4 tool analytics; update docstring. (P-006) `capability_guard.py`: `check_tool_capability(dataset_id: str, ...)` — `str` bukan `Optional[str]`, `""` = global alias, non-empty = dataset-specific. |
| Verifikasi | `pytest -q` → **761 passed, 0 failed**. `mypy financial_mcp/` → 0 error, 25 source files. P-005: `test_different_row_index_different_id` PASSED; `test_no_duplicate_generated_ids[Daily Household Transactions]` PASSED (2414 unique). P-007: `test_analytics.py` 96 test — 1 baru (guard fixture), semua PASSED. |
| Pelajaran | Guard P-004/M-007 harus diterapkan ke SEMUA tools, bukan hanya `transactions.py`. Saat menambah parameter ke `generate_transaction_id`, pastikan parameter tersebut benar-benar masuk payload hash, bukan hanya tanda tangan. |
| Log Keyword | P-005, P-006, P-007, row_index, generate_transaction_id, check_tool_capability, analytics guard, check_prompt_capability, dataset_id: str, 761 passed |
| Deploy | — (lokal, belum commit/push) |

### Fix #9 — Audit final: prompt partial, scaled_float, reconcili, error report lengkap

| | |
|---|---|
| Tanggal | 2026-12-21 |
| File | `financial_mcp/schema/capability.py`, `financial_mcp/es_client.py`, `financial_mcp/schema/converter.py`, `financial_mcp/ingest.py`, `financial_mcp/datasets/manager.py`, `tests/test_multi_dataset.py` |
| Masalah | 1) Status prompt tidak mempropagasi partial dari tool dependencies — prompt dengan tool `partial` tetap dilaporkan `supported`. 2) `transaction_type` tidak masuk daftar `all_fields`/`available_fields` di `compute_profile` → field report tidak lengkap. 3) Nilai monetary sub-unit (>2 desimal) tidak didukung mapping ES default. 4) `skipped_details` di `convert_csv` dibatasi 50 entri — diagnostik baris invalid terpotong. 5) Jendela kegagalan: alias ES switch sukses tapi `mark_active()` SQLite gagal → dataset stuck di INGESTING tanpa mekanisme reconcili. |
| Akar | 1) `compute_profile` hanya cek tool `unsupported`, tidak mempropagasi `partial`. 2) Daftar field hardcoded tanpa `transaction_type`. 3) `INDEX_MAPPING` global memakai `long` untuk amount/signed_amount; tidak ada mapping khusus sub-unit. 4) Cap `[:50]` sengaja diterapkan untuk payload kecil, tapi mengorbankan diagnostik penuh. 5) Tidak ada mekanisme auto-detect untuk dataset stuck INGESTING. |
| Fix | (1) `compute_profile`: tambah cabang — jika ada tool dependency `partial` (bukan `unsupported`), prompt status jadi `partial` dengan `missing_capabilities` dari tool-tool partial. (2) Tambah `transaction_type` ke `all_fields` dan `available_fields`. (3) Tambah `INDEX_MAPPING_SUBUNIT` (`scaled_float` scaling_factor=100) di `es_client.py`; `_create_staging_index` menerima flag `allow_subunit` untuk memilih mapping; converter coerce amount ke `Decimal` saat `allow_subunit=True`. (4) Hapus cap `[:50]` di `convert_csv` — `skipped_details` sekarang daftar lengkap; format entri diperkaya jadi `{"row", "field", "value", "reason"}`; `ConversionError` mendapat atribut `field` dan `value`. (5) Tambah `DatasetManager.reconcile_stuck_ingestions(resolve_alias_target)` — deteksi dataset stuck INGESTING, inspeksi alias aktual via callable read-only, auto-recover hanya jika unambiguous, kembalikan diagnostic jika ambiguous. |
| Verifikasi | `pytest -q` → **761 passed, 0 failed**. `mypy financial_mcp/` → 0 error, 25 source files. Test baru: `TestScaledFloatPrecision` (5 test), `TestCurrencyConfiguration` (5 test), `TestReconciliation` (4 test), `TestIngestionErrorReporting` (2 test), `TestToolExecution` (5 test) — total 21 test baru. Dataset A: `query_transactions` dan `get_financial_summary` → `partial`; prompt `monthly_report`/`spending_analysis`/`cashflow_check` → `partial` (sebelumnya `supported`, salah). Dataset B: sama. Dataset C: semua tool dan prompt `supported`. |
| Pelajaran | Prompt status harus mengikuti minimum dari tool dependencies — jika ada tool `partial`, prompt harus `partial`, bukan `supported`. `scaled_float` dengan scaling_factor=100 membulatkan ke 2 desimal; dokumentasikan batas presisi ini. Jendela kegagalan pasca-alias-switch harus punya mekanisme reconcili yang aman (non-destruktif di state ambigu). |
| Log Keyword | prompt partial, scaled_float, INDEX_MAPPING_SUBUNIT, reconcile_stuck_ingestions, ConversionError field value, skipped_details full list, transaction_type available_fields, 761 passed |
| Deploy | — (lokal, belum commit/push) |

### Fix #8 — Integrasi 3 dataset referensi: test suite + capability matrix

| | |
|---|---|
| Tanggal | 2026-12-21 |
| File | `tests/test_reference_datasets.py` (baru), `README.md` (capability profile table, test count 689→722) |
| Masalah | Tiga dataset referensi (Daily Household, Data_Finance_6_Bulan, Financ - Transactions) belum punya test suite terintegrasi; capability profile belum didokumentasikan di README. |
| Akar | Fase 1 (arsitektur multi-dataset) selesai di sesi sebelumnya; fase 3 (testing & validasi) dan fase 9 (dokumentasi) belum dikerjakan. |
| Fix | (1) `tests/test_reference_datasets.py` — 33 test: profiling 3 dataset, auto-map, converter doc counts, ID strategy (source vs generated), duplicate-ID check, capability profile per dataset (C=supported, A/B=partial), lifecycle, guard behavior, normalizer edge cases. (2) README: capability profile matrix + missing fields per dataset, test count diperbarui ke 722. |
| Verifikasi | `pytest -q` → **722 passed, 0 failed** (33 test baru). `mypy financial_mcp/` → 0 error. Dataset A: 2414/2461 baris dikonversi (47 baris `#VALUE!` dilewati). Dataset B: 1200/1200 baris. Dataset C: 1365/1365 baris. |
| Pelajaran | Row count ≠ doc count: Dataset A punya 47 sel Excel error (`#VALUE!`) di kolom Amount yang secara desain harus dilewati, bukan difabrikasi. Test harus klaim angka konversi aktual, bukan jumlah baris file. |
| Log Keyword | test_reference_datasets, capability, reference datasets, Daily Household, Data_Finance_6_Bulan, Financ, #VALUE!, id_strategy, 722 |
| Deploy | — (lokal, belum commit/push) |

### Fix #7 — Arsitektur multi-dataset: schema flexible + capability profiles

| | |
|---|---|
| Tanggal | 2026-12-21 |
| File | `financial_mcp/schema/{aliases,capability,mapper,normalizer,profiler,converter}.py`, `financial_mcp/datasets/{models,repository,manager,lifecycle}.py`, `financial_mcp/es_client.py`, `financial_mcp/ingest.py`, `financial_mcp/tools/{datasets,capability_guard,transactions,analytics}.py`, `financial_mcp/config.py`, `financial_mcp/server.py`, `tests/{test_schema,test_multi_dataset,test_datasets}.py` |
| Masalah | Sistem terikat satu dataset global (`financial-transactions-active`); converter mengasumsikan header CSV tetap; `validate_transaction` menolak nilai `parent_category`/`source_account` yang nullable; tak ada capability awareness untuk tool/prompt; 3 dataset referensi (Daily Household, Data_Finance_6_Bulan, Financ - Transactions) tidak bisa terdaftar sebagai dataset independen. |
| Akar | 1) Alias global tunggal → tidak ada isolasi antar-dataset. 2) `ALIAS_TABLE` tidak mengenal kolom `Mode`, `Income/Expense`, `Title` → auto-map gagal. 3) `REQUIRED_FIELDS` mewajibkan semua 12 field → dataset tanpa `signed_amount`/`transaction_id` tak bisa divalidasi. 4) Tool analytics tidak memvalidasi capability sebelum query → hasil misleading untuk dataset minim. |
| Fix | (1) `dataset_alias_name()` / `dataset_index_prefix()` → alias & index per-dataset. (2) `ALIAS_TABLE` diperluas: `Mode→source_account`, `Income/Expense→transaction_type`, `Title/Note→description`. (3) `validate_flexible_doc()` + `validate_dataset_doc()` → field opsional nullable. (4) `TOOL_REQUIREMENTS` + `PROMPT_REQUIREMENTS` registry → `compute_profile()` menghasilkan status supported/partial/unsupported per tool. (5) `ingest_dataset_csv()` → pipeline CSV→profile→map→convert→ES. (6) 6 MCP dataset tools + `capability_guard` decorator. |
| Verifikasi | `pytest -q` → 689 passed, 0 failed. `mypy financial_mcp/schema/ financial_mcp/datasets/` → 0 error. Dataset A: 435/435 baris dikonversi, capability `get_financial_summary=partial`. Dataset B: 1200/1200 baris, subunit Decimal, `get_financial_summary=partial`. Dataset C: 739/739 baris, semua tool `supported`. |
| Pelajaran | Capability profile harus dihitung dari profiling file aktual, bukan dari nama kolom saja. Field yang tidak ada di source (mis. `signed_amount`) tidak boleh difabrikasi — tool harus melaporkan partial/unsupported dengan alasan eksplisit. |
| Log Keyword | multi-dataset, capability, schema, profiler, mapper, normalizer, converter, validate_flexible_doc, dataset_alias, ingest_dataset_csv, TOOL_REQUIREMENTS |
| Deploy | — (lokal, belum commit/push) |

### Fix #6 — Data sintetis TX-00003 tak valid: kategori/tipe/parent salah

| | |
|---|---|
| Tanggal | 2026-11-26 |
| File | `synthetic/transactions.json` |
| Masalah | TX-00003 memakai `category="Transfer"`, `type="Expense"`, `parent_category="Financial"` — ketiganya salah terhadap skema kanonik. `category` harus berupa label kategori yang dikenal (`CATEGORY_MAPPING`), bukan jenis transaksi; transfer ber-tipe `Transfer` tidak boleh ber-tipe `Expense`; dan parent transfer bukan `Financial`. Akibatnya `generate_actions` (yang memvalidasi tiap baris) melempar `ValueError` di baris 3 dari 5, sehingga pipeline tidak pernah sampai ke ingestion. |
| Akar | Data sintetis ditulis sebagai *tipe* transaksi alih-alih *kategori* — `type` dan `category` ditukar peran, dan parent diinferensikan asal. Transfer sesungguhnya: `category="Bank Transfer"` (kategori leaf di bawah parent `Internal`, parent-nya `Internal`), `type="Transfer"`, `pay_cycle=null`, `signed_amount<0`, `destination_account` terisi. |
| Fix | TX-00003 diperbaiki ke `category="Bank Transfer"`, `type="Transfer"`, `parent_category="Internal"`, `pay_cycle=null` (field lain sudah benar: `source=BNI`, `destination=BRI`, `amount=500000`, `signed=-500000`). |
| Verifikasi | `python -c "...validate_transaction per doc; generate_actions('synthetic/transactions.json', '__synth_test__')"` → **5/5 doc lolos** (sebelumnya gagal di doc ke-3). Suite penuh: `uv run pytest -q` → 517 passed, 1 warning. |
| Pelajaran | Data sample/sintetis harus divalidasi lewat pipeline sesungguhnya (skema kanonik + validator), bukan cuma "terlihat mirip". Skema kanonik memisahkan `type` (Expense/Income/Transfer) dari `category` (label daun `CATEGORY_MAPPING`); transfer = `Bank Transfer`/`Internal`, bukan `Transfer`/`Financial`. |
| Log Keyword | synthetic, TX-00003, Bank Transfer, Internal, generate_actions, category, type, parent_category |
| Deploy | — (lokal saja; belum commit/push) |

### Fix #5 — Validasi `destination_account` non-Transfer: cabang `else` tak terjangkau

| | |
|---|---|
| Tanggal | 2026-11-20 |
| File | `financial_mcp/es_client.py` (`validate_transaction`), `tests/test_es_client.py` |
| Masalah | `test_non_transfer_with_destination_rejected` dan `test_income_with_destination_rejected` gagal: `validate_transaction` tidak menolak Expense/Income dengan `destination_account != null`. |
| Akar | Rule non-Transfer diletakkan di cabang `else:` dari `if/elif Income/Expense/Transfer`. Karena validasi sebelumnya sudah menjamin `transaction_type in CATEGORY_MAPPING[category]`, dan mapping itu hanya menghasilkan tiga tipe itu, cabang `else` tak pernah dieksekusi. Rule-nya ada di bytecode tapi tak pernah terpanggil. |
| Fix | Rule dipindah menjadi guard eksplisit sebelum cabang `if/elif`: `if transaction_type != "Transfer" and destination_account is not None: raise`. Cabang `else:` dihapus. |
| Verifikasi | `uv run pytest -q` → 517 passed, 0 failed (sebelumnya 515 passed, 2 failed). |
| Pelajaran | `else` di akhir `if/elif` chain hanya akan jalan jika tak ada satu pun kondisi terpenuhi. Jika precondition sudah menjamin salah satu kondisi selalu benar, `else` adalah dead code — guard eksplisit lebih aman. |
| Log Keyword | non-Transfer, destination_account, else, unreachable, dead code, CATEGORY_MAPPING, es_client |
| Deploy | belum |

### Fix #4 — `monthly_report` prompt: rentang tanggal salah + tanpa validasi

| | |
|---|---|
| Tanggal | 2026-11-20 |
| File | `financial_mcp/server.py` (prompt `monthly_report`), `tests/test_server.py` (baru) |
| Masalah | Prompt `monthly_report(month="2026-02")` menghasilkan `end_date='2026-02-31'` — tanggal tak valid; bulan 30-hari dapat `-31`, bulan 28-hari dapat `-31`. Input `"2026-13"` tak ditolak dan lolos ke prompt. |
| Akar | Batas akhir bulan di-hardcode `f"{month}-31"` alih-alih dihitung (`calendar.monthrange`); tidak ada validasi format `YYYY-MM`. |
| Fix | Regex `^\d{4}-(0[1-9]\|1[0-2])$` + `ValueError` untuk input tak valid; akhir bulan dihitung `calendar.monthrange(year, mon)[1]`. |
| Verifikasi | `pytest tests/test_server.py -q` → 7 passed (2026-02→28, 2024-02→29, 2026-04→30, 2026-12→31, `"2026-13"`→ValueError). Suite penuh: 359 passed, 112 skipped, 0 failed. |
| Pelajaran | String template dengan konstanta di tempat semantik kalender = bug; gunakan library stdlib (`calendar`) dan validasi input di batas. |
| Log Keyword | monthly_report, YYYY-MM, monthrange, hardcode 31, calendar, ValueError |
| Deploy | belum |

### Fix #3 — Koreksi Fix #2: `coerce_count` terpisah dari `coerce_monetary`

| Field | Nilai |
|---|---|
| Tanggal | 2026-11-20 |
| File | `financial_mcp/tools/money.py`, `financial_mcp/tools/analytics.py`, `financial_mcp/tools/transactions.py`, `tests/test_money.py`, `tests/test_analytics.py`, `tests/test_transactions.py`, `docs/USER_MANUAL.md` |
| Masalah | Fix #2 memakai satu validator (`coerce_monetary`) untuk SEMUA angka: nilai uang **dan** hitungan (`tx_count`, `categories.tx_count`). Batas `abs ≤ 2^53−1` itu benar untuk uang (float64 kehilangan presisi), tapi salah untuk hitungan — `value_count` ES selalu `long`, dan count bisa sah jauh di atas 2^53 tanpa masalah presisi. Akibatnya transaksi legal ber-volume besar ditolak dengan pesan "monetary value failed validation", padahal nilainya tidak bermasalah. |
| Akar | Satu kontrak dipakai untuk dua semantik berbeda. Fix #2 memperbaiki masalah `int()` mentah tapi mengganti guard-nya dengan guard uang, bukan guard hitungan. |
| Fix | `money.py`: tambah `coerce_count(value, field)` — terima `int ≥ 0` (tanpa batas 2^53) dan float integral non-negatif terbatas; tolak `bool`, negatif, pecahan, non-finit, `None`/`str`/`bytes`/`Decimal`. `analytics.py` + `transactions.py`: `tx_count` / `categories.tx_count` dialihkan ke `coerce_count`; `total_income`/`total_expense`/`grand_total`/`categories.total`/`top_categories.total` tetap di `coerce_monetary`. `get_financial_summary.total_documents` tidak dikoersi sama sekali (bukan output moneter, dibaca langsung dari `hits.total`). Docs: bedakan tabel kontrak moneter vs count. |
| Verifikasi | `uv run pytest -q` → 430 passed (naik dari 391). Test baru: 4 kelas `TestCoerceCount*` di `tests/test_money.py` (terima int besar 10^20/2^200, tolak negatif/pecahan/bool/non-finit/tipe tak didukung; kontrak exception tanpa bocor nilai); `test_negative_tx_count_rejected` + `test_tx_count_above_2_pow_53_passes` (count 2^53+1 diterima sementara `coerce_monetary` menolak float yang sama — inilah pemisahan semantik yang jadi alasan fix ini); 5 parametrisasi `test_get_spending_by_category_rejects_bad_tx_count`. Satu test lama (`test_rejects_bad_tx_count[2**53+1]`) sengaja diubah: nilai itu kini SAH untuk count, jadi tesnya pindah ke `test_tx_count_above_2_pow_53_passes`. `mypy financial_mcp/` → 1 error pre-existing (stub pandas di `converter.py`, tidak terkait). |
| Pelajaran | Jangan pakai satu validator untuk dua semantik hanya karena keduanya "angka". Batas presisi float64 relevan untuk uang; untuk hitungan, batas yang benar adalah "bilangan bulat non-negatif". Test lama yang memakai nilai `2**53+1` sebagai "contoh buruk" menjadi FAIL saat semantik diperbaiki — itu tanda test-nya yang salah, bukan kodenya. |
| Log Keyword | coerce_count, coerce_monetary, tx_count, value_count, 2**53, precision guard, semantic split, Fix #2 correction |
| Deploy | — (lokal saja; belum commit/push) |

### Fix #2 — F-003: Koersi moneter fail-closed + rata-rata presisi

| Field | Nilai |
|---|---|
| Tanggal | 2026-11-20 |
| File | `financial_mcp/tools/money.py` (baru), `financial_mcp/tools/analytics.py`, `financial_mcp/tools/transactions.py`, `tests/test_money.py` (baru), `tests/test_analytics.py`, `tests/test_transactions.py`, `docs/USER_MANUAL.md` |
| Masalah | Nilai moneter ES (sum/value_count) sampai sebagai float64 → diam-diam kehilangan presisi di atas 2^53−1; sub-agregasi `avg` menghasilkan rata-rata float yang tidak presisi dan tidak terdokumentasi; `tx_count` dipaksakan `int()` yang bisa memotong desimal secara diam-diam |
| Akar | Tidak ada lapisan koersi di jalur output; `avg_per_tx` dihitung di ES (`{"avg": ...}`) bukan di sisi klien; `tx_count` memakai `int()` mentah |
| Fix | Modul `money.py`: `coerce_monetary` (reject bool, desimal, non-finit, abs>2^53−1, tipe tak didukung; raise `MonetaryCoercionError` tanpa menyimpan/meloloskan nilai mentah), `half_even_div` (banker's rounding presisi penuh tanpa float), `monetary_error` (envelope JSON: nama field saja, tanpa nilai). `get_spending_by_category`: hilangkan sub-agg `avg`; `avg_per_tx` = `half_even_div(total, tx_count)` (0 bila `tx_count==0`); koersi `grand_total`/`categories.total`/`categories.tx_count`. `get_financial_summary`: koersi `total_income`/`total_expense`/`top_categories.total`; `total_documents` **tidak** dikoersi moneter (dibaca langsung dari `hits.total.value` — hitungan, bukan nilai uang; dikoreksi di Fix #3). `query_transactions` (mode agregasi): koersi `total_expense`/`total_income`/`tx_count` (sekarang int, bukan float64). Kesalahan koersi → `{"error": "monetary value failed validation: <field>"}` tanpa hasil parsial, tanpa log nilai mentah. `docs/USER_MANUAL.md`: kontrak moneter, rumus `avg_per_tx`, `tx_count` int, pesan error. |
| Verifikasi | `uv run pytest -q` → 391 passed (termasuk 29 test F-003 baru di `tests/test_money.py`: accept/reject `coerce_monetary`, kontrak `MonetaryCoercionError` (field saja, tanpa nilai), 6 contoh `half_even_div` (5/2→2, 7/2→4, 5/3→2, 8/3→3, 1/2→0, 3/2→2) + negative + boundary + reject den≤0/bool/non-int; 8 test `get_spending_by_category` avg-per-tx int; 5 test error envelope `get_financial_summary`; 12 test error envelope agregasi `query_transactions` + valid aggregation int). `git diff --check` bersih. Catatan: `2**53+1` sebagai **int Python** diterima (presisi penuh, arbitrary precision) — guard hanya menolak *float* di atas 2^53−1. |
| Pelajaran | Koersi tipe dan batasan presisi di satu modul kecil (`money.py`) memudahkan audit dan pengujian ulang; hindari `int()` mentah di output moneter — selalu validasi dulu; `avg` sebagai sub-agregasi ES tidak terdokumentasi sebagai presisi penuh, jadi hitung rata-rata di sisi klien dengan integer exact arithmetic |
| Log Keyword | F-003, coerce_monetary, MonetaryCoercionError, half_even_div, 2**53, avg_per_tx, banker's, tx_count, monetary_error, value leak, no partial result |
| Deploy | — (lokal saja; belum commit/push) |

### Fix #1 — F-005: Validasi batas `limit` pagination

| Field | Nilai |
|---|---|
| Tanggal | 2026-11-20 |
| File | `financial_mcp/models.py`, `financial_mcp/tools/transactions.py`, `docs/USER_MANUAL.md` |
| Masalah | `limit` tanpa batas: `limit=0` diam-diam jadi 50 (falsy di `params.limit or 50`); `limit=-1` lolos sebagai `size=-1` ke ES → error generik; `limit=1000000` lolos → ditolak ES di batas 10k dengan pesan tidak informatif |
| Akar | `limit: Optional[int] = 50` tanpa constraint `ge`/`le`, dan fallback truthiness `params.limit or 50` di `transactions.py:168` |
| Fix | Hardening: `limit: int = Field(default=50, ge=1, le=10000)` (field non-optional agar `None` ditolak, bukan lolos); fallback truthiness `params.limit or 50` diganti `params.limit` langsung; docstring model + tool + USER_MANUAL disesuaikan |
| Verifikasi | `uv run pytest -q` → 287 passed (termasuk 13 test F-005 baru: batas valid 1/50/10000, default 50, reject 0/-1/-100/10001/1000000/**None**/string/float; koersi string numerik `"50"`→50 didokumentasikan; limit eksplisit sampai ke `size` ES; `size` raw-mode selalu int, tidak pernah `None`; aggregation tetap `size=0`). `git diff --check` bersih. |
| Pelajaran | Fallback truthiness (`x or default`) di parameter pagination menyembunyikan nilai eksplisit yang tidak valid — gunakan constraint model di satu tempat, lalu konsumsi nilai tanpa fallback |
| Log Keyword | F-005, limit, ge=1, le=10000, size |
| Deploy | — (lokal saja; belum commit/push) |
