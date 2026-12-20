#!/usr/bin/env python3
"""Verify CRC/nonce evidence against the supplied DLL, without executing it."""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import zlib

EXPECTED_SHA256 = "bec4b3206fdbfdc2a32cb56dd7dbe7a2da3782cfd6b8a99395355918be00f38a"

def verify_status_request_assembly(path):
    """Emulate only the straight-line packet assembly; no device/API calls."""
    import pefile
    from unicorn import Uc,UC_ARCH_X86,UC_MODE_64,UC_PROT_READ,UC_PROT_WRITE,UC_PROT_EXEC
    from unicorn.x86_const import UC_X86_REG_RSI,UC_X86_REG_RBP,UC_X86_REG_RIP
    from sranipal_linux.eye_hid import build_status_request
    blob=path.read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED_SHA256:
        raise ValueError("Status-request verification requires the supplied DLL")
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
    mask=list(range(13))+list(range(60,64));reference=build_status_request();runs=[]
    for canary in (0x5a,0xa5):
        uc=Uc(UC_ARCH_X86,UC_MODE_64)
        uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095,UC_PROT_READ|UC_PROT_EXEC)
        uc.mem_write(base,pe.get_memory_mapped_image())
        packet,stack=0x20000000,0x20001000
        uc.mem_map(packet,0x2000,UC_PROT_READ|UC_PROT_WRITE)
        uc.mem_write(packet,bytes([canary])*0x2000)
        uc.reg_write(UC_X86_REG_RSI,packet);uc.reg_write(UC_X86_REG_RBP,stack)
        uc.emu_start(base+0x86ca,base+0x8749,timeout=100000,count=1000)
        if uc.reg_read(UC_X86_REG_RIP)!=base+0x8749:raise AssertionError("Packet assembly did not finish")
        observed=bytes(uc.mem_read(packet,64))
        if any(observed[i]!=reference[i] for i in mask):raise AssertionError("Initialized request fields differ")
        if observed[13:60]!=bytes([canary])*47:raise AssertionError("Unexpected source reserved-byte initialization")
        runs.append({"canary_hex":f"{canary:02x}","initialized_fields_match":True,
                     "source_payload_13_to_59_retains_canary":True})
    return {"dll_sha256":EXPECTED_SHA256,"method":"isolated straight-line original packet-assembly instructions",
            "instruction_range_va":["0x1800086ca","0x180008749"],
            "initialized_report_offsets":mask,"source_stack_payload_offsets_unspecified":[13,59],
            "linux_unspecified_payload_policy":"zero initialization",
            "full_packet_bit_identity_claimed":False,"native_vendor_process_started":False,
            "device_calls_executed":False,"cold_start_verified":False,"runs":runs}

def verify(path):
    import pefile
    blob = path.read_bytes()
    digest = hashlib.sha256(blob).hexdigest()
    if digest != EXPECTED_SHA256:
        raise ValueError("This source verification is scoped to the supplied 1.3.1.1 DLL")
    pe = pefile.PE(data=blob)
    checks = {
        "crc_helper_complements_seed": (0x14f6, "f7d1"),
        "crc_helper_complements_result": (0x1530, "f7d1"),
        "serial_crc_initial_accumulator_ffffffff": (0x8f8b, "83ceff"),
        "serial_crc_complements_result": (0x8fc1, "f7d6"),
        "nonce_low_byte_from_status_offset_62": (0x943c, "0fb6458a"),
        "nonce_high_byte_from_status_offset_63": (0x9446, "0fb6458b"),
        "nonce_length_two": (0x948a, "41b802000000"),
        "nonce_seed_is_serial_crc": (0x9497, "8bce"),
    }
    results = []
    for name, (rva, expected) in checks.items():
        expected = bytes.fromhex(expected)
        observed = pe.get_data(rva, len(expected))
        if observed != expected:
            raise ValueError(f"Instruction evidence mismatch: {name}")
        results.append({"name": name, "rva": hex(rva),
                        "file_offset": pe.get_offset_from_rva(rva), "bytes": observed.hex()})
    table_bytes = pe.get_data(0x2b7d0, 1024)
    table = struct.unpack("<256I", table_bytes)
    generated = []
    for n in range(256):
        c = n
        for _ in range(8):
            c = (c >> 1) ^ (0xedb88320 if c & 1 else 0)
        generated.append(c)
    if tuple(generated) != table:
        raise ValueError("CRC table is not reflected IEEE CRC-32")
    # Emulate only the observed mathematical CRC loop, not executable code.
    def source_crc(data, public_seed=0):
        c = public_seed ^ 0xffffffff
        for byte in data:
            c = (c >> 8) ^ table[(c ^ byte) & 255]
        return c ^ 0xffffffff
    vectors = []
    for serial, nonce in ((b"SYNTHETIC", b"\x12\x34"), (b"123456789", b"\xff\xff")):
        observed = source_crc(nonce, source_crc(serial))
        expected = zlib.crc32(serial + nonce)
        if observed != expected:
            raise ValueError("CRC accumulator convention mismatch")
        vectors.append({"synthetic_serial": serial.decode(), "nonce_hex": nonce.hex(),
                        "crc32_hex": f"{observed:08x}"})
    return {"dll_sha256": digest, "method": "static_PE_bytes_and_CRC_loop_translation",
            "vendor_code_executed": False, "hardware_accessed": False,
            "crc_table_rva": "0x2b7d0", "crc_table_sha256": hashlib.sha256(table_bytes).hexdigest(),
            "instruction_checks": results, "synthetic_vectors": vectors,
            "conclusion": "Standard incremental IEEE CRC-32; raw no-complement CRC is incompatible with these observed loops.",
            "limitations": ["Does not validate device serial encoding or firmware acceptance",
                            "Does not establish cold-camera startup or a live image stream"]}

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("dll", type=Path)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--status-request-assembly",action="store_true",help="verify initial request assembly with optional Unicorn dependency")
    a = p.parse_args()
    result = verify_status_request_assembly(a.dll) if a.status_request_assembly else verify(a.dll)
    with a.output.open("x") as stream:
        json.dump(result, stream, indent=2)
        stream.write("\n")
    print("Request assembly verified in isolation; no device calls" if a.status_request_assembly
          else "Static CRC/nonce evidence verified; no hardware or vendor code executed")

if __name__ == "__main__":
    main()
