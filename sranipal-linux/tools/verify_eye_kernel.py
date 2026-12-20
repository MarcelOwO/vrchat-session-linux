#!/usr/bin/env python3
"""Record isolated original eye-kernel behavior, not translation conformance.

There is no independent Python eye translation yet. This tool establishes a
bounded reference for that work and must not report camera/gaze readiness.
"""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import numpy as np
from eye_oracle import EyeOracle,EXPECTED_SHA256

def verify(dll):
    cases=[]
    for valid in ((False,False),(True,True),(True,False),(False,True)):
        oracle=EyeOracle(dll);rng=np.random.default_rng(20261109)
        inputs,outputs,states=hashlib.sha256(),hashlib.sha256(),hashlib.sha256()
        frame_count=0
        for confidence,count in ((0,30),(1,250),(0,30),(1,250)):
            for _ in range(count):
                raw=rng.random(5,dtype=np.float32);raw[0]=confidence
                output=oracle.step(raw,left_origin_valid=valid[0],right_origin_valid=valid[1])
                if not all(np.isfinite(output)):raise AssertionError("Non-finite numeric output")
                if oracle.allocations:raise AssertionError("Unreleased temporary allocations")
                inputs.update(raw.tobytes());outputs.update(struct.pack("<30f",*output));states.update(oracle.state())
                frame_count+=1
        cases.append({"left_origin_valid":valid[0],"right_origin_valid":valid[1],"frames":frame_count,
                      "inputs_sha256":inputs.hexdigest(),"outputs_sha256":outputs.hexdigest(),
                      "state_sha256":states.hexdigest(),"modeled_import_calls":dict(oracle.import_calls)})
    return {"dll_sha256":EXPECTED_SHA256,"method":"isolated original-instruction eye-expression reference",
            "frames_exercised":sum(c["frames"] for c in cases),"cases":cases,
            "independent_eye_translation_available":False,"hardware_accessed":False,
            "gaze_readout_verified":False,"native_vendor_process_started":False,
            "windows_loader_or_DllMain_executed":False,
            "modeled_imports":["malloc","free","memmove","memset"],
            "raw_shape":5,"intermediate_output_shape":30,
            "output_slot_lookup_pairs":[[0,1],[2,3],[4,5],[6,7]],
            "raw_slot_lookup_pairs":[[1,2],[3,4]],
            "limitations":["This records original instruction behavior; it does not compare an independent eye translation",
                           "Private allocation and memory-copy primitives are modeled; no full Windows runtime is emulated",
                           "The separate timestamp/history/USB-status routine is excluded",
                           "No camera frames, calibrated gaze, accuracy or latency measurement is established"]}

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dll",type=Path,required=True)
    parser.add_argument("--output",type=Path,required=True)
    args=parser.parse_args();result=verify(args.dll)
    with args.output.open("x") as stream:json.dump(result,stream,indent=2);stream.write("\n")
    print(f"Recorded {result['frames_exercised']} synthetic eye-kernel frames; live readout unverified")

if __name__=="__main__":main()
