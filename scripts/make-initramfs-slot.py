#!/usr/bin/env python3
"""把 ZWRT 的 initramfs.itb 转成可写 B 槽镜像。

上游 initramfs 的 DTB 把 u-boot/others/parameter tags/wlan/usercfg/dbus/bbt_reserved
都标成 read-only，导致内存版里无法写 U-Boot env（stage2）。本脚本：
  1. 去掉这些分区节点上的 read-only（保留 bbt_reserved 只读）
  2. 重算 fdt-1 上的哈希
  3. 补齐到 16 MiB（0xFF 填充，正好填满 kernel2 槽）

用法: make-initramfs-slot.py <initramfs.itb> <out-16m.bin>
"""
import gzip
import hashlib
import struct
import sys
import zlib

KEEP_READONLY = ("bbt_reserved",)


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


def compute(algo, data):
    if algo == "crc32":
        return zlib.crc32(data).to_bytes(4, "big")
    t = {"md5": hashlib.md5, "sha1": hashlib.sha1, "sha256": hashlib.sha256, "sha512": hashlib.sha512}
    if algo not in t:
        raise SystemExit("unsupported hash: %s" % algo)
    return t[algo](data).digest()


def child(node, name):
    for c in node.children:
        if c.name == name:
            return c
    raise SystemExit("missing FIT node %r" % name)


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    src, dst = sys.argv[1], sys.argv[2]
    fit = open(src, "rb").read()
    root = parse_fdt(fit)
    ss, smap = fdt_strings(fit)
    imgs = child(root, "images")
    f1 = child(imgs, "fdt-1")
    dtb = f1.props["data"]
    droot = parse_fdt(dtb)
    dss, dsmap = fdt_strings(dtb)
    removed, kept = [], []

    def walk(n):
        if "label" in n.props and "read-only" in n.props:
            lab = n.props["label"].rstrip(b"\x00").decode()
            if lab in KEEP_READONLY:
                kept.append(lab)
            else:
                del n.props["read-only"]
                removed.append(lab)
        for c in n.children:
            walk(c)

    walk(droot)
    new_dtb = fdt_dump(droot, dss, dsmap)
    f1.props["data"] = new_dtb
    for h in f1.children:
        algo = h.props.get("algo", b"").rstrip(b"\x00").decode()
        if algo in ("crc32", "md5", "sha1", "sha256", "sha512"):
            h.props["value"] = compute(algo, new_dtb)
    out = fdt_dump(root, ss, smap)

    # 自校验
    r2 = parse_fdt(out)
    f2 = child(child(r2, "images"), "fdt-1")
    d2 = parse_fdt(f2.props["data"])
    still = []

    def check(n):
        if "label" in n.props and "read-only" in n.props:
            still.append(n.props["label"].rstrip(b"\x00").decode())
        for c in n.children:
            check(c)

    check(d2)
    assert still == list(KEEP_READONLY), "read-only 残留异常: %s" % still
    for h in f2.children:
        algo = h.props.get("algo", b"").rstrip(b"\x00").decode()
        if algo in ("crc32", "md5", "sha1", "sha256", "sha512"):
            assert h.props["value"] == compute(algo, f2.props["data"]), "hash %s mismatch" % algo
    cfg = child(child(r2, "configurations"), "config-1")
    assert "ramdisk" in cfg.props, "config-1 丢了 ramdisk"

    if len(out) > 16 * 1024 * 1024:
        raise SystemExit("initramfs 超过 16MiB: %d" % len(out))
    slot = out + b"\xff" * (16 * 1024 * 1024 - len(out))
    with open(dst, "wb") as f:
        f.write(slot)
    print("[ok] %s -> %s" % (src, dst))
    print("     fit=%d  slot=%d  removed=%s  kept=%s" % (len(out), len(slot), removed, still))
    return 0


if __name__ == "__main__":
    sys.exit(main())
