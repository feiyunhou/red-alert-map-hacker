#!/usr/bin/env python3
"""Read-only Red Alert Remastered single-player command-line probes.

Run python ra_reveal.py beside an active campaign or local skirmish on Windows.

The probes show the steps used to develop and test the reader in the paper.
Use c for local credits, power and totals, a for houses, u for infantry,
t for ground vehicles, b for buildings, and q to quit. Object commands print
the located heap headers and detected field offsets before listing objects.

SinglePlayerReader supplies the same decoded map data to ra_radar.py, the
AI-assisted Tkinter minimap derived from these command-line probes. Both
frontends verify that the local RedAlert.dll has an active game before presenting data.
"""

import ctypes
import ctypes.wintypes
import io
import json
import os
import struct
import sys
import time
from collections import Counter
from contextlib import redirect_stdout
from dataclasses import dataclass
from functools import wraps

# ---------------------------------------------------------------------------
# Console input — stdin is often piped (VS Code, conda launchers, etc.)
# On Windows we bypass it entirely and read directly from the keyboard.
# ---------------------------------------------------------------------------
if sys.platform == 'win32':
    import msvcrt

    def _readline(prompt: str) -> str:
        sys.stdout.write(prompt)
        sys.stdout.flush()
        buf = []
        while True:
            ch = msvcrt.getwch()
            if ch in ('\r', '\n'):
                sys.stdout.write('\n')
                sys.stdout.flush()
                return ''.join(buf)
            if ch == '\x03':                  # Ctrl+C
                raise KeyboardInterrupt
            if ch in ('\x00', '\xe0'):        # special key prefix (arrows, F-keys)
                msvcrt.getwch()
                continue
            if ch == '\b':                    # backspace
                if buf:
                    buf.pop()
                    sys.stdout.write('\b \b')
                    sys.stdout.flush()
            elif ord(ch) >= 32:
                buf.append(ch)
                sys.stdout.write(ch)
                sys.stdout.flush()
else:
    def _readline(prompt: str) -> str:
        return input(prompt)

# ---------------------------------------------------------------------------
# HouseClass field offsets (HOUSE.H, layout under /Zp1 in RedAlert.vcxproj).
# HouseClass has no virtual functions in this build, so there is no leading
# vtable pointer -- the first field (RTTIType RTTI) sits at offset 0.
# All values below are empirically verified against the running RedAlert.dll
# and cross-checked against HOUSE.H field ordering.
# ---------------------------------------------------------------------------
H_REMAP_COLOR   = 0x17D5  # PlayerColorType (1-byte signed enum); -1 = PCOLOR_NONE.
                          # Sits immediately before IniName -- used to anchor IniName.
H_INI_NAME      = 0x17D6  # char IniName[HOUSE_NAME_MAX=12]. Names >11 chars truncated
                          # at scenario load.  Used as the primary "is this slot real?"
                          # signal (printable ASCII => slot has been populated at least once).
H_CUR_UNITS     = 0x19C   # unsigned -- contiguous CurUnits/CurBuildings/CurInfantry/
H_CUR_BUILDINGS = 0x1A0   # CurVessels/CurAircraft block (HOUSE.H lines 415-419).
H_CUR_INFANTRY  = 0x1A4   # These are running totals maintained by the engine, not
H_CUR_VESSELS   = 0x1A8   # by counting heap slots -- so they reflect ownership limits
H_CUR_AIRCRAFT  = 0x1AC   # rather than live count (matters for kennel dogs etc.).
H_TIBERIUM      = 0x1B0   # long Tiberium  -- currently stored in silos.  Spent BEFORE
                          #                   Credits in HouseClass::Spend_Money().
H_CREDITS       = 0x1B4   # long Credits   -- liquid cash reserve.
                          #                   HouseClass::Available_Money() == Tiberium + Credits.
H_CAPACITY      = 0x1B8   # long Capacity  -- total Tiberium storage.  Tiberium is hard-capped
                          #                   here -- excess from harvesters is discarded.
H_POWER         = 0x200   # int Power -- total output across all powered structures.
H_DRAIN         = 0x204   # int Drain -- total consumption.  Power<Drain => brownouts.

# Kill/loss counters live in a contiguous block (HOUSE.H lines 505-508).
# Source declares both arrays as [HOUSE_COUNT] (= 20), but in the running
# binary the gap between BuildingsKilled and BuildingsLost is 76 bytes,
# i.e. 19 ints, not 20.  Read counts below match the binary, not the source.
H_UNITS_KILLED  = 0x227   # unsigned UnitsKilled[20] -- per-enemy unit kill counts.
H_UNITS_LOST    = 0x277   # unsigned UnitsLost      -- own units killed by anyone.
H_BLDGS_KILLED  = 0x27B   # unsigned BuildingsKilled[19] -- per-enemy structure kills.
H_BLDGS_LOST    = 0x2C7   # unsigned BuildingsLost  -- own structures destroyed by anyone.

# TFixedIHeapClass / FixedHeapClass shared layout (HEAP.H).
# All five game-object heaps (Houses, Units, Infantry, Buildings, Bullets, ...)
# and all the *Types heaps share this header.  Layout under /Zp1 with a
# virtual destructor (=> vtable ptr at offset 0):
#   +00 void* vtable
#   +04 unsigned IsAllocated:1  (bitfield container, 4 bytes wide)
#   +08 int Size         = sizeof(T)             -- set by FixedHeapClass ctor
#   +0C int TotalCount   = number of slots       -- set by Set_Heap()
#   +10 int ActiveCount  = currently allocated   -- maintained by Alloc/Free
#   +14 void* Buffer     = raw slot array        -- contiguous T[TotalCount]
HEAP_OFF_SIZE    = 0x08
HEAP_OFF_TOTAL   = 0x0C
HEAP_OFF_ACTIVE  = 0x10
HEAP_OFF_BUFFER  = 0x14

# HouseClass.<flag bitfield> -- offset is auto-detected by
# _aob_detect_flags_and_player().  Bit positions match HOUSE.H lines 155-205:
#   bit 0  IsActive       (always 1 for slots currently in use)
#   bit 1  IsHuman        (set for the human player's slot)
#   bit 2  WasHuman
#   bit 3  IsPlayerControl
#   bit 4  IsStarted      (production / game-start flag; 0 on idle country houses)
#   bit 5  IsAlerted
#   ...
#   bit 9  IsDefeated     (multiplayer/skirmish loss state)
H_FLAGS_BIT_HUMAN    = 1
H_FLAGS_BIT_STARTED  = 4
H_FLAGS_BIT_DEFEATED = 9

# PlayerColorType (DEFINES.H line 1226, `enum : char`).  Maps the byte stored
# in HouseClass.RemapColor to a human-readable label.  Where the source name
# disagrees with how the colour actually renders in the Remastered client
# (Westwood reshuffled the palette without updating the enum), we use the
# observed in-game name.
PLAYER_COLORS = {
    -1: 'None',        # PCOLOR_NONE        -- slot has no assigned colour
    0:  'Yellow',      # PCOLOR_GOLD
    1:  'LtBlue',      # PCOLOR_LTBLUE
    2:  'Red',         # PCOLOR_RED
    3:  'Green',       # PCOLOR_GREEN
    4:  'Orange',      # PCOLOR_ORANGE
    5:  'Blue',        # PCOLOR_BLUE        -- note: source comment says "red scheme used in dialogs"
    6:  'Purple',      # PCOLOR_GREY        -- source says "Grey", renders Purple in Remastered
    7:  'Pink',        # PCOLOR_BROWN       -- source says "Brown", renders Pink in Remastered
    8:  'Teal',        # PCOLOR_TYPE        -- placeholder name in source
    9:  'ReallyBlue',  # PCOLOR_REALLY_BLUE
    10: 'DialogBlue',  # PCOLOR_DIALOG_BLUE
}

# ---------------------------------------------------------------------------
# Live-object heap scanning -- constants (DEFINES.H, RULES.CPP, UDATA.CPP)
# ---------------------------------------------------------------------------

# RTTIType (DEFINES.H line 421, `enum : unsigned char`).  Every game object
# stores its RTTIType as the first byte after its vtable, so we can identify
# what's living in a heap slot without dereferencing anything else.
RTTI_BUILDING  = 5
RTTI_INFANTRY  = 13
RTTI_UNIT      = 28
# (Not yet wired up: RTTI_AIRCRAFT=1, RTTI_VESSEL=30 -- see "Future work" below.)

# Live-object heap capacities come from RulesClass defaults (RULES.CPP) and
# can be overridden by rules.ini at scenario load.  These are *upper bounds*
# only -- the script reads TotalCount from each heap at runtime and trusts
# that, but keeping the constants here for reference / sanity bounds.
UNIT_MAX       = 500   # RulesClass::UnitMax
INFANTRY_MAX   = 500   # RulesClass::InfantryMax
BUILDING_MAX   = 500   # RulesClass::BuildingMax
# (Vessels default 100, Aircraft default 100.)

# Sample type-enum values used for AOB sentinels and cross-checks.
# UnitType enum (DEFINES.H, sequential from 0 in declaration order):
UNIT_HTANK  = 0   # "4TNK" Mammoth tank
UNIT_MTANK  = 1   # "3TNK" Heavy tank
UNIT_MTANK2 = 2   # "2TNK" Medium tank
UNIT_LTANK  = 3   # "1TNK" Light tank
UNIT_APC    = 4   # "APC"

# InfantryType enum (DEFINES.H, sequential from 0):
INFANTRY_E1  = 0   # "E1" Rifle soldier
INFANTRY_E2  = 1   # "E2" Grenadier
INFANTRY_E3  = 2   # "E3" Rocket soldier

# AbstractClass slot layout (ABSTRACT.H).  AbstractClass has a virtual dtor,
# so every derived game object begins with a vtable pointer at offset 0,
# followed by `RTTIType RTTI` (1 byte, unsigned char) at offset 4.  RTTI's
# offset is alignment-independent and rock-solid -- the AOB scans rely on it.
#
# Coord (COORDINATE = uint32) and the IsActive/IsRecentlyCreated bitfield
# come right after RTTI, but their byte offsets depend on struct packing:
#   - Under /Zp1 (1-byte alignment, what RedAlert.vcxproj sets) the layout
#     is Coord=0x09, IsActive bitfield=0x11.
#   - Under default /Zp4 or /Zp8 alignment the int after the 1-byte RTTI
#     gets padded, giving Coord=0x0C, IsActive bitfield=0x14.
# Both layouts have been observed in different builds of the DLL, so we
# auto-detect at runtime (_detect_unit_layout) rather than guessing.  The
# constants below are only used as a last-resort fallback if detection fails.
UC_RTTI_OFF  = 0x04
UC_COORD_OFF = 0x0C
UC_FLAGS_OFF = 0x14

# CCPtr<HouseClass>::ID offset inside any TechnoClass-derived slot
# (Infantry / Unit / Building all share this via TechnoClass).  CCPtr<T>
# stores a single 32-bit int ID (CCPTR.H) -- the house's index in the Houses
# heap.  House count is bounded by HOUSE_MAX=21, so the value always fits in
# byte[0]; bytes [1..3] are always 0.  Empirically located for this build
# and re-validated at runtime; if validation fails, _detect_house_id_off
# rescans for a current offset.
INF_HOUSE_ID_OFF = 0x107

# IniName offset within a UnitTypeClass / InfantryTypeClass / BuildingTypeClass
# slot is auto-detected at runtime by anchoring on a known sentinel
# (b'4TNK\x00' for unit types, b'E1\x00' for infantry, b'ATEK\x00' for buildings).
# AbstractTypeClass (TYPE.H) declares IniName at +0x0C nominally, but exact
# byte position depends on packing of the parent classes, so we don't trust it.

# IniNames for first several UnitType indices (UDATA.CPP Init_Heap order = enum order).
# Used for AOB verification and CCPtr auto-detection cross-checks.
_UT_KNOWN = {
    0: '4TNK', 1: '3TNK', 2: '2TNK', 3: '1TNK',
    4: 'APC',  5: 'MNLY', 6: 'JEEP', 7: 'HARV',
    8: 'ARTY', 9: 'MRJ', 10: 'MGG', 11: 'MCV',
}

# Human-readable display names for unit IniNames (UDATA.CPP)
UNIT_DISPLAY_NAMES = {
    '4TNK': 'Mammoth Tank',
    '3TNK': 'Heavy Tank',
    '2TNK': 'Medium Tank',
    '1TNK': 'Light Tank',
    'APC':  'APC',
    'MNLY': 'Mine Layer',
    'JEEP': 'Ranger',
    'HARV': 'Ore Truck',
    'ARTY': 'Artillery',
    'MRJ':  'Radar Jammer',
    'MGG':  'Mobile Gap Gen',
    'MCV':  'MCV',
    'V2RL': 'V2 Rocket',
    'TRUK': 'Supply Truck',
}

# Human-readable display names for building IniNames (BDATA.CPP / DEFINES.H StructType enum)
BUILDING_DISPLAY_NAMES = {
    # Core structures
    'ATEK': 'Adv. Tech Center',   'IRON': 'Iron Curtain',
    'WEAP': 'Weapons Factory',    'PDOX': 'Chronosphere',
    'PBOX': 'Pillbox',            'HBOX': 'Camo Pillbox',
    'DOME': 'Radar Dome',         'GAP':  'Gap Generator',
    'GUN':  'Guard Tower',        'AGUN': 'AA Gun',
    'FTUR': 'Flame Tower',        'FACT': 'Construction Yard',
    'PROC': 'Ore Refinery',       'SILO': 'Ore Silo',
    'HPAD': 'Helipad',            'SAM':  'SAM Site',
    'AFLD': 'Airfield',           'POWR': 'Power Plant',
    'APWR': 'Adv. Power Plant',   'STEK': 'Soviet Tech Center',
    'HOSP': 'Hospital',           'BARR': 'Allied Barracks',
    'TENT': 'Soviet Barracks',    'KENN': 'Kennel',
    'FIX':  'Service Depot',      'BIO':  'Bio Research Lab',
    'MISS': 'Tech Bunker',        'SYRD': 'Naval Yard',
    'SPEN': 'Sub Pen',            'MSLO': 'Missile Silo',
    'FCOM': 'Forward Command',    'TSLA': 'Tesla Coil',
    # Fakes
    'WEAF': 'Fake Weapons Fac.',  'FACF': 'Fake Con. Yard',
    'SYRF': 'Fake Naval Yard',    'SPEF': 'Fake Sub Pen',
    'DOMF': 'Fake Radar Dome',
    # Walls
    'SBAG': 'Sandbag Wall',  'CYCL': 'Chain-link Fence',
    'BRIK': 'Concrete Wall', 'BARB': 'Barbed Wire',
    'WOOD': 'Wood Fence',    'FENC': 'Fence',
    # Mines / misc
    'MINV': 'AV Mine',  'MINP': 'AP Mine',
    'BARL': 'Barrel',   'BRL3': 'Barrel (x3)',
    # Ant missions
    'QUEE': 'Ant Queen', 'LAR1': 'Ant Larva', 'LAR2': 'Ant Larva',
}

# Human-readable display names for infantry IniNames (IDATA.CPP)
INFANTRY_DISPLAY_NAMES = {
    'E1':       'Rifle Soldier',
    'E2':       'Grenadier',
    'E3':       'Rocket Soldier',
    'E4':       'Flame Trooper',
    'E5':       'Chemical Warrior',
    'E6':       'Engineer',
    'E7':       'Tanya',
    'SPY':      'Spy',
    'THF':      'Thief',
    'MEDI':     'Medic',
    'GNRL':     'General',
    'DOG':      'Attack Dog',
    'C1':  'Civilian 1',  'C2':  'Civilian 2',  'C3':  'Civilian 3',
    'C4':  'Civilian 4',  'C5':  'Civilian 5',  'C6':  'Civilian 6',
    'C7':  'Civilian 7',  'C8':  'Civilian 8',  'C9':  'Civilian 9',
    'C10': 'Civilian 10',
    'EINSTEIN': 'Einstein',
    'DELPHI':   'Agent Delphi',
    'CHAN':      'Dr. Chan',
    'SHOK':     'Shock Trooper',
    'DESO':     'Desolator',
}

# Pre-seeded CCPtr<TypeClass>.ID offsets for the current RedAlert.dll build.
# Each entry maps (RTTI tag, slot stride in bytes) -> byte offset of the
# CCPtr<*TypeClass>::ID int field within a *Class slot.  Stride is part of
# the key so a future DLL with a different sizeof(*Class) will fall through
# to live detection instead of using a stale offset.
#   UnitClass     stride 587 -> Class.ID at 0x20C  (CCPtr<UnitTypeClass>)
#   InfantryClass stride 550 -> Class.ID at 0x1EC  (CCPtr<InfantryTypeClass>)
#   BuildingClass stride 436 -> Class.ID at 0x164  (CCPtr<BuildingTypeClass>)
# (Each *Class declares `CCPtr<*TypeClass> Class` as its first own field,
#  so the offset is essentially `sizeof(parent classes)`.)
_KNOWN_TYPE_ID_OFFS = {
    (RTTI_UNIT,     587): 0x20C,
    (RTTI_INFANTRY, 550): 0x1EC,
    (RTTI_BUILDING, 436): 0x164,
}

# Disk-backed cache for runtime-detected offsets, keyed identically.  The
# _KNOWN entries above are seeded in and treated as authoritative -- the
# cache loader will never overwrite them with stale disk data.  This lets
# us recover gracefully if .ra_reveal_offsets.json gets corrupted or stale.
_type_id_off_cache: dict = dict(_KNOWN_TYPE_ID_OFFS)

_CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            '.ra_reveal_offsets.json')


def _load_offset_cache():
    """Load previously-detected offsets from .ra_reveal_offsets.json.

    Entries already present in _KNOWN_TYPE_ID_OFFS are NOT overridden -- the
    in-source constants always win.  Disk entries only fill in offsets for
    (rtti, stride) pairs we haven't pre-seeded (e.g. after a DLL update)."""
    try:
        with open(_CACHE_PATH) as f:
            raw = json.load(f)
        for k, v in raw.get('type_id_offsets', {}).items():
            rtti, stride = k.split(',')
            key = (int(rtti), int(stride))
            if v is not None and key not in _KNOWN_TYPE_ID_OFFS:
                _type_id_off_cache[key] = int(v)
    except (FileNotFoundError, Exception):
        pass


def _save_offset_cache():
    """Persist high-confidence offsets to .ra_reveal_offsets.json so the
    next run can skip live detection.  Best-effort: silently swallows
    write errors (read-only directories etc.) -- detection still works."""
    try:
        raw = {'type_id_offsets': {
            f'{k[0]},{k[1]}': v for k, v in _type_id_off_cache.items()
        }}
        with open(_CACHE_PATH, 'w') as f:
            json.dump(raw, f, indent=2)
    except Exception:
        pass


_load_offset_cache()

# ---------------------------------------------------------------------------
# Windows API plumbing -- read-only attach to InstanceServerG.exe + RedAlert.dll.
# We deliberately do NOT request PROCESS_VM_WRITE so this tool cannot mutate
# game memory even if someone slips a WriteProcessMemory call in by mistake.
# ---------------------------------------------------------------------------
kernel32 = ctypes.windll.kernel32
PROCESS_VM_READ           = 0x0010
PROCESS_QUERY_INFORMATION = 0x0400
TH32CS_SNAPPROCESS        = 0x00000002
TH32CS_SNAPMODULE         = 0x00000008   # 64-bit modules on 64-bit Windows
TH32CS_SNAPMODULE32       = 0x00000010   # 32-bit modules on 64-bit Windows (we need both)
INVALID_HANDLE_VALUE      = ctypes.wintypes.HANDLE(-1).value
TARGET_EXE = "InstanceServerG.exe"
TARGET_DLL = "RedAlert.dll"


class PROCESSENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize",              ctypes.wintypes.DWORD),
        ("cntUsage",            ctypes.wintypes.DWORD),
        ("th32ProcessID",       ctypes.wintypes.DWORD),
        ("th32DefaultHeapID",   ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID",        ctypes.wintypes.DWORD),
        ("cntThreads",          ctypes.wintypes.DWORD),
        ("th32ParentProcessID", ctypes.wintypes.DWORD),
        ("pcPriClassBase",      ctypes.c_long),
        ("dwFlags",             ctypes.wintypes.DWORD),
        ("szExeFile",           ctypes.c_char * 260),
    ]


class MODULEENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize",       ctypes.wintypes.DWORD),
        ("th32ModuleID", ctypes.wintypes.DWORD),
        ("th32ProcessID",ctypes.wintypes.DWORD),
        ("GlblcntUsage", ctypes.wintypes.DWORD),
        ("ProccntUsage", ctypes.wintypes.DWORD),
        ("modBaseAddr",  ctypes.POINTER(ctypes.c_byte)),
        ("modBaseSize",  ctypes.wintypes.DWORD),
        ("hModule",      ctypes.wintypes.HMODULE),
        ("szModule",     ctypes.c_char * 256),
        ("szExePath",    ctypes.c_char * 260),
    ]


kernel32.CreateToolhelp32Snapshot.restype = ctypes.wintypes.HANDLE
kernel32.OpenProcess.restype = ctypes.wintypes.HANDLE
kernel32.CloseHandle.argtypes = (ctypes.wintypes.HANDLE,)
kernel32.Process32First.argtypes = kernel32.Process32Next.argtypes = (
    ctypes.wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32))
kernel32.Module32First.argtypes = kernel32.Module32Next.argtypes = (
    ctypes.wintypes.HANDLE, ctypes.POINTER(MODULEENTRY32))
kernel32.ReadProcessMemory.argtypes = (
    ctypes.wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
    ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t))


def _find_pid(name: str):
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == INVALID_HANDLE_VALUE:
        return None
    entry = PROCESSENTRY32()
    entry.dwSize = ctypes.sizeof(PROCESSENTRY32)
    pid = None
    if kernel32.Process32First(snap, ctypes.byref(entry)):
        while True:
            if entry.szExeFile.lower() == name.lower().encode():
                pid = entry.th32ProcessID
                break
            if not kernel32.Process32Next(snap, ctypes.byref(entry)):
                break
    kernel32.CloseHandle(snap)
    return pid


def wait_for_process(name: str, poll: float = 2.0) -> int:
    """Block until a process with the given exe name appears, then return its PID.
    The Remastered launcher spawns InstanceServerG.exe lazily, so we may need
    to wait for the user to actually start the game from the launcher menu."""
    print(f"[1] Waiting for '{name}' ...")
    while True:
        pid = _find_pid(name)
        if pid:
            print(f"    pid={pid}")
            return pid
        print(f"    not found -- retrying in {poll:.0f}s")
        time.sleep(poll)


def _find_module(pid: int, dll_name: str):
    snap = kernel32.CreateToolhelp32Snapshot(
        TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, pid)
    if snap == INVALID_HANDLE_VALUE:
        return None, None
    entry = MODULEENTRY32()
    entry.dwSize = ctypes.sizeof(MODULEENTRY32)
    result = None, None
    try:
        if kernel32.Module32First(snap, ctypes.byref(entry)):
            while True:
                if entry.szModule.lower() == dll_name.lower().encode():
                    base = ctypes.cast(entry.modBaseAddr, ctypes.c_void_p).value
                    result = base, entry.modBaseSize
                    break
                if not kernel32.Module32Next(snap, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snap)
    return result


def wait_for_module(pid: int, dll_name: str, poll: float = 2.0):
    """Block until RedAlert.dll is loaded into the host process.

    InstanceServerG.exe loads RedAlert.dll only when a mission/skirmish is
    actually starting -- not at process launch.  So this often waits for
    the user to click into a game from the menu."""
    print(f"[2] Waiting for '{dll_name}' (start a mission first) ...")
    while True:
        base, size = _find_module(pid, dll_name)
        if base:
            print(f"    base=0x{base:08X}  size={size//1024}KB")
            return base, size
        time.sleep(poll)


def open_process(pid: int, *, verbose: bool = True) -> int:
    """Open the target process for read-only memory access.

    Requests only PROCESS_VM_READ + PROCESS_QUERY_INFORMATION, never
    PROCESS_VM_WRITE -- guarantees the OS will refuse any accidental write."""
    if verbose:
        print(f"[3] Opening pid={pid} ...")
    h = kernel32.OpenProcess(PROCESS_VM_READ | PROCESS_QUERY_INFORMATION, False, pid)
    if not h:
        raise OSError(f"OpenProcess failed (err {kernel32.GetLastError()})")
    if verbose:
        print(f"    handle=0x{h:X}")
    return h


# ---------------------------------------------------------------------------
# Memory read helpers.  Every cross-process read in this script goes through
# rpm() so that a single point of failure (closed handle, page-protected
# region, freed slot) raises OSError -- callers handle it locally.
# ---------------------------------------------------------------------------

def rpm(h: int, addr: int, n: int) -> bytes:
    """ReadProcessMemory wrapper -- exact-length read or raise OSError."""
    buf = ctypes.create_string_buffer(n)
    nr = ctypes.c_size_t()
    ok = kernel32.ReadProcessMemory(h, ctypes.c_void_p(addr), buf, n, ctypes.byref(nr))
    if not ok or nr.value != n:
        raise OSError(f"RPM 0x{addr:X} n={n} err={kernel32.GetLastError()}")
    return bytes(buf)


def r32(h, a):
    """Read 4 bytes at `a` as an UNSIGNED 32-bit little-endian int."""
    return struct.unpack_from('<I', rpm(h, a, 4))[0]


def rs32(h, a):
    """Read 4 bytes at `a` as a SIGNED 32-bit little-endian int.
    Used for money/power fields that can legitimately go negative briefly."""
    return struct.unpack_from('<i', rpm(h, a, 4))[0]


class SessionUnavailable(RuntimeError):
    """The local DLL cannot currently confirm an active supported game."""


def _session_addresses(h, base, size):
    """Resolve Session.Type and GameActive from two PE32 exports.

    Read the loaded DLL's x86 code as data. The instruction forms below match
    the retail build and the corresponding guards in DLLInterface.cpp.
    An unfamiliar build must fail closed.
    """
    def read(rva, length):
        if not (0 <= rva <= size - length):
            raise ValueError("RVA outside DLL")
        return rpm(h, base + rva, length)

    dos = read(0, 64)
    pe = read(struct.unpack_from('<I', dos, 0x3C)[0], 128)
    if dos[:2] != b'MZ' or pe[:6] != b'PE\0\0\x4c\x01' or pe[24:26] != b'\x0b\x01':
        raise ValueError("expected a PE32 x86 DLL")
    export_rva, export_size = struct.unpack_from('<II', pe, 120)
    if not 40 <= export_size <= 0x10000:
        raise ValueError("invalid export directory")
    exports = read(export_rva, export_size)
    function_count, name_count, functions, names, ordinals = struct.unpack_from(
        '<5I', exports, 20)

    def table(rva, count, fmt):
        offset = rva - export_rva
        width = struct.calcsize(fmt)
        if not (0 <= offset <= len(exports) - count * width):
            raise ValueError("invalid export table")
        return struct.unpack_from(f'<{count}{fmt}', exports, offset)

    function_rvas = table(functions, function_count, 'I')
    name_rvas = table(names, name_count, 'I')
    name_ordinals = table(ordinals, name_count, 'H')
    wanted = {b'CNC_Set_Difficulty', b'CNC_Start_Mission_Timer'}
    code = {}
    for name_rva, ordinal in zip(name_rvas, name_ordinals):
        offset = name_rva - export_rva
        if not 0 <= offset < len(exports) or ordinal >= function_count:
            raise ValueError("invalid export name or ordinal")
        name = exports[offset:].split(b'\0', 1)[0]
        if name in wanted:
            code[name] = read(function_rvas[ordinal], 20)

    difficulty = code.get(b'CNC_Set_Difficulty', b'')
    timer = code.get(b'CNC_Start_Mission_Timer', b'')
    if (difficulty[:5] != b'\x55\x8b\xec\x83\x3d'
            or difficulty[9:14] != b'\x00\x75\x06\x5d\xe9'
            or difficulty[18:20] != b'\x5d\xc3'
            or timer[:8] != b'\x55\x8b\xec\x83\xec\x0c\x80\x3d'
            or timer[12:14] != b'\x00\x74'):
        raise ValueError("unrecognized session guards")
    session_type = struct.unpack_from('<I', difficulty, 5)[0]
    game_active = struct.unpack_from('<I', timer, 8)[0]
    if not (base <= session_type <= base + size - 4 and base <= game_active < base + size):
        raise ValueError("session globals outside DLL")
    return session_type, game_active


def _require_local_session(h, addresses):
    session_type, game_active = addresses
    try:
        mode = r32(h, session_type)
        # The local server DLL also uses GAME_GLYPHX_MULTIPLAYER for skirmish.
        if mode not in (0, 5, 8):  # GameType values in SESSION.H
            raise SessionUnavailable("The DLL session is outside supported game modes.")
        if rpm(h, game_active, 1) != b'\x01':
            raise SessionUnavailable("Waiting for an active campaign or skirmish.")
    except OSError as exc:
        raise SessionUnavailable("The local game session is unavailable.") from exc


def _checked_session(h, base, size):
    try:
        return _session_addresses(h, base, size)
    except (OSError, ValueError) as exc:
        raise SessionUnavailable("Cannot verify the session for this RedAlert.dll.") from exc


# ---------------------------------------------------------------------------
# Heap discovery -- AOB / structural scans, NEVER hardcoded RVAs.
#
# Every heap-finder below has the same shape: scan the DLL image in 64 KB
# chunks, treat every 4-byte-aligned offset as a candidate TFixedIHeapClass
# header, and verify by reading expected sentinel data through the candidate
# Buffer pointer.  Patterns differ only in the size/count bounds and the
# sentinel check (slot name, RTTI tag, etc.).
# ---------------------------------------------------------------------------

def _aob_find_houses(h: int, dll_base: int, dll_size: int):
    """Locate the global TFixedIHeapClass<HouseClass> Houses inside RedAlert.dll.

    Structural fingerprint (offsets relative to the heap header start):
      +08  int Size         -- sizeof(HouseClass), expected 4000..50000
      +0C  int TotalCount   -- HOUSE_MAX = 21 (exact match, very discriminating)
      +10  int ActiveCount  -- 1..21
      +14  void* Buffer     -- non-NULL, plausible userspace pointer

    The TotalCount==21 hit alone is rare enough in a DLL image to be near-unique,
    but we still verify by walking the Buffer and reading H_INI_NAME from each
    slot -- a real Houses buffer will have at least one printable ASCII name.

    Note: we do NOT require name_count == ActiveCount, because freed slots
    retain their old IniName bytes after MPlayer_Defeated(), so name_count
    >= ActiveCount is normal.

    Returns (rva, slot_size, buf_ptr) or (None, None, None) if not found
    (mission not yet loaded, DLL paged out, etc.).
    """
    CHUNK = 0x10000
    for chunk_off in range(0, dll_size, CHUNK):
        read_size = min(CHUNK + 28, dll_size - chunk_off)
        if read_size < 28:
            break
        try:
            data = rpm(h, dll_base + chunk_off, read_size)
        except OSError:
            continue
        for i in range(0, len(data) - 24, 4):
            if struct.unpack_from('<I', data, i + HEAP_OFF_TOTAL)[0] != 21:
                continue
            slot_size = struct.unpack_from('<I', data, i + HEAP_OFF_SIZE)[0]
            if not (4000 < slot_size < 50000):
                continue
            active = struct.unpack_from('<I', data, i + HEAP_OFF_ACTIVE)[0]
            if not (1 <= active <= 21):
                continue
            buf_ptr = struct.unpack_from('<I', data, i + HEAP_OFF_BUFFER)[0]
            if buf_ptr < 0x10000:
                continue
            # Verify: at least 1 slot has a printable ASCII IniName.
            # We do NOT require name_count == active because ActiveCount tracks
            # currently-allocated slots, while freed slots retain their old names
            # in memory — so name_count >= active is normal.
            # The structural filter (TotalCount=21, slot_size, buf_ptr) is already
            # unique to the Houses heap; the name check just confirms buf_ptr is valid.
            name_count = 0
            for s in range(21):
                try:
                    raw = rpm(h, buf_ptr + s * slot_size + H_INI_NAME, 12)
                except OSError:
                    continue
                name_b = raw.split(b'\x00')[0]
                if name_b and all(32 <= b <= 126 for b in name_b):
                    name_count += 1
            if name_count >= 1:
                return chunk_off + i, slot_size, buf_ptr
    return None, None, None


def _iter_buffer_houses(h: int, buf_ptr: int, slot_size: int):
    """Walk all 21 slots of the Houses heap buffer and yield each populated one.

    Yields one tuple per slot whose IniName is non-empty printable ASCII:
      (slot_addr, name, tiberium, credits, capacity, units, bldgs, inf, vsl, air)

    Tuple field semantics follow the source (HOUSE.H field names):
      - `tiberium`  = HouseClass.Tiberium  -- ore stored in silos.  Spent FIRST
                      by HouseClass::Spend_Money().
      - `credits`   = HouseClass.Credits   -- liquid cash reserve.  Spent SECOND.
      - Sum tiberium + credits == HouseClass::Available_Money() (HOUSE.CPP:1923).
      - `capacity`  = HouseClass.Capacity  -- silo storage cap.  When
                      tiberium >= capacity, the silo is full and further
                      Harvested() calls discard the excess.
      - "Ghost" slots from a previous mission may pass the ASCII filter but
        have all-zero stats -- caller is responsible for filtering those out
        if they want only currently-active houses.
    """
    for i in range(21):          # HOUSE_MAX
        slot_addr = buf_ptr + i * slot_size
        try:
            raw = rpm(h, slot_addr + H_INI_NAME, 12)
        except OSError:
            continue
        name_b = raw.split(b'\x00')[0]
        if not name_b or not all(32 <= b <= 126 for b in name_b):
            continue
        try:
            name     = name_b.decode('ascii')
            tiberium = rs32(h, slot_addr + H_TIBERIUM)
            credits  = rs32(h, slot_addr + H_CREDITS)
            capacity = rs32(h, slot_addr + H_CAPACITY)
            units    = r32(h,  slot_addr + H_CUR_UNITS)
            bldgs    = r32(h,  slot_addr + H_CUR_BUILDINGS)
            inf      = r32(h,  slot_addr + H_CUR_INFANTRY)
            vsl      = r32(h,  slot_addr + H_CUR_VESSELS)
            air      = r32(h,  slot_addr + H_CUR_AIRCRAFT)
        except OSError:
            continue
        yield slot_addr, name, tiberium, credits, capacity, units, bldgs, inf, vsl, air


def _aob_detect_flags_and_player(h: int, houses: list):
    """Locate the HouseClass `IsActive:1 / IsHuman:1 / ...` bitfield and the
    local player's slot in one pass.

    The bitfield lives somewhere in HouseClass past the BScan/UScan blocks,
    but exact byte position depends on packing of preceding fields.  Strategy:
    try every 4-byte-aligned offset in [0x40, 0x140) and accept the one where
    EVERY live slot has bit 0 (IsActive) set AND EXACTLY ONE slot has bit 1
    (IsHuman) set.  That uniquely-IsHuman slot is the local human player.

    This labels houses after the separate DLL session-mode check.

    Returns (flag_off, player_ptr) or (None, None) on failure.
    """
    slot_addrs = [row[0] for row in houses]
    if len(slot_addrs) < 2:
        return None, None
    for off in range(0x40, 0x140, 4):
        human_addr = None
        valid = True
        for addr in slot_addrs:
            try:
                flags = r32(h, addr + off)
            except OSError:
                valid = False
                break
            if not (flags & 1):       # IsActive must be 1
                valid = False
                break
            if (flags >> 1) & 1:      # IsHuman
                if human_addr is not None:   # more than one → not skirmish
                    valid = False
                    break
                human_addr = addr
        if valid and human_addr is not None:
            return off, human_addr
    return None, None


# ---------------------------------------------------------------------------
# Object-heap discovery and per-slot iteration.
#
# Once the *Types heap is located (via b'4TNK', b'E1', b'ATEK' sentinels in
# slot 0) we know the canonical IniName offset and the (rtti, stride) pair
# for slot inspection.  The Unit/Infantry/Building live-heaps are then
# found by structural scan + RTTI-tag verification.
# ---------------------------------------------------------------------------

def _read_ini_name(h: int, addr: int):
    """Read a null-terminated ASCII IniName from `addr` (up to 24 bytes).

    Returns the decoded string, or None if the bytes aren't printable ASCII
    or the read fails.  Used both for slot identification (is this slot's
    type pointer pointing into a real *Types entry?) and for display."""
    try:
        raw = rpm(h, addr, 24)
    except OSError:
        return None
    b = raw.split(b'\x00')[0]
    if b and all(32 <= c <= 126 for c in b):
        return b.decode('ascii')
    return None




def _aob_find_infantry_types(h: int, dll_base: int, dll_size: int):
    """
    AOB scan for the InfantryTypes TFixedIHeapClass<InfantryTypeClass>.
    Sentinels: slot[0]='E1' (INFANTRY_E1), slot[2]='E3' (INFANTRY_E3).
    Returns (rva, inf_type_count, it_stride, buf_ptr, ini_off) or (None,)*5.
    """
    CHUNK = 0x10000
    for chunk_off in range(0, dll_size, CHUNK):
        read_size = min(CHUNK + 28, dll_size - chunk_off)
        if read_size < 28:
            break
        try:
            data = rpm(h, dll_base + chunk_off, read_size)
        except OSError:
            continue
        for i in range(0, len(data) - 24, 4):
            total = struct.unpack_from('<I', data, i + HEAP_OFF_TOTAL)[0]
            if not (10 <= total <= 40):
                continue
            slot_size = struct.unpack_from('<I', data, i + HEAP_OFF_SIZE)[0]
            if not (150 <= slot_size <= 1000):
                continue
            active = struct.unpack_from('<I', data, i + HEAP_OFF_ACTIVE)[0]
            if not (1 <= active <= total):
                continue
            buf_ptr = struct.unpack_from('<I', data, i + HEAP_OFF_BUFFER)[0]
            if buf_ptr < 0x10000:
                continue
            try:
                slot0 = rpm(h, buf_ptr, 64)
            except OSError:
                continue
            ini_off = None
            for o in range(60):
                if slot0[o:o+3] == b'E1\x00':
                    ini_off = o
                    break
            if ini_off is None:
                continue
            if _read_ini_name(h, buf_ptr + slot_size * 2 + ini_off) != 'E3':
                continue
            return chunk_off + i, total, slot_size, buf_ptr, ini_off
    return None, None, None, None, None


def _aob_find_building_types(h: int, dll_base: int, dll_size: int):
    """
    AOB scan for the BuildingTypes TFixedIHeapClass<BuildingTypeClass>.
    Sentinels: slot[0]='ATEK' (STRUCT_ADVANCED_TECH=0), slot[2]='WEAP' (STRUCT_WEAP=2).
    Returns (rva, btype_count, bt_stride, buf_ptr, ini_off) or (None,)*5.
    """
    CHUNK = 0x10000
    for chunk_off in range(0, dll_size, CHUNK):
        read_size = min(CHUNK + 28, dll_size - chunk_off)
        if read_size < 28:
            break
        try:
            data = rpm(h, dll_base + chunk_off, read_size)
        except OSError:
            continue
        for i in range(0, len(data) - 24, 4):
            total = struct.unpack_from('<I', data, i + HEAP_OFF_TOTAL)[0]
            if not (60 <= total <= 150):
                continue
            slot_size = struct.unpack_from('<I', data, i + HEAP_OFF_SIZE)[0]
            if not (200 <= slot_size <= 20000):
                continue
            active = struct.unpack_from('<I', data, i + HEAP_OFF_ACTIVE)[0]
            if not (1 <= active <= total):
                continue
            buf_ptr = struct.unpack_from('<I', data, i + HEAP_OFF_BUFFER)[0]
            if buf_ptr < 0x10000:
                continue
            try:
                slot0 = rpm(h, buf_ptr, 80)
            except OSError:
                continue
            ini_off = None
            for o in range(76):
                if slot0[o:o+5] == b'ATEK\x00':
                    ini_off = o
                    break
            if ini_off is None:
                continue
            if _read_ini_name(h, buf_ptr + slot_size * 2 + ini_off) != 'WEAP':
                continue
            return chunk_off + i, total, slot_size, buf_ptr, ini_off
    return None, None, None, None, None


def _aob_find_infantry(h: int, dll_base: int, dll_size: int):
    """Locate TFixedIHeapClass<InfantryClass> Infantry inside RedAlert.dll.

    Unlike the *Types heaps we cannot pin this with a slot-0 sentinel (the
    Infantry heap is sparse and the lowest-index slot may be empty).
    Instead we:

      1. Enumerate ALL candidates with a plausible-looking header
         (50<=TotalCount<=2000, 300<=Size<=8000, valid Buffer pointer).
      2. For each candidate, do a one-shot bulk read of `total*slot_size`
         bytes and count slots whose first byte after the vtable equals
         RTTI_INFANTRY (13).
      3. Return the candidate with the highest RTTI count.

    Why "highest count" rather than "first match": there can be stale or
    embryonic heap structures elsewhere in BSS that pass the structural
    filter with ActiveCount > 0; the real Infantry heap is the one with
    the most RTTI_INFANTRY tags physically present in its buffer.

    Pre-game / zero-active state: if no candidate has any RTTI hits we
    fall back to the first zero-active candidate so the caller still gets
    something to display ("No active infantry found.").

    Returns (rva, slot_size, buf_ptr, total, rtti_count) or (None,)*5.
    `rtti_count` is the empirical RTTI hit count, NOT the header's
    ActiveCount -- they should agree but headers can lag during transitions.
    """
    best = None      # (rtti_count, rva, slot_size, buf_ptr, total)
    fallback = None  # zero-active heap, kept for pre-game state
    CHUNK = 0x10000
    for chunk_off in range(0, dll_size, CHUNK):
        read_size = min(CHUNK + 28, dll_size - chunk_off)
        if read_size < 28:
            break
        try:
            data = rpm(h, dll_base + chunk_off, read_size)
        except OSError:
            continue
        for i in range(0, len(data) - 24, 4):
            total = struct.unpack_from('<I', data, i + HEAP_OFF_TOTAL)[0]
            if not (50 <= total <= 2000):
                continue
            slot_size = struct.unpack_from('<I', data, i + HEAP_OFF_SIZE)[0]
            if not (300 <= slot_size <= 8000):
                continue
            active = struct.unpack_from('<I', data, i + HEAP_OFF_ACTIVE)[0]
            if not (0 <= active <= total):
                continue
            buf_ptr = struct.unpack_from('<I', data, i + HEAP_OFF_BUFFER)[0]
            if buf_ptr < 0x10000:
                continue
            if active == 0:
                if fallback is None:
                    fallback = (chunk_off + i, slot_size, buf_ptr, total, 0)
                continue
            # Quick check: any of the first (active+5) slots has RTTI_INFANTRY?
            quick = False
            for s in range(min(active + 5, total)):
                try:
                    if rpm(h, buf_ptr + s * slot_size + UC_RTTI_OFF, 1)[0] == RTTI_INFANTRY:
                        quick = True
                        break
                except OSError:
                    break
            if not quick:
                continue
            # Full-buffer RTTI count (one bulk read, avoids N round-trips)
            n_check = min(total, 2000)
            try:
                buf_data = rpm(h, buf_ptr, n_check * slot_size)
                rtti_count = sum(
                    1 for s in range(n_check)
                    if buf_data[s * slot_size + UC_RTTI_OFF] == RTTI_INFANTRY
                )
            except OSError:
                rtti_count = 1  # at least the quick hit was real
            if best is None or rtti_count > best[0]:
                best = (rtti_count, chunk_off + i, slot_size, buf_ptr, total)
    if best is None:
        return fallback if fallback else (None, None, None, None, None)
    rtti_count, rva, slot_size, buf_ptr, total = best
    return rva, slot_size, buf_ptr, total, rtti_count


def _aob_find_buildings(h: int, dll_base: int, dll_size: int):
    """Locate TFixedIHeapClass<BuildingClass> Buildings inside RedAlert.dll.

    Same "pick the candidate with the most RTTI tags" strategy as
    _aob_find_infantry above -- see that function's docstring for rationale.
    Looks for RTTI_BUILDING (5) instead of RTTI_INFANTRY.

    Returns (rva, slot_size, buf_ptr, total, rtti_count) or (None,)*5.
    """
    best, best_count = None, -1
    CHUNK = 0x10000
    for chunk_off in range(0, dll_size, CHUNK):
        read_size = min(CHUNK + 28, dll_size - chunk_off)
        if read_size < 28:
            break
        try:
            data = rpm(h, dll_base + chunk_off, read_size)
        except OSError:
            continue
        for i in range(0, len(data) - 24, 4):
            total = struct.unpack_from('<I', data, i + HEAP_OFF_TOTAL)[0]
            if not (50 <= total <= 2000):
                continue
            slot_size = struct.unpack_from('<I', data, i + HEAP_OFF_SIZE)[0]
            if not (200 <= slot_size <= 5000):
                continue
            active = struct.unpack_from('<I', data, i + HEAP_OFF_ACTIVE)[0]
            if not (1 <= active <= total):
                continue
            buf_ptr = struct.unpack_from('<I', data, i + HEAP_OFF_BUFFER)[0]
            if buf_ptr < 0x10000:
                continue
            quick = False
            for s in range(min(active + 3, total)):
                try:
                    if rpm(h, buf_ptr + s * slot_size + UC_RTTI_OFF, 1)[0] == RTTI_BUILDING:
                        quick = True
                        break
                except OSError:
                    break
            if not quick:
                continue
            n_check = min(total, 2000)
            try:
                buf_data = rpm(h, buf_ptr, n_check * slot_size)
                count = sum(
                    1 for s in range(min(n_check, len(buf_data) // slot_size))
                    if buf_data[s * slot_size + UC_RTTI_OFF] == RTTI_BUILDING
                )
            except OSError:
                count = 1
            if count > best_count:
                best_count = count
                best = (chunk_off + i, slot_size, buf_ptr, total, count)
    return best if best is not None else (None, None, None, None, None)


def _aob_find_unit_types(h: int, dll_base: int, dll_size: int):
    """Locate TFixedIHeapClass<UnitTypeClass> UnitTypes inside RedAlert.dll.

    Sentinels (defined by UDATA.CPP Init_Heap declaration order):
        slot[0].IniName == "4TNK"   (UNIT_HTANK,  Mammoth tank)
        slot[1].IniName == "3TNK"   (UNIT_MTANK,  Heavy tank)
    Both must match -- two-slot cross-check rules out coincidental sentinel
    bytes inside string-table sections of the DLL.

    Also yields the runtime-discovered IniName offset inside each slot, which
    is then used to look up display names for every unit shown by the tool.

    Returns (rva, unit_type_count, ut_stride, buf_ptr, ini_off) or (None,)*5.
    """
    CHUNK = 0x10000
    for chunk_off in range(0, dll_size, CHUNK):
        read_size = min(CHUNK + 28, dll_size - chunk_off)
        if read_size < 28:
            break
        try:
            data = rpm(h, dll_base + chunk_off, read_size)
        except OSError:
            continue
        for i in range(0, len(data) - 24, 4):
            total = struct.unpack_from('<I', data, i + HEAP_OFF_TOTAL)[0]
            if not (10 <= total <= 40):
                continue
            slot_size = struct.unpack_from('<I', data, i + HEAP_OFF_SIZE)[0]
            if not (150 <= slot_size <= 2000):
                continue
            active = struct.unpack_from('<I', data, i + HEAP_OFF_ACTIVE)[0]
            if not (1 <= active <= total):
                continue
            buf_ptr = struct.unpack_from('<I', data, i + HEAP_OFF_BUFFER)[0]
            if buf_ptr < 0x10000:
                continue
            try:
                slot0 = rpm(h, buf_ptr, 64)
            except OSError:
                continue
            ini_off = None
            for o in range(60):
                if slot0[o:o+5] == b'4TNK\x00':
                    ini_off = o
                    break
            if ini_off is None:
                continue
            if _read_ini_name(h, buf_ptr + slot_size + ini_off) != '3TNK':
                continue
            return chunk_off + i, total, slot_size, buf_ptr, ini_off
    return None, None, None, None, None


def _aob_find_units(h: int, dll_base: int, dll_size: int):
    """Locate TFixedIHeapClass<UnitClass> Units inside RedAlert.dll.

    Same strategy as _aob_find_infantry but looking for RTTI_UNIT (28).
    `UnitClass` covers ground vehicles (tanks/jeeps/harvesters/MCV/...);
    aircraft and vessels are separate heaps not yet handled by this tool.

    Returns (rva, slot_size, buf_ptr, total, rtti_count) or (None,)*5.
    rtti_count == 0 is legitimate -- happens pre-game and briefly after
    deploying the MCV before the first harvester spawns.  Caller should
    treat 0 as "no vehicles yet", not as a heap-not-found error.
    """
    best, best_count = None, -1
    fallback = None  # zero-active heap kept for pre-game / between-deploy state
    CHUNK = 0x10000
    for chunk_off in range(0, dll_size, CHUNK):
        read_size = min(CHUNK + 28, dll_size - chunk_off)
        if read_size < 28:
            break
        try:
            data = rpm(h, dll_base + chunk_off, read_size)
        except OSError:
            continue
        for i in range(0, len(data) - 24, 4):
            total = struct.unpack_from('<I', data, i + HEAP_OFF_TOTAL)[0]
            if not (50 <= total <= 2000):
                continue
            slot_size = struct.unpack_from('<I', data, i + HEAP_OFF_SIZE)[0]
            if not (200 <= slot_size <= 5000):
                continue
            active = struct.unpack_from('<I', data, i + HEAP_OFF_ACTIVE)[0]
            if not (0 <= active <= total):
                continue
            buf_ptr = struct.unpack_from('<I', data, i + HEAP_OFF_BUFFER)[0]
            if buf_ptr < 0x10000:
                continue
            if active == 0:
                if fallback is None:
                    fallback = (chunk_off + i, slot_size, buf_ptr, total, 0)
                continue
            quick = False
            for s in range(min(active + 3, total)):
                try:
                    if rpm(h, buf_ptr + s * slot_size + UC_RTTI_OFF, 1)[0] == RTTI_UNIT:
                        quick = True
                        break
                except OSError:
                    break
            if not quick:
                continue
            n_check = min(total, 2000)
            try:
                buf_data = rpm(h, buf_ptr, n_check * slot_size)
                count = sum(
                    1 for s in range(min(n_check, len(buf_data) // slot_size))
                    if buf_data[s * slot_size + UC_RTTI_OFF] == RTTI_UNIT
                )
            except OSError:
                count = 1
            if count > best_count:
                best_count = count
                best = (chunk_off + i, slot_size, buf_ptr, total, count)
    if best is None:
        return fallback if fallback else (None, None, None, None, None)
    return best


def _flags_bit0(h: int, addr: int) -> bool:
    try:
        return bool(r32(h, addr) & 1)
    except OSError:
        return False


def _all_valid_cells(h: int, slot_addrs, coord_off: int) -> bool:
    """True iff every slot decodes to a plausible map cell at `coord_off`.

    Used as the inner predicate of _detect_unit_layout to validate a
    candidate Coord byte offset.  Definition of "plausible":
      - coord == 0xFFFFFFFF (COORDINATE_NONE -- AbstractClass ctor's default,
        meaning the object is currently InLimbo / inside a transport)
        -> skip, don't count against the candidate
      - coord == 0 (uninitialised slot) -> reject the candidate immediately
      - decoded cell (cx, cy) must be inside the 1..126 inclusive range
        (RA maps are 128x128 with border cells reserved) -> reject otherwise
    Requires at least one slot in the valid (non-Limbo) bucket -- a layout
    where every slot is InLimbo is treated as inconclusive."""
    good = 0
    for sa in slot_addrs:
        try:
            coord = r32(h, sa + coord_off)
            if coord == 0xFFFFFFFF:  # InLimbo: unit alive but not on map — skip
                continue
            if coord == 0:
                return False
            cx = (coord & 0xFFFF) >> 8
            cy = coord >> 24
            if not (1 <= cx <= 126 and 1 <= cy <= 126):
                return False
            good += 1
        except OSError:
            return False
    return good > 0


def _detect_unit_layout(h: int, buf_ptr: int, slot_size: int,
                        total: int, expected_active: int,
                        rtti_value: int = RTTI_UNIT):
    """Auto-detect Coord and IsActive-bitfield offsets inside a *Class slot.

    AbstractClass declares its layout as:
        vtable ptr  | RTTIType RTTI | int ID | COORDINATE Coord | int Height
        | unsigned IsActive:1 ...
    Byte positions of Coord and the IsActive bitfield depend on struct
    packing (see comment near UC_COORD_OFF / UC_FLAGS_OFF up top).  Two
    layouts have been observed in real DLL builds:
        Coord=0x09, flags=0x11   -- under /Zp1 (1-byte alignment)
        Coord=0x0C, flags=0x14   -- under default int alignment
    Both are tried before any blind scan.

    Detection strategy, in order:
      1. Try each of the two known (coord, flags) pairs.  A pair is accepted
         when filtering by bit-0 of `flags` produces a set of slots whose
         Coord bytes all decode to valid map cells (or InLimbo).
      2. If RTTI count <= expected_active (heap has no stale slots) try a
         range of Coord offsets *without* the flags filter -- this rescues
         the case where the IsActive layout is unfamiliar but coords are
         well-behaved.
      3. Fall back to a blind scan of flags offsets >= 0x11 (anything less
         is structurally impossible given AbstractClass field order).

    Returns (coord_off, flags_off).  flags_off=None means "no reliable
    IsActive bit found; treat every RTTI-matching slot as active".
    Either may be None on total failure.
    """
    # Collect every slot in this heap whose first post-vtable byte matches
    # rtti_value -- these are the only slots that could legitimately encode
    # an active object of this type.
    rtti_slots = []
    for s in range(min(total, 2000)):
        try:
            if rpm(h, buf_ptr + s * slot_size + UC_RTTI_OFF, 1)[0] == rtti_value:
                rtti_slots.append(buf_ptr + s * slot_size)
        except OSError:
            continue
    if not rtti_slots:
        return None, None

    # Pass 1: try the two known (coord_off, flags_off) pairs first.  Starting
    # the flags scan at offset 0x08 (Pass 3) risks landing on misaligned Coord
    # bytes whose low byte coincidentally has bit 0 set -- a near-miss that
    # passes the bit-count check but blows up cell decoding.  Trying the
    # known-good pairs up front sidesteps that.
    for coord_c, flags_c in ((0x09, 0x11), (0x0C, 0x14)):
        active = [sa for sa in rtti_slots if _flags_bit0(h, sa + flags_c)]
        # Accept: at least one active slot, at most all RTTI-tagged slots
        # (the heap's ActiveCount can lag; InLimbo slots also count as active).
        if 1 <= len(active) <= max(expected_active, len(rtti_slots)) and _all_valid_cells(h, active, coord_c):
            return coord_c, flags_c

    # Pass 2: every RTTI slot looks alive (no ghosts) -- try coord offsets
    # alone, no flags filtering needed.  Order of candidates favours the
    # two known layouts first, then a handful of plausible alternatives.
    if len(rtti_slots) <= expected_active:
        for coord_c in (0x09, 0x0C, 0x08, 0x0D, 0x11, 0x14, 0x15, 0x18, 0x1C):
            if _all_valid_cells(h, rtti_slots, coord_c):
                return coord_c, None
        return None, None

    # Pass 3: there ARE stale slots but neither known layout matched.
    # Blind-scan for flags_off starting at 0x11 (minimum structurally
    # possible offset given AbstractClass field ordering).
    for fo in range(0x11, 0x40):
        active = [sa for sa in rtti_slots if _flags_bit0(h, sa + fo)]
        if not (1 <= len(active) <= max(expected_active, len(rtti_slots))):
            continue
        for coord_c in (0x09, 0x0C, 0x08, 0x0D, 0x11, 0x14, 0x15, 0x18, 0x1C):
            if _all_valid_cells(h, active, coord_c):
                return coord_c, fo
        break  # plausible flags_off found but no Coord matches -- give up

    return None, None


def _iter_active_unit_slots(h: int, buf_ptr: int, slot_size: int, total: int,
                            coord_off: int, flags_off,
                            rtti_value: int = RTTI_UNIT):
    """Yield (slot_addr, coord) for every active object in a unit heap.

    Filtering rules:
      - slot's RTTI byte must match rtti_value (rules out free / repurposed slots)
      - if flags_off is provided, bit 0 (IsActive) must be 1
      - coord == 0xFFFFFFFF (COORDINATE_NONE): the object is InLimbo --
        alive but currently inside a transport, or a building waiting to
        be placed.  These ARE yielded so callers can count and display
        them with an "InLimbo" marker.
      - coord == 0 (literally uninitialised): treated as a dead slot and
        skipped.  Genuine map coord (0, 0) would still be skipped, but
        that's the top-left border cell and not a legal unit position.

    flags_off=None means the auto-detector couldn't find an IsActive
    bitfield; in that case every RTTI-matching slot is treated as active.
    """
    for i in range(min(total, 2000)):
        slot_addr = buf_ptr + i * slot_size
        try:
            if rpm(h, slot_addr + UC_RTTI_OFF, 1)[0] != rtti_value:
                continue
            if flags_off is not None:
                if not (r32(h, slot_addr + flags_off) & 1):
                    continue
            coord = r32(h, slot_addr + coord_off)
            if coord == 0:
                continue  # uninitialised / dead slot
        except OSError:
            continue
        yield slot_addr, coord


def _detect_type_id_offset(h: int, buf_ptr: int, slot_size: int,
                           ut_buf_ptr: int, ut_stride: int,
                           unit_type_count: int, ini_off: int,
                           total: int, coord_off: int, flags_off,
                           rtti_value: int = RTTI_UNIT):
    """Auto-detect the byte offset of CCPtr<*TypeClass>::ID within a *Class slot.

    Each *Class declares `CCPtr<*TypeClass> Class` (CCPTR.H) as its first
    own field after all base-class data.  CCPtr<T> is essentially a
    serialisation-friendly handle: it stores just `int ID`, the index of
    the type in the corresponding *Types heap.

    The correct offset will satisfy ALL of these for EVERY active object:
      1. The 4-byte int there is in [0, unit_type_count).
      2. Indexing UnitTypes by that int yields a readable ASCII IniName.

    Cross-checking against multiple live slots discriminates the real
    Class.ID field from other small-int neighbours that might
    coincidentally pass for a single slot -- MissionType enums and
    CCPtr<TriggerClass> are the usual false positives, and the latter is
    nearly always -1 (no trigger) and so filtered by the `>= 0` check.

    Returns (best_off, best_variety).  `best_variety` is the number of
    distinct type IDs observed at that offset -- higher = more confident.
    A variety of 1 (all units same type) is suspicious; >=2 is high confidence.
    """
    active = list(_iter_active_unit_slots(h, buf_ptr, slot_size, total, coord_off, flags_off, rtti_value))
    if not active:
        return None, 0

    # Build the full set of valid IniNames from the UnitTypes buffer.
    valid_names = set()
    for uid in range(unit_type_count):
        n = _read_ini_name(h, ut_buf_ptr + ut_stride * uid + ini_off)
        if n:
            valid_names.add(n)

    # Use up to 20 units for the scan; favour having at least 2 distinct types
    # so that a single coincidental int value can't satisfy all checks.
    sample = active[:20]

    best_off, best_variety = None, 0
    for off in range(0x40, min(0x800, slot_size - 3), 4):
        ids_seen = set()
        ok = True
        for slot_addr, _ in sample:
            try:
                tid = struct.unpack_from('<i', rpm(h, slot_addr + off, 4))[0]
            except OSError:
                ok = False
                break
            if not (0 <= tid < unit_type_count):
                ok = False
                break
            name = _read_ini_name(h, ut_buf_ptr + ut_stride * tid + ini_off)
            if name not in valid_names:
                ok = False
                break
            ids_seen.add(tid)
        if not ok:
            continue
        if len(ids_seen) > best_variety:
            best_variety = len(ids_seen)
            best_off = off

    return best_off, best_variety


def _validate_type_id_off(h: int, buf_ptr: int, slot_size: int,
                           total: int, coord_off: int, flags_off,
                           ut_buf_ptr: int, ut_stride: int,
                           unit_type_count: int, ini_off: int,
                           off: int, rtti_value: int = RTTI_UNIT) -> bool:
    """Return True iff every active slot has a valid type index at offset `off`."""
    active = list(_iter_active_unit_slots(
        h, buf_ptr, slot_size, total, coord_off, flags_off, rtti_value))
    if not active:
        return False
    for slot_addr, _ in active:
        try:
            tid = struct.unpack_from('<i', rpm(h, slot_addr + off, 4))[0]
        except OSError:
            return False
        if not (0 <= tid < unit_type_count):
            return False
        if _read_ini_name(h, ut_buf_ptr + ut_stride * tid + ini_off) is None:
            return False
    return True


def _coord_to_cell(coord: int):
    """Decode a 32-bit COORDINATE into (cell_x, cell_y).

    Per CLAUDE.md and the engine's lepton/cell macros:
      - 1 lepton = 1/256th of a pixel; 1 cell = 256 leptons wide.
      - COORDINATE packs: low 16 bits = X lepton, high 16 bits = Y lepton.
      - cell_x = (X lepton) >> 8 = ((coord & 0xFFFF) >> 8)
      - cell_y = (Y lepton) >> 8 = (coord >> 16) >> 8 = (coord >> 24)
        (RA maps top out at 128 cells, so Y lepton fits in <15 bits and the
        bit-31 sign concern doesn't arise.)"""
    return (coord & 0xFFFF) >> 8, coord >> 24


class EngineHeapSnapshotReader:
    """Diagnostic snapshots of allocated engine objects, never a life/death oracle.

    HEAP.H/HEAP.CPP maintain an ActivePointers vector separately from the slot
    bytes. A freed slot can retain its RTTI, coordinates and health; membership
    in this vector is stronger evidence of allocation than scanning those bytes.
    Allocated objects can still be dying or in limbo. Slot IDs are reused.

    Discovery requires a nonempty, uniquely identified heap for each category.
    An initially empty/unknown heap or an inconsistent read is unavailable,
    with objects=None, rather than a false empty roster. A discovered heap may
    subsequently return a validated empty list. Construct a new reader after a
    process/mission change. This class neither attaches nor waits for a game.

    read_memory(addr, size) may be supplied for deterministic offline checks.
    """

    CATEGORIES = {RTTI_UNIT: 'unit', RTTI_INFANTRY: 'inf', RTTI_BUILDING: 'bldg'}
    HEADER_BYTES = 128

    def __init__(self, h, dll_base, dll_size, read_memory=None):
        self.h, self.dll_base, self.dll_size = h, dll_base, dll_size
        self._read_memory = read_memory or (lambda addr, size: rpm(h, addr, size))
        self._heaps = None
        self._discovery_errors = {}

    def _read(self, addr, size):
        data = self._read_memory(addr, size)
        if len(data) != size:
            raise OSError(f'short read at 0x{addr:X}: {len(data)}/{size}')
        return data

    def _in_dll(self, addr):
        return self.dll_base <= addr < self.dll_base + self.dll_size

    def _fixed_header(self, raw):
        vtable, flags, stride, total, count, buffer = struct.unpack_from('<6I', raw)
        if not (self._in_dll(vtable) and 200 <= stride <= 8000
                and 50 <= total <= 2000 and count <= total
                and buffer >= 0x10000 and buffer % 4 == 0
                and buffer + stride * total <= 0x100000000):
            raise ValueError('invalid fixed-heap header')
        return stride, total, count, buffer

    def _vector_header(self, raw, off, total, count):
        # VectorClass: vtable, Vector, VectorMax, allocation bitfield;
        # DynamicVectorClass adds ActiveCount and GrowthStep (VECTOR.H).
        vtable, pointer, maximum, flags, active, growth = struct.unpack_from('<6I', raw, off)
        if not (self._in_dll(vtable) and pointer >= 0x10000 and pointer % 4 == 0
                and maximum == total and active == count and flags in (0, 1)
                and growth <= 2000):
            raise ValueError('invalid ActivePointers vector header')
        return pointer

    @staticmethod
    def _abstract_layout(objects):
        """Only annotate the two source layouts when every sampled ID agrees.

        No ObjectClass health/limbo offsets are guessed here. In particular,
        COORDINATE_NONE is not equivalent to the actual IsInLimbo flag.
        """
        matches = []
        for coord_off, flags_off in ((0x09, 0x11), (0x0C, 0x14)):
            if objects and all(
                    struct.unpack_from('<I', raw, coord_off - 4)[0] == index
                    and struct.unpack_from('<I', raw, flags_off)[0] & 1
                    and (struct.unpack_from('<I', raw, coord_off)[0] == 0xFFFFFFFF
                         or all(c <= 127 for c in _coord_to_cell(
                             struct.unpack_from('<I', raw, coord_off)[0])))
                    for index, addr, raw in objects):
                matches.append((coord_off, flags_off))
        return matches[0] if len(matches) == 1 else None

    def _sample_heap(self, address, vector_off, expected_rtti=None):
        header = self._read(address, self.HEADER_BYTES)
        stride, total, count, buffer = self._fixed_header(header)
        pointer = self._vector_header(header, vector_off, total, count)
        pointer_bytes = self._read(pointer, count * 4) if count else b''
        pointers = struct.unpack('<' + 'I' * count, pointer_bytes)
        if len(set(pointers)) != count:
            raise ValueError('duplicate ActivePointers entries')
        records = []
        rtti = expected_rtti
        for addr in pointers:
            delta = addr - buffer
            if not (0 <= delta < total * stride and delta % stride == 0):
                raise ValueError('ActivePointers entry is outside/aligned incorrectly to the heap')
            raw = self._read(addr, self.HEADER_BYTES)
            if rtti is None:
                rtti = raw[UC_RTTI_OFF]
            if rtti not in self.CATEGORIES or raw[UC_RTTI_OFF] != rtti:
                raise ValueError('ActivePointers RTTI mismatch or unsupported class')
            if not self._in_dll(struct.unpack_from('<I', raw)[0]):
                raise ValueError('object vtable is outside RedAlert.dll')
            records.append((delta // stride, addr, raw))
        if rtti is None:
            raise ValueError('cannot identify an initially empty heap')

        # Detect allocation/removal during our reads. This is a consistency
        # check, not an atomic snapshot or a guarantee against allocate/free ABA.
        after = self._read(address, self.HEADER_BYTES)
        if (header[:24] != after[:24]
                or header[vector_off:vector_off + 24] != after[vector_off:vector_off + 24]
                or (count and self._read(pointer, count * 4) != pointer_bytes)):
            raise ValueError('heap membership changed during snapshot; retry next sample')

        layout = self._abstract_layout(records)
        objects = []
        for index, addr, raw in records:
            obj = {'address': addr, 'slot_index': index, 'rtti': rtti,
                   'header_hex': raw.hex()}
            if layout:
                co, fo = layout
                coord = struct.unpack_from('<I', raw, co)[0]
                obj.update(object_id=struct.unpack_from('<I', raw, co - 4)[0],
                           coord=coord, abstract_flags=struct.unpack_from('<I', raw, fo)[0],
                           is_active=bool(struct.unpack_from('<I', raw, fo)[0] & 1))
                if coord != 0xFFFFFFFF:
                    obj['cx'], obj['cy'] = _coord_to_cell(coord)
            objects.append(obj)
        return {'ok': True, 'objects': objects, 'rtti': rtti,
                'heap_address': address, 'buffer': buffer, 'stride': stride,
                'total': total, 'allocated_count': count, 'vector_offset': vector_off,
                'abstract_layout': ({'coord_offset': layout[0], 'flags_offset': layout[1],
                                     'confidence': 'source layout with sampled slot-ID checks'}
                                    if layout else None),
                'confidence': 'validated ActivePointers membership; allocated, not necessarily living/on-map',
                'identity_scope': 'heap slot, reused after deallocation'}

    def _discover(self):
        candidates = {name: [] for name in self.CATEGORIES.values()}
        unreadable = 0
        for offset in range(0, self.dll_size, 0x10000):
            size = min(0x10000 + self.HEADER_BYTES, self.dll_size - offset)
            try:
                chunk = self._read(self.dll_base + offset, size)
            except OSError:
                unreadable += 1
                continue
            for i in range(0, min(0x10000, len(chunk) - self.HEADER_BYTES + 1), 4):
                raw = chunk[i:i + self.HEADER_BYTES]
                try:
                    stride, total, count, buffer = self._fixed_header(raw)
                except ValueError:
                    continue
                if not count:
                    continue
                valid = []
                for vo in range(24, self.HEADER_BYTES - 24 + 1):
                    try:
                        self._vector_header(raw, vo, total, count)
                        sample = self._sample_heap(self.dll_base + offset + i, vo)
                        shape = (sample['buffer'], sample['stride'], sample['total'])
                        valid.append((sample['rtti'], self.dll_base + offset + i, vo, shape))
                    except (OSError, ValueError, struct.error):
                        continue
                if len(valid) == 1:
                    rtti, address, vo, shape = valid[0]
                    candidates[self.CATEGORIES[rtti]].append((address, vo, rtti, shape))
        self._heaps = {}
        for name, choices in candidates.items():
            if len(choices) == 1:
                self._heaps[name] = choices[0]
            else:
                self._discovery_errors[name] = (
                    'no validated nonempty heap found' if not choices
                    else 'multiple validated heaps; refusing an ambiguous reference')
        self._discovery_unreadable_chunks = unreadable

    def snapshot(self):
        """Return per-category success; unavailable categories have objects=None."""
        started = time.monotonic()
        if self._heaps is None:
            self._discover()
        heaps = {}
        for name in self.CATEGORIES.values():
            if name not in self._heaps:
                heaps[name] = {'ok': False, 'objects': None,
                               'error': self._discovery_errors[name]}
                continue
            address, vo, rtti, shape = self._heaps[name]
            try:
                sample = self._sample_heap(address, vo, rtti)
                if (sample['buffer'], sample['stride'], sample['total']) != shape:
                    raise ValueError('heap storage changed; construct a new reference reader')
                heaps[name] = sample
            except (OSError, ValueError, struct.error) as exc:
                heaps[name] = {'ok': False, 'objects': None, 'error': str(exc),
                               'heap_address': address}
        return {'heaps': heaps, 'complete': all(h['ok'] for h in heaps.values()),
                'started_monotonic': started, 'finished_monotonic': time.monotonic(),
                'discovery_unreadable_chunks': self._discovery_unreadable_chunks,
                'scope': 'allocated engine heap membership; excludes neither limbo nor dying objects'}


def _validate_house_id_off(h: int, buf_ptr: int, slot_size: int,
                            total: int, known_ids: set, off: int,
                            coord_off: int = None, flags_off=None,
                            rtti_value: int = RTTI_INFANTRY) -> bool:
    """Return True iff every *active* rtti_value slot has byte at `off` in known_ids
    and the following 3 bytes are all 0x00.
    Pass coord_off/flags_off to restrict checking to live slots only (skips stale
    heap entries that retain RTTI bytes but have garbage house indices)."""
    if not known_ids:
        return False
    if coord_off is not None:
        active_slots = [sa for sa, _ in _iter_active_unit_slots(
            h, buf_ptr, slot_size, total, coord_off, flags_off, rtti_value)]
    else:
        active_slots = []
        for s in range(min(total, 2000)):
            sa = buf_ptr + s * slot_size
            try:
                if rpm(h, sa + UC_RTTI_OFF, 1)[0] == rtti_value:
                    active_slots.append(sa)
            except OSError:
                continue
    if not active_slots:
        return False
    for sa in active_slots:
        try:
            data4 = rpm(h, sa + off, 4)
            if data4[0] not in known_ids or data4[1] or data4[2] or data4[3]:
                return False
        except OSError:
            return False
    return True


def _detect_house_id_off(h: int, buf_ptr: int, slot_size: int,
                          total: int, known_ids: set,
                          coord_off: int = None, flags_off=None,
                          rtti_value: int = RTTI_INFANTRY):
    """Auto-detect the byte offset of CCPtr<HouseClass>::ID within a *Class slot.

    `CCPtr<HouseClass> House` is declared on TechnoClass (TECHNO.H:193) so
    every Infantry/Unit/Building shares the same offset.  CCPtr stores a
    32-bit int ID (CCPTR.H); house indices are 0..HOUSE_MAX-1 (= 0..20) so
    only byte[0] of the int is nonzero -- bytes [1:4] are always 0x00.

    Scan strategy: walk byte offsets from 0x60 upward in steps of 1
    (NOT 4: under /Zp1 packing the CCPtr can land on a non-aligned
    boundary).  Accept an offset only if EVERY active slot satisfies
        slot[off:off+4] == bytes([h_id, 0, 0, 0])  with h_id in known_ids.
    Among accepting offsets, prefer the one with the most distinct h_id
    values observed -- "variety" is our confidence proxy.

    Pass coord_off/flags_off to restrict the check to live slots only;
    that's important because stale freed slots can retain their old RTTI
    tag but have a stale or garbage house index that would fail validation.
    Returns the best-variety offset, or None if no offset accepted."""
    if coord_off is not None:
        slots = [sa for sa, _ in _iter_active_unit_slots(
            h, buf_ptr, slot_size, total, coord_off, flags_off, rtti_value)]
    else:
        slots = []
        for s in range(min(total, 2000)):
            sa = buf_ptr + s * slot_size
            try:
                if rpm(h, sa + UC_RTTI_OFF, 1)[0] == rtti_value:
                    slots.append(sa)
            except OSError:
                continue
    if not slots:
        return None

    try:
        s0 = rpm(h, slots[0], slot_size)
    except OSError:
        return None

    # Candidate offsets: byte[0] in known_ids, bytes[1:4] == 0.
    # Step 1 (not 4) because CCPtr may sit at a non-4-aligned offset in packed structs.
    candidates = [
        off for off in range(0x60, min(slot_size - 3, 0x500))
        if s0[off] in known_ids and not s0[off+1] and not s0[off+2] and not s0[off+3]
    ]

    best_off, best_variety = None, 0
    for off in candidates:
        hids = {s0[off]}
        ok = True
        for sa in slots[1:]:
            try:
                b = rpm(h, sa + off, 4)
            except OSError:
                ok = False
                break
            if b[0] not in known_ids or b[1] or b[2] or b[3]:
                ok = False
                break
            hids.add(b[0])
        if ok and len(hids) > best_variety:
            best_variety, best_off = len(hids), off

    return best_off


@dataclass(frozen=True)
class MapObject:
    """Decoded engine data shared by the console and the minimap."""

    type_id: int
    ini_name: str
    type_name: str
    cell: tuple[int, int] | None
    subcell: tuple[int, int]
    house_name: str = '?'
    house_color: int | None = None


@dataclass
class _ObjectHeap:
    category: str
    rtti: int
    rva: int
    stride: int
    total: int
    buffer: int
    has_samples: bool
    coord_offset: int
    flags_offset: int | None
    type_offset: int | None
    house_offset: int | None
    names: dict

    def read(self, h, base, houses):
        header_addr = base + self.rva + HEAP_OFF_SIZE
        header = rpm(h, header_addr, 16)
        stride, total, _, buffer = struct.unpack('<4I', header)
        if (stride, total, buffer) != (self.stride, self.total, self.buffer):
            raise OSError("Object heap storage changed")
        data = rpm(h, self.buffer, self.total * self.stride)
        updated = rpm(h, header_addr, 16)
        if updated[:8] != header[:8] or updated[12:] != header[12:]:
            raise OSError("Object heap changed during the read")

        objects = []
        view = memoryview(data)
        for start in range(0, len(data), self.stride):
            slot = view[start:start + self.stride]
            if slot[UC_RTTI_OFF] != self.rtti:
                continue
            if self.flags_offset is not None and not (
                    struct.unpack_from('<I', slot, self.flags_offset)[0] & 1):
                continue
            coord = struct.unpack_from('<I', slot, self.coord_offset)[0]
            if not coord:
                continue
            type_id = -1 if self.type_offset is None else struct.unpack_from(
                '<i', slot, self.type_offset)[0]
            ini, name = self.names.get(type_id, ('?', f'{self.category}{type_id}'))
            if type_id == -1:
                name = 'unknown_type'
            house_id = None if self.house_offset is None else slot[self.house_offset]
            owner, color = houses.get(house_id, ('?', None))
            cell = None if coord == 0xFFFFFFFF else _coord_to_cell(coord)
            objects.append(MapObject(type_id, ini, name, cell,
                                     (coord & 0xFF, (coord >> 16) & 0xFF), owner, color))
        return objects


_OBJECT_POOLS = {
    'units': (RTTI_UNIT, 'Unit', _aob_find_units, _aob_find_unit_types, UNIT_DISPLAY_NAMES),
    'infantry': (RTTI_INFANTRY, 'Infantry', _aob_find_infantry,
                 _aob_find_infantry_types, INFANTRY_DISPLAY_NAMES),
    'buildings': (RTTI_BUILDING, 'Building', _aob_find_buildings,
                  _aob_find_building_types, BUILDING_DISPLAY_NAMES),
}


def _read_house_labels(h, buffer, stride):
    houses = {}
    for addr, name, ore, cash, _, *counts in _iter_buffer_houses(h, buffer, stride):
        if not (ore or cash or any(counts)):
            continue
        try:
            color = struct.unpack('<b', rpm(h, addr + H_REMAP_COLOR, 1))[0]
        except OSError:
            continue
        houses[(addr - buffer) // stride] = (f"{name} ({PLAYER_COLORS.get(color, f'#{color}')})", color)
    return houses


def _discover_object_heap(h, base, size, category, houses, trace=None):
    rtti, class_name, find_objects, find_types, display_names = _OBJECT_POOLS[category]
    type_rva, type_count, type_stride, type_buffer, ini_offset = find_types(h, base, size)
    if type_rva is None:
        if trace:
            trace(f"  {class_name}Types heap unavailable.")
        return None
    if trace:
        trace(f"  {class_name}Types @ DLL+0x{type_rva:08X}  count={type_count}  "
              f"stride={type_stride}  ini_off=0x{ini_offset:02X}")

    rva, stride, buffer, total, rtti_count = find_objects(h, base, size)
    if rva is None:
        if trace:
            trace(f"  {category.capitalize()} heap unavailable.")
        return None
    if trace:
        trace(f"  {category.capitalize()} @ DLL+0x{rva:08X}  stride={stride}  "
              f"total={total}  rtti_found={rtti_count}")

    coord, flags = _detect_unit_layout(h, buffer, stride, total, rtti_count, rtti)
    if coord is None:
        coord = UC_COORD_OFF
    type_layout = (type_buffer, type_stride, type_count, ini_offset)
    cache_key = (rtti, stride)
    type_offset = _type_id_off_cache.get(cache_key)
    type_source = 'cached offset validated'
    if type_offset is None or not _validate_type_id_off(
            h, buffer, stride, total, coord, flags, *type_layout, type_offset, rtti):
        type_offset, variety = _detect_type_id_offset(
            h, buffer, stride, *type_layout, total, coord, flags, rtti)
        type_source = 'auto-detected' if variety >= 2 else 'auto-detected, low confidence'
        if type_offset is not None and variety >= 2:
            _type_id_off_cache[cache_key] = type_offset
            _save_offset_cache()

    house_offset = None
    if houses:
        if _validate_house_id_off(h, buffer, stride, total, houses, INF_HOUSE_ID_OFF,
                                  coord, flags, rtti):
            house_offset = INF_HOUSE_ID_OFF
        else:
            house_offset = _detect_house_id_off(h, buffer, stride, total, houses,
                                                coord, flags, rtti)
    if trace:
        trace(f"  Layout: coord_off={coord:#x}  flags_off={flags!r}")
        trace(f"  Type ID: {type_offset:#x} ({type_source})" if type_offset is not None
              else "  Type ID unavailable.")
        trace(f"  House ID: {house_offset:#x}" if house_offset is not None
              else "  House ID unavailable.")

    names = {}
    for type_id in range(type_count):
        ini = _read_ini_name(h, type_buffer + type_stride * type_id + ini_offset)
        names[type_id] = (ini or '?', display_names.get(ini, ini or f'{category}{type_id}'))
    return _ObjectHeap(category, rtti, rva, stride, total, buffer, bool(rtti_count), coord, flags,
                       type_offset, house_offset, names)


class SinglePlayerReader:
    """Poll the current RedAlert.dll session and cache its detected heap layouts."""

    def __init__(self):
        self.pid = self.handle = self.module = self.session = None
        self.generation = 0
        self._houses = None
        self._heaps = {}
        self._next_discovery = 0

    def _reset_layout(self):
        self._houses = None
        self._heaps.clear()
        self._next_discovery = 0
        self.generation += 1

    def close(self):
        if self.handle:
            kernel32.CloseHandle(self.handle)
        self.pid = self.handle = self.module = self.session = None
        self._reset_layout()

    def snapshot(self):
        """Return map objects by category. An undiscovered heap has value None."""
        pid = self.pid or _find_pid(TARGET_EXE)
        if pid is None:
            raise SessionUnavailable(f"Waiting for {TARGET_EXE}...")
        module = _find_module(pid, TARGET_DLL)
        if module[0] is None:
            if self.handle is not None:
                self.close()
            raise SessionUnavailable(f"Waiting for {TARGET_DLL}...")
        if self.handle is None:
            try:
                self.handle = open_process(pid, verbose=False)
            except OSError as exc:
                raise SessionUnavailable(str(exc)) from exc
            self.pid = pid
        if module != self.module:
            self.module = module
            self.session = None
            self._reset_layout()

        try:
            if self.session is None:
                self.session = _checked_session(self.handle, *module)
            _require_local_session(self.handle, self.session)
            result = self._read_map(*module)
            _require_local_session(self.handle, self.session)
            return result
        except SessionUnavailable:
            if self._houses is not None or self._heaps:
                self._reset_layout()
            raise
        except OSError as exc:
            self._reset_layout()
            raise SessionUnavailable("Mission data changed. Refreshing the map...") from exc

    def _read_map(self, base, size):
        h = self.handle
        if self._houses is None:
            rva, _, _ = _aob_find_houses(h, base, size)
            if rva is None:
                raise SessionUnavailable("Waiting for the mission's house pool...")
            self._houses = rva
        # The header is in the DLL. Read its current buffer and stride each time.
        header_addr = base + self._houses + HEAP_OFF_SIZE
        header = rpm(h, header_addr, 16)
        stride, total, active, buffer = struct.unpack('<4I', header)
        if not (4000 < stride < 50000 and total == 21 and 1 <= active <= total
                and buffer >= 0x10000):
            raise OSError("House heap storage changed")
        houses = _read_house_labels(h, buffer, stride)

        now = time.monotonic()
        if now >= self._next_discovery and len(self._heaps) < len(_OBJECT_POOLS):
            for category in _OBJECT_POOLS:
                if category in self._heaps:
                    continue
                heap = _discover_object_heap(h, base, size, category, houses)
                # The heap finders can return a structural match with zero
                # RTTI samples. Wait for objects before caching their layout.
                if heap is not None and heap.has_samples:
                    self._heaps[category] = heap
            self._next_discovery = time.monotonic() + 2

        result = {
            category: self._heaps[category].read(h, base, houses)
            if category in self._heaps else None
            for category in _OBJECT_POOLS
        }
        updated = rpm(h, header_addr, 16)
        if updated[:8] != header[:8] or updated[12:] != header[12:]:
            raise OSError("House heap changed during snapshot")
        return result


def _single_player_command(command):
    """Publish CLI diagnostics only after checks on both sides of the read."""
    @wraps(command)
    def checked(h, dll_base, dll_size):
        try:
            session = _checked_session(h, dll_base, dll_size)
            _require_local_session(h, session)
            with redirect_stdout(io.StringIO()) as output:
                command(h, dll_base, dll_size)
            _require_local_session(h, session)
        except (SessionUnavailable, OSError) as exc:
            print(f"  {exc}")
        else:
            print(output.getvalue(), end='')
    return checked


def _check_objects(h, base, size, category, label, title, limbo_label):
    print(f"[{title}] Scanning for active {label} ...")
    _, stride, buffer = _aob_find_houses(h, base, size)
    houses = _read_house_labels(h, buffer, stride) if buffer is not None else {}
    heap = _discover_object_heap(h, base, size, category, houses, trace=print)
    if heap is None:
        return

    objects = heap.read(h, base, houses)
    if not objects:
        print(f"  No active {label} found.")
        return

    groups = {}
    for obj in objects:
        groups.setdefault(obj.type_id, []).append(obj)
    in_limbo = sum(obj.cell is None for obj in objects)
    suffix = f"  ({in_limbo} {limbo_label})" if in_limbo else ""
    owners = Counter(obj.house_name for obj in objects if obj.house_name != '?')
    summary = '  '.join(f'{name}:{count}' for name, count in sorted(owners.items()))
    print(f"  {len(objects)} active {label} ({len(objects) - in_limbo} on-map{suffix})"
          f"  across {len(groups)} type(s)" + (f"   [{summary}]" if summary else "") + ":")
    for type_id in sorted(groups):
        entries = groups[type_id]
        owners = Counter(obj.house_name for obj in entries if obj.house_name != '?')
        summary = '  '.join(f'{name}:{count}' for name, count in sorted(owners.items()))
        print(f"\n  {entries[0].type_name} ({len(entries)})"
              + (f"  [{summary}]" if summary else "") + ":")
        for obj in entries:
            position = "InLimbo"
            if obj.cell is not None:
                x, y = obj.cell
                position = f"Cell=({x:3d},{y:3d})"
            print(f"    {'[' + obj.house_name + ']':<26s}  {position}")


@_single_player_command
def check_all_infantry(h: int, dll_base: int, dll_size: int):
    _check_objects(h, dll_base, dll_size, 'infantry', 'infantry', 'ALL INFANTRY', 'InLimbo')


@_single_player_command
def check_all_buildings(h: int, dll_base: int, dll_size: int):
    _check_objects(h, dll_base, dll_size, 'buildings', 'buildings', 'ALL BUILDINGS', 'ready-to-place')


@_single_player_command
def check_all_units(h: int, dll_base: int, dll_size: int):
    _check_objects(h, dll_base, dll_size, 'units', 'ground vehicles', 'ALL UNITS', 'InLimbo/transport')


@_single_player_command
def check_all_players(h: int, dll_base: int, dll_size: int):
    print("[ALL PLAYERS] AOB scan for active houses ...")

    rva, slot_size, buf_ptr = _aob_find_houses(h, dll_base, dll_size)
    if rva is None:
        print("  Houses heap not found in DLL — is a mission active?")
        return
    print(f"  Houses @ DLL+0x{rva:08X}  stride={slot_size}  buf=0x{buf_ptr:08X}")

    houses = list(_iter_buffer_houses(h, buf_ptr, slot_size))
    if not houses:
        print("  No active houses in buffer.")
        return

    # A stale slot can retain its name, house flags, and silo capacity.
    # Use money and object counts to identify the houses in play.
    live = [row for row in houses
            if row[2] or row[3] or any(v != 0 for v in row[5:])]
    flag_off, player_ptr = _aob_detect_flags_and_player(h, live if len(live) >= 2 else houses)
    participants = {row[0] for row in live}
    if flag_off is not None:
        print(f"  H_FLAGS auto-detected at HouseClass+0x{flag_off:02X}")
        participants.add(player_ptr)
        # Campaign houses can have units and money before IsStarted is set.
        # Use the flag only to retain defeated houses with no remaining assets.
        defeated = (1 << H_FLAGS_BIT_STARTED) | (1 << H_FLAGS_BIT_DEFEATED) | 1
        for row in houses:
            try:
                flags = r32(h, row[0] + flag_off)
            except OSError:
                continue
            if flags & defeated == defeated:
                participants.add(row[0])
    else:
        # Detection requires at least two live houses, including one human.
        print("  H_FLAGS not auto-detected (need >=1 AI opponent); Human/AI label unavailable")

    filtered = [row for row in houses if row[0] in participants]
    skipped = len(houses) - len(filtered)
    if skipped:
        print(f"  Skipped {skipped} inactive/ghost house(s)")
    houses = filtered

    for slot_addr, name, tiberium, credits, capacity, units, bldgs, inf, vsl, air in houses:
        idx = (slot_addr - buf_ptr) // slot_size
        is_local = (slot_addr == player_ptr)
        try:
            color_raw  = struct.unpack_from('<b', rpm(h, slot_addr + H_REMAP_COLOR, 1))[0]
            color_name = PLAYER_COLORS.get(color_raw, f'#{color_raw}')
        except OSError:
            color_name = '?'
        display_name = f"{name} ({color_name})"
        if flag_off is not None:
            try:
                flags    = r32(h, slot_addr + flag_off)
                is_human = bool((flags >> H_FLAGS_BIT_HUMAN) & 1)
                is_dead  = bool((flags >> H_FLAGS_BIT_DEFEATED) & 1)
                kind     = 'HUMAN' if is_human else 'AI'
            except OSError:
                kind, is_dead = '?', False
        else:
            kind    = '?'
            is_dead = False
        tags = (' [DEFEATED]' if is_dead else '') + (' <-- YOU' if is_local else '')
        # Silo state: Tiberium is hard-capped at Capacity (HOUSE.CPP Adjust_Capacity)
        capacity_full = capacity > 0 and tiberium >= capacity
        capacity_str  = f"{tiberium}/{capacity}" + (" [FULL]" if capacity_full else "")
        try:
            power = rs32(h, slot_addr + H_POWER)
            drain = rs32(h, slot_addr + H_DRAIN)
            pwr_str = f"{'OFF' if power < drain else 'ON ':3s}  {power}/{drain}"
        except OSError:
            pwr_str = "?"
        try:
            uk = struct.unpack_from('<20I', rpm(h, slot_addr + H_UNITS_KILLED, 80))
            bk = struct.unpack_from('<19I', rpm(h, slot_addr + H_BLDGS_KILLED, 76))
            ul = r32(h, slot_addr + H_UNITS_LOST)
            bl = r32(h, slot_addr + H_BLDGS_LOST)
            kill_str = (f"Killed: U={sum(uk)}  B={sum(bk)}"
                        f"  |  Lost: U={ul}  B={bl}")
        except OSError:
            kill_str = "Killed/Lost: ?"
        # Display labels mirror HOUSE.H field names.  Available_Money is the
        # HouseClass member function HOUSE.CPP:1923 (Tiberium + Credits).
        print(f"  [{idx}] {display_name!r:24s}  {kind}{tags}   ptr=0x{slot_addr:08X}")
        print(f"       Available_Money={tiberium+credits:6d}  "
              f"Tiberium/Capacity={capacity_str}  Credits={credits}"
              f"  |  Power: {pwr_str}")
        print(f"       Units={units}  Bldgs={bldgs}  Inf={inf}  Vsl={vsl}  Air={air}")
        print(f"       {kill_str}")


# ---------------------------------------------------------------------------
# check_player_credits -- the simplest command, useful as a connectivity test
# ---------------------------------------------------------------------------

@_single_player_command
def check_player_credits(h: int, dll_base: int, dll_size: int):
    """Report the local human house using the detected IsHuman bit."""
    print("[PLAYER] Human player info (skirmish/singleplayer) ...")
    rva, slot_size, buf_ptr = _aob_find_houses(h, dll_base, dll_size)
    if rva is None:
        print("  Houses heap not found — is a mission active?")
        return
    houses = list(_iter_buffer_houses(h, buf_ptr, slot_size))
    # Exclude capacity (row[4]) from the activity check — ghost slots can have
    # stale non-zero capacity (silos from a previous game) while having 0 money/units.
    live = [row for row in houses
            if row[2] or row[3] or any(v != 0 for v in row[5:])]
    _, player_ptr = _aob_detect_flags_and_player(h, live if len(live) >= 2 else houses)
    if player_ptr is None:
        print("  Cannot identify the local house reliably.")
        return
    try:
        print(f"  HouseClass* = 0x{player_ptr:08X}")
        name_raw = rpm(h, player_ptr + H_INI_NAME, 12)
        name     = name_raw.split(b'\x00')[0].decode('ascii', errors='replace')
        tiberium = rs32(h, player_ptr + H_TIBERIUM)
        credits  = rs32(h, player_ptr + H_CREDITS)
        capacity = rs32(h, player_ptr + H_CAPACITY)
        units    = r32(h, player_ptr + H_CUR_UNITS)
        bldgs    = r32(h, player_ptr + H_CUR_BUILDINGS)
        inf      = r32(h, player_ptr + H_CUR_INFANTRY)
        vsl      = r32(h, player_ptr + H_CUR_VESSELS)
        air      = r32(h, player_ptr + H_CUR_AIRCRAFT)
        capacity_full = capacity > 0 and tiberium >= capacity
        capacity_str  = f"{tiberium}/{capacity}" + (" [FULL]" if capacity_full else "")
        power = rs32(h, player_ptr + H_POWER)
        drain = rs32(h, player_ptr + H_DRAIN)
        pwr_str = f"{'OFF' if power < drain else 'ON ':3s}  {power}/{drain}"
        uk = struct.unpack_from('<20I', rpm(h, player_ptr + H_UNITS_KILLED, 80))
        bk = struct.unpack_from('<19I', rpm(h, player_ptr + H_BLDGS_KILLED, 76))
        ul = r32(h, player_ptr + H_UNITS_LOST)
        bl = r32(h, player_ptr + H_BLDGS_LOST)
        # Display labels match HOUSE.H field names.  Available_Money == Tiberium + Credits
        # per HouseClass::Available_Money() in HOUSE.CPP:1923.
        print(f"  Name            : {name!r}")
        print(f"  Available_Money : {tiberium+credits}  "
              f"(Tiberium/Capacity={capacity_str}  Credits={credits})"
              f"  |  Power: {pwr_str}")
        print(f"  Units           : {units}   Buildings: {bldgs}   Infantry: {inf}"
              f"   Vessels: {vsl}   Aircraft: {air}")
        print(f"  Killed          : U={sum(uk)}  B={sum(bk)}"
              f"  |  Lost: U={ul}  B={bl}")
    except OSError as e:
        print(f"  WARN: {e}")


# ---------------------------------------------------------------------------
# Command-line probes
# ---------------------------------------------------------------------------

class RASpyTool:
    TARGET_EXE = TARGET_EXE
    TARGET_DLL = TARGET_DLL

    def __init__(self):
        self.pid      = None
        self.h        = None
        self.dll_base = None
        self.dll_size = None

    def attach(self):
        self.pid = wait_for_process(self.TARGET_EXE)
        self.h   = open_process(self.pid)
        self.dll_base, self.dll_size = wait_for_module(self.pid, self.TARGET_DLL)

    def detach(self):
        if self.h:
            kernel32.CloseHandle(self.h)
            self.h = None

    def run_interactive(self):
        """Run each command with fresh heap discovery and session checks."""
        commands = {
            'c': check_player_credits,
            'a': check_all_players,
            'u': check_all_infantry,
            't': check_all_units,
            'b': check_all_buildings,
        }
        print()
        print("Commands:")
        print("  c   - player credits & totals (human player, verified offsets)")
        print("  a   - houses and player stats (with layout diagnostics)")
        print("  u   - all infantry locations grouped by type")
        print("  t   - all ground vehicle locations grouped by type")
        print("  b   - all building locations grouped by type")
        print("  q   - quit")
        print()
        try:
            while True:
                try:
                    cmd = _readline("> ").strip().lower()
                except EOFError:
                    break
                if cmd == 'q':
                    break
                if cmd in commands:
                    self._inspect(commands[cmd])
                else:
                    print("  Unknown command (c / a / u / t / b / q)")
                print()  # blank line between command outputs for readability
        except KeyboardInterrupt:
            print()
        finally:
            self.detach()

    def _inspect(self, command):
        pid = _find_pid(self.TARGET_EXE)
        if pid is None:
            self.detach()
            print(f"  Start the game to inspect {self.TARGET_DLL}.")
            return
        if pid != self.pid:
            self.detach()
        self.pid = pid
        self.dll_base, self.dll_size = _find_module(pid, self.TARGET_DLL)
        if self.dll_base is None:
            self.detach()
            print("  Start a single-player mission and retry the command.")
            return
        try:
            if self.h is None:
                self.h = open_process(pid)
            command(self.h, self.dll_base, self.dll_size)
        except OSError as exc:
            self.detach()
            print(f"  {exc}")


def main():
    RASpyTool().run_interactive()


if __name__ == '__main__':
    main()
