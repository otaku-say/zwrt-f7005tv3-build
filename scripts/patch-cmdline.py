#!/usr/bin/env python3
"""ZWRT F7005TV3 sysupgrade 内核 cmdline 补丁工具。

背景：ZWRT 的 target 配置里 CONFIG_CMDLINE_FORCE=y，内置 cmdline 是
  earlycon console=ttyAMA0,115200n8 rootfstype=squashfs ro rootwait
没有 root=。initramfs.itb 自带 ramdisk 不受影响；但写入 flash 的 sysupgrade
内核在启动时就找不到根文件系统。本脚本把内置 cmdline 换成带 root= 的版本，
并重算 FIT 内所有哈希（crc32/sha1/sha256/sha512/md5），最后自校验。

用法：patch-cmdline.py <sysupgrade.bin> <out.bin>
"""
import hashlib
import io
import struct
import sys
import tarfile
import zlib

OLD = b"earlycon console=ttyAMA0,115200n8 rootfstype=squashfs ro rootwait"
NEW = b"console=ttyAMA0,115200 root=/dev/ubiblock0_0 ubi.block=0,rootfs"

CMD_FORCE = "--force"


# ---------------- FDT ----------------

class Node:
    __slots__ = ("name", "parent", "props", "children")

    def __init__(self, name, parent=None):
        self.name = name
        self.parent = parent
        self.props = {}
        self.children = []


def parse_fdt(d):
    h = struct.unpack(">10I", d[:40])
    if h[0] != 0xD00DFEED:
        raise ValueError("not an FDT blob")
    strings = d[h[3]:h[3] + h[8]]
    s = d[h[2]:h[2] + h[9]]

    def sname(o):
        e = strings.find(b"\x00", o)
        return strings[o:e].decode("latin-1")

    root = Node("")
    cur = root
    pos = 0
    while pos < len(s):
        (tok,) = struct.unpack(">I", s[pos:pos + 4])
        pos += 4
        if tok == 1:
            e = s.find(b"\x00", pos)
            n = Node(s[pos:e].decode("latin-1"), cur)
            cur.children.append(n)
            cur = n
            pos = (e + 1 + 3) & ~3
        elif tok == 2:
            cur = cur.parent
        elif tok == 3:
            ln, no = struct.unpack(">II", s[pos:pos + 8])
            pos += 8
            cur.props[sname(no)] = s[pos:pos + ln]
            pos = (pos + ln + 3) & ~3
        elif tok == 9:
            break
    if len(root.children) == 1 and root.children[0].name == "":
        r = root.children[0]
        r.parent = None
        return r
    return root


def fdt_strings(d):
    h = struct.unpack(">10I", d[:40])
    sb = d[h[3]:h[3] + h[8]]
    m = {}
    for off in range(len(sb)):
        if off == 0 or sb[off - 1] == 0:
            e = sb.find(b"\x00", off)
            if e < 0:
                break
            m.setdefault(sb[off:e].decode("latin-1"), off)
    return sb, m


def fdt_dump(root, base_strings, base_map):
    stridx = dict(base_map)
    strings = bytearray(base_strings)

    def sget(name):
        if name not in stridx:
            stridx[name] = len(strings)
            strings.extend(name.encode("latin-1") + b"\x00")
        return stridx[name]

    out = bytearray()

    def emit(node):
        out.extend(struct.pack(">I", 1))
        out.extend(node.name.encode("latin-1") + b"\x00")
        while len(out) % 4:
            out.append(0)
        for name, val in node.props.items():
            out.extend(struct.pack(">III", 3, len(val), sget(name)))
            out.extend(val)
            while len(out) % 4:
                out.append(0)
        for c in node.children:
            emit(c)
        out.extend(struct.pack(">I", 2))

    emit(root)
    out.extend(struct.pack(">I", 9))
    while len(out) % 4:
        out.append(0)
    off_struct = 40 + 16
    off_strings = off_struct + len(out)
    total = off_strings + len(strings)
    return struct.pack(">10I", 0xD00DFEED, total, off_struct, off_strings, 40, 17, 16, 0,
                       len(strings), len(out)) + b"\x00" * 16 + bytes(out) + bytes(strings)


# ---------------- hashes ----------------

def compute(algo, data):
    if algo == "crc32":
        return zlib.crc32(data).to_bytes(4, "big")
    table = {"md5": hashlib.md5, "sha1": hashlib.sha1,
             "sha256": hashlib.sha256, "sha512": hashlib.sha512}
    if algo not in table:
        raise SystemExit("unsupported hash algo: %s" % algo)
    return table[algo](data).digest()


def find_child(node, name):
    for c in node.children:
        if c.name == name:
            return c
    raise SystemExit("FIT node %r not found" % name)


def patch_fit(fit_bytes):
    root = parse_fdt(fit_bytes)
    ss, smap = fdt_strings(fit_bytes)
    imgs = find_child(root, "images")
    kn = find_child(imgs, "kernel-1")
    comp = kn.props.get("compression", b"none\x00").rstrip(b"\x00")
    if comp not in (b"gzip", b"none"):
        raise SystemExit("unexpected kernel compression: %r" % comp)
    raw = __import__("gzip").decompress(kn.props["data"]) if comp == b"gzip" else kn.props["data"]
    hits = raw.count(OLD)
    if hits < 1:
        raise SystemExit("未找到内置 cmdline，不敢动：%r" % OLD)
    patched = NEW + b"\x00" * (len(OLD) - len(NEW))
    raw2 = raw.replace(OLD, patched)
    data2 = __import__("gzip").compress(raw2, compresslevel=9, mtime=0) if comp == b"gzip" else raw2
    kn.props["data"] = data2
    for h in kn.children:
        algo = h.props.get("algo", b"").rstrip(b"\x00").decode()
        if algo in ("crc32", "md5", "sha1", "sha256", "sha512"):
            h.props["value"] = compute(algo, data2)
    return fdt_dump(root, ss, smap), raw2, data2


def verify(fit_bytes, expect_raw):
    root = parse_fdt(fit_bytes)
    imgs = find_child(root, "images")
    kn = find_child(imgs, "kernel-1")
    comp = kn.props.get("compression", b"none\x00").rstrip(b"\x00")
    raw = __import__("gzip").decompress(kn.props["data"]) if comp == b"gzip" else kn.props["data"]
    assert raw == expect_raw, "kernel payload mismatch after refit"
    assert raw.count(NEW) >= 1, "patched cmdline missing"
    assert raw.count(OLD) == 0, "old cmdline still present"
    for h in kn.children:
        algo = h.props.get("algo", b"").rstrip(b"\x00").decode()
        if algo in ("crc32", "md5", "sha1", "sha256", "sha512"):
            assert h.props["value"] == compute(algo, kn.props["data"]), "hash %s invalid" % algo
    cfgs = find_child(root, "configurations")
    c1 = find_child(cfgs, "config-1")
    return c1.props.get("kernel", b"").rstrip(b"\x00").decode(), comp.decode()


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    src, dst = sys.argv[1], sys.argv[2]
    tf = tarfile.open(src)
    members = tf.getmembers()
    kname = None
    for m in members:
        if m.name.endswith("/kernel"):
            kname = m.name
            break
    if kname is None:
        raise SystemExit("tar 内找不到 */kernel")
    fit = tf.extractfile(kname).read()
    new_fit, raw2, data2 = patch_fit(fit)
    cfg_kernel, comp = verify(new_fit, raw2)
    print("[patch] cmdline occurrences replaced=%d" % (raw2.count(NEW),))
    print("[patch] kernel-1 compression=%s config-1.kernel=%s new_fit=%d bytes"
          % (comp, cfg_kernel, len(new_fit)))

    buf = io.BytesIO()
    out = tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT)
    for m in members:
        data = new_fit if m.name == kname else (tf.extractfile(m).read() if m.isfile() else b"")
        ti = tarfile.TarInfo(m.name)
        ti.mode = m.mode
        ti.mtime = m.mtime
        ti.uid, ti.gid = m.uid, m.gid
        ti.uname, ti.gname = m.uname, m.gname
        ti.type = m.type
        ti.size = len(data)
        out.addfile(ti, io.BytesIO(data) if data else None)
    out.close()
    blob = buf.getvalue()
    with open(dst, "wb") as f:
        f.write(blob)
    print("[out] %s  %d bytes" % (dst, len(blob)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
