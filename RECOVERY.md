# Phase 4 recovery runbook

## Before enabling the weekly job

1. Save a unique random single-line passphrase with at least 32 characters in a password manager. Keep an independent recovery copy. Retain previous versions until their archives expire.
2. Add it as the Actions repository secret `BACKUP_PASSPHRASE`. Keep the existing HTTPS `APP_URL` and `VENUE_API_TOKEN` settings. The workflow refuses to export if encryption is unconfigured. Never include credentials in URLs, tickets or logs.
3. Deploy the matching API and workflow together. After deployment run Weekly Off-Site Backup and verify all stages, including the isolated restore, encryption check, upload and status callback. The only uploaded file should end in `.json.gpg`. Keep an independent private copy outside GitHub.
4. Look for the verified timestamp in Backups. An unknown or overdue status requires checking the workflow. A successful download alone does not establish recovery. Sensitive downloads from the website are plaintext, so use a private encrypted folder.

## Rehearsal on a private machine

Use trusted archives only. Select an empty directory outside synced folders and source control. Unzip the Actions download there. From the repository root, use GnuPG and Python, replacing the paths with private local paths. GnuPG prompts for the stored passphrase.

```text
gpg --output /private/backup.json --decrypt /private/archive.json.gpg
python scripts/restore_json_backup.py /private/backup.json /private/rehearsal.db
```

The command verifies the manifest, tables, sequence counters, attached files, integrity and foreign keys. A fresh target invalidates old signed sessions and adds a 15-minute vehicle cooldown. Existing targets retain ledger entries and revocations. Never run the CLI against a database in use. Keep an independent copy and stop all writers before using the explicit overwrite option. Test the recovered database offline, with vehicle access disabled. Open representative files and confirm record counts, including Trash, before cutover.

The current CLI rejects legacy pairs that lack the new manifest. For earlier split exports use the matching historical CLI only in an isolated offline folder against a new database, with both JSON files. Independently check the attachment inventory and data before considering migration. Older exports cannot prove that the parts came from the same snapshot.

## Storage and recovery constraints

- Local ZIP restore expects a compatible manifest, up to 200 MiB per member, 500 MiB expanded and 510 MiB compressed. Use full JSON for larger backups. The restore route alone accepts a 512 MiB request. Local ZIP cutover embeds referenced files into the staged database so the database transaction covers their bytes. Existing disk files are retained. Stop other writer processes before restoring.
- Run the desktop server with `python app.py` for hourly rotation checks. Optional off-machine storage uses an existing directory specified by `BACKUP_COPY_DIR`. Keep that location private. An external WSGI launcher needs its own scheduler.
- Use a fresh, isolated Turso database for migration. Start from the recovered SQLite database with files embedded. Set `TELEMETRY_DATA_DIR` to a private directory containing it as `telemetry.db`, point the migration environment at the empty staging destination, and run `python scripts/migrate_to_turso.py`. Abandon a partial target and retry with a fresh target. Verify content and capacity before changing service configuration. Keep the original database available for rollback.
- Attachment bytes stream in chunks. The relational metadata and rows still need to fit in one database read batch, and the offline restore needs memory for the JSON. If provider size or duration limits intervene, keep the last verified archive and take a provider snapshot before attempting recovery. Do not cut over on a failed job.
