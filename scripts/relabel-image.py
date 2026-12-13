#!/usr/bin/env python3
"""把 sysupgrade 包的默认 LAN IP 改成指定值（同时补好内核 cmdline）。

为什么必须改 squashfs 里的文件：ZWRT 的默认 LAN IP 写在
/etc/uci-defaults/99-zte-onu-network（ROM 里），恢复出厂后 uci-defaults 会重跑，
所以只有把它写进 squashfs，改过的 IP 才能扛住 factory reset。

用法: relabel-image.py <in-sysupgrade.bin> <lan-ip> <out.bin>
"""
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))


def run(cmd, **kw):
    # squashfs 里含 /dev 设备节点，解/打包都需要 root
    if os.geteuid() != 0 and cmd and cmd[0] in ("unsquashfs", "mksquashfs"):
        cmd = ["sudo"] + list(cmd)
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if r.returncode != 0:
        raise SystemExit("command failed: %s\n%s\n%s" % (" ".join(cmd), r.stdout, r.stderr))
    return r.stdout


def squashfs_info(path):
    out = run(["unsquashfs", "-s", path])
    comp = re.search(r"Compression (\S+)", out)
    bsize = re.search(r"Block size (\d+)", out)
    return (comp.group(1) if comp else "xz"), (bsize.group(1) if bsize else "262144")


def main():
    if len(sys.argv) < 4:
        print(__doc__)
        return 2
    src, lan_ip, dst = sys.argv[1], sys.argv[2], sys.argv[3]
    if not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", lan_ip):
        raise SystemExit("bad ip: %s" % lan_ip)

    tf = tarfile.open(src)
    members = tf.getmembers()
    kname = [m.name for m in members if m.name.endswith("/kernel")][0]
    rname = [m.name for m in members if m.name.endswith("/root")][0]
    print("[in] kernel=%s root=%s" % (kname, rname))

    tmp = tempfile.mkdtemp(prefix="relabel.")
    try:
        # 1) 先用现成脚本补内核 cmdline（它同时会校验 FIT/hash）
        patched = os.path.join(tmp, "patched.bin")
        run([sys.executable, os.path.join(HERE, "patch-cmdline.py"), src, patched])
        tf = tarfile.open(patched)
        members = tf.getmembers()

        # 2) 解包 squashfs
        root_blob = os.path.join(tmp, "root.squashfs")
        with open(root_blob, "wb") as f:
            f.write(tf.extractfile(rname).read())
        comp, bsize = squashfs_info(root_blob)
        tree = os.path.join(tmp, "tree")
        run(["unsquashfs", "-no-progress", "-d", tree, root_blob])
        if os.geteuid() != 0:   # sudo 解包后属主是 root，交还给当前用户再改文件
            run(["sudo", "chown", "-R", "%d:%d" % (os.getuid(), os.getgid()), tree])

        # 3) 改默认 LAN IP
        targets = [
            "etc/uci-defaults/99-zte-onu-network",
            "etc/config/network",
            "etc/board.json",
        ]
        changed = []
        for rel in targets:
            p = os.path.join(tree, rel)
            if os.path.isfile(p):
                s = open(p, encoding="utf-8", errors="surrogateescape").read()
                if "192.168.1.1" in s:
                    open(p, "w", encoding="utf-8", errors="surrogateescape").write(
                        s.replace("192.168.1.1", lan_ip))
                    changed.append(rel)
        if not changed:
            raise SystemExit("没找到任何含 192.168.1.1 的默认配置文件，拒绝继续")
        print("[patch] replaced <- %s" % ", ".join(changed))

        # 4) 重新打 squashfs（沿用原压缩/块大小）
        new_root = os.path.join(tmp, "root.new")
        run(["mksquashfs", tree, new_root, "-noappend", "-comp", comp, "-b", bsize,
             "-all-root", "-no-progress"])
        print("[squashfs] old=%d new=%d comp=%s bs=%s"
              % (os.path.getsize(root_blob), os.path.getsize(new_root), comp, bsize))

        # 5) 复核新 rootfs 里的默认值
        cat = run(["unsquashfs", "-cat", new_root, "/etc/uci-defaults/99-zte-onu-network"])
        if lan_ip not in cat or "192.168.1.1" in cat:
            raise SystemExit("复核失败：新 rootfs 里的 uci-defaults 不对")

        # 6) 重打 tar（root 换新，其余保持）
        buf = io.BytesIO()
        out = tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT)
        for m in members:
            data = b""
            if m.isfile():
                if m.name == rname:
                    data = open(new_root, "rb").read()
                else:
                    data = tf.extractfile(m).read()
            ti = tarfile.TarInfo(m.name)
            ti.mode, ti.mtime, ti.uid, ti.gid = m.mode, m.mtime, m.uid, m.gid
            ti.uname, ti.gname, ti.type = m.uname, m.gname, m.type
            ti.size = len(data)
            out.addfile(ti, io.BytesIO(data) if data else None)
        out.close()
        blob = buf.getvalue()
        with open(dst, "wb") as f:
            f.write(blob)
        print("[out] %s  %d bytes" % (dst, len(blob)))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
