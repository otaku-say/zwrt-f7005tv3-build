# zwrt-f7005tv3-build

给 **ZTE ZXHN F7005TV3**（中国电信无 Wi-Fi 万兆光猫，ZX279133 / 256MiB SPI-NAND / vid=4）自动编译
[fxfall/ZWRT](https://github.com/fxfall/ZWRT)（ImmortalWrt / Linux 7.3）固件的流水线。

上游每次编译都从 `fxfall/ZWRT` 的**当天最新提交**拉取，Release 里会写明 commit SHA，
产物可追溯。

## 产物

| 文件 | 用途 |
| :--- | :--- |
| `immortalwrt-zte-zx279133-zte_f7005tv3-initramfs.itb` | 内存试跑版：TFTP 加载 + `bootm 0x88000000#config-1` |
| `immortalwrt-zte-zx279133-zte_f7005tv3-squashfs-sysupgrade.bin` | 上游原包 |
| `immortalwrt-zte_f7005tv3-squashfs-sysupgrade-patched.bin` | **推荐刷写**：内核内置 cmdline 已补齐 `root=` 并重算 FIT 哈希 |
| `sha256sums` / `BUILD-INFO.txt` | 校验与来源信息（上游 SHA、内核版本、构建时间） |

## 为什么需要 patched 包

上游 `target/linux/zte/zx279133/config-7.3` 里：

```
CONFIG_CMDLINE="earlycon console=ttyAMA0,115200n8 rootfstype=squashfs ro rootwait"
CONFIG_CMDLINE_FORCE=y
```

内置 cmdline **没有 `root=`**，且强制覆盖 U-Boot 传入的 bootargs。

- `initramfs.itb` 自带 ramdisk 作为 rootfs，不受影响；
- 写入 flash 的 sysupgrade 内核没有 ramdisk，缺 `root=` 就找不到根文件系统，启动即失败。

`scripts/patch-cmdline.py` 把这段 65 字节替换成 63 字节的

```
console=ttyAMA0,115200 root=/dev/ubiblock0_0 ubi.block=0,rootfs
```

并重算 `kernel-1` 上所有 `crc32`/`sha1`/`sha256` 的哈希，最后自校验（命中次数、哈希、FIT 结构、16MiB 槽位余量）。
`scripts/verify.py` 会再独立复核一遍产物。

## 构建缓存

流水线缓存两类东西（`actions/cache`，滚动 key）：

- `.owrt-cache/dl`：源码包下载目录（通过 `CONFIG_DOWNLOAD_FOLDER` 指到源码树外，避免挡住 `git clone`）
- `.owrt-cache/ccache`：ccache 编译缓存（`CONFIG_CCACHE=y`，4G 上限、content 校验）

首次构建没有缓存、耗时与之前相同；**从第二次起** `make download` 直接命中、重复编译基本全命中 ccache。

## 手动触发

Actions → `build-zwrt-f7005tv3` → Run workflow：

- `mode=build`：全量编译上游最新代码（约 1.5–3 小时）
- `mode=probe`：不做编译，只对参考件跑一遍 cmdline 补丁 + 校验（约 1 分钟，用于验证脚本）

## 目标布局（本机实测）

```
0x0000000 u-boot(3M, env@0x280000) 0x0300000 others(2M) 0x0500000 parameter tags(4M)
0x0900000 wlan(4M) 0x0d00000 usercfg(8M) 0x1500000 dbus(2M)
0x1700000 kernel(16M) 0x2700000 ubi(216M) 0xff00000 bbt_reserved(1M)
```

前 23MiB（u-boot / others / parameter tags / wlan / usercfg / dbus）含光校准与机器身份，**切勿擦写**。
