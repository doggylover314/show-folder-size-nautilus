#!/usr/bin/env python3
"""What the login entry starts, and whether every way to install has the tracker.

Changes nothing on this machine.  The tracker is replaced by a script that
writes down what it was called with.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NAME = "show-folder-size-tracker"
fails = 0


def check(label, got, want=True):
    global fails
    fails += got != want
    print("  %-66s %s" % (label, "PASS" if got == want else "FAIL"))
    if got != want:
        print("    got  %r\n    want %r" % (got, want))


def read(*path):
    with open(os.path.join(ROOT, *path), encoding="utf-8") as f:
        return f.read()


box = tempfile.mkdtemp(prefix="login-")
home = box + "/home"
os.makedirs(home + "/.config")
os.makedirs(home + "/a b")
for file in ("show_folder_size.py", "show-folder-size-index"):
    shutil.copy(os.path.join(ROOT, file), box)


def login(config="", tracker=True, before=""):
    """What the tracker was called with, and what was said."""
    with open(home + "/.config/show-folder-size-nautilus.conf", "w") as f:
        f.write(config)
    if os.path.exists(box + "/called"):
        os.unlink(box + "/called")
    if tracker:
        with open("%s/%s" % (box, NAME), "w") as f:
            f.write('#!/bin/sh\nprintf "%%s\\n" "$@" > "%s/called"\n' % box)
        os.chmod("%s/%s" % (box, NAME), 0o755)
    elif os.path.exists("%s/%s" % (box, NAME)):
        os.unlink("%s/%s" % (box, NAME))
    # The one that may be installed on this machine is not to be found.
    code = ("import os, runpy, sys\nreal = os.access\n"
            "os.access = lambda p, m, **k: not p.startswith('/usr/') and "
            "real(p, m, **k)\n%s\n"
            "sys.argv = ['show-folder-size-index', '--autostart', '--delay', "
            "'0']\nsys.path.insert(0, %r)\n"
            "runpy.run_path(%r, run_name='__main__')\n"
            % (before, box, box + "/show-folder-size-index"))
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
        env={"HOME": home, "PATH": os.environ["PATH"],
             "XDG_CACHE_HOME": home + "/.cache", "XDG_RUNTIME_DIR": box})
    called = None
    if os.path.exists(box + "/called"):
        with open(box + "/called") as f:
            called = f.read().splitlines()
    return called, done.stderr


try:
    print("what the login entry starts")
    rest = ["--background", "--recheck", "0"]
    check("the tracker, for the home folder and every drive",
          login()[0], ["--drives", home] + rest)
    check("...for the folders that were chosen, and only those",
          login("autostart_dirs=%s/a b:/nowhere:/usr" % home)[0],
          ["--only", home + "/a b", "/usr"] + rest)
    called, said = login("autostart_dirs=")
    check("...nothing if none were chosen",
          (called, "nothing to follow" in said, "indexed" in said),
          (None, True, False))
    for label, arguments in (
            ("tracker=0: no tracker, the home folder is indexed",
             ("tracker=0",)),
            ("no tracker there: the same", ("", False)),
            ("a system that is too old for it: the same",
             ("", True, "os.confstr = lambda name: 'glibc 2.33'")),
            ("one that is not known: the same",
             ("", True, "os.confstr = lambda name: None"))):
        called, said = login(*arguments)
        check(label, (called, os.path.isdir(home + "/.cache"),
                      "starting" in said), (None, True, False))
        shutil.rmtree(home + "/.cache", ignore_errors=True)

    print("how the packages are made")
    if shutil.which("cc") and shutil.which("objdump"):
        out = box + "/tracker"
        subprocess.run([os.path.join(ROOT, "tracker", "build.sh"), out],
                       check=True)
        symbols = subprocess.run(["objdump", "-T", out], capture_output=True,
                                 text=True, check=True).stdout
        newest = max(tuple(map(int, found.split(".")))
                     for found in re.findall(r"GLIBC_([\d.]+)", symbols))
        wanted = re.search(r"TRACKER_GLIBC = \((\d+), (\d+)\)",
                           read("show-folder-size-index"))
        check("the tracker needs no newer glibc than the login entry checks for",
              newest <= tuple(map(int, wanted.groups())))
        check("...or than the .deb recommends",
              "libc6 (>= %s.%s)" % wanted.groups() in read("build-deb.sh"))
    else:
        print("  SKIP: no C compiler or no objdump")
    for label, path in ((".deb", "build-deb.sh"),
                        (".rpm", "fedora/show-folder-size-nautilus.spec"),
                        ("install.sh", "install.sh")):
        text = read(*path.split("/"))
        check("%s compiles and installs it" % label,
              "tracker/build.sh" in text and NAME in text)
    release = read(".github", "workflows", "release.yml")
    check("a release has one for each kind of processor",
          "for arch in amd64 arm64 i386" in release
          and "for arch in x86_64 aarch64" in release)
finally:
    shutil.rmtree(box)

print("\nFAILED" if fails else "\nall passed")
sys.exit(bool(fails))
