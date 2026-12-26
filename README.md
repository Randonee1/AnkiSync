# AnkiSync

Sync your Anki collection with AnkiWeb, back it up locally, compare versions and restore individual notes. Keep add-ons the same on every computer and push backups through a private GitHub repository. Do it from a window in Anki or from the command line.

[Download AnkiSync v0.6.0](https://github.com/Randonee1/AnkiSync/releases/download/v0.6.0/AnkiSync-0.6.0.ankiaddon) · [Release notes](https://github.com/Randonee1/AnkiSync/releases/latest) · [Command](https://github.com/Randonee1/AnkiSync/releases/download/v0.6.0/ankisync) · [Backup checker](https://github.com/Randonee1/AnkiSync/releases/download/v0.6.0/ankisync-check.pyz)

**New in 0.6.0** — [Sync add-ons and their settings](#sync-add-ons) between computers. [Back up automatically](#back-up-after-every-sync) whenever Anki syncs. Several computers can now share one private repository.

## Quick start

1. Install Git and open Anki Desktop 25.02.7 or later.
2. Choose **Tools → Add-ons → Install from file** and select the downloaded `.ankiaddon` file. Restart Anki.
3. Open your profile, let AnkiWeb finish syncing, then choose **Tools → AnkiSync**.
4. Select **Back Up Locally**. Leave Anki open. You can make your first backup without a GitHub account.

AnkiSync uses Anki's own AnkiWeb login and keeps your sync settings unchanged. A backup saves the collection database, including review history, along with media, an add-on list and a verification manifest. It skips duplicate snapshots.

**Upgrading from an earlier version** — Install the new add-on and restart Anki once. Your existing history and repository settings carry over. The snapshot format is unchanged.

## Sync with AnkiWeb

| To | Use |
| --- | --- |
| Keep computers and phones up to date, including reviews, media and card styles | **Sync with AnkiWeb** |
| Keep add-ons and their settings the same on every computer | [`ankisync addons`](#sync-add-ons) |
| Keep older versions you can go back to | **Back Up Locally** and **Back Up & Push** |

**Sync with AnkiWeb** does the same as the Sync button in Anki. It merges changes from both sides, then waits for media to finish. Log in once with Anki's Sync button first.

Sometimes AnkiWeb and your computer cannot be merged and one copy has to replace the other. AnkiSync never makes that choice. It stops without changing anything. Back up first, then click **Sync** in Anki's main window and choose which copy to keep.

GitHub backups are not a sync method. Reviews from two computers cannot be merged there.

## Use the command line

Sync, back up and push with one command. Anki can be open or closed.

Download the [ankisync command](https://github.com/Randonee1/AnkiSync/releases/download/v0.6.0/ankisync) to a folder on your `PATH`. It needs Python 3.9+ and Git.

```sh
install -m 755 ankisync ~/.local/bin/ankisync
ankisync
```

| Command | Result |
| --- | --- |
| `ankisync` or `ankisync status` | Shows whether Anki is open, what is waiting to sync and the last backup |
| `ankisync sync` | Syncs cards and media with AnkiWeb, then waits until both finish |
| `ankisync backup` | Saves a local backup |
| `ankisync push` | Saves a local backup and pushes it to GitHub |
| `ankisync addons` | Syncs add-ons and their settings through GitHub. Lists the changes and asks first |
| `ankisync sync addons push` | Runs all three in order and stops at the first failure |
| `ankisync auto on` | [Backs up after every sync](#back-up-after-every-sync). Turn it off with `ankisync auto off` |
| `ankisync connect owner/repository` | Chooses the private GitHub repository for `push` and `addons`. Needed once on each computer |

**While Anki is open**, the command asks the AnkiSync add-on to do the work. If Anki is already syncing, it waits for its turn.

**While Anki is closed**, the command uses the Python and sync code inside your installed Anki. It reads your saved AnkiWeb login from Anki's preferences and never changes them. Log in once in Anki first. Opening Anki during those few seconds shows a message that the collection is in use. Wait for the command to finish, then open it again.

The command exits with 0 on success and 1 on failure, so you can use it in scripts and scheduled jobs. With several profiles, the open one is used. Choose another with `--profile`.

If the command cannot find Anki's Python, open Anki first. To work with Anki closed on such a system, install the `anki` package in the same version as your app and point to it:

```sh
python3 -m venv ~/.ankisync
~/.ankisync/bin/pip install anki==25.2.7
export ANKISYNC_PYTHON=~/.ankisync/bin/python
```

## Back up after every sync

```sh
ankisync auto on
```

From then on, a backup follows every successful sync with AnkiWeb, after its media has finished. This covers the Sync button, Anki's automatic sync when you open or close it, and `ankisync sync`. With a private repository connected, the backup is also pushed there. Nothing is saved if nothing changed.

While Anki is open, this happens in the background. When you close Anki, the backup is saved first and Git finishes the upload on its own. If an automatic backup fails, Anki shows a short message, `ankisync status` shows the reason, and the next sync tries again.

The setting applies to one profile on one computer and is off until you turn it on. Restart Anki after updating the add-on. Each backup reads all media, so closing Anki can take noticeably longer with a very large collection. AnkiSync packs old backups from time to time to keep the history small.

## Sync add-ons

AnkiWeb does not sync add-ons. `ankisync addons` does it through your private GitHub repository. Set up the repository [as described below](#use-github), then run this on each computer:

```sh
ankisync connect owner/repository
ankisync addons
```

The command compares both sides, lists what it would upload, install or remove, and asks before changing anything. Restart Anki afterwards if it is open. Changes made on two computers are combined. If both changed the same part of an add-on, you choose a version. The other one stays in the Git history.

| Add-on | What AnkiSync does |
| --- | --- |
| Installed from AnkiWeb | Records the AnkiWeb page and version. Anki keeps offering updates, and the updated version syncs to your other computers |
| Installed from AnkiWeb and changed by you | Recognizes this by comparing it with the original. Saves your version together with the original and turns off Anki's updates for it, so they cannot overwrite your changes |
| Your own, or from another Git repository | Records its homepage or Git address and an installable copy. A linked folder or Git checkout is uploaded but never overwritten. Continue to develop it in its own repository |

Enabled states, changed settings and `user_files` sync too. These stay on each computer: settings that look like keys, tokens or passwords, settings that contain local paths, caches, and AnkiSync's own settings. Secrets that an add-on saves in its own files are not recognized. An add-on that does not support the installed version of Anki is left alone.

Add-ons run code on your computer. Only use a repository that nobody else can write to. For scripts, `ankisync addons --yes` skips the question and prefers the later version. It still leaves an add-on alone if it cannot tell which version is later.

Add-ons are stored on the `addons` branch: `addons.json` lists them, `files` holds the installable copies, `originals` the unmodified versions, and `settings` and `user_files` the rest.

## Find a backup

Open **History**, select a date and choose **Export Backup**. Hover over a date for card, review, media and add-on counts. The folder icon opens the local Git storage location.

History shows the 100 most recent local versions. Older commits stay in Git. Each profile path has its own history, so renaming or moving a profile changes where AnkiSync looks for backups.

## Compare backups and restore a note

1. Open **History**, select a backup and choose **View Changes**. The initial comparison uses the preceding backup. For the oldest listed backup it uses **Current collection** instead.
2. Use the selectors to compare any two listed versions, or choose **Current collection** on the right to see changes since a backup. **Refresh** captures the current state again. Comparing reads temporary database copies and creates no commits.
3. Check the counts for added, modified and deleted notes and new or removed review entries. Search by field text, tag, note type or note ID. Select a note to compare fields and tags side by side. Formatting and media references appear as literal markup.
4. If both backups contain the note, choose **Earlier backup** or **Later backup**. Select **Restore Note** to preview the saved version against the actual note in Anki, including any edits made since the last backup. Choose **Cancel** to leave it alone.
5. Confirm to restore the fields and tags of this one note. If the note is missing, select a regular destination deck and choose **Recreate Note**. After closing AnkiSync, use **Edit → Undo** in Anki to reverse the restore.

AnkiSync saves a local backup before writing, reusing an identical snapshot if available. It stops if backup fails, the note changed after preview, the ID or GUID conflicts, or the field layout is incompatible. Recovery uses Anki's normal edit operations. A later AnkiWeb sync can propagate the change.

Existing cards keep their scheduling and review history. Anki can generate new cards from restored fields. Recreating a deleted note gives it a new ID and new cards, without its former scheduling or review history. No media files are restored. Use **Export Backup** if you need the original media or the full historical collection.

## Use GitHub

**Use a private repository just for AnkiSync.** Your computers can share it. This public project distributes the software. Never upload personal collections here.

1. Create an empty private repository with no initial files. Make sure GitHub SSH access works with `ssh -T git@github.com`.
2. In **AnkiSync → GitHub**, enter `owner/repository` or paste a GitHub URL. From the command line, use `ankisync connect owner/repository` and `ankisync push` instead of steps 2 and 3.
3. Choose **Back Up & Push** and confirm the destination.

Each push includes the full local backup history. SSH protects data in transit. Anyone with read access to the repository can read the stored files, including older versions. AnkiSync checks for public access before pushing. An upload that finishes while Anki closes relies on the check made earlier in the same session. A failed push leaves your local backup intact.

**Download Copy** retrieves the latest version. If several computers use the repository, choose one. Both downloads and exports create a new, verified folder and leave your active collection untouched. Each computer keeps its own backup history. The first one uses the `main` branch and the others use `computers/<name>`, so they never overwrite each other. AnkiSync refuses a repository that contains other files.

<details>
<summary>Backup contents and privacy</summary>

| Path | Contents |
| --- | --- |
| `profiles/<profile>/collection.anki2` | A consistent SQLite snapshot of committed data, including decks, notes, templates and scheduling |
| `profiles/<profile>/collection.media/` | Media, fonts, styles and other card assets |
| `addons/installed.json` | Add-on IDs, names, reported versions, timestamps and enabled states |
| `manifest.json` | Format and software versions, platform, profile, timestamp, counts and SHA-256 checksums |

Backups exclude account preferences, add-on code and configuration, add-on user files (see [Sync add-ons](#sync-add-ons)), media indexes, SQLite sidecars, logs and the trash. Checksums detect missing or changed data. Only open backups from sources you trust.

</details>

<details>
<summary>Verify a backup or create a development copy on Linux</summary>

With Python 3.9+ and the standard SQLite module, run the [backup checker](https://github.com/Randonee1/AnkiSync/releases/download/v0.6.0/ankisync-check.pyz) against an exported folder or a fresh clone. Replace OWNER and the example repository name with your private repository.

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

While the profile is open, the add-on watches a private temporary folder in the profile's AnkiSync storage. A request asks for one snapshot of the current database, or for one of the four fixed `ankisync` actions. The add-on accepts no paths, options or other commands and opens no network port. A push request can only use the repository chosen in the AnkiSync window or with `ankisync connect`, with the same check for public access.

AnkiSync uses Anki's collection task queue and a short transaction to stage the database and its write-ahead log together. SQLite reads committed changes from that private copy. AnkiSync compares it with the open collection and verifies the snapshot before updating Git. Transient locks are retried for up to 10 seconds. If AnkiWeb or media sync is active, let it finish and retry. Failed captures leave the previous backup intact.

With Anki closed, the same Python entry point uses SQLite's online backup API directly.

</details>

## Build and test

Run from the project root with Git and Python 3.9+.

```sh
python3 -m unittest discover -s tests -v
python3 build.py
```

Builds go to `dist/`. Tests use disposable databases and local Git repositories. Install the optional `anki==25.2.7` or `anki==26.11` Python package to include the collection, recovery, scheduling and undo tests.
