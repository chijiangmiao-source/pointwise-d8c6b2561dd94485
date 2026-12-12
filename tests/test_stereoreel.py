"""stereoreel 故障注入与并发回归测试（无第三方依赖）。"""

import copy
import os
import random
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import stereoreel
from stereoreel import PAGE, N_SEG, NAMES

ONES = b"\x01" * PAGE
NINES = b"\x09" * PAGE
FIVES = b"\x05" * PAGE
SEVENS = b"\x07" * PAGE


class Crash(Exception):
    """模拟强停：在写页半程杀死进程。"""


class CrashController:
    """跨盘共享的写计数：第 crash_at 次写（任意盘）半页强停。"""

    def __init__(self):
        self.crash_at = None
        self.counter = 0

    def tick(self):
        self.counter += 1
        return self.crash_at is not None and self.counter == self.crash_at


class RamDisk:
    def __init__(self, name, controller=None):
        self.name = name
        self.pages = [bytearray(PAGE) for _ in range(136)]
        self.controller = controller or CrashController()
        self.gate = None          # threading.Event：暂停期间的放行门
        self.pause_after = None   # 第 N 次写起在半页处等 gate
        self.writes = 0

    def read(self, p):
        return bytes(self.pages[p])

    def write(self, p, data):
        if len(data) != PAGE:
            raise ValueError("bad page")
        self.writes += 1
        if (self.pause_after is not None and self.gate is not None
                and self.writes >= self.pause_after
                and not self.gate.is_set()):
            self.gate.wait()
        if self.controller.tick():
            # 强停：只留下新页前 2048 + 旧页后 2048
            self.pages[p][:2048] = data[:2048]
            raise Crash()
        self.pages[p][:] = data

    def snapshot(self):
        return copy.deepcopy(self.pages)


def make_disks(names=NAMES):
    ctrl = CrashController()
    return {n: RamDisk(n, ctrl) for n in names}


def reopen(disks):
    return stereoreel.open({n: d for n, d in disks.items()})


def peak(a, b):
    return max(abs(x - y) for x, y in zip(a, b))


class FreshVolumeTests(unittest.TestCase):
    def test_silent_three_and_two(self):
        for keep in (NAMES, ("A", "C"), ("B", "C"), ("A", "B")):
            reel = reopen(make_disks(keep))
            for i in (0, 17, 127):
                l, r, p = reel.listen(i)
                self.assertEqual(l, b"\x00" * PAGE)
                self.assertEqual(r, b"\x00" * PAGE)
                self.assertEqual(p, 0)

    def test_open_validation(self):
        with self.assertRaises(ValueError):
            stereoreel.open({})
        with self.assertRaises(ValueError):
            stereoreel.open({"X": object()})
        with self.assertRaises(ValueError):
            stereoreel.open({"A": RamDisk("A")})
        with self.assertRaises(ValueError):
            stereoreel.open({"A": object()})

    def test_retake_validation_leaves_state(self):
        reel = reopen(make_disks())
        for bad in (-1, 128, 1.0, "17", None, True, False):
            with self.assertRaises(ValueError):
                reel.retake(bad, "L", ONES)
        with self.assertRaises(ValueError):
            reel.retake(17, "X", ONES)
        with self.assertRaises(ValueError):
            reel.retake(17, 1, ONES)
        with self.assertRaises(ValueError):
            reel.retake(17, "L", ONES[:-1])
        with self.assertRaises(ValueError):
            reel.retake(17, "L", bytearray(ONES)[:10])
        with self.assertRaises(ValueError):
            reel.retake(17, "L", [1] * PAGE)
        with self.assertRaises(ValueError):
            reel.listen(128)
        l, r, p = reel.listen(17)
        self.assertEqual((l, r, p), (b"\x00" * PAGE, b"\x00" * PAGE, 0))
        self.assertIsNone(reel.retake(17, "L", bytearray(ONES)))


class RedundancyTests(unittest.TestCase):
    def test_any_two_disks(self):
        rng = random.Random(42)
        reel = reopen(make_disks())
        model = {i: (b"\x00" * PAGE, b"\x00" * PAGE) for i in range(N_SEG)}
        for _ in range(30):
            i = rng.randrange(N_SEG)
            side = rng.choice(("L", "R"))
            audio = bytes(rng.randrange(256) for _ in range(PAGE))
            reel.retake(i, side, audio)
            l, r = model[i]
            model[i] = (audio, r) if side == "L" else (l, audio)
        # 三盘在役：任取两张冷开，第三张同步代际一致、数据页可重建
        for drop in NAMES:
            keep = tuple(n for n in NAMES if n != drop)
            r2 = reopen({n: reel.cards[n] for n in keep})
            for i in model:
                l, r, p = r2.listen(i)
                self.assertEqual(l, model[i][0])
                self.assertEqual(r, model[i][1])
                self.assertEqual(p, peak(*model[i]))

    def test_degraded_pair_survives_retakes(self):
        # 双盘降级卷持续补录，原两张盘冷开始终正确
        reel = reopen(make_disks(("A", "C")))
        rng = random.Random(99)
        model = {i: (b"\x00" * PAGE, b"\x00" * PAGE) for i in range(N_SEG)}
        for _ in range(30):
            i = rng.randrange(N_SEG)
            side = rng.choice(("L", "R"))
            audio = bytes(rng.randrange(256) for _ in range(PAGE))
            reel.retake(i, side, audio)
            l, r = model[i]
            model[i] = (audio, r) if side == "L" else (l, audio)
        r2 = reopen({n: reel.cards[n] for n in ("A", "C")})
        for i in model:
            self.assertEqual(r2.listen(i)[:2], model[i])

    def test_torn_page_self_heal(self):
        reel = reopen(make_disks())
        reel.retake(17, "L", ONES)
        reel.retake(17, "R", NINES)
        # 直接在某盘段17页上制造撕裂（CRC 必然不符）
        reel.cards["A"].pages[17][:2048] = b"\xab" * 2048
        # 三盘开卷：撕裂页由另外两盘异或重建并自愈
        r2 = reopen({n: reel.cards[n] for n in NAMES})
        self.assertEqual(r2.listen(17), (ONES, NINES, 8))
        # 自愈后任意双盘冷开仍然正确
        for drop in NAMES:
            keep = tuple(n for n in NAMES if n != drop)
            r3 = reopen({n: reel.cards[n] for n in keep})
            self.assertEqual(r3.listen(17), (ONES, NINES, 8))


class AtomicityCrashTests(unittest.TestCase):
    def _base_state(self):
        disks = make_disks()
        reel = reopen(disks)
        reel.retake(17, "L", ONES)
        reel.retake(17, "R", NINES)
        return {n: d.snapshot() for n, d in disks.items()}

    def _trial(self, snap, present, crash_at):
        ctrl = CrashController()
        disks = {n: RamDisk(n, ctrl) for n in present}
        for n in present:
            disks[n].pages = copy.deepcopy(snap[n])
        ctrl.crash_at = crash_at
        reel = reopen(disks)
        crashed = False
        try:
            reel.retake(17, "L", FIVES)
        except Crash:
            crashed = True
        # 强停后用在场盘冷开
        ctrl.crash_at = None
        r2 = reopen(disks)
        l, r, p = r2.listen(17)
        # 原子性：左轨要么整轨旧（全1，幅差8），要么整轨新（全5，幅差4）
        self.assertIn((l, p), [(ONES, 8), (FIVES, 4)])
        # 另一轨每个采样都保留
        self.assertEqual(r, NINES)
        return crashed, (l, p)

    def test_crash_at_every_write_three_disk(self):
        snap = self._base_state()
        outcomes = set()
        for k in range(1, 18):
            crashed, state = self._trial(snap, NAMES, k)
            self.assertTrue(crashed)
            outcomes.add(state)
        # 早崩溃缺席、晚崩溃生效两种结局都应出现
        self.assertEqual(outcomes, {(ONES, 8), (FIVES, 4)})

    def test_crash_at_every_write_two_disk(self):
        snap = self._base_state()
        outcomes = set()
        for k in range(1, 12):
            crashed, state = self._trial(snap, ("A", "C"), k)
            self.assertTrue(crashed)
            outcomes.add(state)
        self.assertEqual(outcomes, {(ONES, 8), (FIVES, 4)})

    def test_uncommitted_last_write_other_track_intact(self):
        # 日志提交点之前的崩溃：整轨缺席，右轨逐采样保留
        snap = self._base_state()
        _, state = self._trial(snap, NAMES, 1)
        self.assertEqual(state, (ONES, 8))


class RebuildTests(unittest.TestCase):
    def test_rebuild_basic_and_all_pairs(self):
        reel = reopen(make_disks(("A", "C")))
        rng = random.Random(7)
        model = {}
        for _ in range(20):
            i = rng.randrange(N_SEG)
            side = rng.choice(("L", "R"))
            audio = bytes(rng.randrange(256) for _ in range(PAGE))
            reel.retake(i, side, audio)
            l, r, _ = reel.listen(i)
            model[i] = (l, r)
        blank = {"B": RamDisk("B")}
        got = reel.rebuild(blank)
        self.assertEqual(got, "B")
        self.assertEqual(sorted(reel.cards), list(NAMES))
        for drop in NAMES:
            keep = tuple(n for n in NAMES if n != drop)
            r2 = reopen({n: reel.cards[n] for n in keep})
            for i, (l, r) in model.items():
                gl, gr, gp = r2.listen(i)
                self.assertEqual((gl, gr), (l, r))
                self.assertEqual(gp, peak(l, r))

    def test_rebuild_pause_concurrent_retake_and_listen(self):
        reel = reopen(make_disks(("A", "C")))
        reel.retake(17, "L", ONES)
        reel.retake(17, "R", NINES)
        blank_disk = RamDisk("B")
        gate = threading.Event()
        # 两次超级块写放行后，从第 3 次写（搬录第一页）起在半页处暂停
        blank_disk.pause_after = 3
        blank_disk.gate = gate

        done = []
        t = threading.Thread(target=lambda: done.append(reel.rebuild({"B": blank_disk})))
        t.start()
        threading.Event().wait(0.3)
        # 搬录停在半页门；同段补录照常签收并立刻听到新原音
        self.assertIsNone(reel.retake(17, "R", SEVENS))
        l, r, p = reel.listen(17)
        self.assertEqual((l, r, p), (ONES, SEVENS, 6))
        # 其他段也持续可写
        reel.retake(40, "L", FIVES)
        gate.set()
        t.join()
        self.assertEqual(done, ["B"])
        l, r, p = reel.listen(17)
        self.assertEqual((l, r, p), (ONES, SEVENS, 6))
        self.assertEqual(reel.listen(40)[0], FIVES)
        # 三盘任意两张冷开一致
        for drop in NAMES:
            keep = tuple(n for n in NAMES if n != drop)
            r2 = reopen({n: reel.cards[n] for n in keep})
            self.assertEqual(r2.listen(17), (ONES, SEVENS, 6))
            self.assertEqual(r2.listen(40)[0], FIVES)

    def test_rebuild_crash_old_two_disks_continue(self):
        reel = reopen(make_disks(("A", "C")))
        reel.retake(17, "L", ONES)
        reel.retake(17, "R", NINES)
        snap = {n: reel.cards[n].snapshot() for n in ("A", "C")}
        # 覆盖：首个超级块写、搬录首/中/末段、日志段、收敛段
        points = [1, 2, 3, 10, 50, 100, 129, 130, 131, 132]
        for k in points:
            disks = {n: RamDisk(n) for n in ("A", "C")}
            for n in ("A", "C"):
                disks[n].pages = copy.deepcopy(snap[n])
            r = reopen(disks)
            blank = RamDisk("B")
            blank.controller.crash_at = k
            with self.assertRaises(Crash):
                r.rebuild({"B": blank})
            # 原两张盘续录
            r2 = reopen(disks)
            self.assertEqual(r2.listen(17), (ONES, NINES, 8))
            r2.retake(17, "L", FIVES)
            self.assertEqual(r2.listen(17), (FIVES, NINES, 4))

    def test_crash_after_rebuild_any_pair_cold_opens(self):
        # 换盘成功后强停：三盘中任选两张冷开，所有补录都在
        rng = random.Random(31337)
        old = reopen(make_disks(("A", "C")))
        model = {}
        for _ in range(15):
            i = rng.randrange(N_SEG)
            side = rng.choice(("L", "R"))
            audio = bytes(rng.randrange(256) for _ in range(PAGE))
            old.retake(i, side, audio)
            model[i] = old.listen(i)[:2]
        blank = RamDisk("B")
        self.assertEqual(old.rebuild({"B": blank}), "B")
        # 模拟换盘定格后的强停：直接以落盘快照冷开，不经过活句柄
        snap = {n: old.cards[n].snapshot() for n in NAMES}
        for drop in NAMES:
            keep = tuple(n for n in NAMES if n != drop)
            disks = {n: RamDisk(n) for n in keep}
            for n in keep:
                disks[n].pages = copy.deepcopy(snap[n])
            r2 = reopen(disks)
            for i, (l, r) in model.items():
                gl, gr, gp = r2.listen(i)
                self.assertEqual((gl, gr), (l, r))
                self.assertEqual(gp, peak(l, r))

    def test_rebuild_validation(self):
        reel = reopen(make_disks())
        with self.assertRaises(ValueError):
            reel.rebuild({})
        with self.assertRaises(ValueError):
            reel.rebuild({"X": RamDisk("X")})
        with self.assertRaises(ValueError):
            reel.rebuild({"A": RamDisk("A")})
        r2 = reopen(make_disks(("A", "C")))
        with self.assertRaises(ValueError):
            r2.rebuild({"B": object()})


class FuzzTests(unittest.TestCase):
    def test_random_retakes_crashes_on_fixed_pair(self):
        # 固定双盘降级卷：随机补录 + 随机半页强停 + 反复冷开
        rng = random.Random(2026)
        pair = ("A", "C")
        disks = make_disks(pair)
        reel = reopen(disks)
        model = {i: [bytearray(PAGE), bytearray(PAGE)] for i in range(N_SEG)}
        for round_no in range(80):
            i = rng.randrange(N_SEG)
            side = rng.choice(("L", "R"))
            val = rng.randrange(256)
            audio = bytes([val]) * PAGE
            if rng.random() < 0.5:
                ctrl = next(iter(disks.values())).controller
                ctrl.counter = 0
                ctrl.crash_at = rng.randrange(1, 13)
                try:
                    reel.retake(i, side, audio)
                    applied = True
                except Crash:
                    applied = None
                ctrl.crash_at = None
                reel = reopen({n: disks[n] for n in pair})
                l, r, _ = reel.listen(i)
                got = l if side == "L" else r
                other = r if side == "L" else l
                mi = 0 if side == "L" else 1
                # 另一轨逐采样保留；末笔整轨生效或整轨缺席
                self.assertEqual(other, bytes(model[i][1 - mi]))
                self.assertIn(got, (bytes(model[i][mi]), audio))
                if applied is True:
                    self.assertEqual(got, audio)
                model[i][mi] = bytearray(got)
            else:
                reel.retake(i, side, audio)
                model[i][0 if side == "L" else 1] = bytearray(audio)
        # 同一对盘冷开逐段核对
        reel = reopen({n: disks[n] for n in pair})
        for i in range(N_SEG):
            l, r, p = reel.listen(i)
            self.assertEqual(l, bytes(model[i][0]))
            self.assertEqual(r, bytes(model[i][1]))
            self.assertEqual(p, peak(l, r))

    def test_three_disk_crash_fuzz_then_each_pair(self):
        # 三盘在役：随机补录 + 随机强停，崩溃后任取两盘冷开均正确
        rng = random.Random(77)
        disks = make_disks()
        reel = reopen(disks)
        model = {i: [bytearray(PAGE), bytearray(PAGE)] for i in range(N_SEG)}
        for _ in range(80):
            i = rng.randrange(N_SEG)
            side = rng.choice(("L", "R"))
            audio = bytes([rng.randrange(256)]) * PAGE
            ctrl = next(iter(disks.values())).controller
            ctrl.counter = 0
            ctrl.crash_at = rng.randrange(1, 17)
            try:
                reel.retake(i, side, audio)
            except Crash:
                pass
            ctrl.crash_at = None
            # 先用三盘冷开自愈撕裂页（崩溃不改变在役盘集合）
            reel = reopen(disks)
            l, r, _ = reel.listen(i)
            mi = 0 if side == "L" else 1
            # 三盘同代际，另一轨必保留，本轨整旧或整新
            self.assertIn((l if side == "L" else r),
                          (bytes(model[i][mi]), audio))
            model[i][mi] = bytearray(l if side == "L" else r)
            # 再验证任取两盘冷开结果与三盘一致
            keep = tuple(rng.sample(NAMES, 2))
            rp = reopen({n: disks[n] for n in keep})
            self.assertEqual(rp.listen(i)[:2], (l, r))
        for drop in NAMES:
            keep = tuple(n for n in NAMES if n != drop)
            r2 = reopen({n: disks[n] for n in keep})
            for i in range(N_SEG):
                l, r, p = r2.listen(i)
                self.assertEqual(l, bytes(model[i][0]))
                self.assertEqual(r, bytes(model[i][1]))
                self.assertEqual(p, peak(l, r))


if __name__ == "__main__":
    unittest.main(verbosity=2)
