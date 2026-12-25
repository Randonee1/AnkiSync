# AnkiSync

Back up your Anki collection locally. Push a copy to a private GitHub repository when you choose.

[Download AnkiSync](https://github.com/Randonee1/AnkiSync/releases/download/v0.2.0/AnkiSync-0.2.0.ankiaddon) · [Release notes](https://github.com/Randonee1/AnkiSync/releases/latest) · [Backup checker](https://github.com/Randonee1/AnkiSync/releases/download/v0.2.0/ankisync-check.pyz)

## Quick start

1. Install Git and open Anki Desktop 25.02.7 or later.
2. Choose **Tools → Add-ons → Install from file** and select the downloaded `.ankiaddon` file. Restart Anki.
3. Open your profile, let AnkiWeb finish syncing, then choose **Tools → AnkiSync**.
4. Select **Back Up Locally**. Leave Anki open. You can make your first backup without a GitHub account.

AnkiSync keeps your AnkiWeb settings unchanged. It saves the collection database, including review history, along with media, an add-on list and a verification manifest. It skips duplicate snapshots.

**Upgrading from 0.1.x** — Install the new add-on and restart Anki once. Your existing history and repository settings carry over. The snapshot format is unchanged.

## Find a backup

Open **History**, select a date and choose **Export Backup**. Hover over a date for card, review, media and add-on counts. The folder icon opens the local Git storage location.

History shows the 100 most recent local versions. Older commits stay in Git. Each profile path has its own history, so renaming or moving a profile changes where AnkiSync looks for backups.

## Use GitHub

**Use a dedicated private repository for each profile.** This public project distributes the software. Never upload personal collections here.

1. Create an empty private repository with no initial files. Make sure GitHub SSH access works with `ssh -T git@github.com`.
2. In **AnkiSync → GitHub**, enter `owner/repository` or paste a GitHub URL.
3. Choose **Back Up & Push** and confirm the destination.

Each push includes the full local backup history. SSH protects data in transit. Anyone with read access to the repository can read the stored files, including older versions. AnkiSync checks for public access before pushing. A failed push leaves your local backup intact.

**Download Copy** retrieves the latest version from `main`. Both downloads and exports create a new, verified folder and leave your active collection untouched. If the remote branch has independent changes, AnkiSync stops the push. Download a copy and compare the versions before proceeding.

<details>
<summary>Backup contents and privacy</summary>

| Path | Contents |
| --- | --- |
| `profiles/<profile>/collection.anki2` | A consistent SQLite snapshot of committed data, including decks, notes, templates and scheduling |
| `profiles/<profile>/collection.media/` | Media, fonts, styles and other card assets |
| `addons/installed.json` | Add-on IDs, names, reported versions, timestamps and enabled states |
| `manifest.json` | Format and software versions, platform, profile, timestamp, counts and SHA-256 checksums |

Backups exclude account preferences, add-on code and configuration, add-on user files, media indexes, SQLite sidecars, logs and the trash. Checksums detect missing or changed data. Only open backups from sources you trust.

</details>

<details>
<summary>Verify a backup or create a development copy on Linux</summary>

With Python 3.9+ and the standard SQLite module, run the [backup checker](https://github.com/Randonee1/AnkiSync/releases/download/v0.2.0/ankisync-check.pyz) against an exported folder or a fresh clone. Replace OWNER and the example repository name with your private repository.

```sh
umask 077
git clone --branch main git@github.com:OWNER/anki-data.git anki-data
python3 ankisync-check.pyz anki-data --copy-to anki-dev
```

The checker verifies the snapshot before copying the database and media into a new directory. Open `anki-dev/collection.anki2` in an isolated test environment. Omit `--copy-to` to verify without creating a copy.

</details>

<details>
<summary>Back up an open collection from a local script</summary>

Anki Desktop can hold an exclusive SQLite lock for the entire session. Use AnkiSync 0.2.0 or later in both the add-on and the script. The existing Python entry point, `Repository.save(source)`, detects the matching open profile. Run the script as the same OS user on the computer running Anki. A direct SQLite connection from another process can still report a lock.

While the profile is open, the add-on watches a private temporary folder in the profile's AnkiSync storage. A request asks for one snapshot of the current database. The add-on accepts no destination paths or commands, opens no network port, and never pushes in response to a request.

AnkiSync uses Anki's collection task queue and a short transaction to stage the database and its write-ahead log together. SQLite reads committed changes from that private copy. AnkiSync compares it with the open collection and verifies the snapshot before updating Git. Transient locks are retried for up to 10 seconds. If AnkiWeb or media sync is active, let it finish and retry. Failed captures leave the previous backup intact.

With Anki closed, the same Python entry point uses SQLite's online backup API directly.

</details>

<details>
<summary>Build and test</summary>

Run from the project root with Git and Python 3.9+.

```sh
python3 -m unittest discover -s tests -v
python3 build.py
```

Builds go to `dist/`. Tests use disposable databases and local Git repositories. Install the optional `anki==25.2.7` Python package to include the real collection, undo and reopen test. The desktop interface has been tested on macOS with Anki 25.02.7.

</details>
