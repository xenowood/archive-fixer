"""Analyse, repair and extract archives. No GUI code here.

Originals are never modified: every repair works on copies and writes to a new folder.
"""
import bz2
import glob
import mmap
import os
import re
import shlex
import shutil
import signal
import platform
import struct
import subprocess
import tarfile
import tempfile
import threading
import time
import zipfile
import zlib
from dataclasses import dataclass, field

__version__ = "1.2.1"
APP_NAME = "Archive Fixer"
APP_ID = "org.xenowood.ArchiveFixer"
REPO_URL = "https://github.com/xenowood/archive-fixer"
COPYRIGHT = "Copyright \u00a9 2026 xenowood"
COMMENTS = ("Check ZIP, RAR, 7-Zip and gzip archives for errors, repair what can be "
            "repaired and extract the files. Created with the help of Claude, "
            "an AI assistant made by Anthropic.")

LICENSE_TEXT = """MIT License

Copyright (c) 2026 xenowood

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated documentation files (the "Software"), to deal in the Software without restriction, including without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE."""

# File states
OK = "ok"                    # checksum verified
UNVERIFIED = "unverified"    # content complete, but no checksum confirms it
DAMAGED = "damaged"          # checksum or data error, or incomplete
MISSING = "missing"          # listed, but nothing could be recovered

CHUNK = 1 << 20


class ArchiveError(Exception):
    pass


class Cancelled(ArchiveError):
    pass


class PasswordNeeded(ArchiveError):
    pass


@dataclass
class Entry:
    name: str
    size: int = 0
    status: str = OK
    note: str = ""


@dataclass
class ArchiveSet:
    """One archive, which may consist of several part files."""
    kind: str                 # zip, rar, 7z, tar.gz, gz
    name: str                 # file name without archive and part suffixes
    parts: list               # part paths in order
    layout: str = "single"    # single, numbered, zipspan, rarvol
    missing: list = field(default_factory=list)

    @property
    def first(self):
        return self.parts[0]


@dataclass
class Report:
    archive: ArchiveSet
    entries: list = field(default_factory=list)
    problems: list = field(default_factory=list)
    has_par2: bool = False

    @property
    def healthy(self):
        return not self.problems and all(e.status == OK for e in self.entries)


@dataclass
class Result:
    output_dir: str
    files_dir: str
    entries: list
    notes: list
    repaired_archives: list = field(default_factory=list)
    failed: bool = False        # the repair failed, but damaged files were kept

    def count(self, status):
        return sum(1 for e in self.entries if e.status == status)

    def summary(self):
        parts = [f"{self.count(OK)} verified"]
        for status, label in ((UNVERIFIED, "unverified"), (DAMAGED, "damaged"), (MISSING, "lost")):
            if self.count(status):
                parts.append(f"{self.count(status)} {label}")
        return ", ".join(parts)


def _printable_command(args):
    """The command line with passwords hidden."""
    hidden = [re.sub(r"^(-h?p).+", r"\1***", a) if re.match(r"-h?p.", a) and not a.startswith("-p-") else a
              for a in args]
    return " ".join(shlex.quote(a) for a in hidden)


class Job:
    """Progress reporting and cancellation shared by one operation."""

    def __init__(self, progress=None):
        self.cancelled = threading.Event()
        self._progress = progress
        self._proc = None
        self.log = []                 # lines for the debug view

    def note(self, text):
        self.log.append(text)

    def say(self, text):
        if self._progress:
            self._progress(text)

    def check(self):
        if self.cancelled.is_set():
            raise Cancelled("Cancelled")

    def cancel(self):
        self.cancelled.set()
        proc = self._proc
        if proc and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    def run(self, args, cwd=None):
        """Run a tool and return (exit code, output). Never prompts."""
        self.check()
        env = dict(os.environ, LC_ALL="C.UTF-8")
        self._proc = subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      start_new_session=True)
        started = time.monotonic()
        out = self._proc.communicate()[0].decode("utf-8", "replace")
        code = self._proc.returncode
        self._proc = None
        self.log.append(f"$ {_printable_command(args)}" + (f"   (in {cwd})" if cwd else ""))
        self.log.append(f"  exit code {code}, {time.monotonic() - started:.1f} s")
        text = out.strip()
        for word in {re.sub(r"^-h?p", "", a) for a in args if re.match(r"-h?p.{2,}", a)} - {"-"}:
            text = text.replace(word, "***")
        if len(text) > 4000:
            text = text[:2000] + f"\n  ... {len(text) - 4000} characters left out ...\n" + text[-2000:]
        if text:
            self.log.append("  " + text.replace("\n", "\n  "))
        self.check()
        return code, out


# ---------------------------------------------------------------- tools

def find_tool(*names):
    for name in names:
        path = shutil.which(name)
        if path:
            return path
    return None


def sevenzip():
    tool = find_tool("7z", "7zz")
    if not tool:
        raise ArchiveError("7-Zip is not installed. Run: sudo apt install 7zip")
    return tool


def missing_tools():
    """Optional or required programs that are not installed, as readable lines."""
    lines = []
    if not find_tool("7z", "7zz"):
        lines.append("7zip is missing (required for ZIP and 7-Zip)")
    if not find_tool("unrar", "rar"):
        lines.append("unrar is missing (needed for RAR)")
    if not find_tool("rar"):
        lines.append("rar is missing (needed to repair RAR with its recovery record)")
    if not find_tool("par2"):
        lines.append("par2 is missing (needed to repair from .par2 files)")
    return lines


def _tool_version(tool):
    try:
        out = subprocess.run([tool], stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
                             env=dict(os.environ, LC_ALL="C.UTF-8")).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return "cannot be started"
    return next((line.strip() for line in out.splitlines() if re.search(r"\d+\.\d+", line)), "version unknown")


def debug_header(extra=()):
    """Facts about the program and the computer, for a bug report. Contains no file contents."""
    lines = [f"{APP_NAME} {__version__}", f"Python {platform.python_version()}, {platform.platform()}"]
    lines += list(extra)
    lines.append("Tools:")
    for label, names in (("7-Zip", ("7z", "7zz")), ("unrar", ("unrar",)), ("rar", ("rar",)), ("par2", ("par2",))):
        tool = find_tool(*names)
        lines.append(f"  {label}: " + (f"{tool}  {_tool_version(tool) if label != 'par2' else ''}".rstrip() if tool else "not installed"))
    return "\n".join(lines)


# ---------------------------------------------------------------- detection

_EXTENSIONS = ((".tar.gz", "tar.gz"), (".tgz", "tar.gz"), (".zip", "zip"),
               (".rar", "rar"), (".7z", "7z"), (".7zip", "7z"), (".gz", "gz"))


def _split_ext(filename):
    low = filename.lower()
    for ext, kind in _EXTENSIONS:
        if low.endswith(ext):
            return filename[:-len(ext)], kind
    return filename, None


def _sniff(path):
    with open(path, "rb") as f:
        head = f.read(8)
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return "zip"
    if head.startswith(b"Rar!\x1a\x07"):
        return "rar"
    if head.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "7z"
    if head.startswith(b"\x1f\x8b"):
        return "gz"
    return None


def _siblings(folder, pattern):
    """Files in folder whose whole name matches the regular expression, as {group(1): path}."""
    regex = re.compile(pattern, re.IGNORECASE)
    found = {}
    for name in os.listdir(folder):
        match = regex.fullmatch(name)
        if match and os.path.isfile(os.path.join(folder, name)):
            found[match.group(1)] = os.path.join(folder, name)
    return found


def _numbered(found, first, last_name):
    """Order {number string: path} and list the gaps."""
    numbers = {int(k): v for k, v in found.items()}
    width = len(next(iter(found)))
    missing = [last_name(n, width) for n in range(first, max(numbers) + 1) if n not in numbers]
    return [numbers[n] for n in sorted(numbers)], missing


def open_set(path):
    """Find all parts that belong to path and work out the archive type."""
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise ArchiveError(f"Not a file: {path}")
    folder, filename = os.path.split(path)

    # name.partN.rar
    m = re.fullmatch(r"(.+)\.part(\d+)\.rar", filename, re.IGNORECASE)
    if m:
        base = m.group(1)
        found = _siblings(folder, re.escape(base) + r"\.part(\d+)\.rar")
        parts, missing = _numbered(found, 1, lambda n, w: f"{base}.part{n:0{w}d}.rar")
        return ArchiveSet("rar", base, parts, "rarvol", missing)

    # name.rar + name.r00, name.r01 ...
    m = re.fullmatch(r"(.+)\.(rar|r\d\d)", filename, re.IGNORECASE)
    if m:
        base = m.group(1)
        found = _siblings(folder, re.escape(base) + r"\.r(\d\d)")
        head = _siblings(folder, re.escape(base) + r"\.(rar)")
        if found:
            rest, missing = _numbered(found, 0, lambda n, w: f"{base}.r{n:02d}")
            if not head:
                missing.insert(0, base + ".rar")
            return ArchiveSet("rar", base, list(head.values()) + rest, "rarvol", missing)
        return ArchiveSet("rar", base, [path])

    # name.z01, name.z02 ... name.zip
    m = re.fullmatch(r"(.+)\.(zip|z\d\d+)", filename, re.IGNORECASE)
    if m:
        base = m.group(1)
        found = _siblings(folder, re.escape(base) + r"\.z(\d\d+)")
        if found:
            parts, missing = _numbered(found, 1, lambda n, w: f"{base}.z{n:0{w}d}")
            last = _siblings(folder, re.escape(base) + r"\.(zip)")
            if not last:
                missing.append(base + ".zip")
            return ArchiveSet("zip", base, parts + list(last.values()), "zipspan", missing)

    # name.ext.001, .002 ...  and  split(1) style .aa/.ab or .partaa
    m = re.fullmatch(r"(.+)\.(\d{3,})", filename)
    if m:
        stem = m.group(1)
        found = _siblings(folder, re.escape(stem) + r"\.(\d{3,})")
        parts, missing = _numbered(found, 1, lambda n, w: f"{stem}.{n:0{w}d}")
        base, kind = _split_ext(stem)
        kind = kind or _sniff(parts[0])
        if not kind:
            raise ArchiveError("These parts are not a supported archive type")
        return ArchiveSet(kind, base, parts, "numbered", missing)

    m = re.fullmatch(r"(.+\.(?:tar\.gz|tgz|gz|zip|7z))(\.part|\.)([a-z]{2})", filename, re.IGNORECASE)
    if m and m.group(3).lower() != "gz":
        stem, sep = m.group(1), m.group(2)
        found = _siblings(folder, re.escape(stem + sep) + r"([a-z]{2})")
        letters = sorted(found)
        index = [(ord(k[0].lower()) - 97) * 26 + ord(k[1].lower()) - 97 for k in letters]
        missing = [f"{stem}{sep}{chr(97 + n // 26)}{chr(97 + n % 26)}"
                   for n in range(max(index) + 1) if n not in index]
        base, kind = _split_ext(stem)
        return ArchiveSet(kind, base, [found[k] for k in letters], "numbered", missing)

    base, kind = _split_ext(filename)
    kind = kind or _sniff(path)
    if not kind:
        raise ArchiveError("Unsupported file type. Supported: zip, rar, 7z, tar.gz, tgz, gz")
    return ArchiveSet(kind, base, [path])


# ---------------------------------------------------------------- selected parts

_PART_STYLES = (("partrar", r"(.+)\.part\d+\.rar"), ("rar", r"(.+)\.(?:rar|r\d\d)"),
                ("zip", r"(.+)\.(?:zip|z\d\d+)"), ("numbered", r"(.+)\.\d{3,}"),
                ("letters", r"(.+\.(?:tar\.gz|tgz|gz|zip|7z)(?:\.part|\.))(?!gz$)[a-z]{2}"))
_RECOVERY = re.compile(r"\.(par2|rev)$", re.IGNORECASE)


def set_key(filename):
    """Files with the same key are parts of the same archive."""
    for style, pattern in _PART_STYLES:
        m = re.fullmatch(pattern, filename, re.IGNORECASE)
        if m:
            return style, m.group(1).lower()
    return "single", filename.lower()


def collect_parts(paths):
    """Turn the files a user selected into one path that analyze() and recover() accept.

    The parts may lie in different folders. They are then linked into a temporary folder,
    which is returned as the second value so the caller can delete it; otherwise it is None.
    """
    paths = list(dict.fromkeys(os.path.abspath(p) for p in paths))
    for path in paths:
        if not os.path.isfile(path):
            raise ArchiveError(f"Not a file: {path}")
    main = [p for p in paths if not _RECOVERY.search(p)]
    if not main:
        raise ArchiveError("Select the archive itself, not only its recovery files")
    keys = {set_key(os.path.basename(p)) for p in main}
    if len(keys) > 1:
        names = ", ".join(sorted(os.path.basename(p) for p in main)[:4])
        raise ArchiveError(f"These files belong to different archives: {names}")
    key = keys.pop()
    stem = re.sub(r"\.(tar\.gz|tgz|gz|zip|7z|7zip)?(\.part)?\.?$", "", key[1])

    members = {}                                  # file name -> path
    for folder in dict.fromkeys(os.path.dirname(p) for p in paths):
        for name in sorted(os.listdir(folder)):
            path = os.path.join(folder, name)
            recovery = _RECOVERY.search(name) and name.lower().startswith(stem + ".")
            if os.path.isfile(path) and (set_key(name) == key or recovery):
                members.setdefault(name.lower(), path)
    for path in paths:                            # what was selected wins over a namesake
        members[os.path.basename(path).lower()] = path

    if len({os.path.dirname(p) for p in members.values()}) == 1:
        return main[0], None
    staging = tempfile.mkdtemp(prefix="parts-", dir=_work_root())
    for path in members.values():
        os.symlink(path, os.path.join(staging, os.path.basename(path)))
    return os.path.join(staging, os.path.basename(main[0])), staging


def find_par2(arc):
    """The main .par2 file that protects this archive, if there is one."""
    folder = os.path.dirname(arc.first)
    names = {os.path.basename(p) for p in arc.parts}
    candidates = sorted(glob.glob(os.path.join(glob.escape(folder), "*.par2")),
                        key=lambda p: (".vol" in os.path.basename(p).lower(), len(p)))
    for path in candidates:
        stem = os.path.basename(path)[:-5]
        stem = re.sub(r"\.vol\d+\+\d+$", "", stem, flags=re.IGNORECASE)
        if stem == arc.name or any(n == stem or n.startswith(stem + ".") for n in names):
            return path
    return None


# ---------------------------------------------------------------- helpers

def safe_relpath(name):
    """Turn a name stored in an archive into a relative path that cannot leave the target."""
    pieces = [p for p in name.replace("\\", "/").split("/") if p not in ("", ".", "..")]
    pieces = [p.replace("\0", "")[:200] for p in pieces]
    return os.path.join(*pieces) if pieces else "unnamed"


def unique_path(path):
    if not os.path.lexists(path):
        return path
    n = 2
    while os.path.lexists(f"{path} ({n})"):
        n += 1
    return f"{path} ({n})"


def _crc_file(path, job):
    crc = 0
    with open(path, "rb") as f:
        while block := f.read(CHUNK):
            job.check()
            crc = zlib.crc32(block, crc)
    return crc


def _join(arc, workdir, job):
    """Return one file with the content of all parts (the original if there is only one)."""
    if len(arc.parts) == 1:
        return arc.first
    total = sum(os.path.getsize(p) for p in arc.parts)
    if shutil.disk_usage(workdir).free < total:
        raise ArchiveError("Not enough free space to join the parts")
    joined = os.path.join(workdir, "joined")
    with open(joined, "wb") as out:
        for part in arc.parts:
            job.say(f"Joining {os.path.basename(part)}")
            with open(part, "rb") as f:
                while block := f.read(CHUNK):
                    job.check()
                    out.write(block)
    return joined


def _strip_links_outside(root):
    """Remove symbolic links that point outside the extraction folder."""
    real_root = os.path.realpath(root)
    removed = []
    for folder, dirs, files in os.walk(root):
        for name in dirs + files:
            path = os.path.join(folder, name)
            if os.path.islink(path):
                target = os.path.realpath(path)
                if target != real_root and not target.startswith(real_root + os.sep):
                    os.unlink(path)
                    removed.append(os.path.relpath(path, root))
    return removed


# ---------------------------------------------------------------- 7-Zip and unrar

def _password_arg(password, unrar=False):
    # Stops the tools from asking on the terminal: -p (7-Zip) or -p- (RAR) for "no password".
    return "-p" + (password or ("-" if unrar else ""))


def _wants_password(output):
    low = output.lower()
    return any(text in low for text in ("wrong password", "enter password", "incorrect password",
                                        "can not open encrypted archive", "password is incorrect"))


REJECTED = "The password was not accepted. It may be wrong, or the archive may be damaged."


def _cannot_open_encrypted(output):
    """Header-encrypted archive: with a wrong password nothing can be read at all."""
    low = output.lower()
    return "cannot open encrypted archive" in low or "can not open encrypted archive" in low


def _password_rejected(output, listed, password):
    """True only if the password itself is the problem.

    7-Zip and unrar word every data error inside an encrypted file as "wrong password?", so
    the wording alone proves nothing once a password was given. A wrong password breaks every
    encrypted file, damage breaks only some of them.
    """
    if not _wants_password(output):
        return False
    if not password:
        return not listed or _is_encrypted(listed)
    return False        # a given password is never refused here, see _all_encrypted_failed


def _headers_encrypted(*outputs):
    """File names were encrypted, so being able to list them proves that the password is right."""
    return any(re.search(r"encrypted headers|headers encrypted\s*=\s*\+", text, re.IGNORECASE) for text in outputs)


def _all_encrypted_failed(output, listed):
    """Every encrypted file failed: a wrong password, or damage in a solid block."""
    encrypted = [e["name"] for e in listed if e["encrypted"]]
    return bool(encrypted) and _wants_password(output) and all(
        any(_blames(line.strip(), name) for line in output.splitlines()) for name in encrypted)


def _is_encrypted(entries):
    """A single "encrypted" flag among many plain files is more likely damage than encryption."""
    return bool(entries) and 2 * sum(e["encrypted"] for e in entries) >= len(entries)


def _list_7z(path, password, job):
    code, out = job.run([sevenzip(), "l", "-slt", _password_arg(password), "--", path])
    entries = []
    body = out.split("\n----------\n", 1)
    if len(body) == 2:
        for block in body[1].split("\n\n"):
            info = dict(line.split(" = ", 1) for line in block.splitlines() if " = " in line)
            if "Path" not in info or info.get("Folder") == "+" or info.get("Attributes", "").startswith("D"):
                continue
            crc = info.get("CRC") or None
            entries.append({"name": info["Path"], "size": int(info.get("Size") or 0),
                            "crc": int(crc, 16) if crc else None,
                            "encrypted": info.get("Encrypted") == "+"})
    mostly_plain = entries and not _is_encrypted(entries)
    if not password and _wants_password(out) and not mostly_plain:
        raise PasswordNeeded("This archive is encrypted. Enter the password.")
    if password and _cannot_open_encrypted(out):
        raise PasswordNeeded(REJECTED)
    if not password and _is_encrypted(entries):
        raise PasswordNeeded("This archive is encrypted. Enter the password.")
    return code, out, entries


def _unrar_tool():
    return find_tool("unrar", "rar")


def _list_rar(path, password, job):
    tool = _unrar_tool()
    if not tool:
        return _list_7z(path, password, job)
    code, out = job.run([tool, "vt", "-v", _password_arg(password, True), "--", path])
    if code == 11 or (not password and _wants_password(out)):
        raise PasswordNeeded(REJECTED if password else "This archive is encrypted. Enter the password.")
    found = {}
    info = {}

    def flush():
        if info.get("Type") == "File" and "Name" in info:
            entry = found.setdefault(info["Name"], {"name": info["Name"], "size": 0,
                                                    "crc": None, "encrypted": False})
            entry["size"] = int(info.get("Size") or 0)
            if "CRC32" in info:          # "Pack-CRC32" covers one volume only
                entry["crc"] = int(info["CRC32"], 16)
            entry["encrypted"] |= "encrypted" in info.get("Flags", "")
        info.clear()

    for line in out.splitlines():
        key, sep, value = line.strip().partition(": ")
        if key == "Name":
            flush()
        if sep:
            info[key] = value.strip()
    flush()
    entries = list(found.values())
    if not password and _is_encrypted(entries):
        raise PasswordNeeded("This archive is encrypted. Enter the password.")
    return code, out, entries


def _extract_tool(arc, source, password, dest, job):
    """Extract with 7-Zip or unrar into dest. Damaged files are kept for inspection."""
    if arc.kind == "rar" and _unrar_tool():
        return job.run([_unrar_tool(), "x", "-kb", "-y", "-o+", _password_arg(password, True),
                        "--", source, dest + os.sep])
    return job.run([sevenzip(), "x", "-y", "-o" + dest, _password_arg(password), "--", source])


def _tool_problems(code, out):
    problems = []
    for line in out.splitlines():
        line = line.strip()
        if re.search(r"checksum error|CRC Failed|Data Error|Unexpected end|Headers Error|"
                     r"header is corrupt|Cannot open the file as|Is not archive|Missing volume|"
                     r"Cannot find volume|Cannot open .*\.(r\d\d|rar)|Unsupported Method", line, re.IGNORECASE):
            line = re.sub(r"^(ERROR:\s*)+", "", line)
            if line and line not in problems:
                problems.append(line)
    if code not in (0,) and not problems:
        problems.append(f"The archive test failed (exit code {code})")
    return problems[:30]


def _blames(line, name):
    """True if a tool's error line is about this file."""
    return bool(re.search(r"(^|[\s:/])" + re.escape(name) + r"($|\s+-| : |\.(\s|$))", line))


def _verify_extracted(listed, out, dest, job):
    """Compare every listed file with what really landed on disk."""
    entries = []
    failed = [l for l in out.splitlines()
              if re.search(r"checksum error|CRC Failed|Data Error|packed data checksum", l, re.IGNORECASE)]
    for item in listed:
        job.check()
        path = os.path.join(dest, safe_relpath(item["name"]))
        entry = Entry(item["name"], item["size"])
        blamed = any(_blames(line, item["name"]) for line in failed)
        if os.path.islink(path):
            entry.status, entry.note = UNVERIFIED, "symbolic link"
        elif not os.path.isfile(path):
            entry.status, entry.note = MISSING, "could not be extracted"
        elif os.path.getsize(path) != item["size"]:
            entry.status, entry.note = DAMAGED, "incomplete"
        elif item["crc"] is not None:
            if _crc_file(path, job) != item["crc"]:
                entry.status, entry.note = DAMAGED, "checksum error"
        elif blamed:
            entry.status, entry.note = DAMAGED, "checksum error"
        elif failed:
            entry.status, entry.note = UNVERIFIED, "no CRC32 stored for this file"
        entries.append(entry)
    return entries


# ---------------------------------------------------------------- ZIP salvage

def _zip64_sizes(extra, usize, csize, offset=None):
    pos = 0
    while pos + 4 <= len(extra):
        tag, length = struct.unpack_from("<HH", extra, pos)
        if tag == 1:
            data = extra[pos + 4:pos + 4 + length]
            values = [struct.unpack_from("<Q", data, i)[0] for i in range(0, len(data) - 7, 8)]
            if usize == 0xFFFFFFFF and values:
                usize = values.pop(0)
            if csize == 0xFFFFFFFF and values:
                csize = values.pop(0)
            if offset == 0xFFFFFFFF and values:
                offset = values.pop(0)
        pos += 4 + length
    return usize, csize, offset


def _decode_name(raw, flags):
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp437")


def _central_directory(data):
    """All readable central directory records, by name, and the names by local header offset."""
    records, offsets = {}, {}
    pos = data.find(b"PK\x01\x02")
    while pos != -1 and pos + 46 <= len(data):
        (flags, method, _t, _d, crc, csize, usize, nlen, elen, clen) = struct.unpack_from("<HHHHIIIHHH", data, pos + 8)
        name = bytes(data[pos + 46:pos + 46 + nlen])
        extra = bytes(data[pos + 46 + nlen:pos + 46 + nlen + elen])
        offset = struct.unpack_from("<I", data, pos + 42)[0]
        usize, csize, offset = _zip64_sizes(extra, usize, csize, offset)
        records[_decode_name(name, flags)] = (crc, csize, usize)
        offsets[offset] = _decode_name(name, flags)
        pos = data.find(b"PK\x01\x02", pos + 46)
    return records, offsets


def _inflate(data, start, end, method, out, job):
    """Decompress data[start:end] into out. Returns (complete, consumed, size, crc, error)."""
    crc = size = 0
    pos = start
    if method == 0:
        while pos < end:
            job.check()
            block = data[pos:min(end, pos + CHUNK)]
            if not block:
                break
            out.write(block)
            crc, size, pos = zlib.crc32(block, crc), size + len(block), pos + len(block)
        return pos == end, pos - start, size, crc, ""
    d = zlib.decompressobj(-15) if method == 8 else bz2.BZ2Decompressor()
    step = 1 << 16
    try:
        while pos < end and not d.eof:
            job.check()
            block = data[pos:min(end, pos + step)]
            if not block:
                break
            backup = d.copy() if method == 8 and step > 1 else None
            try:
                piece = d.decompress(block)
            except zlib.error:
                if backup is None:
                    raise
                d, step = backup, 1      # creep up to the damaged byte
                continue
            out.write(piece)
            crc, size, pos = zlib.crc32(piece, crc), size + len(piece), pos + len(block)
    except (zlib.error, OSError, EOFError) as err:
        if isinstance(err, OSError) and err.errno:
            raise
        return False, pos - start, size, crc, "compressed data is corrupt"
    consumed = pos - start - len(d.unused_data)
    return d.eof, consumed, size, crc, "" if d.eof else "data ends too early"


def salvage_zip(source, staging, damaged_dir, job):
    """Read a ZIP entry by entry, ignoring a broken directory. Returns (entries, saved files)."""
    entries, saved = [], []
    with open(source, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
        central, central_names = _central_directory(data)
        seen = set()
        pos = data.find(b"PK\x03\x04")
        while pos != -1 and pos + 30 <= len(data):
            job.check()
            (_v, flags, method, mtime, mdate, crc, csize, usize, nlen, elen) = struct.unpack_from("<HHHHHIIIHH", data, pos + 4)
            raw = bytes(data[pos + 30:pos + 30 + nlen])
            start = pos + 30 + nlen + elen
            nxt = pos + 4
            if not raw or len(raw) != nlen or b"\0" in raw or start > len(data):
                pos = data.find(b"PK\x03\x04", nxt)
                continue
            name = _decode_name(raw, flags)
            usize, csize, _ = _zip64_sizes(bytes(data[pos + 30 + nlen:start]), usize, csize)
            other_name = central_names.get(pos)
            cd = central.get(name) or central.get(other_name)
            expected = {c for c in (crc, cd[0] if cd else None) if c is not None}
            descriptor = bool(flags & 8)
            if descriptor:
                expected.discard(0)
                usize, csize = (cd[2], cd[1]) if cd else (None, None)
            if name.endswith("/"):
                os.makedirs(os.path.join(staging, safe_relpath(name)), exist_ok=True)
                pos = data.find(b"PK\x03\x04", start)
                continue
            job.say(f"Recovering {name}")
            entry = Entry(name, usize or 0)
            rel = safe_relpath(name)
            if rel in seen:
                rel = f"{rel}.{pos}"
            seen.add(rel)
            if flags & 1:
                entry.status, entry.note = MISSING, "encrypted entry in a damaged archive"
            elif method not in (0, 8, 12):
                entry.status, entry.note = MISSING, f"compression method {method} cannot be salvaged"
            else:
                end = len(data) if csize is None or (descriptor and not cd) else start + csize
                if method == 0 and descriptor and not cd:
                    end = data.find(b"PK\x07\x08", start)
                    end = len(data) if end == -1 else end
                target = os.path.join(staging, rel)
                try:
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    with open(target, "wb") as out:
                        complete, consumed, size, real, error = _inflate(
                            data, start, min(end, len(data)), method, out, job)
                except (NotADirectoryError, FileExistsError, IsADirectoryError):
                    entry.status, entry.note = MISSING, "name clashes with another entry"
                    entries.append(entry)
                    pos = data.find(b"PK\x03\x04", nxt)
                    continue
                if descriptor and not cd and complete:
                    after = data[start + consumed:start + consumed + 8]
                    if after[:4] == b"PK\x07\x08" and len(after) == 8:
                        expected.add(struct.unpack("<I", after[4:])[0])
                truncated = end > len(data) or (usize is not None and size < usize)
                entry.size = size
                if complete and real in expected:
                    if len(expected) > 1:
                        entry.note = "wrong checksum in one header, data verified by the other"
                    nxt = start + consumed
                elif complete and not truncated and (usize is None or size == usize) and not (
                        cd is not None and crc and crc == cd[0]):
                    # Only one header is left to vouch for the checksum, and it may be the damaged one.
                    entry.status = UNVERIFIED
                    entry.note = "checksum mismatch: content may be altered"
                else:
                    entry.status = DAMAGED
                    entry.note = error or "incomplete"
                if entry.status == DAMAGED:
                    if size:
                        keep = unique_path(os.path.join(damaged_dir, rel))
                        os.makedirs(os.path.dirname(keep), exist_ok=True)
                        shutil.move(target, keep)
                        entry.note += f"; {size} bytes saved in damaged/"
                    else:
                        os.unlink(target)
                        entry.status = MISSING
                else:
                    stamp = (((mdate >> 9) + 1980, (mdate >> 5) & 15, mdate & 31,
                              mtime >> 11, (mtime >> 5) & 63, (mtime & 31) * 2))
                    try:
                        when = time.mktime(stamp + (0, 0, -1))
                        os.utime(target, (when, when))
                    except (ValueError, OverflowError, OSError):
                        pass
                    saved.append(rel)
            if other_name and other_name != name:
                if entry.status == OK:
                    entry.status = UNVERIFIED
                entry.note = f"the two headers disagree about the name (the other says {other_name!r})"
            entries.append(entry)
            pos = data.find(b"PK\x03\x04", nxt)
        # Files the directory lists but whose own header is gone
        found = {e.name for e in entries}
        found |= {central_names[o] for o in central_names if data[o:o + 4] == b"PK\x03\x04"}
        for name, (_crc, _c, usize) in central.items():
            if name not in found and not name.endswith("/"):
                entries.append(Entry(name, usize, MISSING, "its local header is destroyed"))
    return entries, saved


def _write_zip(path, staging, saved, job):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as z:
        for rel in saved:
            job.check()
            z.write(os.path.join(staging, rel), rel)


# ---------------------------------------------------------------- gzip and tar

def salvage_gzip(source, out_path, job):
    """Decompress as much as possible. Returns (size, list of problems, original name)."""
    problems, original = [], None
    total = 0
    with open(source, "rb") as f, open(out_path, "wb") as out:
        if os.fstat(f.fileno()).st_size == 0:
            return 0, ["The file is empty"], None
        with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
            pos, length = 0, len(data)
            first = True
            while pos < length:
                job.check()
                if data[pos:pos + 3] != b"\x1f\x8b\x08":
                    if not first and not data[pos:pos + CHUNK].strip(b"\0"):
                        break                            # zero padding
                    if first:
                        problems.append("The gzip header is damaged")
                    found = data.find(b"\x1f\x8b\x08", pos + 1)
                    if first and (found == -1 or found > 64):
                        start = 10                       # assume a plain 10 byte header
                    elif found == -1:
                        problems.append("Unreadable data after the compressed stream")
                        break
                    else:
                        pos = found
                        continue
                else:
                    flags = data[pos + 3]
                    start = pos + 10
                    if flags & 4:
                        start += 2 + int.from_bytes(data[start:start + 2], "little")
                    for bit in (8, 16):
                        if flags & bit:
                            end = data.find(b"\0", start)
                            if end == -1:
                                break
                            if bit == 8 and first:
                                original = data[start:end].decode("latin-1")
                            start = end + 1
                    if flags & 2:
                        start += 2
                first = False
                complete, consumed, size, crc, error = _inflate(data, start, length, 8, out, job)
                total += size
                if not complete:
                    problems.append("The file is truncated" if error == "data ends too early"
                                    else "The compressed data is corrupt")
                    found = data.find(b"\x1f\x8b\x08\x00", start + consumed + 1)
                    if found == -1:
                        break
                    pos = found
                    continue
                trailer = data[start + consumed:start + consumed + 8]
                if len(trailer) < 8:
                    problems.append("The checksum at the end is missing")
                    break
                stored_crc, stored_size = struct.unpack("<II", trailer)
                if stored_crc != crc:
                    problems.append("Checksum error (CRC32 does not match)")
                if stored_size != size & 0xFFFFFFFF:
                    problems.append("The stored length does not match")
                pos = start + consumed + 8
    return total, list(dict.fromkeys(problems)), original


def _valid_header(block):
    try:
        return tarfile.TarInfo.frombuf(block, "utf-8", "surrogateescape")
    except tarfile.TarError:
        return None


def _with_fixed_checksum(block):
    blank = block[:148] + b" " * 8 + block[156:]
    return blank[:148] + b"%06o\0 " % sum(blank) + blank[156:]


def _plausible_after(f, offset, info, length):
    """True if the block following this member looks like a tar header or the end."""
    after = offset + 512 + (info.size + 511) // 512 * 512
    if after >= length:
        return after == length
    f.seek(after)
    block = f.read(512)
    return block == b"\0" * len(block) or _valid_header(block) is not None


def scan_tar(path, job):
    """Read a possibly damaged tar. Returns (members, problems); path may be patched in place."""
    members, problems = [], []
    length = os.path.getsize(path)
    pos = 0
    with open(path, "r+b") as f:
        while pos + 512 <= length:
            job.check()
            f.seek(pos)
            block = f.read(512)
            if block == b"\0" * 512:
                rest = f.read(CHUNK)
                if not rest.strip(b"\0"):
                    return members, problems
                pos += 512
                continue
            try:
                f.seek(pos)
                with tarfile.TarFile(fileobj=f, mode="r") as tf:
                    info = tf.next()
                    end = tf.offset
            except (tarfile.TarError, ValueError, OverflowError):
                info = None
            if info is not None:
                complete = info.offset_data + (info.size if info.isreg() else 0) <= length
                members.append((info, complete))
                if not complete:
                    problems.append(f"The tar data ends inside {info.name}")
                    return members, problems
                pos = max(end, pos + 512)
                continue
            # The bad block may follow pax or long-name records that belong to the same member.
            bad = pos
            while True:
                extension = _valid_header(block)
                if extension is None or extension.type not in (b"x", b"g", b"L", b"K"):
                    break
                bad += 512 + (extension.size + 511) // 512 * 512
                f.seek(bad)
                block = f.read(512)
            fixed = _with_fixed_checksum(block) if len(block) == 512 else b""
            repaired = _valid_header(fixed)
            if (repaired is not None and _valid_header(block) is None and block[257:262] == b"ustar"
                    and _plausible_after(f, bad, repaired, length)):
                f.seek(bad)
                f.write(fixed)
                problems.append(f"Tar header checksum error at {repaired.name} (corrected)")
                continue
            problems.append(f"Damaged tar header at byte {pos}, skipping to the next file")
            pos += 512
            while pos + 512 <= length:
                job.check()
                f.seek(pos)
                probe = f.read(512)
                if probe[257:262] == b"ustar" and _valid_header(probe):
                    break
                pos += 512
    if not problems:
        problems.append("The tar end marker is missing")
    return members, problems


def _open_tar(path, members):
    """Open a tar at its first readable member, so an unreadable first header cannot stop the open."""
    f = open(path, "rb")
    f.seek(members[0][0].offset if members else 0)
    try:
        return tarfile.open(fileobj=f, mode="r:"), f
    except (tarfile.TarError, OSError):
        f.close()
        raise


def _extract_tar(path, members, dest, damaged_dir, doubtful, job):
    """Extract scanned members. Returns (entries, good members)."""
    entries, good = [], []
    if not members:
        return entries, good
    tf, handle = _open_tar(path, members)
    with handle, tf:
        for info, complete in members:
            job.check()
            if info.isdir():
                try:
                    tf.extract(info, dest, filter="data")
                    good.append(info)
                except (tarfile.TarError, OSError):
                    pass
                continue
            entry = Entry(info.name, info.size)
            if not complete:
                target = unique_path(os.path.join(damaged_dir, safe_relpath(info.name)))
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(path, "rb") as src, open(target, "wb") as out:
                    src.seek(info.offset_data)
                    shutil.copyfileobj(src, out)
                entry.status, entry.note = DAMAGED, "incomplete; partial copy saved in damaged/"
            else:
                job.say(f"Extracting {info.name}")
                try:
                    tf.extract(info, dest, filter="data")
                    good.append(info)
                    if doubtful:
                        entry.status, entry.note = UNVERIFIED, "tar stores no checksum for file contents"
                except (tarfile.TarError, OSError, KeyError) as err:
                    entry.status, entry.note = MISSING, f"not extracted: {err}"
            entries.append(entry)
    return entries, good


def _write_targz(path, tar_path, good, job, members=()):
    src, handle = _open_tar(tar_path, members or [(good[0], True)])
    with handle, src, tarfile.open(path, "w:gz", format=tarfile.PAX_FORMAT) as dst:
        for info in good:
            job.check()
            if info.isreg():
                src.fileobj.seek(info.offset_data)
                dst.addfile(info, src.fileobj)
            else:
                dst.addfile(info)


# ---------------------------------------------------------------- analyse

def analyze(path, password="", job=None):
    """Test an archive without writing anything next to it."""
    job = job or Job()
    arc = open_set(path)
    report = Report(arc, has_par2=find_par2(arc) is not None)
    for name in arc.missing:
        report.problems.append(f"Missing part: {name}")
    with tempfile.TemporaryDirectory(prefix="archive-fixer-", dir=_work_root()) as work:
        job.say("Testing the archive")
        if arc.kind in ("gz", "tar.gz"):
            _analyze_gzip(arc, work, report, job)
        else:
            _analyze_container(arc, work, password, report, job)
    return report


def _work_root():
    """Temporary files can be large, and /tmp is often held in RAM, so use the cache folder."""
    root = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "archive-fixer")
    os.makedirs(root, exist_ok=True)
    return root


def _analyze_gzip(arc, work, report, job):
    source = _join(arc, work, job)
    plain = os.path.join(work, "plain")
    size, problems, _name = salvage_gzip(source, plain, job)
    report.problems += problems
    doubtful = bool(problems or arc.missing)
    if arc.kind == "gz":
        status = OK
        note = ""
        if doubtful:
            status = UNVERIFIED if all("hecksum" in p or "length" in p for p in problems) else DAMAGED
            note = "; ".join(problems)
        report.entries.append(Entry(arc.name, size, status, note))
        return
    members, tar_problems = scan_tar(plain, job)
    report.problems += tar_problems
    for info, complete in members:
        if not info.isdir():
            status = DAMAGED if not complete else UNVERIFIED if doubtful else OK
            report.entries.append(Entry(info.name, info.size, status))


def _zip_header_mismatches(path):
    """A ZIP stores every name twice. 7-Zip does not always report when the two differ."""
    problems = []
    try:
        with zipfile.ZipFile(path) as z, open(path, "rb") as f:
            for info in z.infolist():
                f.seek(info.header_offset)
                head = f.read(30)
                if len(head) < 30 or head[:4] != b"PK\x03\x04":
                    problems.append(f"The ZIP directory points to the wrong place for {info.filename}")
                    continue
                local = _decode_name(f.read(int.from_bytes(head[26:28], "little")),
                                     int.from_bytes(head[6:8], "little"))
                if local.replace("\\", "/") != info.orig_filename.replace("\\", "/"):
                    problems.append(f"The two ZIP headers disagree about a file name: {local}")
    except (zipfile.BadZipFile, NotImplementedError, ValueError, OSError):
        pass        # an unreadable directory is reported by the 7-Zip test
    return problems[:10]


def _by_part(problems, output):
    """Prefix errors with the part unrar was testing ("Testing archive x.part2.rar") when they appeared."""
    owner, current = {}, None
    for line in output.splitlines():
        m = re.match(r"\s*Testing archive (.+?)\s*$", line)
        if m:
            current = os.path.basename(m.group(1))
        elif current:
            owner.setdefault(line.strip(), current)
    return [f"{owner[p]}: {p}" if p in owner and owner[p] not in p else p for p in problems]


def _analyze_container(arc, work, password, report, job):
    source = arc.first
    if arc.layout == "zipspan":
        source = arc.parts[-1]
    lister = _list_rar if arc.kind == "rar" else _list_7z
    _code, list_out, listed = lister(source, password, job)
    tool = _unrar_tool() if arc.kind == "rar" else None
    test = [tool, "t"] if tool else [sevenzip(), "t"]
    code, out = job.run(test + [_password_arg(password, bool(tool)), "--", source])
    if _password_rejected(out, listed, password):
        raise PasswordNeeded(REJECTED if password else "This archive is encrypted. Enter the password.")
    if password and _headers_encrypted(list_out):
        job.note("The password was accepted: the file names are encrypted and could be read.")
    elif password and _all_encrypted_failed(out, listed):
        report.problems.append("Every encrypted file failed. Either the password is wrong or the "
                               "archive is damaged. Check the password if you are unsure.")
    report.problems += _by_part(_tool_problems(code, out), out)
    if arc.kind == "zip" and arc.layout != "zipspan" and not arc.missing:
        report.problems += _zip_header_mismatches(_join(arc, work, job))
    errors = [line.strip() for line in out.splitlines() if re.search("error|fail", line, re.IGNORECASE)]
    blamed = {item["name"] for item in listed if any(_blames(line, item["name"]) for line in errors)}
    # Problems with the archive structure cast doubt on every file; a bad checksum only on its own.
    structural = bool(arc.missing) or not blamed or any(
        re.search(r"unexpected end|headers? error|corrupt|missing|cannot|not archive|disagree|wrong place", p, re.IGNORECASE)
        for p in report.problems)
    for item in listed:
        if item["name"] in blamed:
            entry = Entry(item["name"], item["size"], DAMAGED, "checksum or data error")
        else:
            entry = Entry(item["name"], item["size"], UNVERIFIED if report.problems and structural else OK)
        report.entries.append(entry)
    if not listed and not report.problems:
        report.problems.append("No files could be listed")


# ---------------------------------------------------------------- extract / repair

def recover(path, out_root, password="", job=None, keep_damaged=True):
    """Extract an archive, repairing it first if it is damaged. Returns a Result.

    keep_damaged: files that fail their checksum are kept in the folder "damaged", also when the
    repair as a whole fails. If false, only verified files are kept and a failed repair leaves nothing.
    """
    job = job or Job()
    report = analyze(path, password, job)
    arc = report.archive
    os.makedirs(out_root, exist_ok=True)
    name = safe_relpath(os.path.basename(arc.name)) or "archive"
    output = unique_path(os.path.join(out_root, name if report.healthy else name + "-recovered"))
    os.makedirs(output)
    files = output if report.healthy else os.path.join(output, "files")
    os.makedirs(files, exist_ok=True)
    result = Result(output, files, [], list(report.problems))
    try:
        with tempfile.TemporaryDirectory(prefix="archive-fixer-", dir=_work_root()) as work:
            if not report.healthy:
                arc = _try_par2(arc, output, result, job)
            if arc.kind in ("gz", "tar.gz"):
                _recover_gzip(arc, work, report.healthy, result, job)
            elif arc.kind == "rar":
                _recover_rar(arc, work, password, report.healthy, result, job)
            else:
                _recover_container(arc, work, password, report.healthy, result, job)
    except (Cancelled, PasswordNeeded):
        shutil.rmtree(output, ignore_errors=True)
        raise
    except ArchiveError as err:
        damaged = os.path.join(output, "damaged")
        kept = keep_damaged and os.path.isdir(damaged) and bool(os.listdir(damaged))
        if not kept and not os.listdir(files) and not result.repaired_archives:
            shutil.rmtree(output, ignore_errors=True)
            raise
        if not kept and not result.repaired_archives:
            shutil.rmtree(output, ignore_errors=True)
            raise
        result.failed = True
        result.notes.append("The repair failed: " + str(err).replace("\n", " "))
        job.note(f"Repair failed: {err}")
    except BaseException:
        shutil.rmtree(output, ignore_errors=True)
        raise
    if not keep_damaged:
        shutil.rmtree(os.path.join(output, "damaged"), ignore_errors=True)
        for entry in result.entries:
            entry.note = re.sub(r";[^;]*saved in damaged/", "", entry.note)
    if not keep_damaged and not result.repaired_archives and not (result.count(OK) + result.count(UNVERIFIED)):
        shutil.rmtree(output, ignore_errors=True)
        raise ArchiveError("No file could be verified, and \u201cKeep damaged files\u201d is off, so nothing "
                           "was kept. Switch it on to keep what could be read.")
    for link in _strip_links_outside(files):
        result.notes.append(f"Removed a link that pointed outside the folder: {link}")
    if not report.healthy:
        _write_report(result, path)
    return result


def _try_par2(arc, output, result, job):
    """If PAR2 recovery data exists, rebuild the exact original files from it."""
    par = find_par2(arc)
    tool = find_tool("par2")
    if not par or not tool:
        if par:
            result.notes.append("PAR2 files found, but par2 is not installed")
        return arc
    folder = os.path.dirname(par)
    fixed = os.path.join(output, "repaired-archive")
    os.makedirs(fixed)
    job.say("Repairing with PAR2 recovery data")
    stem = re.sub(r"(\.vol\d+\+\d+)?\.par2$", "", os.path.basename(par), flags=re.IGNORECASE)
    wanted = [p for p in arc.parts]
    wanted += glob.glob(os.path.join(glob.escape(folder), glob.escape(stem) + "*.par2"))
    for src in wanted:
        job.check()
        shutil.copy2(src, os.path.join(fixed, os.path.basename(src)))
    code, _out = job.run([tool, "repair", "--", os.path.basename(par)], cwd=fixed)
    keep = None
    if code == 0:
        first = os.path.join(fixed, os.path.basename(arc.first))
        if not os.path.exists(first):
            restored = [f for f in os.listdir(fixed) if f.startswith(arc.name) and not f.lower().endswith(".par2")]
            first = os.path.join(fixed, sorted(restored)[0]) if restored else None
        if first:
            keep = open_set(first)
    if keep is None:
        shutil.rmtree(fixed)
        result.notes.append("PAR2 could not repair the archive (not enough recovery data)")
        return arc
    for extra in os.listdir(fixed):
        if os.path.join(fixed, extra) not in keep.parts:
            os.unlink(os.path.join(fixed, extra))
    result.notes.append("Archive repaired from PAR2 recovery data")
    result.repaired_archives = list(keep.parts)
    return keep


def _recover_gzip(arc, work, healthy, result, job):
    source = _join(arc, work, job)
    plain = os.path.join(work, "plain")
    job.say("Decompressing")
    size, problems, original = salvage_gzip(source, plain, job)
    if not size:
        raise ArchiveError("Nothing could be decompressed from this file")
    damaged_dir = os.path.join(result.output_dir, "damaged")
    repaired = os.path.join(result.output_dir, "repaired-archive")
    needs_new = bool(problems or arc.missing)
    if arc.kind == "gz":
        name = safe_relpath(os.path.basename(original or arc.name))
        target = os.path.join(result.files_dir, name)
        shutil.copyfile(plain, target)
        entry = Entry(name, size)
        if needs_new:
            only_sum = all("hecksum" in p or "length" in p for p in problems) and not arc.missing
            entry.status = UNVERIFIED if only_sum else DAMAGED
            entry.note = "; ".join(problems)
        result.entries.append(entry)
    else:
        members, tar_problems = scan_tar(plain, job)
        needs_new = needs_new or bool(tar_problems)
        result.entries, good = _extract_tar(plain, members, result.files_dir, damaged_dir,
                                            bool(problems or arc.missing), job)
        if not good:
            raise ArchiveError(_nothing_recovered(result, arc))
    if healthy or not needs_new or result.repaired_archives:
        return
    job.say("Writing a repaired archive")
    os.makedirs(repaired, exist_ok=True)
    if arc.kind == "gz":
        out = os.path.join(repaired, safe_relpath(arc.name) + ".gz")
        import gzip
        with open(plain, "rb") as src, gzip.open(out, "wb") as dst:
            shutil.copyfileobj(src, dst)
    else:
        out = os.path.join(repaired, safe_relpath(arc.name) + ".tar.gz")
        _write_targz(out, plain, good, job, members)
    result.repaired_archives = [out]
    _warn_new_checksums(result)


def _fix_7z_headers(source, work, password, job):
    """Rewrite wrong header checksums. Returns a fixed copy that passes a full test, or None."""
    size = os.path.getsize(source)
    with open(source, "rb") as f:
        head = f.read(32)
        if len(head) < 32 or head[:6] != b"7z\xbc\xaf\x27\x1c":
            return None
        offset, length, stored = struct.unpack("<QQI", head[12:32])
        if 32 + offset + length > size or length > 64 * CHUNK:
            return None
        f.seek(32 + offset)
        next_crc = zlib.crc32(f.read(length))
    start = struct.pack("<QQI", offset, length, next_crc)
    fixed_head = head[:8] + struct.pack("<I", zlib.crc32(start)) + start
    if fixed_head == head:
        return None
    copy = os.path.join(work, "fixed.7z")
    shutil.copyfile(source, copy)
    with open(copy, "r+b") as f:
        f.write(fixed_head)
    code, _ = job.run([sevenzip(), "t", _password_arg(password), "--", copy])
    return copy if code == 0 else None


def _recover_container(arc, work, password, healthy, result, job):
    """ZIP and 7-Zip."""
    damaged_dir = os.path.join(result.output_dir, "damaged")
    repaired_dir = os.path.join(result.output_dir, "repaired-archive")
    base = safe_relpath(arc.name)
    source = arc.parts[-1] if arc.layout == "zipspan" else arc.first
    if healthy or result.repaired_archives:
        _code, _o, listed = _list_7z(source, password, job)
        job.say("Extracting")
        _code, out = _extract_tool(arc, source, password, result.files_dir, job)
        result.entries = _verify_extracted(listed, out, result.files_dir, job)
        return
    joined = _join(arc, work, job)

    if arc.kind == "7z":
        fixed = _fix_7z_headers(joined, work, password, job)
        if fixed:
            os.makedirs(repaired_dir, exist_ok=True)
            out_path = os.path.join(repaired_dir, base + ".7z")
            shutil.move(fixed, out_path)
            result.repaired_archives = [out_path]
            result.notes.append("Repaired the 7-Zip header checksums; all files pass the test")
            _code, _o, listed = _list_7z(out_path, password, job)
            _code, out = _extract_tool(arc, out_path, password, result.files_dir, job)
            result.entries = _verify_extracted(listed, out, result.files_dir, job)
            return

    _code, _o, listed = _list_7z(source, password, job)
    encrypted = _is_encrypted(listed)
    if arc.kind == "zip" and not encrypted and os.path.getsize(joined):
        job.say("Rebuilding the ZIP from its entries")
        result.entries, saved = salvage_zip(joined, result.files_dir, damaged_dir, job)
    else:
        job.say("Extracting everything that can still be read")
        _code, out = _extract_tool(arc, source, password, result.files_dir, job)
        result.entries = _verify_extracted(listed, out, result.files_dir, job)
        saved = _set_damaged_aside(result, damaged_dir)
    if not saved:
        if not result.entries or all(e.status == MISSING for e in result.entries):
            raise ArchiveError(_nothing_recovered(result, arc))
        return
    job.say("Writing a repaired archive")
    os.makedirs(repaired_dir, exist_ok=True)
    out_path = os.path.join(repaired_dir, base + (".zip" if arc.kind == "zip" else ".7z"))
    if arc.kind == "zip" and not encrypted:
        _write_zip(out_path, result.files_dir, saved, job)
    else:
        extra = []
        if encrypted:
            extra = [_password_arg(password)] + (["-mhe=on"] if arc.kind == "7z" else ["-mem=AES256"])
        listfile = os.path.join(work, "list.txt")
        with open(listfile, "w", encoding="utf-8") as f:
            f.writelines(rel + "\n" for rel in saved)
        code, out = job.run([sevenzip(), "a", "-spd", *extra, out_path, "@" + listfile],
                            cwd=result.files_dir)
        if code != 0:
            result.notes.append("The repaired archive could not be written")
            return
    result.repaired_archives = [out_path]
    _warn_new_checksums(result)


def _warn_new_checksums(result):
    if result.count(UNVERIFIED):
        result.notes.append("Unverified files are in the repaired copy with a new checksum: it will test "
                            "as error-free although their content may be altered")


def _nothing_recovered(result, arc):
    """Say why nothing came out, using what the analysis found."""
    lines = ["No files could be recovered."]
    if arc.missing:
        lines.append("Parts are missing: " + ", ".join(arc.missing[:5]) + ". Add them and try again.")
    if any("password" in n.lower() for n in result.notes):
        lines.append("Check the password first: every encrypted file failed.")
    shown = [n for n in result.notes if not n.startswith("Missing part")][:4]
    if shown:
        lines.append("Found: " + "; ".join(shown))
    if len(lines) == 1:
        lines.append("The archive is too badly damaged.")
    return "\n".join(lines)


def _set_damaged_aside(result, damaged_dir):
    """Move damaged files out of files/ and return the names of the good ones."""
    good = []
    for entry in result.entries:
        rel = safe_relpath(entry.name)
        path = os.path.join(result.files_dir, rel)
        if entry.status == DAMAGED and os.path.isfile(path):
            keep = unique_path(os.path.join(damaged_dir, rel))
            os.makedirs(os.path.dirname(keep), exist_ok=True)
            shutil.move(path, keep)
            entry.note += "; copy saved in damaged/"
        elif entry.status in (OK, UNVERIFIED) and os.path.isfile(path):
            good.append(rel)
    return good


def _rar_repair_volumes(arc, result, password, job):
    """Use .rev recovery volumes and recovery records. Returns a repaired set or None."""
    rar = find_tool("rar")
    if not rar:
        result.notes.append("Install 'rar' to repair with RAR recovery records")
        return None
    fixed = os.path.join(result.output_dir, "repaired-archive")
    os.makedirs(fixed)
    folder = os.path.dirname(arc.first)
    revs = [p for p in glob.glob(os.path.join(glob.escape(folder), glob.escape(arc.name) + ".*"))
            if p.lower().endswith(".rev")]
    for src in arc.parts + revs:
        job.check()
        shutil.copy2(src, os.path.join(fixed, os.path.basename(src)))
    first = os.path.join(fixed, os.path.basename(arc.first))
    pw = _password_arg(password, True)
    if revs:
        job.say("Rebuilding volumes from .rev files")
        start = next((os.path.join(fixed, f) for f in sorted(os.listdir(fixed))
                      if not f.lower().endswith(".rev")), first)
        job.run([rar, "rc", "-y", pw, "--", start])
    volumes = sorted(f for f in os.listdir(fixed) if re.search(r"\.(rar|r\d\d)$", f, re.IGNORECASE))
    for volume in volumes:
        path = os.path.join(fixed, volume)
        code, out = job.run([rar, "t", "-y", pw, "--", path])
        if code == 0:
            continue
        job.say(f"Repairing {volume}")
        _code, out = job.run([rar, "r", "-y", pw, "--", volume], cwd=fixed)
        rebuilt = os.path.join(fixed, "fixed." + volume)
        guessed = os.path.join(fixed, "rebuilt." + volume)
        if os.path.isfile(rebuilt):              # made from the recovery record
            os.replace(rebuilt, path)
        if os.path.isfile(guessed):              # header reconstruction only, keep the original
            os.unlink(guessed)
    for extra in os.listdir(fixed):
        if extra.lower().endswith((".rev", ".bad")):
            os.unlink(os.path.join(fixed, extra))
    if os.path.isfile(first):
        repaired = open_set(first)
        code, _ = job.run([rar, "t", "-y", pw, "--", repaired.first])
        if code == 0 and not repaired.missing:
            result.notes.append("RAR volumes repaired with recovery data; all files pass the test")
            result.repaired_archives = list(repaired.parts)
            return repaired
    shutil.rmtree(fixed)
    result.notes.append("No usable RAR recovery record or recovery volumes")
    return None


def _recover_rar(arc, work, password, healthy, result, job):
    if not healthy and not result.repaired_archives:
        arc = _rar_repair_volumes(arc, result, password, job) or arc
    _code, _o, listed = _list_rar(arc.first, password, job)
    job.say("Extracting")
    _code, out = _extract_tool(arc, arc.first, password, result.files_dir, job)
    result.entries = _verify_extracted(listed, out, result.files_dir, job)
    _set_damaged_aside(result, os.path.join(result.output_dir, "damaged"))
    if not any(e.status in (OK, UNVERIFIED) for e in result.entries):
        raise ArchiveError(_nothing_recovered(result, arc))


def _write_report(result, source):
    lines = [f"{APP_NAME} {__version__} report", f"Source: {source}", "",
             "Result: " + result.summary(), ""]
    if result.notes:
        lines += ["Findings:"] + [f"  - {n}" for n in result.notes] + [""]
    lines.append("Files:")
    lines += [f"  [{e.status}] {e.name}" + (f"  ({e.note})" if e.note else "") for e in result.entries]
    with open(os.path.join(result.output_dir, "REPORT.txt"), "w", encoding="utf-8", errors="replace") as f:
        f.write("\n".join(lines) + "\n")
