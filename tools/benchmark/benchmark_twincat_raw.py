"""Benchmark raw ADS reads using pre-resolved index group/offset."""
from __future__ import annotations

import ctypes
import time

import pyads


AMS_NET_ID = '169.254.226.99.1.1'
AMS_PORT = 851
IP_ADDRESS = '192.168.22.22'

SYMBOLS = {
    'joint_angles': 'Sir_RunRunShaw_Database.Joint_Angles',
    'armframe_positions': 'Sir_RunRunShaw_Database.EndEffector_Coordinate_ArmFrame',
    'scopeframe_positions': 'Sir_RunRunShaw_Database.EndEffector_Coordinate_ScopeFrame',
    'orientations': 'Sir_RunRunShaw_Database.EndEffector_Orientation',
    'instrument_types': 'Sir_RunRunShaw_Database.Instrument_Type',
}

DURATION = 5.0


def get_symbol_info(plc, name):
    sym = plc.get_symbol(name)
    return sym.index_group, sym.index_offset, ctypes.sizeof(sym.plc_type), sym.plc_type


def measure_list_by_name(plc, duration):
    names = list(SYMBOLS.values())
    for _ in range(5):
        plc.read_list_by_name(names)
    samples = 0
    start = time.perf_counter()
    deadline = start + duration
    while time.perf_counter() < deadline:
        plc.read_list_by_name(names)
        samples += 1
    total = time.perf_counter() - start
    print(f'read_list_by_name: {samples} samples, {samples/total:.1f} Hz, mean={total*1000/samples:.3f}ms')


def measure_raw_reads(plc, infos, duration):
    for _ in range(5):
        for ig, io, size, plc_type in infos:
            plc.read(ig, io, plc_type)
    samples = 0
    start = time.perf_counter()
    deadline = start + duration
    while time.perf_counter() < deadline:
        for ig, io, size, plc_type in infos:
            plc.read(ig, io, plc_type)
        samples += 1
    total = time.perf_counter() - start
    print(f'raw read (5 separate): {samples} samples, {samples/total:.1f} Hz, mean={total*1000/samples:.3f}ms')


def measure_raw_single_block(plc, infos, duration):
    """Read all symbols in one contiguous block if they are contiguous."""
    ordered = sorted(infos, key=lambda entry: entry[1])
    first_ig, first_io, _, _ = ordered[0]
    next_offset = first_io
    for group, offset, size, _ in ordered:
        if group != first_ig or offset != next_offset:
            print('Symbols are not contiguous, skipping single block read')
            return
        next_offset += size
    total_size = next_offset - first_io
    block_type = ctypes.c_ubyte * total_size
    for _ in range(5):
        plc.read(first_ig, first_io, block_type)
    samples = 0
    start = time.perf_counter()
    deadline = start + duration
    while time.perf_counter() < deadline:
        plc.read(first_ig, first_io, block_type)
        samples += 1
    total = time.perf_counter() - start
    print(f'raw single block ({total_size} bytes): {samples} samples, {samples/total:.1f} Hz, mean={total*1000/samples:.3f}ms')


def main():
    plc = pyads.Connection(AMS_NET_ID, AMS_PORT, IP_ADDRESS)
    plc.open()
    print(f'Connected, PLC state: {plc.read_state()}\n')

    try:
        measure_list_by_name(plc, DURATION)

        infos = []
        for name in SYMBOLS.values():
            ig, io, size, plc_type = get_symbol_info(plc, name)
            print(f'{name}: ig={ig}, io={io}, size={size}')
            infos.append((ig, io, size, plc_type))

        print()
        measure_raw_reads(plc, infos, DURATION)

        # Only try single block if all symbols share the same index_group.
        if len(set(ig for ig, _, _, _ in infos)) == 1:
            try:
                measure_raw_single_block(plc, infos, DURATION)
            except Exception as e:
                print(f'raw single block failed: {e}')
        else:
            print('Symbols are not in same index group, skipping single block read')

    finally:
        plc.close()
        print('\nConnection closed.')


if __name__ == '__main__':
    raise SystemExit(main())
