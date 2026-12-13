import gzip
import importlib.util
import os
import sys
import tarfile

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("pc", os.path.join(HERE, "patch-cmdline.py"))
pc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pc)

fails = 0


def check_art(path):
    global fails
    print("=" * 70)
    print(path, os.path.getsize(path), "bytes")
    with open(path, "rb") as f:
        head = f.read(4)
    if path.endswith(".itb"):
        if head != b"\xd0\x0d\xfe\xed":
            print("  FAIL: not a FIT blob")
            fails += 1
            return
        root = pc.parse_fdt(open(path, "rb").read())
        names = [c.name for c in root.children]
        print("  FIT top-level:", names)
        imgs = pc.find_child(root, "images")
        print("  images:", [c.name for c in imgs.children])
        cfgs = pc.find_child(root, "configurations")
        c1 = pc.find_child(cfgs, "config-1")
        print("  config-1:", {k: v.rstrip(b"\x00").decode(errors="replace")
                              for k, v in c1.props.items()})
        kn = pc.find_child(imgs, "kernel-1")
        raw = gzip.decompress(kn.props["data"])
        print("  kernel payload:", len(raw), "bytes")
        print("  has root= :", b"root=/dev/ubiblock0_0" in raw)
        for h in kn.children:
            algo = h.props.get("algo", b"").rstrip(b"\x00").decode()
            ok = h.props["value"] == pc.compute(algo, kn.props["data"])
            print("  hash", algo, "OK" if ok else "FAIL")
            if not ok:
                fails += 1
        return

    tf = tarfile.open(path)
    names = tf.getnames()
    print("  tar members:", [(n, tf.getmember(n).size) for n in names])
    ctl = [n for n in names if n.endswith("/CONTROL")][0]
    print("  CONTROL:", tf.extractfile(ctl).read().decode(errors="replace").strip())
    kname = [n for n in names if n.endswith("/kernel")][0]
    fit = tf.extractfile(kname).read()
    root = pc.parse_fdt(fit)
    imgs = pc.find_child(root, "images")
    kn = pc.find_child(imgs, "kernel-1")
    raw = gzip.decompress(kn.props["data"])
    has_new = raw.count(pc.NEW)
    has_old = raw.count(pc.OLD)
    print("  kernel in tar:", len(fit), "bytes; payload", len(raw))
    print("  patched cmdline count:", has_new, "| legacy cmdline count:", has_old)
    if has_new != 1 or has_old != 0:
        print("  FAIL: kernel cmdline not patched")
        fails += 1
    for h in kn.children:
        algo = h.props.get("algo", b"").rstrip(b"\x00").decode()
        ok = h.props["value"] == pc.compute(algo, kn.props["data"])
        print("  hash", algo, "OK" if ok else "FAIL")
        if not ok:
            fails += 1
    room = 16 * 1024 * 1024 - len(fit)
    print("  kernel slot headroom (16MiB):", room, "bytes")
    if room < 0:
        fails += 1


if __name__ == "__main__":
    for p in sys.argv[1:]:
        check_art(p)
    print("=" * 70)
    print("RESULT:", "FAIL" if fails else "PASS")
    sys.exit(1 if fails else 0)
