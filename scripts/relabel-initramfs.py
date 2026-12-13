#!/usr/bin/env python3
"""把 initramfs.itb 里的默认 LAN IP 改掉（用于 2 号机这种非 192.168.1.1 的网段）。

原理：initramfs 的 rootfs 是 cpio（压缩后放在 FIT 的 initrd-1 节点里），
`192.168.1.1` 在 cpio 里以明文出现。新旧 IP 等长，所以可以直接在解压后的
字节流里做等长替换，cpio 结构不受影响；随后重压缩、重算 FIT 哈希。

用法: relabel-initramfs.py <in.itb> <lan-ip> <out.itb>
"""
import gzip
import hashlib
import lzma
import struct
import sys
import zlib

OLD = b"192.168.1.1"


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
        raise ValueError("not FDT")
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
    return t[algo](data).digest()


def child(node, name):
    for c in node.children:
        if c.name == name:
            return c
    raise SystemExit("missing FIT node %r" % name)


def main():
    if len(sys.argv) < 4:
        print(__doc__)
        return 2
    src, ip, dst = sys.argv[1], sys.argv[2], sys.argv[3]
    new_ip = ip.encode()
    if len(new_ip) != len(OLD):
        raise SystemExit("IP 长度必须与 %s 相同（等长替换）" % OLD.decode())

    fit = open(src, "rb").read()
    root = parse_fdt(fit)
    ss, smap = fdt_strings(fit)
    imgs = child(root, "images")
    ird = child(imgs, "initrd-1")
    data = ird.props["data"]
    comp = "none"
    if data[:2] == b"\x1f\x8b":
        comp, raw = "gzip", gzip.decompress(data)
    elif data[:6] == b"\xfd7zXZ\x00":
        comp, raw = "xz", lzma.decompress(data)
    else:
        raw = data
    hits = raw.count(OLD)
    print("[initrd] comp=%s raw=%d hits=%d" % (comp, len(raw), hits))
    if hits == 0:
        raise SystemExit("initrd 里没有 %s，无法等长替换" % OLD.decode())
    raw2 = raw.replace(OLD, new_ip)
    if comp == "gzip":
        data2 = gzip.compress(raw2, compresslevel=9, mtime=0)
    elif comp == "xz":
        # 必须沿用上游的 CRC32 校验（内核 xz 解码器不一定支持 CRC64）
        data2 = lzma.compress(raw2, format=lzma.FORMAT_XZ, check=lzma.CHECK_CRC32,
                              filters=[{"id": lzma.FILTER_LZMA2, "preset": 6}])
    else:
        data2 = raw2
    ird.props["data"] = data2
    for h in ird.children:
        algo = h.props.get("algo", b"").rstrip(b"\x00").decode()
        if algo in ("crc32", "md5", "sha1", "sha256", "sha512"):
            h.props["value"] = compute(algo, data2)
    out = fdt_dump(root, ss, smap)

    # 自校验
    r2 = parse_fdt(out)
    d2 = child(child(r2, "images"), "initrd-1").props["data"]
    raw3 = gzip.decompress(d2) if comp == "gzip" else (lzma.decompress(d2) if comp == "xz" else d2)
    assert raw3 == raw2, "重建后的 initrd 与预期不一致"
    assert OLD not in raw3, "仍残留旧 IP"
    print("[out] %s  %d bytes  (%s -> %s, %d 处)" % (dst, len(out), OLD.decode(), ip, hits))
    open(dst, "wb").write(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
