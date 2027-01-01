"""起動中のrekordboxのメモリから、MASTERデッキの曲名とアーティスト名を読む（読み取り専用）。

番地はrekordboxの版ごとに変わるので持たず、ポインタのたどり方（構造）を手がかりに起動時に探す。
構造は rkbx_link (https://github.com/grufkork/rkbx_link) が公開しているrekordbox 7.2.2の情報に基づく。
    root -> +0x20 -> +0x410 -> +0x80+8*deck -> +0x168 -> +0xF0 -> "Title: ...\\nArtist: ...\\n..."
    root -> +0x20 -> +0x278 -> +0x124 = MASTERデッキの番号
"""
import ctypes
import re
import struct
import time
from ctypes import wintypes

import numpy as np
import psutil

CHAIN = (0x20, 0x410, 0x80, 0x168, 0xF0)
DRIFT = (0x20, 0x100, 0x40, 0x80, 0x60)  # 版の違いで各段がずれても見つけられる幅
MASTER = (0x278, 0x124)
TEXT = re.compile(rb"[^\x00-\x1f:]{2,40}: [^\x00\n]{1,300}\n[^\x00-\x1f:]{2,40}: [^\x00\n]{0,300}\n[^\x00-\x1f:]{2,40}: ")


class Region(ctypes.Structure):
    _fields_ = [("base", ctypes.c_uint64), ("alloc", ctypes.c_uint64), ("alloc_protect", wintypes.DWORD),
                ("partition", wintypes.WORD), ("size", ctypes.c_uint64), ("state", wintypes.DWORD),
                ("protect", wintypes.DWORD), ("type", wintypes.DWORD)]


class Process:
    def __init__(self, pid):
        self.k32 = k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_size_t,
                                        ctypes.POINTER(ctypes.c_size_t)]
        k.VirtualQueryEx.argtypes = [wintypes.HANDLE, ctypes.c_uint64, ctypes.POINTER(Region), ctypes.c_size_t]
        k.VirtualQueryEx.restype = ctypes.c_size_t
        k.K32EnumProcessModulesEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_uint64), wintypes.DWORD,
                                              ctypes.POINTER(wintypes.DWORD), wintypes.DWORD]
        self.handle = k.OpenProcess(0x0410, False, pid)  # VM_READ | QUERY_INFORMATION（書き込み権限は取らない）
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        module = ctypes.c_uint64()
        if not k.K32EnumProcessModulesEx(self.handle, ctypes.byref(module), 8, ctypes.byref(wintypes.DWORD()), 3):
            raise ctypes.WinError(ctypes.get_last_error())
        self.base = module.value

    def close(self):
        self.k32.CloseHandle(self.handle)

    def read(self, address, size):
        buffer, got = ctypes.create_string_buffer(size), ctypes.c_size_t()
        self.k32.ReadProcessMemory(self.handle, address, buffer, size, ctypes.byref(got))
        return buffer.raw[:got.value]

    def pointer(self, address):
        raw = self.read(address, 8)
        value = struct.unpack("<Q", raw)[0] if len(raw) == 8 else 0
        return value if 0x10000 < value < 0x7FFFFFFFFFFF else 0

    def text(self, address):
        # ページ境界をまたぐ読み取りは丸ごと失敗するので、境界で分けて読む
        first = min(1024, 0x1000 - address % 0x1000)
        raw = self.read(address, first)
        if len(raw) == first and b"\0" not in raw and first < 1024:
            raw += self.read(address + first, 1024 - first)
        return raw.split(b"\0")[0]

    def static(self):
        """rekordbox.exe本体の書き込み可能な領域を (番地, 中身) で返す"""
        head = self.read(self.base, 0x1000)
        pe = struct.unpack_from("<I", head, 0x3C)[0]
        count, optional = struct.unpack_from("<H", head, pe + 6)[0], struct.unpack_from("<H", head, pe + 20)[0]
        for i in range(count):
            at = pe + 24 + optional + 40 * i
            size, start = struct.unpack_from("<II", head, at + 8)
            if struct.unpack_from("<I", head, at + 36)[0] & 0x80000000:
                for offset in range(0, size, 0x1000):
                    page = self.read(self.base + start + offset, min(0x1000, size - offset))
                    if page:
                        yield self.base + start + offset, page

    def heap(self):
        address, r = 0x10000, Region()
        while self.k32.VirtualQueryEx(self.handle, address, ctypes.byref(r), ctypes.sizeof(r)):
            # 確保済み・読み書き可・プライベート。64MB超は音声などのバッファなので飛ばす
            if r.state == 0x1000 and r.protect == 4 and r.type == 0x20000 and r.size <= 1 << 26:
                if data := self.read(r.base, r.size):
                    yield r.base, data
            address = r.base + r.size


def parse(raw):
    """"Title: 曲名\\nArtist: 名前\\n..." → (曲名, 名前)。形が違えばNone"""
    lines = [line.partition(": ") for line in raw.decode("utf-8", "replace").split("\n")]
    if len(lines) < 3 or not all(colon for _, colon, _ in lines[:2]) or not lines[0][2].strip():
        return None
    return lines[0][2].strip(), lines[1][2].strip()


def deck_track(process, root, chain, deck):
    address = root
    for i, offset in enumerate((0, *chain)):
        address = process.pointer(address + offset + (8 * deck if i == 3 else 0))
        if not address:
            return None
    return parse(process.text(address))


def master_deck(process, root, chain):
    top = process.pointer(process.pointer(root) + chain[0])
    raw = process.read(process.pointer(top + MASTER[0]) + MASTER[1], 1) if top else b""
    return raw[0] if raw and raw[0] < 4 else None


def find_fast(process):
    """構造が7.2.2と同じなら数秒で見つかる"""
    for address, page in process.static():
        values = np.frombuffer(page[:len(page) // 8 * 8], "<u8")
        for i in np.flatnonzero((values > 0x10000) & (values < 0x7FFFFFFFFFFF) & (values % 8 == 0)):
            root = address + int(i) * 8
            if master_deck(process, root, CHAIN) is not None and any(deck_track(process, root, CHAIN, d) for d in range(4)):
                return root, CHAIN
    return None


def find_slow(process, log):
    """曲情報の文字列から逆にポインタをたどる。構造が少しずれた版でも見つけられる"""
    texts = {}
    for address, data in process.heap():
        for m in TEXT.finditer(data):
            # 直前が文字列の途中でないものだけ
            texts[address + m.start()] = ()
            log(f"text {address + m.start():x} {m[0][:120]!r}")
    log(f"texts: {len(texts)}")
    found = {a: () for a in texts}  # 番地 → そこから文字列までのオフセット列
    for step in range(5, -1, -1):
        # この段で、foundの番地を含むオブジェクトを指すポインタを探す
        center, width = ((CHAIN[step], DRIFT[step]) if step < 5 else (0, 0))
        targets = np.array(sorted(found), "<u8")
        if not len(targets):
            return None
        parents = {}
        for address, data in (process.static() if step == 0 else process.heap()):
            values = np.frombuffer(data[:len(data) // 8 * 8], "<u8")
            low = values + np.uint64(max(0, center - width))
            at = np.searchsorted(targets, low)
            near = np.flatnonzero((values > 0x10000) & (at < len(targets)))
            near = near[targets[at[near]] <= values[near] + np.uint64(center + width + (24 if step == 2 else 0))]
            for i in near:
                target = int(targets[at[i]])
                offset = target - int(values[i])
                if step == 2 and CHAIN[2] <= offset <= CHAIN[2] + 24:
                    offset = CHAIN[2]  # 2〜4番デッキから逆にたどった分
                parents.setdefault(address + int(i) * 8, found[target] if step == 5 else (offset, *found[target]))
        log(f"step {step}: {len(parents)}")
        found = dict(list(parents.items())[:200000])
    for root, chain in found.items():
        log(f"root {root - process.base:x} chain {[hex(c) for c in chain]} master {master_deck(process, root, chain)}")
    return min(((root, chain) for root, chain in found.items() if master_deck(process, root, chain) is not None),
               key=lambda x: sum(abs(a - b) for a, b in zip(x[1], CHAIN)), default=None)


class Decks:
    """find()で見つけてから、current()でMASTERデッキの (曲名, アーティスト名) を返す"""

    def __init__(self, log):
        self.log, self.process, self.place, self.slow_after = log, None, None, 0

    def find(self):
        p = next((p for p in psutil.process_iter(["name"]) if (p.info["name"] or "").lower() == "rekordbox.exe"), None)
        if not p:
            return False
        if self.process:
            self.process.close()
        self.process = Process(p.pid)
        try:
            self.place = find_fast(self.process)
            if not self.place and time.monotonic() > self.slow_after:  # 重いので間隔を空ける
                self.log(f"exe {p.exe()} base {self.process.base:x}")
                self.place = find_slow(self.process, self.log)
                self.slow_after = time.monotonic() + 120
        except psutil.Error:
            return False
        return bool(self.place)

    def current(self):
        """読めなくなったらOSErrorを出す"""
        root, chain = self.place
        deck = master_deck(self.process, root, chain)
        if deck is None:
            self.place = None
            raise OSError("rekordboxのデッキを読めなくなりました")
        return deck_track(self.process, root, chain, deck)
