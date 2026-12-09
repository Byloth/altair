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
    .venv/Scripts/python tools/rotate-test.py --selfcheck

The fixture is generated locally (`build/rotate/`): no game file is read and `--any-exe` is
passed only for this generated executable.

`--selfcheck` runs the regression checks for the defects found while reviewing the tool (the OF
rule, the reference model, memory operand diversity, flag and value variation, platform-aware
discovery); it needs neither a compiler nor Unicorn.

The C translation and Unicorn are compared with the model on the architectural checks.
Full turns with a nonzero masked count have a separate OF check for the translator's no-op
behavior. Unicorn's OF changes on those turns are reported as observations.
"""
import os
import random
import shutil
import struct
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, 'tools'))

# Executables carry a suffix only where the platform does: automatic discovery must never pick
# a Windows binary on Linux or WSL, and vice versa.
EXE = '.exe' if os.name == 'nt' else ''
BUILD = os.path.join(REPO, 'build', 'rotate')
TEXT_VA, IMAGE_BASE = 0x1000, 0x00400000
PAGE = 0x1000

# The fixture reads EAX, ECX and EFLAGS at 0x00, 0x04 and 0x08, and writes EAX, ECX,
# LAHF, OF, EDX and EBX at 0x0C..0x24. The saved EDX/EBX inputs at 0x24..0x2C and
# the bytes around the memory operand at 0x30 must be preserved.
RECORD = 0x38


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


def fixture_function(op):
    """Prologue, rotate, then materialize the observable state in the record.

    EFLAGS is loaded with `push [esi+8]`/`popfd`, so the case controls every flag bit.
    LAHF captures SF ZF AF PF CF; SETO captures OF. Neither modifies flags.
    """
    b = bytearray(b'\x56')                      # push esi
    b += bytes([0x8B, 0x74, 0x24, 0x08])        # mov esi, [esp+8]
    b += bytes([0xFF, 0x76, 0x08, 0x9D])        # push dword [esi+8]; popfd
    b += mov_reg_mem(2, 0x24)                   # mov edx, [esi+0x24]
    b += mov_reg_mem(3, 0x28)                   # mov ebx, [esi+0x28]
    b += mov_reg_mem(0, 0x00)               # mov eax, [esi+0]
    b += mov_reg_mem(1, 0x04)               # mov ecx, [esi+4]
    b += op
    b += mov_mem_reg(0x0C, 0)
    b += mov_mem_reg(0x10, 1)
    b += mov_mem_reg(0x1C, 2)
    b += mov_mem_reg(0x20, 3)
    b += b'\x9F'                                # lahf
    b += b'\x0F\xB6\xC4'                        # movzx eax, ah
    b += mov_mem_reg(0x14, 0)
    b += b'\x0F\x90\xC0'                        # seto al
    b += b'\x0F\xB6\xC0'                        # movzx eax, al
    b += mov_mem_reg(0x18, 0)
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
            text += fixture_function(op_bytes(name, width, 'cl', dest_ecx=True))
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
# (SF, ZF, AF, PF): the flags the rotation must leave alone. The four single-bit patterns
# isolate each flag, so a defect that clobbers one of them shows which; none and all set close
# the set. CF and OF are varied independently by the case matrix.
FLAG_PATTERNS = ((0, 0, 0, 0), (1, 0, 0, 0), (0, 1, 0, 0), (0, 0, 1, 0), (0, 0, 0, 1),
                 (1, 1, 1, 1))
# Random values come from a seeded stream inside make_cases(), one per function: reproducible,
# and the bits above the operand vary from case to case instead of being a single pattern.


def eflags(sf, zf, af, pf, cf, of):
    return (cf & 1) | 2 | (pf << 2) | (af << 4) | (zf << 6) | (sf << 7) | (of << 11)


def model(name, width, value, count, cf, of_in):
    """Reference semantics, rotating one bit at a time.

    The translator rotates an entire word in one step. The per-bit model returns the
    result, CF, and the architecturally compared OF for masked counts 0 and 1.
    The driver checks OF for other effective-zero rotations separately.
    """
    mask = (1 << width) - 1
    v = value & mask
    masked = count & 31
    if masked == 0:
        return v, cf & 1, of_in & 1          # no operation, no flag changes
    c = cf & 1
    for _ in range(masked % (width + 1)):
        if name == 'rcl':
            top = (v >> (width - 1)) & 1
            v = ((v << 1) & mask) | c
            c = top
        else:
            low = v & 1
            v = (v >> 1) | (c << (width - 1))
            c = low
    if masked != 1:
        of = None
    elif name == 'rcl':
        of = ((v >> (width - 1)) & 1) ^ c
    else:
        of = ((v >> (width - 1)) & 1) ^ ((v >> (width - 2)) & 1)
    return v, c, of


def make_cases(spec):
    """Builds the records of one function.

    For the CL forms the count comes from the low byte of the ECX input. Immediate counts
    also appear in the case metadata so the checker can model the instruction.
    """
    name, width, form, imm, memory, dest_ecx = spec
    mask = (1 << width) - 1
    combos = [(cf, of_in, pat) for pat in FLAG_PATTERNS for cf in (0, 1) for of_in in (0, 1)]
    # One seeded stream per function: deterministic, and independent of the other functions.
    form_id = {'1': 1, 'cl': 2, 'imm': 3}[form]
    seed = 0xA17A1 ^ (width << 12) ^ (form_id << 8) ^ (imm << 16) ^ (memory << 20) \
        ^ (dest_ecx << 21)
    rng = random.Random(seed)
    out = []

    def add(value, count, cf, of_in, pat):
        wb = width // 8
        block = bytearray(RECORD)
        if dest_ecx:
            eax, ecx = count, value
        else:
            eax, ecx = (value ^ mask) if memory else value, count
        struct.pack_into('<III', block, 0, eax, ecx, eflags(*pat, cf, of_in))
        struct.pack_into('<II', block, 0x24, 0xDEADBEEF, 0xCAFEBABE)
        block[0x2C:] = b'\xA5' * 12
        if memory:
            block[0x30:0x30 + wb] = (value & mask).to_bytes(wb, 'little')
        out.append((block, (value, count, cf, of_in, pat)))

    def emit(value, count):
        # Vary the upper bits per operand and count, before testing each flag combination.
        value = (value & mask) | (rng.getrandbits(32) & ~mask)
        for cf, of_in, pat in combos:
            add(value, count, cf, of_in, pat)

    def values():
        return list(VALUES[width]) + [rng.getrandbits(width) for _ in range(4)]

    if dest_ecx:
        # The destination is the count register: one case per count value. Its low byte is the
        # count itself, the rest is random.
        for count in range(256):
            emit((rng.getrandbits(width) & ~0xFF) | count, count)
    elif form == 'cl':
        # Every count for the 8-bit register form (cheap); the boundaries elsewhere. A memory
        # operand does not change how the count is read, so it uses the short list.
        counts = range(256) if width == 8 and not memory else COUNTS
        for count in counts:
            for value in values():
                emit(value, count)
    elif form == '1':
        for value in values():
            emit(value, 1)
    else:
        for value in values():
            emit(value, imm)
    return out


# --- driver ----------------------------------------------------------------------------------

DRIVER = r'''/* C driver: runs the translated functions over a file of records. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "altair.h"

enum { BLOCK = 0x20000000, STACK = 0x20010000, RECORD = 0x38 };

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
        unsigned char block[RECORD];
        while (fread(block, 1, RECORD, in) == RECORD) {
            memcpy(mem + BLOCK, block, RECORD);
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
            fwrite(mem + BLOCK, 1, RECORD, out);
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
    """The C compiler, discovered for this platform.

    On Windows the upstream environment uses llvm-mingw (80-bit `long double`, needed by the
    runtime), either extracted under `opt/` or on `PATH`; on Linux the native `clang` is used.
    A `.exe` is never selected automatically where the platform does not run it.
    """
    cc = find_tool('ROTATE_CC', os.path.join(
        REPO, 'opt', 'llvm-mingw-20261202-ucrt-x86_64', 'bin', 'clang' + EXE))
    if cc:
        return cc
    opt = os.path.join(REPO, 'opt')
    if os.path.isdir(opt):
        for d in sorted(os.listdir(opt)):
            p = os.path.join(opt, d, 'bin', 'clang' + EXE)
            if os.path.exists(p):
                return p
    return shutil.which('clang') or 'clang'


def altair():
    """The recompiler built for this platform."""
    p = os.path.join(REPO, 'target', 'release', 'altair' + EXE)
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
    out = os.path.join(BUILD, f'driver{opt.replace("-", "")}{"_ubsan" if ubsan else ""}{EXE}')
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
    return struct.unpack_from('<IIIIII', block, 0x0C)


def check(funcs, cases, native, oracle):
    """Check both engines against the model and track OF on full turns separately."""
    failures = []
    counts = dict(architectural_of=0, full_turns=0, unicorn_of_changes=0, unchecked_of=0)
    for i, (spec, _) in enumerate(funcs):
        op, width, form, imm, memory, dest_ecx = spec
        mask = (1 << width) - 1
        wb = width // 8
        for k, (block, (value, count, cf, of_in, pat)) in enumerate(cases[i]):
            eax, ecx = struct.unpack_from('<II', block)
            operand = block[0x30:0x30 + wb]
            op_value = int.from_bytes(operand, 'little') if memory else ecx if dest_ecx else eax
            dest, out_cf, out_of = model(op, width, op_value, count, cf, of_in)
            want_eax, want_ecx = eax, ecx
            if dest_ecx:
                want_ecx = (ecx & ~mask) | dest
            elif not memory:
                want_eax = (eax & ~mask) | dest
            want_lahf = (block[0x08] & 0xD4) | out_cf | 2
            want = (want_eax, want_ecx, want_lahf, out_of, 0xDEADBEEF, 0xCAFEBABE)
            want_mem = block[0x24:]
            if memory:
                want_mem[0x0C:0x0C + wb] = dest.to_bytes(wb, 'little')

            def differences(record):
                return [
                    f'{field} {got:#x} != {expected:#x}'
                    for field, got, expected in zip(('eax', 'ecx', 'lahf', 'of', 'edx', 'ebx'),
                                                    decode(record), want)
                    if expected is not None and got != expected
                ]

            start = k * RECORD
            n_record = native[i][start:start + RECORD]
            u_record = oracle[i][start:start + RECORD]
            dn, du = differences(n_record), differences(u_record)
            if n_record[0x24:] != want_mem:
                dn.append(f'memory {n_record[0x24:].hex()} != {want_mem.hex()}')
            if u_record[0x24:] != want_mem:
                du.append(f'memory {u_record[0x24:].hex()} != {want_mem.hex()}')

            if out_of is not None:
                counts['architectural_of'] += 1
            elif (count & 31) % (width + 1) == 0:
                # The SDM describes zero-bit rotates as no-ops, while its OF pseudocode
                # only specifies a new value at masked count 1. Treat a full turn as an
                # Altaïr no-op regression check. Record the oracle's behavior independently.
                counts['full_turns'] += 1
                native_of, = struct.unpack_from('<I', n_record, 0x18)
                oracle_of, = struct.unpack_from('<I', u_record, 0x18)
                if native_of != of_in:
                    dn.append(f'OF on full turn (Altaïr no-op) {native_of} != {of_in}')
                counts['unicorn_of_changes'] += oracle_of != of_in
            else:
                counts['unchecked_of'] += 1

            if dn or du:
                detail = (f'{op} width={width} form={form} imm={imm} mem={memory} '
                          f'alias={dest_ecx} value={value:#x} count={count} cf={cf} '
                          f'of_in={of_in} flags={pat}')
                failures.append((detail, dn, du))
    return failures, counts


def selfcheck():
    """Check serialized inputs and the same result checker used by the full run."""
    def want(cond, what):
        if not cond:
            sys.exit(f'selfcheck: FAILED {what}')
        print(f'  ok  {what}')

    for width in (8, 16, 32):
        wb = width // 8
        records = make_cases(('rcl', width, 'cl', 0, True, False))
        flag_words = {}
        values = set()
        for block, (value, count, cf, of, pat) in records:
            eax, ecx, flags = struct.unpack_from('<III', block)
            operand = int.from_bytes(block[0x30:0x30 + wb], 'little')
            if operand != value & ((1 << width) - 1) or ecx != count or eax == value:
                sys.exit(f'selfcheck: FAILED serialized {width}-bit memory input')
            if block[0x2C:0x30] + block[0x30 + wb:] != b'\xA5' * (12 - wb):
                sys.exit(f'selfcheck: FAILED serialized {width}-bit sentinels')
            expected = 2 | sum(bit << pos for bit, pos in zip(pat + (cf, of), (7, 6, 4, 2, 0, 11)))
            if flags != expected:
                sys.exit(f'selfcheck: FAILED serialized {width}-bit EFLAGS')
            values.add(operand)
            flag_words.setdefault((eax, ecx), set()).add(flags)
        want(len(values) > len(VALUES[width]), f'serialized {width}-bit memory operands vary')
        expected_flags = {2 | status | cf | of for status in (0, 0x80, 0x40, 0x10, 4, 0xD4)
                          for cf in (0, 1) for of in (0, 0x800)}
        want(all(words == expected_flags for words in flag_words.values()),
             f'serialized {width}-bit cases contain all 24 initial flag combinations')

    want(model('rcl', 8, 0x80, 1, 0, 0) == (0, 1, 1), 'rcl al,1 of 0x80')
    want(model('rcr', 8, 0x01, 1, 0, 0) == (0, 1, 0), 'rcr al,1 of 0x01')
    want(model('rcl', 16, 0x8000, 1, 0, 0) == (0, 1, 1), 'rcl ax,1 of 0x8000')
    want(model('rcl', 32, 0x80000000, 33, 0, 0) == (0, 1, 1), 'rcl eax,33 masks to 1')
    want(model('rcr', 32, 0x80000001, 1, 1, 0) == (0xC0000000, 1, 0), 'rcr eax,1 with CF=1')
    want(model('rcr', 16, 0x1234, 64, 1, 1) == (0x1234, 1, 1), 'rcr with masked count 0')

    def result(block, eax, ecx):
        record = bytearray(block)
        struct.pack_into('<IIIIII', record, 0x0C, eax, ecx, 2, 0, 0xDEADBEEF, 0xCAFEBABE)
        return record

    alias = ('rcl', 8, 'cl', 0, False, True)
    case = next(case for case in make_cases(alias) if case[1][1] == 1)
    block, (value, _, _, _, _) = case
    good = result(block, 1, (value & ~0xFF) | 2)
    failures, _ = check([(alias, 0)], [[case]], [good], [good])
    want(not failures, 'checker accepts the known alias result')
    for offset, field in ((0x0C, 'eax'), (0x10, 'ecx'), (0x14, 'lahf'), (0x18, 'of'),
                          (0x1C, 'edx'), (0x20, 'ebx'), (0x2C, 'memory'), (0x30, 'memory')):
        bad = bytearray(good)
        bad[offset] ^= 1
        failures, _ = check([(alias, 0)], [[case]], [bad], [good])
        want(len(failures) == 1 and failures[0][1] and not failures[0][2]
             and failures[0][1][0].startswith(field + ' '),
             f'checker rejects corrupted native alias {field} at {offset:#04x}')
        failures, _ = check([(alias, 0)], [[case]], [good], [bad])
        want(len(failures) == 1 and not failures[0][1] and failures[0][2]
             and failures[0][2][0].startswith(field + ' '),
             f'checker reports corrupted Unicorn alias {field} at {offset:#04x}')

    for width, count, classification in ((8, 32, 'architectural_of'), (8, 9, 'full_turns'),
                                         (16, 17, 'full_turns'), (8, 10, 'unchecked_of'),
                                         (16, 18, 'unchecked_of')):
        spec = ('rcl', width, 'imm', count, False, False)
        case = make_cases(spec)[0]  # operand bits, input CF and input OF are all zero
        block, (value, _, _, _, _) = case
        good = result(block, value, count)
        bad = bytearray(good)
        bad[0x18] = 1
        failures, counts = check([(spec, 0)], [[case]], [bad], [good])
        want(counts[classification] == 1
             and bool(failures) == (classification != 'unchecked_of'),
             f'{width}-bit count {count}: checker uses {classification}')
        failures, counts = check([(spec, 0)], [[case]], [good], [bad])
        want(bool(failures) == (classification == 'architectural_of')
             and counts['unicorn_of_changes'] == (classification == 'full_turns'),
             f'{width}-bit count {count}: checker classifies the Unicorn OF result')

    if os.name != 'nt' and not os.environ.get('ROTATE_CC'):
        cc = clang()
        want(not cc.lower().endswith('.exe'), f'compiler discovery picks {cc}')
    print('selfcheck: OK')


def main(argv):
    argv = argv[1:]
    if '--selfcheck' in argv:
        selfcheck()
        return 0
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
        failures, counts = check(funcs, cases, native, oracle)
        total_failures += failures
        print(f'{opt}: {counts["architectural_of"]} architectural OF cases, '
              f'{counts["full_turns"]} full-turn OF no-op checks '
              f'({counts["unicorn_of_changes"]} Unicorn OF changes), '
              f'{counts["unchecked_of"]} unchecked OF cases, {len(failures)} mismatches')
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
