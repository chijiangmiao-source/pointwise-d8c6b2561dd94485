"""python3 -m stereoreel_demo —— 文件盘上的全场景演示。

子命令
------
* ``run <dir>``        编排：暂停期回听、换盘回执、两种半写强停。
* ``verify <dir> <l>`` 子进程冷开校验：用任意两张盘实读比对，
  l=1 时期待左轨全 1、幅差 8；l=5 时期待左轨全 5、幅差 4。
  右轨始终全 9。任何不符以非零码退出。

文件盘每次 write 拆成两个 2048 字节写并 fsync，因此强停时在写页
自然留下“新页前 2048 + 旧页后 2048”的撕裂形态。
"""

import os
import subprocess
import sys
import threading
import time

import stereoreel

PAGE = 4096
SEG = 17
NAMES = ("A", "B", "C")
# 段 17 固定归属日志槽 1（17 % 2），物理页 133/134/135
JOURNAL_PAGES_SEG = (133, 134, 135)


class FileDisk:
    def __init__(self, path, pause_after=None, gate=None, trap=None):
        self.path = path
        # pause_after：从第 N 次 write 起，半页处等 gate 放行
        self.pause_after = pause_after
        self.gate = gate
        self.writes = 0
        # trap："early"（日志页，提交点前）或 "late"（段17基础页，回放）
        self.trap = trap
        self.f = open(path, "r+b", buffering=0)

    def read(self, p):
        self.f.seek(p * PAGE)
        data = self.f.read(PAGE)
        if len(data) < PAGE:
            data = data + b"\x00" * (PAGE - len(data))
        return data

    def write(self, p, data):
        if len(data) != PAGE:
            raise ValueError("页必须恰好 %d 字节" % PAGE)
        self.writes += 1
        self.f.seek(p * PAGE)
        self.f.write(data[:2048])  # 前半页落稳
        self.f.flush()
        os.fsync(self.f.fileno())

        if self.trap == "early" and p in JOURNAL_PAGES_SEG:
            sys.stderr.write(
                "[demo] 强停（提交点前）：日志页 %d 仅前 2048 字节为新\n"
                % p)
            os._exit(97)
        if self.trap == "late" and p == SEG:
            sys.stderr.write(
                "[demo] 强停（回放阶段）：段17 页 %d 仅前 2048 字节为新\n"
                % p)
            os._exit(97)

        if (self.pause_after is not None and self.gate is not None
                and self.writes >= self.pause_after):
            self.gate.wait()  # 半页暂停：旧盘读写不受影响

        self.f.seek(p * PAGE + 2048)
        self.f.write(data[2048:])  # 后半页
        self.f.flush()
        os.fsync(self.f.fileno())

    def close(self):
        self.f.close()


def _fresh_dir(d):
    os.makedirs(d, exist_ok=True)
    for n in NAMES:
        with open(os.path.join(d, n + ".disk"), "wb") as f:
            f.truncate(136 * PAGE)


def _open_all(d, trap=None):
    return {n: FileDisk(os.path.join(d, n + ".disk"), trap=trap)
            for n in NAMES}


def _open_pair(d, keep, trap=None):
    return {n: FileDisk(os.path.join(d, n + ".disk"), trap=trap)
            for n in keep}


def _verify_one(d, keep, expect_l, expect_peak):
    """独立子进程冷开一对盘，返回 (l_ok, r_ok, peak)。"""
    code = (
        "import sys, os;\n"
        "sys.path.insert(0, %r);\n"
        "from stereoreel_demo import FileDisk, SEG, PAGE;\n"
        "import stereoreel;\n"
        "keep = %r;\n"
        "reel = stereoreel.open({n: FileDisk(os.path.join(%r, n + '.disk'))\n"
        "                        for n in keep});\n"
        "l, r, p = reel.listen(SEG);\n"
        "print(int(l == bytes([%d]) * PAGE),\n"
        "      int(r == b'\\x09' * PAGE), p)\n"
        % (os.getcwd(), list(keep), d, expect_l)
    )
    proc = subprocess.run([sys.executable, "-I", "-c", code],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr.decode())
        return False, False, -1
    l_ok, r_ok, peak = map(int, proc.stdout.decode().split())
    return bool(l_ok), bool(r_ok), peak


def cmd_verify(d, expect_l):
    """强停后用任意两张盘冷开实读，逐组（独立进程）核对双轨与幅差。"""
    expect_l = int(expect_l)
    expect_peak = abs(expect_l - 9)
    failures = []
    for dropped in NAMES:
        keep = tuple(n for n in NAMES if n != dropped)
        l_ok, r_ok, peak = _verify_one(d, keep, expect_l, expect_peak)
        p_ok = peak == expect_peak
        print("  冷开盘组 %s：左轨全%d=%s 右轨全9=%s 最大幅差=%d（期待 %d）"
              % ("+".join(keep), expect_l, l_ok, r_ok, peak, expect_peak))
        if not (l_ok and r_ok and p_ok):
            failures.append("+".join(keep))
    if failures:
        print("FAIL：盘组 %s 核对不符" % ", ".join(failures))
        return 2
    print("PASS：三组双盘冷开结果一致且符合预期")
    return 0


def _setup_crash_state(d):
    """构造起点：三盘在役，段17 左全1、右全9。"""
    reel = stereoreel.open(_open_all(d))
    reel.retake(SEG, "L", b"\x01" * PAGE)
    reel.retake(SEG, "R", b"\x09" * PAGE)
    for x in reel.cards.values():
        x.close()


def _crash_child(d, mode):
    """子进程：签收左轨全5，在指定半写点被强停，返回退出码。"""
    code = (
        "import sys, os;\n"
        "sys.path.insert(0, %r);\n"
        "from stereoreel_demo import FileDisk, NAMES, SEG, PAGE;\n"
        "import stereoreel;\n"
        "disks = {n: FileDisk(os.path.join(%r, n + '.disk'), trap=%r)\n"
        "         for n in NAMES};\n"
        "reel = stereoreel.open(disks);\n"
        "reel.retake(SEG, 'L', b'\\x05' * PAGE);\n"
        % (os.getcwd(), d, mode)
    )
    p = subprocess.run([sys.executable, "-I", "-c", code],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    sys.stderr.write(p.stderr.decode())
    return p.returncode


def cmd_run(d):
    print("== 阶段 0：三张全零盘接卷 ==")
    _fresh_dir(d)
    reel = stereoreel.open(_open_all(d))
    l0, r0, peak0 = reel.listen(0)
    assert l0 == r0 == b"\x00" * PAGE and peak0 == 0
    print("  128 段静音卷就绪，listen(0) 幅差=%d" % peak0)

    print("== 阶段 1：签收段17（左全1、右全9），取走 B 盘双盘冷开 ==")
    assert reel.retake(SEG, "L", b"\x01" * PAGE) is None
    assert reel.retake(SEG, "R", b"\x09" * PAGE) is None
    for x in reel.cards.values():
        x.close()
    reel = stereoreel.open(_open_pair(d, ("A", "C")))
    assert reel.listen(SEG) == (b"\x01" * PAGE, b"\x09" * PAGE, 8)
    print("  双盘（A+C）回听：左全1、右全9、最大幅差 8 ✓")

    print("== 阶段 2：rebuild 搬录，半页暂停期间回听并签收同段补录 ==")
    rep_dir = os.path.join(d, "replacement")
    _fresh_dir(rep_dir)
    gate = threading.Event()
    # 两张超级块页放行后，从第 3 次写（搬录首条带）起半页暂停
    new_disk = FileDisk(os.path.join(rep_dir, "B.disk"),
                        pause_after=3, gate=gate)
    done = []
    t = threading.Thread(
        target=lambda: done.append(reel.rebuild({"B": new_disk})))
    t.start()
    time.sleep(0.4)
    # 搬录线程停在新盘半页门；旧两张盘上的回听/签收不受阻
    assert reel.listen(SEG) == (b"\x01" * PAGE, b"\x09" * PAGE, 8)
    print("  暂停期间回听段17：左全1、右全9、幅差 8 ✓")
    assert reel.retake(SEG, "R", b"\x07" * PAGE) is None
    assert reel.listen(SEG) == (b"\x01" * PAGE, b"\x07" * PAGE, 6)
    print("  暂停期间签收右轨全7并即时听到新原音：幅差 6 ✓")
    gate.set()
    t.join()
    assert done == ["B"]
    assert reel.listen(SEG) == (b"\x01" * PAGE, b"\x07" * PAGE, 6)
    print("  换盘回执 B，三盘在役；回听段17：左全1、右全7、幅差 6 ✓")
    # 恢复题目约定的右全9
    assert reel.retake(SEG, "R", b"\x09" * PAGE) is None
    for x in reel.cards.values():
        x.close()

    print("== 阶段 3a：左轨补全5，提交点前半写强停（未回执=>整轨缺席） ==")
    early_dir = os.path.join(d, "early")
    _fresh_dir(early_dir)
    _setup_crash_state(early_dir)
    rc = _crash_child(early_dir, "early")
    assert rc == 97, rc
    print("  采录子进程退出码 %d" % rc)
    rc = cmd_verify(early_dir, 1)
    if rc:
        return rc

    print("== 阶段 3b：左轨补全5，回放半写强停（已回执=>整轨生效） ==")
    late_dir = os.path.join(d, "late")
    _fresh_dir(late_dir)
    _setup_crash_state(late_dir)
    rc = _crash_child(late_dir, "late")
    assert rc == 97, rc
    print("  采录子进程退出码 %d" % rc)
    rc = cmd_verify(late_dir, 5)
    if rc:
        return rc

    print("全部场景核对通过")
    return 0


def main(argv):
    if len(argv) == 3 and argv[1] == "run":
        return cmd_run(argv[2])
    if len(argv) == 4 and argv[1] == "verify":
        return cmd_verify(argv[2], argv[3])
    print(__doc__)
    return 64


if __name__ == "__main__":
    sys.exit(main(sys.argv))
