"""stereoreel —— 三盘条带化双轨录音存储库。

卷布局（每张盘 136 页，每页 4096 字节）
----------------------------------------
* 页 0..127：128 个轮转校验条带。条带 s 的校验盘为 ``s % 3``，
  其余两盘各存一个数据页（左轨、右轨），校验页 = 左轨 XOR 右轨。
* 页 128、129：超级块双缓冲（CRC 自校验，序号单调递增）。
* 页 130..135：两个稳定日志槽，每槽是标准三页 RAID 条带（左镜像、
  右镜像、纯异或校验），逻辑条带号 128、129，物理页
  ``130 + 3*slot + role``。段 i 固定使用槽 ``i % 2``。

段号不落在日志页内，而由超级块的 ``j_status/j_seg`` 在同一提交点
权威携带：同奇偶段共用固定槽、且提交点先写镜像后登记，因此任何
强停下旧提交都不可能被误记到新段。任一盘缺失时剩余两盘足以异或
重建全部内容；每页带独立 CRC32，强停产生的“前半新页 + 后半旧页”
撕裂页因 CRC 不符被识别，再由日志重做或异或重建修复。补录以
“整段镜像日志 + 超级块提交”保证整轨原子生效。
"""

import struct
import threading
import zlib

__all__ = ["open", "StereoReel"]

PAGE = 4096
N_SEG = 128
PAGES_PER_DISK = 136
SB_PAGES = (128, 129)
J_BASE = 130                # 日志槽物理起始页
J_SLOT_STRIPE = (128, 129)  # 日志槽逻辑条带号（决定轮转校验位置）

NAMES = ("A", "B", "C")
SIDES = ("L", "R")

MAGIC = 0x5352454C  # 'SREL'
VERSION = 1
ZERO_CRC = zlib.crc32(b"\x00" * PAGE) & 0xFFFFFFFF

# 超级块定长头部：
# magic, version, epoch, seq, role(3), j_status(2), j_seg(2),
# sync_gen(3)
_SB_HEAD = struct.Struct("<IIII3B2h2h3i")
_SB_SIZE = (_SB_HEAD.size + 3 * N_SEG * 4 + 3 * 2 * 4 + 4)  # 34+1536+24+4


def _crc(data):
    return zlib.crc32(data) & 0xFFFFFFFF


def _xor(a, b):
    return bytes(x ^ y for x, y in zip(a, b))


def _role_of(stripe, d):
    """条带 stripe 中盘 d 的角色：2=校验，0/1=两个数据槽。"""
    parity = stripe % 3
    if d == parity:
        return 2
    return ((d - parity) % 3) - 1


def _disk_for_role(stripe, role):
    """条带 stripe 中承担角色 role 的盘号。"""
    parity = stripe % 3
    if role == 2:
        return parity
    return (parity + 1 + role) % 3


def _jpage(slot, role):
    return J_BASE + 3 * slot + role


class _Superblock:
    __slots__ = ("epoch", "seq", "roles", "j_status", "j_seg",
                 "sync_gen", "base_crc", "j_crc")

    def __init__(self, epoch=0, seq=0, roles=(0, 1, 2),
                 j_status=(-1, -1), j_seg=(-1, -1),
                 sync_gen=(0, 0, 0), base_crc=None, j_crc=None):
        self.epoch = epoch
        self.seq = seq
        self.roles = tuple(roles)
        # 每槽：-1 空闲，否则为已提交补录的段号
        self.j_status = list(j_status)
        # 槽内镜像对应段号（与 j_status 同提交点发布）
        self.j_seg = list(j_seg)
        # 各盘最后一次与本超级块同步时的卷代际；落后即陈旧盘
        self.sync_gen = list(sync_gen)
        # base_crc[d][s]：盘 d 基础条带 s 所在页的 CRC
        self.base_crc = base_crc if base_crc is not None else [
            [ZERO_CRC for _ in range(N_SEG)] for _ in range(3)
        ]
        # j_crc[d][slot]：盘 d 日志槽 slot 页的 CRC（空闲槽为全零页）
        self.j_crc = j_crc if j_crc is not None else [
            [ZERO_CRC, ZERO_CRC] for _ in range(3)]

    def encode(self):
        out = bytearray(_SB_SIZE)
        _SB_HEAD.pack_into(
            out, 0, MAGIC, VERSION, self.epoch, self.seq,
            self.roles[0], self.roles[1], self.roles[2],
            self.j_status[0], self.j_status[1],
            self.j_seg[0], self.j_seg[1],
            self.sync_gen[0], self.sync_gen[1], self.sync_gen[2],
        )
        off = _SB_HEAD.size
        for d in range(3):
            for s in range(N_SEG):
                struct.pack_into("<I", out, off, self.base_crc[d][s])
                off += 4
        for d in range(3):
            for slot in range(2):
                struct.pack_into("<I", out, off, self.j_crc[d][slot])
                off += 4
        struct.pack_into("<I", out, off, _crc(bytes(out[:off])))
        return bytes(out) + b"\x00" * (PAGE - len(out))

    @classmethod
    def decode(cls, raw):
        if raw is None or len(raw) < _SB_SIZE:
            return None
        try:
            (magic, version, epoch, seq, r0, r1, r2,
             j0, j1, js0, js1, g0, g1, g2) = _SB_HEAD.unpack_from(raw, 0)
        except struct.error:
            return None
        if magic != MAGIC or version != VERSION:
            return None
        off = _SB_HEAD.size
        base_crc = [[0] * N_SEG for _ in range(3)]
        for d in range(3):
            for s in range(N_SEG):
                base_crc[d][s] = struct.unpack_from("<I", raw, off)[0]
                off += 4
        j_crc = [[0, 0] for _ in range(3)]
        for d in range(3):
            for slot in range(2):
                j_crc[d][slot] = struct.unpack_from("<I", raw, off)[0]
                off += 4
        want = struct.unpack_from("<I", raw, off)[0]
        if _crc(raw[:off]) != want:
            return None
        return cls(epoch, seq, (r0, r1, r2), (j0, j1), (js0, js1),
                   (g0, g1, g2), base_crc, j_crc)


class StereoReel:
    """三盘卷句柄，请通过 :func:`stereoreel.open` 获取。"""

    def __init__(self, cards):
        self.cards = dict(cards)
        self.present = sorted(self.cards, key=NAMES.index)
        self.lock = threading.RLock()
        self.sb = None
        # 恢复阶段为 True：基础条带只读重建，不把重建内容回写
        # （防止用旧校验重建出的旧内容覆盖撕裂页里的新内容）
        self._recovering = False
        # 各盘自己最新超级块（双缓冲撕裂时可能与工作 SB 差一窗口）
        self._own_sb = {}

    # ------------------------------------------------------------------
    # 开卷与崩溃恢复
    # ------------------------------------------------------------------
    @classmethod
    def _boot(cls, cards):
        self = cls(cards)
        # 每盘先在自己的双缓冲里取最高 seq 的有效超级块
        own_sb = {}
        for name in self.present:
            best = None
            for p in SB_PAGES:
                sb = _Superblock.decode(self.cards[name].read(p))
                if sb is not None and (best is None or sb.seq > best.seq):
                    best = sb
            own_sb[name] = best
        valid = [sb for sb in own_sb.values() if sb is not None]
        if not valid:
            # 全新全零盘：两张或三张开出 128 段静音卷
            self.sb = _Superblock()
        else:
            # 选全局工作超级块：
            # 1) 若某盘 SB 仍登记着已提交日志槽（崩溃在回放/释放阶段），
            #    该 SB 携带恢复必需的日志段号与 CRC，优先级最高；
            # 2) 否则取最高 seq。
            def journal_score(sb):
                return sum(1 for s in sb.j_status if s >= 0)
            latest = max(valid,
                         key=lambda sb: (journal_score(sb), sb.seq))
            disk_epochs = sorted(sb.epoch for sb in valid)
            quorum_gen = disk_epochs[len(disk_epochs) // 2]
            # 仅当盘的整体代际落后多数派时才判陈旧（典型：盘在降级
            # 期间离线，归来时卷已在缺盘状态推进过一代）。同代际盘
            # 一律保留：页级撕裂由 CRC + 异或重建自愈。
            fresh = [n for n in self.present
                     if own_sb[n] is None or own_sb[n].epoch >= quorum_gen]
            if len(fresh) < 2:
                raise OSError("在场盘不足两张且含陈旧盘，无法开卷")
            self.present = fresh
            self.cards = {n: self.cards[n] for n in fresh}
            self.sb = latest
            # 各盘保留自己的最新 SB，日志/页校验时优先用该盘自己的
            # CRC 表，吸收“一盘 SB 领先、另一盘 SB 滞后”的撕裂窗口
            self._own_sb = {n: own_sb[n] for n in fresh}
            self._reconcile_crcs()
        # 恢复期间禁止基础条带自愈回写：先让权威日志重做，
        # 避免旧校验重建出的旧内容覆盖撕裂页中的新内容
        self._recovering = True
        try:
            self._recover_journals()
        finally:
            self._recovering = False
        return self

    def _reconcile_crcs(self):
        """按条带多数派校正超级块 CRC 表。

        双缓冲超级块撕裂后可能出现“页已更新、该盘 SB 仍存旧 CRC”
        的组合。对每个条带读取在场三页的实际 CRC：若某角色页的
        实际 CRC 与超级块表项不符，但另外两个角色页健康且三者
        满足异或关系，则以实际内容为准更新表项；否则保留表项，
        让该页在后续读取时走异或重建自愈。
        """
        for d, name in enumerate(NAMES):
            if name in self.cards:
                self.sb.sync_gen[d] = self.sb.epoch

    def _reconcile_crcs(self):
        """按条带多数派校正超级块 CRC 表。

        双缓冲超级块撕裂后可能出现“页已更新、该盘 SB 仍存旧 CRC”
        的组合。三盘在场时，若另两角色页健康且异或自洽，则第三页
        必为同一代新内容，采纳其实际 CRC；双盘场景不在此处猜测，
        交由 :meth:`_read_raid` 的异或重建与日志重做处理。
        """
        for d, name in enumerate(NAMES):
            if name in self.cards:
                self.sb.sync_gen[d] = self.sb.epoch

        def fix_stripe(stripe, page_of, get_crc, set_crc):
            if len(self.present) < 3:
                return
            actual = {}
            for d, name in enumerate(NAMES):
                if name in self.cards:
                    actual[d] = _crc(self.cards[name].read(page_of(d)))
            for d, crc in actual.items():
                if crc == get_crc(d):
                    continue
                others = [x for x in actual if x != d]
                raws = {x: self.cards[NAMES[x]].read(page_of(x))
                        for x in others}
                if not all(_crc(raws[x]) == get_crc(x) for x in others):
                    continue
                want = _xor(raws[others[0]], raws[others[1]])
                if self.cards[NAMES[d]].read(page_of(d)) == want:
                    set_crc(d, crc)

        for seg in range(N_SEG):
            fix_stripe(seg,
                       lambda d: seg,
                       lambda d: self.sb.base_crc[d][seg],
                       lambda d, crc: self.sb.base_crc[d].__setitem__(
                           seg, crc))
        for slot in range(2):
            fix_stripe(J_SLOT_STRIPE[slot],
                       lambda d, s=slot: _jpage(
                           s, _role_of(J_SLOT_STRIPE[s], d)),
                       lambda d, s=slot: self.sb.j_crc[d][s],
                       lambda d, crc, s=slot:
                       self.sb.j_crc[d].__setitem__(s, crc))

    def _recover_journals(self):
        """按超级块登记重做已提交日志，随后释放槽（幂等）。"""
        dirty = False
        for slot in range(2):
            seg = self.sb.j_status[slot]
            if seg < 0:
                continue
            # 段号以同一提交点的 j_seg 为准，防止撕裂/陈旧镜像串段
            if self.sb.j_seg[slot] == seg:
                image = self._read_journal(slot)
                if image is not None:
                    # 未回执末笔在此整轨生效；回放本身幂等
                    self._write_base(seg, image[0], image[1])
            # 镜像不可读/段号不符 => 提交未完成，基础条带保留旧整轨
            self.sb.j_status[slot] = -1
            self.sb.j_seg[slot] = -1
            dirty = True
        if dirty:
            self._flush_sb()

    # ------------------------------------------------------------------
    # 通用三页 RAID 读/写
    # ------------------------------------------------------------------
    def _read_raid(self, stripe, page_of, crc_of, own_crc_of=None):
        """返回 (pages, healthy)，pages 按角色 0/1/2 排列，缺页自动重建。

        own_crc_of(d) 若提供，在工作 SB 表项与实际页不符时，用该盘
        自己最新 SB 的 CRC 表项再判一次，吸收双缓冲撕裂窗口。
        """
        pages = [None, None, None]
        ok = [False, False, False]
        for d in range(3):
            name = NAMES[d]
            if name not in self.cards:
                continue
            role = _role_of(stripe, d)
            raw = self.cards[name].read(page_of(role))
            actual = _crc(raw)
            if actual == crc_of(d):
                pages[role] = raw
                ok[role] = True
            elif (own_crc_of is not None
                  and own_crc_of(d) is not None
                  and actual == own_crc_of(d)):
                # 该盘自己的最新 SB 认可此页：工作 SB 滞后，采纳
                pages[role] = raw
                ok[role] = True
        missing = [r for r in range(3) if not ok[r]]
        if not missing:
            return pages, True
        if len(missing) > 1:
            return pages, False
        r = missing[0]
        if r == 2:
            pages[2] = _xor(pages[0], pages[1])
        elif r == 0:
            pages[0] = _xor(pages[2], pages[1])
        else:
            pages[1] = _xor(pages[2], pages[0])
        return pages, False

    def _write_raid(self, stripe, d0, d1, page_of, record_crc):
        payload = (d0, d1, _xor(d0, d1))
        for role in range(3):
            d = _disk_for_role(stripe, role)
            name = NAMES[d]
            if name not in self.cards:
                continue
            data = payload[role]
            self.cards[name].write(page_of(role), data)
            record_crc(d, _crc(data))

    # ------------------------------------------------------------------
    # 基础条带 / 日志槽
    # ------------------------------------------------------------------
    def _read_base(self, seg):
        pages, healthy = self._read_raid(
            seg,
            lambda role: seg,
            lambda d: self.sb.base_crc[d][seg],
            own_crc_of=lambda d: self._own_crc_value(d, "base", seg),
        )
        if pages[0] is None or pages[1] is None:
            raise OSError("段 %d 无法从在场盘重建" % seg)
        if not healthy and not self._recovering:
            # 撕裂页已由健康页异或重建：把正确内容回写到所有
            # CRC 不符的在场盘，并刷新对应 CRC。恢复阶段不回写，
            # 由日志权威重做负责，避免旧重建内容污染新撕裂页。
            payload = (pages[0], pages[1], _xor(pages[0], pages[1]))
            for role in range(3):
                d = _disk_for_role(seg, role)
                name = NAMES[d]
                if name not in self.cards:
                    continue
                if _crc(self.cards[name].read(seg)) != \
                        self.sb.base_crc[d][seg]:
                    self.cards[name].write(seg, payload[role])
                    self.sb.base_crc[d][seg] = _crc(payload[role])
            self._flush_sb()
        return pages[0], pages[1]

    def _own_crc_value(self, d, kind, index):
        """盘 d 自己最新 SB 中某基础页/日志页的 CRC；无则 None。"""
        own = getattr(self, "_own_sb", {}).get(NAMES[d])
        if own is None:
            return None
        if kind == "base":
            return own.base_crc[d][index]
        return own.j_crc[d][index]

    def _write_base(self, seg, left, right):
        self._write_raid(
            seg, left, right,
            lambda role: seg,
            lambda d, crc: self.sb.base_crc[d].__setitem__(seg, crc),
        )

    def _read_journal(self, slot):
        stripe = J_SLOT_STRIPE[slot]
        pages, _ = self._read_raid(
            stripe,
            lambda role: _jpage(slot, role),
            lambda d: self.sb.j_crc[d][slot],
            own_crc_of=lambda d: self._own_crc_value(d, "journal", slot),
        )
        if pages[0] is None or pages[1] is None:
            return None
        return bytes(pages[0]), bytes(pages[1])

    def _write_journal(self, slot, left, right):
        stripe = J_SLOT_STRIPE[slot]
        self._write_raid(
            stripe, left, right,
            lambda role: _jpage(slot, role),
            lambda d, crc: self.sb.j_crc[d].__setitem__(slot, crc),
        )

    def _flush_sb(self):
        """双缓冲超级块：先提备页再提主页，任一时刻至少一份完整。

        seq 随每次发布单调递增（同代际内的更新序号）；epoch 是卷
        代际，仅在 rebuild 换盘时推进，离线旧盘靠代际差被识别。
        在场盘的同步戳 sync_gen 记录其最后一次同步到的代际。
        """
        gen = self.sb.epoch
        for d, name in enumerate(NAMES):
            if name in self.cards:
                self.sb.sync_gen[d] = gen
        primary = SB_PAGES[self.sb.seq % 2]
        standby = SB_PAGES[(self.sb.seq + 1) % 2]
        raw = self.sb.encode()
        for name in self.present:
            self.cards[name].write(standby, raw)
        self.sb.seq += 1
        raw = self.sb.encode()
        for name in self.present:
            self.cards[name].write(primary, raw)

    # ------------------------------------------------------------------
    # 公开 API
    # ------------------------------------------------------------------
    @staticmethod
    def _check_seg(i):
        if isinstance(i, bool) or not isinstance(i, int):
            raise ValueError("段号必须是整数")
        if not (0 <= i < N_SEG):
            raise ValueError("段号 %r 越界（0..%d）" % (i, N_SEG - 1))
        return i

    def _current_image(self, seg):
        """段的最新已提交镜像：待回放日志（段号须相符）优先，其次基础条带。"""
        slot = seg % 2
        if (self.sb.j_status[slot] == seg
                and self.sb.j_seg[slot] == seg):
            image = self._read_journal(slot)
            if image is not None:
                return image
        return self._read_base(seg)

    def retake(self, i, side, audio):
        """把第 i 段的 L/R 轨整轨替换为 audio，签收成功返回 None。"""
        seg = self._check_seg(i)
        if not isinstance(side, str) or side not in SIDES:
            raise ValueError("无效轨名 %r（应为 'L' 或 'R'）" % (side,))
        if not isinstance(audio, (bytes, bytearray)):
            raise ValueError("原音必须是 bytes/bytearray")
        if len(audio) != PAGE:
            raise ValueError("原音长度必须为 %d 字节" % PAGE)
        audio = bytes(audio)

        with self.lock:
            slot = seg % 2
            # 目标槽若被同奇偶的更早提交占着（上一笔在回放阶段
            # 强停），先把旧提交回放并释放，再写本次镜像。
            held = self.sb.j_status[slot]
            if held >= 0:
                old = self._read_journal(slot)
                if old is not None and self.sb.j_seg[slot] == held:
                    self._write_base(held, old[0], old[1])
                self.sb.j_status[slot] = -1
                self.sb.j_seg[slot] = -1
                self._flush_sb()

            left, right = self._current_image(seg)
            image = (audio, right) if side == "L" else (left, audio)

            # 段固定归属槽 seg%2：同槽只服务同奇偶段，段号随提交点
            # 发布，旧提交的回放绝不可能覆盖别的段
            # 1) 整段镜像写日志（标准 RAID 三页，CRC 随超级块记录）
            self._write_journal(slot, image[0], image[1])
            # 2) 提交点：此后强停，补录必然整轨重做生效
            self.sb.j_status[slot] = seg
            self.sb.j_seg[slot] = seg
            self._flush_sb()
            # 3) 回放到基础条带（幂等，崩了下次开卷重做）
            self._write_base(seg, image[0], image[1])
            # 4) 释放日志槽并发布最终 CRC
            self.sb.j_status[slot] = -1
            self.sb.j_seg[slot] = -1
            self._flush_sb()
        return None

    def listen(self, i):
        """回听第 i 段：(左轨 bytes, 右轨 bytes, 逐点绝对幅差最大值)。"""
        seg = self._check_seg(i)
        with self.lock:
            left, right = self._current_image(seg)
        left, right = bytes(left), bytes(right)
        peak = max(abs(a - b) for a, b in zip(left, right))
        return left, right, peak

    # ------------------------------------------------------------------
    # 换盘搬录
    # ------------------------------------------------------------------
    def rebuild(self, blank):
        """用全新替换盘重建三盘冗余，成功返回缺席盘名。

        搬录在后台线程进行：本方法阻塞到搬录结束，但搬录线程只在
        重建数据的短区间持卷锁，写新盘在锁外，因此搬录期间
        retake/listen 照常签收与回听（含同段补录）。
        """
        if not isinstance(blank, dict) or len(blank) != 1:
            raise ValueError("blank 必须是仅含缺席盘名的单元素映射")
        missing, new_disk = next(iter(blank.items()))
        if missing not in NAMES:
            raise ValueError("无效盘名 %r" % (missing,))
        if not hasattr(new_disk, "read") or not hasattr(new_disk, "write"):
            raise ValueError("替换盘对象必须提供 read/write")
        with self.lock:
            if len(self.present) != 2 or missing in self.cards:
                raise ValueError("rebuild 仅适用于恰好缺一张盘的降级卷")

        err = []

        def worker():
            try:
                self._migrate(missing, new_disk)
            except BaseException as exc:  # 失败不动原两张盘
                err.append(exc)

        t = threading.Thread(target=worker, name="stereoreel-migrate",
                             daemon=True)
        t.start()
        t.join()
        if err:
            raise err[0]
        return missing

    def _migrate(self, missing, new_disk):
        d = NAMES.index(missing)

        # 新盘先落当前超级块（锁外写，可在半页处暂停）
        with self.lock:
            raw = self.sb.encode()
        for p in SB_PAGES:
            new_disk.write(p, raw)

        # 第一遍：全量搬录 128 个基础条带 + 2 个日志槽中本盘承担的页
        for seg in range(N_SEG):
            self._copy_one(seg, d, new_disk, journal=False)
        for slot in range(2):
            self._copy_one(slot, d, new_disk, journal=True)

        # 追赶遍：收敛搬录期间签收的补录
        for _ in range(100):
            if not self._catchup(new_disk, d):
                break
        else:
            raise OSError("换盘收敛失败：补录过于频繁")

        # 定格：锁内终扫一遍，推进卷代际并发布三盘超级块
        with self.lock:
            self._catchup(new_disk, d)
            self.cards[missing] = new_disk
            self.present = sorted(self.cards, key=NAMES.index)
            self.sb.epoch += 1  # 换盘归队 => 新一代际，旧盘据此判陈旧
            self._flush_sb()

    def _copy_one(self, ident, d_missing, new_disk, journal):
        """把一个条带/日志槽中缺席盘承担的页重建后写到新盘。

        锁内只重建数据，写新盘在锁外：半页暂停不会挡住旧盘上的
        retake/listen；新盘 CRC 在写完后回锁登记。
        """
        with self.lock:
            if journal:
                slot = ident
                stripe = J_SLOT_STRIPE[slot]
                role = _role_of(stripe, d_missing)
                if self.sb.j_status[slot] >= 0:
                    image = self._read_journal(slot)
                    if image is None:
                        raise OSError("日志槽 %d 无法重建" % slot)
                    payload = (image[0], image[1],
                               _xor(image[0], image[1]))[role]
                else:
                    # 空闲槽：在场盘对应页均为全零页
                    payload = b"\x00" * PAGE
            else:
                stripe = ident
                pages, _ = self._read_raid(
                    stripe,
                    lambda role: stripe,
                    lambda dd: self.sb.base_crc[dd][stripe],
                )
                if pages[0] is None or pages[1] is None:
                    raise OSError("条带 %s 无法重建" % ident)
                role = _role_of(stripe, d_missing)
                payload = bytes(pages[role])
        target_page = _jpage(ident, role) if journal else stripe
        new_disk.write(target_page, payload)
        with self.lock:
            if journal:
                self.sb.j_crc[d_missing][ident] = _crc(payload)
            else:
                self.sb.base_crc[d_missing][stripe] = _crc(payload)

    def _catchup(self, new_disk, d_missing):
        """锁内收集差异，锁外写新盘；返回是否发生重写。"""
        with self.lock:
            pending = []  # (target_page, payload, setter)

            for seg in range(N_SEG):
                pages, _ = self._read_raid(
                    seg,
                    lambda role: seg,
                    lambda dd: self.sb.base_crc[dd][seg],
                )
                if pages[0] is None or pages[1] is None:
                    raise OSError("条带 %d 无法重建" % seg)
                role = _role_of(seg, d_missing)
                pending.append((
                    seg, bytes(pages[role]),
                    lambda crc, s=seg:
                    self.sb.base_crc[d_missing].__setitem__(s, crc),
                ))
            for slot in range(2):
                stripe = J_SLOT_STRIPE[slot]
                role = _role_of(stripe, d_missing)
                if self.sb.j_status[slot] >= 0:
                    image = self._read_journal(slot)
                    if image is None:
                        raise OSError("日志槽 %d 无法重建" % slot)
                    payload = (image[0], image[1],
                               _xor(image[0], image[1]))[role]
                else:
                    payload = b"\x00" * PAGE
                pending.append((
                    _jpage(slot, role), bytes(payload),
                    lambda crc, s=slot:
                    self.sb.j_crc[d_missing].__setitem__(s, crc),
                ))

        # 锁外执行实际写：新盘半页暂停不会挡住旧盘上的补录签收
        changed = False
        for target_page, payload, setter in pending:
            if _crc(new_disk.read(target_page)) != _crc(payload):
                new_disk.write(target_page, payload)
                with self.lock:
                    setter(_crc(payload))
                changed = True
        return changed


def open(cards):
    """接卷：cards 为在场盘名（A/B/C）到盘对象的映射，须含 2 或 3 张。"""
    if not isinstance(cards, dict):
        raise ValueError("cards 必须是盘名到盘对象的映射")
    names = set(cards)
    if not names.issubset(set(NAMES)):
        raise ValueError("盘名只能是 A、B、C")
    if len(names) < 2:
        raise ValueError("至少需要两张在场盘")
    for name, disk in cards.items():
        if not hasattr(disk, "read") or not hasattr(disk, "write"):
            raise ValueError("盘对象 %r 必须提供 read/write" % name)
    return StereoReel._boot(cards)
