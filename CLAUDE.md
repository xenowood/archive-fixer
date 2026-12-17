# CLAUDE.md

This project was created and tested with the help of Claude (claude.ai), an AI
assistant made by Anthropic.

## What Claude did

- Designed the user interface from the project owner's requirements.
- Wrote the application code, the tests, the icon, the desktop entry, the Debian packaging and the
  documentation.
- Captured `docs/screenshot.png` from the running app with `tools/capture.py`.

## How it was tested

- Claude's sandbox ran **Ubuntu 24.04**, not 26.04: Python 3.12, GTK 4.14, 7-Zip 23.01, RAR/UnRAR 7.00.
  The app has **not** been run on Ubuntu 26.04. Please check it there.
- `tests/test_core.py` (34 tests) passed. It builds archives, damages them and compares the extracted
  files with the originals.
- Several hundred randomly damaged archives were run through the repair code to check that no file is
  reported as OK when its content differs from the original.
- The GTK window was run on a headless Weston (Wayland) compositor: opening a damaged ZIP, repairing it
  and showing the About window. File dialogs, drag and drop, the password field, the Cancel button and
  "Open result folder" were not exercised. The parts table, the kept password and an encrypted split 7z with parts in two folders were driven in the real window (calling the load code directly, not the file dialog).
- The debug section (including Copy to clipboard) and the Keep damaged files checkbox were run in the
  real window; the clipboard content was not read back, only that text was placed on it. Passwords are
  hidden in the log (tested).
- The `.deb` was built and installed in the sandbox. The installed launcher could not start there
  because of how the sandbox's `/usr/bin/python3` is set up.

## Notes for working on this code with Claude

- `src/archive_fixer_core.py` has no GUI imports. Put logic there and keep `src/archive_fixer.py` thin.
- Never modify the user's original archive. Repairs work on copies.
- Never report a file as OK unless a checksum confirms it.
- The version is defined in `packaging/control` and `__version__` in the core; `build-deb.sh` stops if
  they differ.
- There are no keyboard shortcuts, on purpose.

Licensed under the MIT license (see `LICENSE`).
