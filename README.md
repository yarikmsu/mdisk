# mdisk

Brings the photos, videos and files that a Mail.ru Cloud account has and iCloud lacks into iCloud Photos
and iCloud Drive. It never changes anything on Mail.ru, and never changes, overwrites or deletes what is
already in Photos or iCloud Drive.

## What it needs

- macOS with iCloud Photos on, [uv](https://docs.astral.sh/uv/) and rclone (`brew install uv rclone`).
- Git and internet access for the first run. uv installs the pinned `ydisk` dependency from GitHub.
- An rclone remote named `mailru` (`rclone config`), with an app password made in the Mail.ru settings.
  rclone keeps it in its own settings file; mdisk never reads it.

## Steps

Each step can be stopped with Ctrl-C and run again; it continues where it stopped.

| Command | What it does |
|---|---|
| `./mdisk check` | Mail.ru answers, the Photos library can be read, iCloud Photos is on, free disk space |
| `./mdisk list` | saves the list of files on Mail.ru |
| `./mdisk match` | compares the list with the Photos library |
| `./mdisk fetch` | downloads what may be missing, checks each file, and compares the pictures |
| `./mdisk review` | opens a page with the pairs you decide on; `--sample 40` shows some automatic marks |
| `./mdisk import` | shows what would be added; `--apply` adds it, `--limit 20` only a few |
| `./mdisk status` | what became of each file; the unfinished ones are in `out/left.csv` |

After an import, run `list`, `match` and `status` again: every file should be accounted for.
Drive copies with uploads still pending or failed stay in `out/left.csv` with the reason reported by macOS.
Photos items that haven't synced to iCloud also stay in `out/left.csv`.
If a recorded iCloud Drive copy goes missing or changes size, `status` lists it in `out/left.csv`.
Run `fetch` and `import --apply` to restore it to its recorded Drive destination. Move any replacement at
that destination aside first.

## How a file is decided

1. Even when the time and size match an item in Photos, the file is downloaded and checked.
2. A matching Photos fingerprint marks the file as already there.
3. Nothing in Photos at that time, or whole hours from it, nor with that size: imported.
4. Otherwise the pictures are compared. The same picture, with no more pixels than the one in Photos, is
   marked "already there" for a single-frame photo when the file sizes differ and there is no competing match.
   You decide about the rest, including animations, same-size photos and videos without matching fingerprints.

Of several Cloud files with the same content only one is brought over. What you import and then delete in
Photos is not brought again, also when the file was moved on Mail.ru.

A mark "already there" holds only while that item is in Photos. The modified time on Mail.ru counts as
the capture time only in `Camera Uploads`; elsewhere only a date inside the file does. A file with no date is
never imported, as Photos would show it under today.

Imports go into the album "From Mail.ru Cloud", and files from any folder but `Camera Uploads` also into an
album named after their folder. Files Photos explicitly rejects, files of unsupported types and videos macOS
can't play go to `Mail.ru Cloud` in iCloud Drive. Interrupted Photos imports stay retryable. `Thumbs.db` and
anything in a `.nosync` folder stay unfinished in `out/left.csv`, as iCloud Drive doesn't upload them.

If Photos shows an import at another time than Mail.ru had, it is listed in `out/wrong-times.csv`. This
happens when a file has no time zone inside.

If an import stops and Photos has a newly matching item whose identity cannot be verified, the download is
kept. Run `fetch` and `review` to check the pair and confirm whether to import the file.

## For another person

Photos and iCloud Drive are those of the macOS user who runs the tool. So run it in that person's own macOS
account, with a copy of this project that has no `out` folder, and with their own `mailru` remote.

## When you are done

1. Delete the app password in the Mail.ru settings, then run `rclone config delete mailru`.
2. Once all files are accounted for, delete the `out` folder if you no longer need its downloads or import history.

## Tests

`uv run pytest`. They use made-up files and never reach Photos, iCloud Drive or Mail.ru.

## License

[MIT](LICENSE)
