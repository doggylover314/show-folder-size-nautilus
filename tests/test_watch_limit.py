#!/usr/bin/env python3
"""The higher limit for folder watches: does it win, and does it get there?

Changes nothing on this machine.  Such files are read in the order of their
names, whatever directory they are in, and the last one to set a number wins.
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NAME = "31-show-folder-size-nautilus.conf"
KERNEL_MOST = 1048576       # the kernel never chooses more than this itself
fails = 0


def check(label, ok):
    global fails
    fails += not ok
    print("  %-66s %s" % (label, "PASS" if ok else "FAIL"))


def read(*path):
    with open(os.path.join(ROOT, *path), encoding="utf-8") as f:
        return f.read()


settings = re.findall(r"^([^#\s][^=]*?)\s*=\s*(\S+)$", read("data", NAME), re.M)
check("it sets one number and nothing else", len(settings) == 1)
check("...the limit for folder watches",
      settings[0][0] == "fs.inotify.max_user_watches")
check("...not below what the kernel may have chosen itself",
      int(settings[0][1]) == KERNEL_MOST)
order = sorted(["10-network-security.conf", "30-tracker.conf", NAME,
                "50-default.conf", "99-local.conf", "99-sysctl.conf"])
check("it comes after Ubuntu's 30-tracker.conf",
      order.index(NAME) == order.index("30-tracker.conf") + 1)
check("...and before an admin's own 99-*.conf",
      order.index(NAME) < order.index("99-local.conf"))

for label, path, name in (
        (".deb", "build-deb.sh", "data/31-${PKG}.conf"),
        (".rpm", "fedora/show-folder-size-nautilus.spec",
         "data/31-%{name}.conf"),
        ("install.sh", "install.sh", NAME)):
    check("%s installs it" % label, name in read(*path.split("/")))
for label, path in ((".deb", "debian/postinst"),
                    (".rpm", "fedora/show-folder-size-nautilus.spec")):
    text = read(*path.split("/"))
    check("%s applies it at once, by the usual order" % label,
          "systemd-sysctl" in text
          # With /proc/sys in front it matches nothing, and says nothing.
          and "--prefix=/fs/inotify/max_user_watches" in text)
    check("...only if that raises it, and only on a running system",
          "-lt %d" % KERNEL_MOST in text and "/run/systemd/system" in text)

print("\nFAILED" if fails else "\nall passed")
sys.exit(bool(fails))
