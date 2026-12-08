#!/usr/bin/env python3
"""Differential test for the rotate-through-carry instructions (`rcl`, `rcr`).

`difftest.py` needs the game executable, so the instructions translated but not yet verified
(see `docs/PLAN.md`) cannot be exercised without it. This tool builds a small PE32 fixture of
original code that contains one function per rotate form, translates it with `altair translate
--any-exe`, compiles the generated C and runs every case twice: in Unicorn (the oracle, through
`harness.py`) and in the translation (through `altair_run`). It compares the destination, CF,
OF where the SDM defines it, the flags the rotation must not touch, the registers it must not
write and the bytes around a memory operand. A spec-derived model of the instruction checks
both sides, so a wrong oracle is reported too.

    .venv/Scripts/python tools/rotate-test.py [--opt -O0,-O2] [--ubsan]

The fixture is generated locally (`build/rotate/`): no game file is read and `--any-exe` is
passed only for this generated executable.

Expected result: every case identical. In the report, `undefined OF` counts the cases where the
architecture leaves OF undefined (rotate count other than 1); those cases are not compared.
"""
import os
import random
import struct
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, 'tools'))

BUILD = os.path.join(REPO, 'build', 'rotate')
TEXT_VA, IMAGE_BASE = 0x1000, 0x00400000
PAGE = 0x1000

# Guest layout of the C driver (all inside the 4 GB space of altair_mem_create).
BLOCK, STACK = 0x2000_0000, 0x2001_0000
SENTINEL = 0x7FFF_0000

# Input record, 64 bytes: the fixture stores its results in the same record.
#   0x00 value, 0x04 count, 0x08 EFLAGS to load, 0x24/0x28 sentinels for edx/ebx,
#   0x2C 4 sentinel bytes, 0x30 8 bytes of memory operand, 0x38 8 bytes copied back
# Output: 0x0C destination, 0x10 ecx, 0x14 LAHF, 0x18 OF, 0x1C edx, 0x20 ebx.
RECORD = 0x40


# --- fixture ---------------------------------------------------------------------------------

def align(n, a=0x200):
    return (n + a - 1) & ~(a - 1)


def build_pe(text, data):
    """A minimal PE32: two sections, an empty import descriptor, no relocations."""
    data_va = TEXT_VA + align(len(text), PAGE)
    text_raw, data_raw = 0x200, 0x200 + align(len(text))
    hdr = bytearray(0x200)
    hdr[0:2] = b'MZ'
    struct.pack_into('<I', hdr, 0x3C, 0x40)
    hdr[0x40:0x44] = b'PE\0\0'
    struct.pack_into('<HHIIIHH', hdr, 0x44, 0x14C, 2, 0x60000000, 0, 0, 0xE0, 0x0102)
    opt = 0x58
    struct.pack_into('<H', hdr, opt, 0x10B)
    struct.pack_into('<BB', hdr, opt + 2, 2, 0)
    struct.pack_into('<III', hdr, opt + 4, align(len(text)), align(len(data)), 0)
    struct.pack_into('<III', hdr, opt + 16, TEXT_VA, TEXT_VA, data_va)
    struct.pack_into('<I', hdr, opt + 28, IMAGE_BASE)
    struct.pack_into('<II', hdr, opt + 32, PAGE, 0x200)
    struct.pack_into('<HHHHHH', hdr, opt + 40, 4, 0, 0, 0, 4, 0)
    struct.pack_into('<III', hdr, opt + 56, align(data_va + len(data), PAGE), 0x200, 0)
    struct.pack_into('<HH', hdr, opt + 68, 3, 0)
    struct.pack_into('<IIII', hdr, opt + 72, 0x100000, 0x1000, 0x100000, 0x1000)
    struct.pack_into('<II', hdr, opt + 88, 0, 16)
    # Data directory 1 (imports) points at the zeroed descriptor that starts .data:
    # a zero `Name` terminates the list (both tools/pe.py and crates/pe read it that way).
    struct.pack_into('<II', hdr, opt + 96 + 8, data_va, 20)
    sec = opt + 0xE0
    for i, (name, va, body, raw) in enumerate((('.text', TEXT_VA, text, text_raw), ('.data', data_va, data, data_raw))):
        struct.pack_into('<8sIIIIIIHHI', hdr, sec + 40 * i, name.encode(), len(body), va, align(len(body)),
                         raw, 0, 0, 0, 0, 0x60000020 if i == 0 else 0xC0000040)
    img = bytearray(hdr) + b'\0' * (text_raw - len(hdr))
    img += text + b'\0' * (align(len(text)) - len(text))
    img += data + b'\0' * (align(len(data)) - len(data))
    return bytes(img)


def mov_reg_mem(reg, disp):
    """`mov r32, [esi+disp8]`."""
    return bytes([0x8B, 0x40 | (reg << 3) | 6, disp])


def mov_mem_reg(disp, reg):
    """`mov [esi+disp8], r32`."""
    return bytes([0x89, 0x40 | (reg << 3) | 6, disp])


def fixture_function(op, dest_ecx=False):
    """Prologue, rotate, then materialize the observable state in the record.

    EFLAGS is loaded with `push [esi+8]`/`popfd`, so the case controls every flag bit.
    LAHF captures SF ZF AF PF CF; SETO captures OF. Neither modifies flags.
    """
    b = bytearray(b'\x56')                      # push esi
    b += bytes([0x8B, 0x74, 0x24, 0x08])        # mov esi, [esp+8]
    b += bytes([0xFF, 0x76, 0x08, 0x9D])        # push dword [esi+8]; popfd
    b += mov_reg_mem(2, 0x24)                   # mov edx, [esi+0x24]
    b += mov_reg_mem(3, 0x28)                   # mov ebx, [esi+0x28]
    if dest_ecx:
        b += mov_reg_mem(1, 0x00)               # mov ecx, [esi+0]  (value: count is CL)
        b += mov_reg_mem(0, 0x04)               # mov eax, [esi+4]
    else:
        b += mov_reg_mem(0, 0x00)               # mov eax, [esi+0]
        b += mov_reg_mem(1, 0x04)               # mov ecx, [esi+4]
    b += op
    b += mov_mem_reg(0x0C, 1 if dest_ecx else 0)
    if not dest_ecx:
        b += mov_mem_reg(0x10, 1)
    b += mov_mem_reg(0x1C, 2)
    b += mov_mem_reg(0x20, 3)
    b += b'\x9F'                                # lahf
    b += b'\x0F\xB6\xC4'                        # movzx eax, ah
    b += mov_mem_reg(0x14, 0)
    b += b'\x0F\x90\xC0'                        # seto al
    b += b'\x0F\xB6\xC0'                        # movzx eax, al
    b += mov_mem_reg(0x18, 0)
    b += mov_reg_mem(0, 0x30)                   # copy the memory operand back
    b += mov_mem_reg(0x38, 0)
    b += mov_reg_mem(0, 0x34)
    b += mov_mem_reg(0x3C, 0)
    b += b'\x5E\xC3'                            # pop esi; ret
    return bytes(b)


def op_bytes(name, width, form, imm=0, memory=False, dest_ecx=False):
    """Encoding of `rcl`/`rcr` in the requested form.

    form: '1' (implicit one), 'cl', 'imm' (imm8). Operand: eax/al/ax or [esi+0x30].
    """
    ext = 2 if name == 'rcl' else 3
    prefix = b'\x66' if width == 16 else b''
    if dest_ecx:
        modrm = 0xC0 | (ext << 3) | 1           # mod=11 rm=001 (ecx/cl/cx)
    elif memory:
        modrm = 0x40 | (ext << 3) | 6           # mod=01 rm=110 ([esi+disp8])
    else:
        modrm = 0xC0 | (ext << 3) | 0           # mod=11 rm=000 (eax/al/ax)
    disp = b'\x30' if memory else b''
    if form == '1':
        opcode = 0xD0 if width == 8 else 0xD1
        return prefix + bytes([opcode, modrm]) + disp
    if form == 'cl':
        opcode = 0xD2 if width == 8 else 0xD3
        return prefix + bytes([opcode, modrm]) + disp
    opcode = 0xC0 if width == 8 else 0xC1
    return prefix + bytes([opcode, modrm]) + disp + bytes([imm])


def make_fixture(path):
    """Writes the fixture and returns [(function, address)] in file order."""
    text = bytearray()
    data = bytes(20)                            # the empty import descriptor
    funcs = []
    for name in ('rcl', 'rcr'):
        for width in (8, 16, 32):
            # Implicit one: the count is encoded in the opcode.
            for memory in (False, True):
                funcs.append(((name, width, '1', 0, memory, False), TEXT_VA + len(text)))
                text += fixture_function(op_bytes(name, width, '1', memory=memory))
                while len(text) % 16:
                    text += b'\xCC'
            # CL on a register destination (the count register is not the destination).
            funcs.append(((name, width, 'cl', 0, False, False), TEXT_VA + len(text)))
            text += fixture_function(op_bytes(name, width, 'cl'))
            while len(text) % 16:
                text += b'\xCC'
            # CL on a memory destination.
            funcs.append(((name, width, 'cl', 0, True, False), TEXT_VA + len(text)))
            text += fixture_function(op_bytes(name, width, 'cl', memory=True))
            while len(text) % 16:
                text += b'\xCC'
            # Immediate counts: one function per count, so that the immediate forms are
            # covered with the same matrix as the CL forms.
            for imm in IMMEDIATES:
                for memory in (False, True):
                    funcs.append(((name, width, 'imm', imm, memory, False), TEXT_VA + len(text)))
                    text += fixture_function(op_bytes(name, width, 'imm', imm, memory))
                    while len(text) % 16:
                        text += b'\xCC'
        # The count register is the destination: CL aliases the rotated byte.
        for width in (8, 16, 32):
            funcs.append(((name, width, 'cl', 0, False, True), TEXT_VA + len(text)))
            text += fixture_function(op_bytes(name, width, 'cl', dest_ecx=True), dest_ecx=True)
            while len(text) % 16:
                text += b'\xCC'
    with open(path, 'wb') as f:
        f.write(build_pe(bytes(text), data))
    return [(spec, IMAGE_BASE + va) for spec, va in funcs]


# --- cases -----------------------------------------------------------------------------------

# Counts applied to every width: the masking (5 bits) and the modulo (size + 1) boundaries.
COUNTS = (0, 1, 2, 7, 8, 9, 15, 16, 17, 31, 32, 33, 63, 64, 255)
# Immediate counts become part of the instruction, so one function per count is generated.
IMMEDIATES = (0, 1, 2, 7, 8, 9, 15, 16, 17, 31, 32, 33, 63, 64, 255)
VALUES = {8: (0x00, 0x01, 0x7F, 0x80, 0xFF, 0xA5),
          16: (0x0000, 0x0001, 0x7FFF, 0x8000, 0xFFFF, 0xA5A5),
          32: (0x00000000, 0x00000001, 0x7FFFFFFF, 0x80000000, 0xFFFFFFFF, 0xA5A5A5A5)}
# Deterministic pseudo-random values, one set per width: the seed is fixed, so a failure is
# reproducible. They exercise operand patterns that the hand-picked values do not.
RANDOM = {w: tuple(random.Random(0xA17A1 + w).getrandbits(w) for _ in range(4)) for w in (8, 16, 32)}
# (SF, ZF, AF, PF): the flags the rotation must leave alone, in several combinations.
FLAG_PATTERNS = ((0, 0, 0, 0), (1, 0, 1, 0), (0, 1, 0, 1), (1, 1, 1, 1))
# The eight bytes at 0x30 of the record: the memory operand lives at their start.
MEM_OPERAND = bytes([0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88])


def eflags(sf, zf, af, pf, cf, of):
    return (cf & 1) | 2 | (pf << 2) | (af << 4) | (zf << 6) | (sf << 7) | (of << 11)


def effective_count(width, count):
    """Masked count (5 bits) then modulo size + 1: the SDM reduction."""
    return (count & 31) % (width + 1)


def model(name, width, value, count, cf, of_in):
    """The SDM pseudocode: (destination, CF, OF). OF is returned for count 1 only;
    for other counts the caller must not compare it."""
    mask = (1 << width) - 1
    v = value & mask
    k = effective_count(width, count)
    if k == 0:
        return v, cf & 1, of_in & 1          # masked count 0: no operation, no flag changes
    w = (cf << width) | v                    # the operand plus CF, size + 1 bits
    m = (1 << (width + 1)) - 1
    if name == 'rcl':
        w = ((w << k) | (w >> (width + 1 - k))) & m
        out_cf = (w >> width) & 1
        dest = w & mask
        of = ((dest >> (width - 1)) & 1) ^ out_cf
    else:
        w = ((w >> k) | (w << (width + 1 - k))) & m
        out_cf = (w >> width) & 1
        dest = w & mask
        of = ((dest >> (width - 1)) & 1) ^ ((dest >> (width - 2)) & 1)
    return dest, out_cf, of


def make_cases(spec):
    """Builds the records of one function.

    The record always carries the count that the instruction actually applies, so the checker
    reads it from the same place the fixture does (the `imm` and implicit-one forms ignore the
    field, but it still describes the case).
    """
    name, width, form, imm, memory, dest_ecx = spec
    mask = (1 << width) - 1
    combos = [(cf, of_in, pat) for pat in FLAG_PATTERNS for cf in (0, 1) for of_in in (0, 1)]
    out = []
    # Bits above the operand: they must survive the instruction, so every case loads a full
    # 32-bit value whose low `width` bits are the operand and checks the whole register back.
    high = RANDOM[32][0] & ~mask

    def add(value, count, cf, of_in, pat):
        block = bytearray(RECORD)
        struct.pack_into('<III', block, 0, value & 0xFFFFFFFF, count & 0xFF,
                         eflags(*pat, cf, of_in) & 0xFFFFFFFF)
        struct.pack_into('<II', block, 0x24, 0xDEADBEEF, 0xCAFEBABE)
        block[0x2C:0x30] = b'\xA5' * 4
        block[0x30:0x38] = MEM_OPERAND
        out.append((block, (value & 0xFFFFFFFF, count, cf, of_in, pat)))

    if dest_ecx:
        # The destination is the count register: one case per count value, with random high
        # bytes above the masked count (the low byte of the destination is the count itself).
        rng = random.Random(0x5EED + width)
        for count in range(256):
            value = ((rng.getrandbits(width) & ~0xFF) | count) & mask
            for cf, of_in, pat in combos:
                add(high | value, count, cf, of_in, pat)
    elif form == 'cl':
        # Every count for the 8-bit register form (cheap); the boundaries elsewhere. A memory
        # operand does not change how the count is read, so it uses the short list.
        counts = range(256) if width == 8 and not memory else COUNTS
        values = ((0x80, 0xA5) + RANDOM[8][:2]) if width == 8 and not memory \
            else VALUES[width] + RANDOM[width]
        for count in counts:
            for value in values:
                for cf, of_in, pat in combos:
                    add(high | value, count, cf, of_in, pat)
    elif form == '1':
        for value in VALUES[width] + RANDOM[width]:
            for cf, of_in, pat in combos:
                add(high | value, 1, cf, of_in, pat)
    else:
        for value in VALUES[width] + RANDOM[width]:
            for cf, of_in, pat in combos:
                add(high | value, imm, cf, of_in, pat)
    return out


# --- driver ----------------------------------------------------------------------------------

DRIVER = r'''/* C driver: runs the translated functions over a file of records. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "altair.h"

enum { BLOCK = 0x20000000, STACK = 0x20010000 };

int main(int argc, char **argv) {
    if (argc != 2) { fprintf(stderr, "usage: driver LIST\n"); return 2; }
    FILE *list = fopen(argv[1], "r");
    if (!list) { perror("list"); return 2; }
    u8 *mem = altair_mem_create();
    if (!mem) { fprintf(stderr, "altair_mem_create failed\n"); return 2; }
    char addr_s[64], in_s[512], out_s[512];
    while (fscanf(list, "%63s %511s %511s", addr_s, in_s, out_s) == 3) {
        u32 fn = (u32)strtoul(addr_s, 0, 0);
        FILE *in = fopen(in_s, "rb"), *out = fopen(out_s, "wb");
        if (!in || !out) { perror("cases"); return 2; }
        unsigned char block[0x40];
        while (fread(block, 1, 0x40, in) == 0x40) {
            memcpy(mem + BLOCK, block, 0x40);
            memset(mem + BLOCK + 0x40, 0xCC, 0x40);
            *(u32 *)(mem + STACK) = 0x7FFF0000u;      /* return address: the fixture ends with `ret` */
            *(u32 *)(mem + STACK + 4) = BLOCK;        /* first argument */
            Ctx c;
            memset(&c, 0, sizeof c);
            c.mem = mem;
            c.esp = STACK;
            c.mxcsr = 0x1f80;
            c.fpcw = 0x027f;
            if (altair_run(&c, fn)) {
                fprintf(stderr, "trap in %#x: %s at %#x\n", fn, c.trap_msg, c.trap_addr);
                return 3;
            }
            fwrite(mem + BLOCK, 1, 0x40, out);
        }
        fclose(in);
        fclose(out);
    }
    fclose(list);
    altair_mem_destroy(mem);
    return 0;
}
'''


def find_tool(env, *candidates):
    p = os.environ.get(env)
    if p:
        return p
    for c in candidates:
        if c and os.path.exists(c):
            return c
    return None


def clang():
    cc = find_tool('ROTATE_CC', os.path.join(REPO, 'opt', 'llvm-mingw-20261202-ucrt-x86_64', 'bin', 'clang.exe'))
    if cc:
        return cc
    # Any llvm-mingw extracted under opt/, then a clang on PATH.
    opt = os.path.join(REPO, 'opt')
    if os.path.isdir(opt):
        for d in sorted(os.listdir(opt)):
            for name in ('clang.exe', 'clang'):
                p = os.path.join(opt, d, 'bin', name)
                if os.path.exists(p):
                    return p
    return 'clang'


def altair():
    for name in ('altair.exe', 'altair'):
        p = os.path.join(REPO, 'target', 'release', name)
        if os.path.exists(p):
            return p
    return None


# --- run -------------------------------------------------------------------------------------

def translate(exe, funcs, gen_c):
    roots = os.path.join(BUILD, 'roots.txt')
    with open(roots, 'w') as f:
        f.write(''.join(f'{addr:#x}\n' for _, addr in funcs))
    cmd = [altair(), 'translate', exe, '--any-exe', '--out', gen_c, '--roots', roots]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode:
        sys.exit(f'translate failed: {r.stderr.strip()}')
    return r.stderr.strip()


def compile_driver(gen_c, opt, ubsan):
    src = os.path.join(BUILD, 'driver.c')
    with open(src, 'w') as f:
        f.write(DRIVER)
    out = os.path.join(BUILD, f'driver{opt.replace("-", "")}{"_ubsan" if ubsan else ""}.exe')
    cmd = [clang(), opt, '-w', '-o', out, src, gen_c, os.path.join(REPO, 'runtime', 'altair.c'),
           '-I', os.path.join(REPO, 'runtime'), '-lm']
    if ubsan:
        # Abort on the first finding: the driver's non-zero exit is then reported as a failure
        # instead of only printing a diagnostic.
        cmd.insert(1, '-fno-sanitize-recover=undefined')
        cmd.insert(1, '-fsanitize=undefined')
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode:
        sys.exit(f'compile failed ({opt}): {r.stderr.strip()[:4000]}')
    return out


def run_native(driver, funcs, cases_dir):
    """Runs the driver from build/rotate/, so the listing can use relative paths (the repository
    path contains a space, which the driver's `fscanf("%s")` would split)."""
    listing = os.path.join(BUILD, 'driver.txt')
    with open(listing, 'w') as f:
        for i, (spec, addr) in enumerate(funcs):
            f.write(f'{addr:#x} cases/in{i}.bin cases/out{i}.bin\n')
    r = subprocess.run([driver, 'driver.txt'], cwd=BUILD, capture_output=True, text=True)
    if r.returncode:
        sys.exit(f'driver failed: {r.stderr.strip()[:4000]}')
    return [open(os.path.join(cases_dir, f'out{i}.bin'), 'rb').read() for i in range(len(funcs))]


def run_unicorn(exe, funcs, cases):
    from harness import Guest
    guest = Guest(exe)
    p = guest.alloc(RECORD)
    out = []
    for i, (spec, addr) in enumerate(funcs):
        results = bytearray()
        for block, _case in cases[i]:
            guest.write(p, block)
            guest.call(addr, [p], max_insns=1000)
            results += guest.read(p, RECORD)
        out.append(bytes(results))
    return out


def decode(block):
    v = struct.unpack_from('<IIIIIIIII', block, 0)
    return {'dest': v[3], 'ecx': v[4], 'lahf': v[5], 'of': v[6], 'edx': v[7], 'ebx': v[8]}


def comparable(got, defined_of):
    """The fields the two engines must agree on; OF only where the SDM defines it."""
    return (got['dest'], got['ecx'], got['lahf'], got['of'] if defined_of else None,
            got['edx'], got['ebx'])


def check(name, funcs, cases, native, oracle):
    """Compares each engine with the model and with each other. Returns the failures."""
    failures, compared, skipped = [], 0, 0
    for i, (spec, addr) in enumerate(funcs):
        op, width, form, imm, memory, dest_ecx = spec
        for k, (block, (value, count, cf, of_in, pat)) in enumerate(cases[i]):
            n = decode(native[i][k * RECORD:(k + 1) * RECORD])
            u = decode(oracle[i][k * RECORD:(k + 1) * RECORD])
            eff = effective_count(width, count)
            defined_of = (count & 31) == 0 or eff == 1
            wb = width // 8 if memory else 0
            # A memory operand rotates the bytes in the record, not the value field.
            op_value = int.from_bytes(MEM_OPERAND[:wb], 'little') if memory else value
            dest, out_cf, out_of = model(op, width, op_value, count, cf, of_in)
            want_lahf = (eflags(*pat, 0, 0) & 0xD4) | out_cf | 2
            new_mem = (dest.to_bytes(wb, 'little') + MEM_OPERAND[wb:]) if memory else MEM_OPERAND
            want_mem_all = block[0x2C:0x30] + new_mem + new_mem

            vmask = (1 << width) - 1
            # Bits above the operand must survive: the whole 32-bit register is compared.
            high = value & ~vmask

            def differences(got, tag):
                d = []
                if dest_ecx:
                    # The destination is ecx and the fixture records it at 0x0C; eax only held
                    # the count, and 0x10 is written only by the other forms.
                    want = dest | high
                    if got['dest'] != want:
                        d.append(f'ecx {got["dest"]:#x} != {want:#x}')
                else:
                    # eax holds the value from the record, unless the operand is eax itself:
                    # the fixture loads the destination into eax, so a register destination
                    # overwrites its low bits.
                    want_eax = (dest | high) if not memory else value
                    if got['dest'] != want_eax:
                        d.append(f'eax {got["dest"]:#x} != {want_eax:#x}')
                    if got['ecx'] != (count & 0xFF):
                        d.append(f'ecx clobbered: {got["ecx"]:#x} != {count & 0xFF:#x}')
                if got['lahf'] != want_lahf:
                    d.append(f'lahf {got["lahf"]:#x} != {want_lahf:#x}')
                if defined_of and got['of'] != out_of:
                    d.append(f'of {got["of"]} != {out_of}')
                if got['edx'] != 0xDEADBEEF or got['ebx'] != 0xCAFEBABE:
                    d.append('edx/ebx clobbered')
                return d
            got_mem_n = native[i][k * RECORD + 0x2C:k * RECORD + RECORD]
            got_mem_u = oracle[i][k * RECORD + 0x2C:k * RECORD + RECORD]
            dn, du = differences(n, 'native'), differences(u, 'oracle')
            if got_mem_n != want_mem_all:
                dn.append('memory differs from the expected bytes')
            if got_mem_u != want_mem_all:
                du.append('memory differs from the expected bytes')
            if defined_of:
                compared += 1
            else:
                skipped += 1
            detail = (f'{op} width={width} form={form} imm={imm} mem={memory} alias={dest_ecx} '
                      f'value={value:#x} count={count} cf={cf} of_in={of_in} flags={pat}')
            if dn or du:
                failures.append((detail, dn, du))
            elif comparable(n, defined_of) != comparable(u, defined_of):
                failures.append((detail, ['translation differs'], ['oracle differs']))
    return failures, compared, skipped


def main(argv):
    argv = argv[1:]
    opts = {'-O0', '-O2'}
    ubsan = False
    if '--opt' in argv:
        opts = set(argv[argv.index('--opt') + 1].split(','))
    if '--ubsan' in argv:
        ubsan = True
    if not altair():
        sys.exit('target/release/altair not found: run `cargo build --release` first')
    os.makedirs(BUILD, exist_ok=True)
    exe = os.path.join(BUILD, 'rotate.exe')
    funcs = make_fixture(exe)
    print(f'fixture: {exe} ({len(funcs)} functions)')

    gen_c = os.path.join(BUILD, 'gen.c')
    print('translate:', translate(exe, funcs, gen_c))

    cases_dir = os.path.join(BUILD, 'cases')
    os.makedirs(cases_dir, exist_ok=True)
    cases = []
    for i, (spec, addr) in enumerate(funcs):
        records = make_cases(spec)
        with open(os.path.join(cases_dir, f'in{i}.bin'), 'wb') as f:
            f.write(b''.join(b for b, _ in records))
        cases.append(records)
    print(f'cases: {sum(len(c) for c in cases)}')

    oracle = run_unicorn(exe, funcs, cases)
    total_failures = []
    for opt in sorted(opts):
        driver = compile_driver(gen_c, opt, ubsan)
        native = run_native(driver, funcs, cases_dir)
        failures, compared, skipped = check(opt, funcs, cases, native, oracle)
        total_failures += failures
        print(f'{opt}: {compared} defined-OF cases, {skipped} undefined-OF cases, '
              f'{len(failures)} mismatches')
        for detail, dn, du in failures[:10]:
            print(f'  {detail}')
            if dn:
                print(f'    translation: {"; ".join(dn)}')
            if du:
                print(f'    oracle:      {"; ".join(du)}')
    if total_failures:
        print('rotate-test: FAILED')
        return 1
    print('rotate-test: OK')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
