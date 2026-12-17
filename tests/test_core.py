"""Builds real archives, damages them and checks what comes back.

Run:  python3 -m unittest -v tests/test_core.py
Tests that need rar or par2 are skipped when those programs are missing.
"""
import filecmp
import glob
import gzip
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import archive_fixer_core as core  # noqa: E402

HAS_RAR = bool(shutil.which("rar"))
HAS_PAR2 = bool(shutil.which("par2"))
SEVENZ = shutil.which("7z") or shutil.which("7zz")


def run(*args, cwd=None):
    subprocess.run(args, cwd=cwd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def flip(path, offset, count=4):
    with open(path, "r+b") as f:
        f.seek(offset)
        data = f.read(count)
        f.seek(offset)
        f.write(bytes(b ^ 0x5A for b in data))


def truncate(path, keep):
    os.truncate(path, int(os.path.getsize(path) * keep))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        os.environ["XDG_CACHE_HOME"] = self.path("cache")
        self.src = self.path("src")
        os.makedirs(os.path.join(self.src, "sub"))
        self.names = ["a.bin", "b.txt", os.path.join("sub", "c.bin")]
        for name, data in zip(self.names, (os.urandom(60000), b"hello archive\n" * 3000, os.urandom(50000))):
            with open(os.path.join(self.src, name), "wb") as f:
                f.write(data)

    def path(self, *p):
        return os.path.join(self.tmp, *p)

    def recover(self, archive, password=""):
        return core.recover(archive, self.path("out"), password)

    def assertSame(self, result, names=None):
        for name in names or self.names:
            self.assertTrue(filecmp.cmp(os.path.join(self.src, name),
                                        os.path.join(result.files_dir, name), shallow=False), name)

    def status(self, result):
        return {e.name.replace("\\", "/"): e.status for e in result.entries}

    def make(self, kind, name=None, *extra):
        if kind in ("zip", "7z"):
            out = self.path(name or f"t.{kind}")
            run(SEVENZ, "a", *extra, out, *self.names, cwd=self.src)
        elif kind == "rar":
            out = self.path(name or "t.rar")
            run("rar", "a", *extra, out, *self.names, cwd=self.src)
        else:
            out = self.path(name or "t.tar.gz")
            with tarfile.open(out, "w:gz") as t:
                for n in self.names:
                    t.add(os.path.join(self.src, n), n)
        return out


class Healthy(Base):
    def test_every_format(self):
        kinds = ["zip", "7z", "tar.gz"] + (["rar"] if HAS_RAR else [])
        for kind in kinds:
            with self.subTest(kind):
                archive = self.make(kind, "h." + kind)
                self.assertTrue(core.analyze(archive).healthy, core.analyze(archive).problems)
                result = self.recover(archive)
                self.assertSame(result)
                self.assertEqual(result.count(core.OK), 3)
                self.assertFalse(result.repaired_archives)

    def test_tgz_and_gz(self):
        tgz = self.make("tar.gz", "x.tgz")
        self.assertSame(self.recover(tgz))
        gz = self.path("b.txt.gz")
        with open(os.path.join(self.src, "b.txt"), "rb") as f, gzip.open(gz, "wb") as out:
            out.write(f.read())
        self.assertSame(self.recover(gz), ["b.txt"])


class Split(Base):
    def split(self, path, size=40000):
        with open(path, "rb") as f:
            n = 1
            while block := f.read(size):
                with open(f"{path}.{n:03d}", "wb") as out:
                    out.write(block)
                n += 1
        os.unlink(path)
        return path + ".001"

    def test_numbered_parts(self):
        for kind in ("zip", "7z", "tar.gz"):
            with self.subTest(kind):
                first = self.split(self.make(kind, "s." + kind))
                report = core.analyze(first)
                self.assertTrue(report.healthy, report.problems)
                self.assertGreater(len(report.archive.parts), 2)
                self.assertSame(self.recover(first))

    def test_split_suffix_letters(self):
        whole = self.make("tar.gz", "l.tar.gz")
        run("split", "-b", "40000", whole, whole + ".part")
        os.unlink(whole)
        self.assertSame(self.recover(whole + ".partaa"))

    def test_spanned_zip(self):
        with open(os.path.join(self.src, "a.bin"), "wb") as f:
            f.write(os.urandom(200000))
        run("zip", "-q", "-s", "64k", self.path("sp.zip"), *self.names, cwd=self.src)
        self.assertSame(self.recover(self.path("sp.z01")))

    def test_missing_part(self):
        first = self.split(self.make("zip", "m.zip"))
        os.unlink(first[:-3] + "002")
        report = core.analyze(first)
        self.assertIn("Missing part: m.zip.002", report.problems)

    @unittest.skipUnless(HAS_RAR, "rar not installed")
    def test_rar_volumes(self):
        self.make("rar", "v.rar", "-v40k")
        self.assertSame(self.recover(self.path("v.part1.rar")))


class Selected(Base):
    """Parts chosen by hand, possibly from different folders."""

    def scatter(self, parts):
        moved = []
        for n, part in enumerate(parts):
            folder = self.path(f"dir{n}")
            os.makedirs(folder)
            moved.append(shutil.move(part, folder))
        return moved

    def open_selected(self, selection):
        path, staging = core.collect_parts(selection)
        if staging:
            self.addCleanup(shutil.rmtree, staging, True)
        return path, staging

    def make_numbered(self, kind="zip"):
        whole = self.make(kind, "n." + kind)
        run("split", "-b", "40000", "--numeric-suffixes=1", "-a", "3", whole, whole + ".")
        os.unlink(whole)
        return sorted(glob.glob(whole + ".*"))

    def test_same_folder_needs_no_links(self):
        parts = self.make_numbered()
        path, staging = self.open_selected(parts)
        self.assertIsNone(staging)
        self.assertEqual(path, parts[0])

    def test_numbered_from_different_folders(self):
        for kind in ("zip", "7z", "tar.gz"):
            with self.subTest(kind):
                parts = self.scatter(self.make_numbered(kind))
                path, staging = self.open_selected(parts[::-1])
                self.assertIsNotNone(staging)
                self.assertSame(self.recover(path))
                for n in range(len(parts)):
                    shutil.rmtree(self.path(f"dir{n}"))

    def test_spanned_zip_from_different_folders(self):
        with open(os.path.join(self.src, "a.bin"), "wb") as f:
            f.write(os.urandom(200000))
        run("zip", "-q", "-s", "64k", self.path("sp.zip"), *self.names, cwd=self.src)
        path, _ = self.open_selected(self.scatter(sorted(glob.glob(self.path("sp.z*")))))
        self.assertSame(self.recover(path))

    @unittest.skipUnless(HAS_RAR, "rar not installed")
    def test_rar_volumes_from_different_folders(self):
        self.make("rar", "v.rar", "-v40k")
        path, _ = self.open_selected(self.scatter(sorted(glob.glob(self.path("v.part*.rar")))))
        self.assertSame(self.recover(path))

    def test_adding_the_missing_part(self):
        parts = self.make_numbered()
        away = self.path("elsewhere")
        os.makedirs(away)
        lost = shutil.move(parts.pop(1), away)
        path, _ = self.open_selected(parts)
        self.assertTrue(core.analyze(path).archive.missing)
        path, _ = self.open_selected(parts + [lost])
        report = core.analyze(path)
        self.assertTrue(report.healthy, report.problems)

    def test_different_archives_are_refused(self):
        with self.assertRaisesRegex(core.ArchiveError, "different archives"):
            core.collect_parts([self.make("zip", "one.zip"), self.make("zip", "two.zip")])

    @unittest.skipUnless(HAS_PAR2, "par2 not installed")
    def test_par2_next_to_one_of_the_folders(self):
        parts = self.make_numbered()
        run("par2", "create", "-r50", "n.zip.par2", *map(os.path.basename, parts), cwd=self.tmp)
        first, *rest = parts
        moved = self.scatter(rest)
        flip(first, 100, 50)
        path, _ = self.open_selected([first, *moved])
        result = self.recover(path)
        self.assertSame(result)
        self.assertIn("Archive repaired from PAR2 recovery data", result.notes)


class Damaged(Base):
    def test_zip_data_damage_keeps_other_files(self):
        archive = self.make("zip")
        with zipfile.ZipFile(archive) as z:
            info = z.getinfo("a.bin")
        flip(archive, info.header_offset + 30000)
        self.assertFalse(core.analyze(archive).healthy)
        result = self.recover(archive)
        self.assertSame(result, self.names[1:])
        self.assertNotEqual(self.status(result)["a.bin"], core.OK)
        self.assertTrue(result.repaired_archives)
        self.assertTrue(core.analyze(result.repaired_archives[0]).healthy)

    def test_zip_wrong_checksum_in_directory_is_fixed(self):
        archive = self.make("zip")
        with open(archive, "rb") as f:
            data = f.read()
        flip(archive, data.find(b"PK\x01\x02") + 16)
        self.assertFalse(core.analyze(archive).healthy)
        result = self.recover(archive)
        self.assertEqual(result.count(core.OK), 3)
        self.assertSame(result)
        self.assertTrue(core.analyze(result.repaired_archives[0]).healthy)

    def test_zip_truncated(self):
        archive = self.make("zip")
        truncate(archive, 0.75)
        result = self.recover(archive)
        self.assertSame(result, self.names[:2])
        self.assertNotEqual(self.status(result).get("sub/c.bin"), core.OK)

    def test_zip_cannot_write_outside(self):
        archive = self.path("evil.zip")
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("../../escape.txt", "x")
            z.writestr("ok.txt", "fine")
        truncate(archive, 0.8)
        self.recover(archive)
        self.assertFalse(os.path.exists(self.path("escape.txt")))

    def test_7z_header_checksum(self):
        for offset in (8, 28):                    # start header CRC, next header CRC
            with self.subTest(offset):
                archive = self.make("7z", f"h{offset}.7z")
                flip(archive, offset)
                self.assertFalse(core.analyze(archive).healthy)
                result = self.recover(archive)
                self.assertSame(result)
                self.assertTrue(core.analyze(result.repaired_archives[0]).healthy)

    def test_7z_data_damage(self):
        archive = self.make("7z", "d.7z", "-ms=off", "-mx=0")
        flip(archive, 32 + 1000)
        result = self.recover(archive)
        self.assertEqual(result.count(core.DAMAGED), 1)
        self.assertEqual(result.count(core.OK), 2)
        self.assertTrue(core.analyze(result.repaired_archives[0]).healthy)

    def test_gzip_wrong_checksum(self):
        gz = self.path("b.txt.gz")
        with open(os.path.join(self.src, "b.txt"), "rb") as f, gzip.open(gz, "wb") as out:
            out.write(f.read())
        flip(gz, os.path.getsize(gz) - 8)
        result = self.recover(gz)
        self.assertSame(result, ["b.txt"])
        self.assertEqual(result.count(core.UNVERIFIED), 1)
        self.assertTrue(core.analyze(result.repaired_archives[0]).healthy)

    def test_targz_truncated(self):
        archive = self.make("tar.gz")
        truncate(archive, 0.8)
        result = self.recover(archive)
        self.assertSame(result, self.names[:2])
        self.assertEqual(result.count(core.DAMAGED), 1)
        self.assertTrue(core.analyze(result.repaired_archives[0]).healthy)

    def test_tar_header_checksum(self):
        archive = self.make("tar.gz")
        with gzip.open(archive, "rb") as f:
            raw = bytearray(f.read())
        at = raw.find(b"b.txt\0")
        raw[at + 148:at + 154] = b"000001"
        with open(archive, "wb") as f:
            f.write(gzip.compress(bytes(raw)))
        report = core.analyze(archive)
        self.assertTrue(any("header checksum" in p for p in report.problems), report.problems)
        result = self.recover(archive)
        self.assertSame(result)
        self.assertTrue(core.analyze(result.repaired_archives[0]).healthy)

    @unittest.skipUnless(HAS_RAR, "rar not installed")
    def test_rar_recovery_record(self):
        archive = self.make("rar", "r.rar", "-rr10p")
        flip(archive, 20000, 64)
        self.assertFalse(core.analyze(archive).healthy)
        result = self.recover(archive)
        self.assertSame(result)
        self.assertEqual(result.count(core.OK), 3)

    @unittest.skipUnless(HAS_RAR, "rar not installed")
    def test_rar_without_recovery_record(self):
        archive = self.make("rar", "n.rar", "-m0")
        flip(archive, 20000)
        result = self.recover(archive)
        self.assertEqual(result.count(core.DAMAGED), 1)
        self.assertEqual(result.count(core.OK), 2)

    @unittest.skipUnless(HAS_RAR, "rar not installed")
    def test_rar_missing_volume_rebuilt_from_rev(self):
        self.make("rar", "v.rar", "-v40k", "-rv1")
        os.unlink(self.path("v.part2.rar"))
        result = self.recover(self.path("v.part1.rar"))
        self.assertSame(result)

    @unittest.skipUnless(HAS_PAR2, "par2 not installed")
    def test_par2_repairs_exactly(self):
        archive = self.make("zip", "p.zip")
        run("par2", "create", "-r30", "p.zip.par2", "p.zip", cwd=self.tmp)
        flip(archive, 30000, 100)
        result = self.recover(archive)
        self.assertSame(result)
        self.assertEqual(result.count(core.OK), 3)
        self.assertIn("Archive repaired from PAR2 recovery data", result.notes)


class Passwords(Base):
    def test_encrypted(self):
        kinds = ["zip", "7z"] + (["rar"] if HAS_RAR else [])
        for kind in kinds:
            with self.subTest(kind):
                archive = self.make(kind, "e." + kind, "-psecret")
                with self.assertRaises(core.PasswordNeeded):
                    core.analyze(archive)
                try:
                    self.assertFalse(core.analyze(archive, "wrong").healthy)
                except core.PasswordNeeded:
                    pass
                self.assertSame(self.recover(archive, "secret"))


class PasswordsAndDamage(Base):
    """7-Zip calls every data error in an encrypted file "wrong password?"."""

    def test_correct_password_on_damaged_archive_is_not_rejected(self):
        for kind in ("zip", "7z"):
            with self.subTest(kind):
                archive = self.make(kind, "d." + kind, "-psecret")
                flip(archive, os.path.getsize(archive) // 2, 8)
                report = core.analyze(archive, "secret")
                self.assertFalse(report.healthy)
                with self.assertRaises(core.PasswordNeeded):
                    core.analyze(archive, "")
                result = self.recover(archive, "secret")
                if kind == "zip":                     # a solid 7z block can fail as a whole
                    self.assertGreaterEqual(result.count(core.OK), 1)

    def test_wrong_password_is_flagged(self):
        archive = self.make("7z", "h.7z", "-psecret", "-mhe=on")
        with self.assertRaises(core.PasswordNeeded):
            core.analyze(archive, "wrong")
        archive = self.make("zip", "w.zip", "-psecret")
        report = core.analyze(archive, "wrong")
        self.assertFalse(report.healthy)
        self.assertTrue(any("password" in p.lower() for p in report.problems), report.problems)
        archive = self.make("7z", "h.7z", "-psecret", "-mhe=on")
        self.assertTrue(core.analyze(archive, "secret").healthy)


class RarVolumeDamage(Base):
    @unittest.skipUnless(HAS_RAR, "rar not installed")
    def test_damaged_part_is_named_and_correct_password_is_not_doubted(self):
        with open(os.path.join(self.src, "a.bin"), "wb") as f:
            f.write(os.urandom(300000))
        self.names = ["a.bin"]
        self.make("rar", "u.rar", "-v100k", "-m0", "-hpsecret")
        flip(self.path("u.part2.rar"), 50000, 16)
        job = core.Job()
        report = core.analyze(self.path("u.part1.rar"), "secret", job)
        text = " ".join(report.problems)
        self.assertIn("u.part2.rar", text)
        self.assertNotIn("password is wrong", text)
        self.assertEqual([e.status for e in report.entries], [core.DAMAGED])
        self.assertIn("password was accepted", "\n".join(job.log))


class KeepDamaged(Base):
    def one_file(self, kind):
        os.remove(os.path.join(self.src, "b.txt"))
        os.remove(os.path.join(self.src, "sub", "c.bin"))
        self.names = ["a.bin"]
        archive = self.make(kind, "one." + kind, *(["-m0"] if kind == "rar" else []))
        flip(archive, 30000, 16)
        return archive

    def check(self, kind):
        archive = self.one_file(kind)
        result = core.recover(archive, self.path("keep"), "", None, True)
        damaged = os.path.join(result.output_dir, "damaged")
        self.assertTrue(os.path.isdir(damaged) and os.listdir(damaged))
        self.assertEqual(result.count(core.OK), 0)
        before = set(os.listdir(self.path("drop"))) if os.path.isdir(self.path("drop")) else set()
        with self.assertRaises(core.ArchiveError):
            core.recover(archive, self.path("drop"), "", None, False)
        self.assertEqual(set(os.listdir(self.path("drop"))), before)      # nothing left behind

    def test_zip(self):
        self.check("zip")

    @unittest.skipUnless(HAS_RAR, "rar not installed")
    def test_rar_failed_repair_keeps_damaged_file(self):
        archive = self.one_file("rar")
        result = core.recover(archive, self.path("keep"), "", None, True)
        self.assertTrue(result.failed)
        self.assertTrue(os.listdir(os.path.join(result.output_dir, "damaged")))
        with self.assertRaises(core.ArchiveError):
            core.recover(archive, self.path("drop"), "", None, False)
        self.assertEqual(os.listdir(self.path("drop")), [])

    def test_passwords_are_hidden_in_the_log(self):
        job = core.Job()
        job.run(["echo", "-psecret", "-hpsecret", "-p-", "x"])
        text = "\n".join(job.log)
        self.assertNotIn("secret", text)
        self.assertIn("-p***", text)


if __name__ == "__main__":
    unittest.main()
