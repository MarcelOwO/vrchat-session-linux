#!/usr/bin/env python3
"""Compare translated lip postprocessing with isolated original instructions."""
import argparse
import hashlib
import json
from pathlib import Path
import numpy as np
from lip_oracle import LipOracle, EXPECTED_SHA256
from sranipal_linux.lip_postprocess import LipPostprocessor

def trajectories():
    rng = np.random.default_rng(20261109)
    frames = []
    for presence, count in ((0,30),(1,1000),(0,30),(1,1000)):
        for _ in range(count):
            raw = rng.random(30,dtype=np.float32)
            raw[0] = presence
            frames.append(raw)
    yield "random_reacquisition_and_calibration", frames
    frames = []
    for presence in (np.nextafter(np.float32(.4),np.float32(0)),np.float32(.4),np.float32(0),np.float32(1)):
        for _ in range(200):
            raw = np.full(30,.5,dtype=np.float32)
            raw[0] = presence
            frames.append(raw)
    yield "presence_threshold_and_baselines", frames
    frames = []
    # Warm each pose beyond the presence/calibration gates; include tongue
    # vertical/horizontal branches, near-closed mouth, and roll heuristics.
    for pose in ((.03,.3,.01,.01,.01,.01),(.25,.4,.3,.1,.05,.03),
                 (.25,.4,.1,.3,.05,.03),(.25,.4,.1,.1,.3,.05),
                 (.25,.4,.1,.1,.05,.3),(.25,.4,.1,.1,.05,.05)):
        for _ in range(180):
            raw = np.zeros(30,dtype=np.float32)
            raw[[0,1,2,5,6]] = [1,.5,.5,.5,.5]
            raw[[3,24,25,26,27,28]] = pose
            frames.append(raw)
    yield "targeted_mouth_and_tongue_transitions", frames
    frames = []
    for _ in range(600):
        raw = rng.uniform(0,3,size=30).astype(np.float32)
        raw[0] = 1
        frames.append(raw)
    yield "nonnegative_extended_amplitudes", frames

def verify(dll):
    cases = []
    for name, frames in trajectories():
        translated, original = LipPostprocessor(), LipOracle(dll)
        if bytes(translated.memory)[0x90:] != original.state()[0x90:]:
            raise AssertionError("Initial numeric state differs")
        inputs, outputs, states = hashlib.sha256(),hashlib.sha256(),hashlib.sha256()
        for index, raw in enumerate(frames):
            actual = translated.step(raw)
            expected = np.asarray(original.step(raw),dtype=np.float32)
            if actual.tobytes() != expected.tobytes():
                raise AssertionError(f"{name} frame{index}: output differs at {np.flatnonzero(actual!=expected).tolist()}")
            state = bytes(translated.memory)[0x90:]
            if state != original.state()[0x90:]:
                raise AssertionError(f"{name} frame{index}: numeric state differs")
            inputs.update(raw.tobytes()); outputs.update(actual.tobytes()); states.update(state)
        cases.append({"name":name,"frames":len(frames),"all_60_output_floats_bit_exact":True,
                      "numeric_state_0x90_to_0x310_bit_exact":True,
                      "inputs_sha256":inputs.hexdigest(),"outputs_sha256":outputs.hexdigest(),
                      "numeric_states_sha256":states.hexdigest()})
    return {"dll_sha256":EXPECTED_SHA256,"method":"Unicorn x86-64 isolated numeric instruction emulation",
            "native_vendor_process_started":False,"windows_imports_executed":False,
            "hardware_accessed":False,"frames_compared":sum(c["frames"] for c in cases),"cases":cases,
            "limitations":["Finite synthetic trajectories do not prove all possible numerical inputs",
                           "Inference output parity, real images, camera transport and user accuracy remain unverified",
                           "Eye postprocessing and calibrated gaze are separate unfinished paths"]}

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dll",required=True,type=Path)
    parser.add_argument("--output",required=True,type=Path)
    args=parser.parse_args()
    result=verify(args.dll)
    with args.output.open("x") as stream:
        json.dump(result,stream,indent=2);stream.write("\n")
    print(f"Compared {result['frames_compared']} synthetic frames: bit-exact outputs and numeric state")

if __name__=="__main__":main()
