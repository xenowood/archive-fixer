# Archive Fixer

Archive Fixer is a GTK 4 app for Ubuntu (Wayland or X11) that checks archives for errors, repairs what
can be repaired and extracts the files. It works with single and split archives. Your original archive
is never modified.

Supported: **ZIP, RAR, 7-Zip, TAR.GZ, TGZ and GZ**.

## UI mockup

```
+--------------------------------------------------------------------------+
| [ Open archive... ]              Archive Fixer               [ About ] x |
+--------------------------------------------------------------------------+
|  Archive     backup.7z.001  (7-Zip, 928.5 KB, 3 parts)   [ Add parts... ]|
|  Password    [ Only for encrypted archives          (o) ] [ Check again ]|
|  Extract to  Next to the archive                     [ Choose folder... ]|
|  > Parts: 3 found                                                        |
|                                                                          |
|  +--------------------------------------------------------------------+  |
|  | Errors found:                                                      |  |
|  |  * CRC Failed : photos/holiday-02.jpg                              |  |
|  +--------------------------------------------------------------------+  |
|  | Status   | File                  |     Size | Details              |  |
|  |----------+-----------------------+----------+----------------------|  |
|  | OK       | notes.txt             |  19.5 KB |                      |  |
|  | OK       | photos/holiday-01.jpg | 390.6 KB |                      |  |
|  | Damaged  | photos/holiday-02.jpg | 293.0 KB | checksum or data ... |  |
|  | OK       | report.pdf            | 244.1 KB |                      |  |
|  +--------------------------------------------------------------------+  |
|  v Debug info                                                            |
|  +--------------------------------------------------------------------+  |
|  | Archive Fixer 1.2.1 / Python 3.12 / Tools: 7-Zip ... / $ 7z t ...  |  |
|  +--------------------------------------------------------------------+  |
|  Contains file names and paths.        [ Clear log ] [Copy to clipboard] |
|                                                                          |
|  (spinner) progress text   [Cancel] [Open result folder]                 |
|                  [x] Keep damaged files          [ Repair and extract ]  |
+--------------------------------------------------------------------------+

  About window
+------------------------------------------+
|           [ About | License ]          x |
+------------------------------------------+
|                 (icon)                   |
|             Archive Fixer                |
|             Version 1.2.1                |
|   Check ZIP, RAR, 7-Zip and gzip ...     |
|   Created with the help of Claude ...    |
|    github.com/xenowood/archive-fixer     |
|        Copyright (c) 2026 xenowood       |
|     Released under the MIT License.      |
+------------------------------------------+
```

The button at the bottom right reads **Extract** for a healthy archive. **Debug info** is collapsed
until you open it. **Cancel** appears only while
work is running, and **Open result folder** only after extracting.

A capture of the running window, after repairing a damaged ZIP:

<p align="center"><img src="docs/screenshot.png" alt="Archive Fixer after a repair: three files verified, one unverified" width="860"></p>

## Install

Build the package, then install it:

```bash
./build-deb.sh
sudo apt install ./build/archive-fixer_1.2.1_all.deb
```

Start **Archive Fixer** from the app grid, or run `archive-fixer [files...]` in a terminal.

| Package | Needed for | Installed by the `.deb` |
|---|---|---|
| `python3`, `python3-gi`, `gir1.2-gtk-4.0`, `librsvg2-common` | the app | yes |
| `7zip` | ZIP and 7-Zip | yes |
| `unrar`, `7zip-rar` | RAR | recommended (multiverse) |
| `par2` | repair from `.par2` files | recommended |
| `rar` | repair with RAR recovery records and `.rev` files | no, install it yourself (proprietary) |

For full RAR support:

```bash
sudo add-apt-repository multiverse
sudo apt install unrar rar
```

To run from the source folder without installing:

```bash
sudo apt install python3-gi gir1.2-gtk-4.0 librsvg2-common 7zip
python3 src/archive_fixer.py
```

## Use

1. Click **Open archive...** or drop files on the window. For a split archive select all of its parts.
   They may lie in different folders. Missing some? Click **Add parts...** to add them.
2. The archive is tested right away. For an encrypted one, type the password and press **Check all parts**.
3. Click **Extract** or **Repair and extract**.

## Keep damaged files

The checkbox **Keep damaged files** (on by default) decides what happens to files that fail their checksum:

- **On:** they are saved in the folder `damaged/`. This also holds when the repair as a whole fails: the
  files that could still be read are kept instead of being thrown away, and the window says that the
  repair failed.
- **Off:** only verified files are kept. If no file can be verified, nothing is left behind and the app
  reports an error.

A damaged file is a file the archive's own checksum rejects. It may be partly right, so open it with care.

## Debug info

Open **Debug info** under the file list to see what the app did: versions of the app, Python and the
tools, the selected parts, the problems found, every command that was run with its exit code and output,
and why an operation stopped. **Copy to clipboard** puts all of it on the clipboard so you can paste it
into a bug report; **Clear log** empties the log.

It contains file names and folder paths, so look at it before you share it. It never contains the
password (it is replaced by `***`) or the contents of your files.

## What can be repaired

A checksum tells that data is wrong, not what it should have been. Exact repair of damaged contents needs
recovery data (PAR2 files, a RAR recovery record or `.rev` volumes). Without it, the app saves everything
that is still intact and tells you which files are not.

| Damage | What the app does | Result |
|---|---|---|
| Any format with `.par2` files | rebuilds the original with `par2` | exact, if there is enough recovery data |
| RAR with recovery record or `.rev` files | repairs or rebuilds volumes with `rar` | exact, if there is enough recovery data |
| 7-Zip: wrong header checksum | rewrites it and tests the whole archive | exact |
| ZIP: one of the two stored checksums is wrong | verifies the data against the other one | exact |
| ZIP: broken or missing directory, truncated file | reads entry by entry and writes a new ZIP | intact files are kept |
| TAR: wrong header checksum | corrects it | file is kept |
| TAR.GZ / GZ: truncated or corrupt | decompresses as far as possible, skips to the next readable file | partial |
| Damaged file data in ZIP, 7-Zip, RAR | extracts the rest and sets the damaged file aside | the damaged file is not restored |

7-Zip archives whose file index is destroyed or cut off (for example a truncated `.7z`) usually cannot
be recovered without PAR2 files.

### File states

| State | Meaning |
|---|---|
| **OK** | the content matches its checksum (for TAR.GZ: the whole stream does) |
| **Unverified** | the content is complete, but no checksum confirms it. Check the file before relying on it |
| **Damaged** | checksum or data error, or incomplete |
| **Lost** | nothing could be recovered |

A repaired ZIP or gzip archive can contain unverified files. They get a new checksum, so the new archive
tests as error-free even though their content may be altered. The app and the report say so.

## Where the files go

A healthy archive is extracted to a new folder named after it. A damaged one gets:

```
backup-recovered/
  files/              extracted files
  repaired-archive/   repaired copy of the archive (when one could be made)
  damaged/            partial or damaged files, kept for inspection
  REPORT.txt          state of every file
```

Existing folders are not overwritten; a number is added to the name.

## Split archives

| Style | Example |
|---|---|
| Numbered parts | `name.7z.001`, `name.zip.002`, `name.tar.gz.003` |
| Spanned ZIP | `name.z01`, `name.z02`, `name.zip` |
| RAR volumes | `name.part1.rar`, or `name.rar` + `name.r00` |
| `split` command | `name.tar.gz.aa`, `name.tar.gz.partaa` |

Select all parts in the file dialog (Ctrl or Shift click), or drop them all on the window. Parts in the
same folder as a selected one are found automatically, so picking one part is enough there. Parts from
other folders are linked, not copied, while you work with them. **Parts** lists what was found and what is
missing. A missing last part of numbered parts cannot be told from the names and shows up as a truncated
archive. Files from two different archives are refused.

## Limits

- Passwords are handed to `7z`, `unrar` and `rar` as command line arguments, so other users on the same
  computer could see them in the process list while the tool runs.
- Encrypted entries in a ZIP with a broken directory are extracted with 7-Zip only; the entry by entry
  recovery does not decrypt.
- Temporary copies are written to `~/.cache/archive-fixer` and removed afterwards. Large archives need
  free space there.
- Only open archives from people you trust with up-to-date `7zip` and `unrar` packages. The app does not
  limit how much an archive can expand to.

## Tests

```bash
sudo apt install 7zip zip unrar rar par2
python3 -m unittest -v tests/test_core.py
```

## Project layout

```
src/archive_fixer.py        GTK 4 interface
src/archive_fixer_core.py   analysis, repair, extraction (no GUI code)
tests/test_core.py          builds archives, damages them, checks the result
bin/archive-fixer           launcher installed to /usr/bin
data/                       desktop entry and icon
packaging/                  Debian control file, copyright and install hooks
tools/capture.py            drives the real window and saves screenshots
docs/screenshot.png         capture used in this README
build-deb.sh                assembles the .deb
CLAUDE.md                   how the project was made and tested with Claude
```

## Created with Claude

This program was created with the help of Claude (claude.ai), an AI assistant made by Anthropic.
See [CLAUDE.md](CLAUDE.md) for what Claude did and how it was tested.

## License

Released under the [MIT License](LICENSE).
