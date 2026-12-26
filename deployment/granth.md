# Granth Inventory

Open **Granth Inventory** in the DhruvDrive sidebar. The catalogue is shared among inventory members. Choose roles under **Administration → Users**. A platform superuser already has access. Reel Studio membership is independent.

| Role | Access |
| --- | --- |
| Inventory Viewer | Read the approved catalogue, counts, stock history and shared references |
| Inventory Volunteer | Viewer access plus photograph, enter, save drafts and submit stock observations |
| Catalogue Reviewer | Volunteer access plus review the queue, correct metadata, import photos or PDFs and approve catalogue-only records |
| Inventory Manager | Reviewer access plus stock approval, spreadsheet import and reports |
| Inventory Exporter | Viewer access plus approved inventory reports |

## Counting

Use **Record a book** for up to four photos of a single book. Pick the printed language. Include the title and publication pages when available. Check spelling and attribution against the originals. OCR confidence is a Tesseract text score. It does not establish that suggested metadata is correct. Select **Use edition** for an existing match, including a PDF edition. The catalogue keeps one title per normalized title and author, with separate editions for publication and contributor variants. A QR label opens the signed-in edition page.

Enter a consistent location such as *Library / Room A / Rack 2 / Shelf 4*. A **shelf count** replaces the total on that shelf. Include damaged, binding and reserved copies in the total, and count each copy in only one condition. **New arrivals** adds copies. **Distribute** and **Transfer** use only available copies. A manager approves physical changes. A pending submission that conflicts with an intervening change needs a fresh review. For the next book, use **Approve and scan next**.

## Importing and exporting

* **Bulk scan** accepts multiple photos or PDFs, a ZIP, selected personal Drive PDFs or a Drive folder with subfolders. Uploaded batches allow up to 100 files and 160 MB. ZIP archives allow 100 MB compressed, 160 MB expanded and 24 MB per member. Individual photo and PDF limits are 24 MB and 100 MB respectively. Each file starts as a draft. Photos can be grouped after scanning. PDFs stay separate.
* The worker reads the first five PDF pages, using extracted text where available and rasterizing up to three pages for OCR. It skips repeat PDFs by checksum within the contributor's queue and library. No copies are added automatically. Jobs can be paused, resumed and cancelled, with failed files retried separately. An in-progress scan may finish after cancellation.
* **Import sheet** accepts the first worksheet of an Excel workbook or UTF-8 CSV. Download the blank template, retain its headers, use values without formulas, and upload up to 2,000 rows or 8 MB at a time. Supply an Edition ID or a title with its details. Use one row per edition and shelf. Blank condition counts mean zero. Leave location and quantity blank for a catalogue-only row. Resolve any errors in your original file before confirming. Changes apply together. The import does not overwrite existing bibliographic metadata.
* **Reports** produces Excel and CSV. Use **Export results** from the catalogue to respect search filters or selected records. The physical inventory report has one row per shelf. Use the edition catalogue for titles without counts. Excel supports cover thumbnails for up to 500 editions. Downloads in **My jobs** expire after 24 hours. Treat downloaded spreadsheets and thumbnails as private copies.
* **My scanned Granths** lists the signed-in contributor's scans across batches. It requires recording and export access. **All scanned Granths** additionally requires review access. Open either report from **Review queue** or **Reports**. Each row shows one scan with its current status, contributor, and record link. Combined photos stay together. Skipped entries, merged source rows and manual counts without a scan are excluded. Scan quantities are observations. Use **Physical inventory** for approved stock totals.
* Scan reports include all available photographs as embedded Excel thumbnails by default for up to 500 scans. Clear **Include all photographs in Excel** for a smaller file. CSV includes photo counts and record links. Opening a link requires sign-in and permission to view the record.
* Uploaded originals count toward the contributor's storage and persist with their entries, including skipped entries. Approved originals are available to inventory viewers. Linked Drive PDFs retain their source file permissions and require matching checksums. Import previews, reference records, revision history and stock movements persist in the database.

## Group photos in a bulk scan

Open **My jobs**, select the scan and look for **Photos of the same Granth**. Reviewers can also open suggestions on individual drafts. The scan compares editable photo drafts across all pages in the same batch. Matching uses titles, authors and publishers, including spelling variations, plus file identity and ISBN. A strong match is still a suggestion.

1. Select **Review group** or **Choose photos manually**. Choose 2–4 photographs of a single edition. **Keep separate** dismisses the suggestion. You can still combine the photos manually.
2. Compare the images, open originals to read small print and correct each page type. Different volume, ISBN, edition, year or language values block combining. If a difference comes from recognition, correct that draft and save it before trying again.
3. Review names, publisher, contributors and other details. Expand the different readings to select one or type a correction. Confirm the edition and choose **Combine into one draft**. The app keeps the originals and defaults to **Catalogue only**. Enter a physical count separately only when known.
4. Before approval, **Ungroup photos** restores the original drafts, labels and readings. This discards edits made to the combined draft, and records the change in revision history. For a submitted draft, a reviewer must return it for editing first.

The command `python manage.py granth_regroup BATCH_ID` classifies previously scanned photos. Use `--refresh` to repeat page classification. It keeps original bibliographic fields and reviewed suggestions. It skips submitted or approved entries, linked editions, grouped drafts, stock entries and PDFs. Suggestions are calculated on opening the scan and require confirmation. The command does not post stock or combine records.

## Server setup

1. Install the project requirements and the system packages for Poppler, Tesseract and the eng, hin, guj, san and mar language packs. Back up the database and the existing storage volume. Apply migrations, run the existing setup_rbac command and collect static files.
2. For enhanced OCR the reference host uses llama.cpp build b13171 on port 8084, bound to loopback. The weights come from unsloth/Qwen3-VL-4B-Instruct-GGUF at revision 00c00da0690c4b14b5539b02c4ea5d7c9102b35e. Verify both files and use the paths in flowdrive-granth-vision.service.

| Local model filename | SHA-256 |
| --- | --- |
| granth-Qwen3-VL-4B-Instruct-Q4_K_M.gguf | d4dcd426bfba75752a312b266b80fec8136fbaca13c62d93b7ac41fa67f0492b |
| granth-mmproj-F16.gguf | 1b9f4e92f0fbda14d7d7b58baed86039b8a980fe503d9d6a9393f25c0028f1fc |

3. Install the two flowdrive-granth systemd units from this directory. Adjust the NFS mount check, private work directory and binary paths for the deployment. Enable and start the units after daemon-reload. Reload the web application. The worker needs read access to the original files and write access to its private report directory and database. Keep a single worker per database. Interrupted scans and exports are requeued at startup.
4. The local text model configured for Reel Studio assists native PDF text. Set GRANTH_LOCAL_AI=false to use only local text extraction, Tesseract and labelled-field parsing. Neither model can approve inventory changes.
5. Check the two service journals, the application log, the signed-in catalogue, sample template downloads and the queue. Run the inventory tests with the Django test runner, using an empty DJANGO_FORCE_SCRIPT_NAME and testserver in DJANGO_ALLOWED_HOSTS.
