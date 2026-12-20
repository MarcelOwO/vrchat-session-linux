"""SRanipal 1.3.1.1 lip-v2 numerical postprocessing translation.

Source: LPredictionModule.dll SHA256
efd0df3462d76824f4cea61c40fd727d9ba137b1f62eec2219183c3cccf68b1f,
numeric initialization VA0x180006e2c..7091, kernel VA0x180007390..7d4e.
No vendor code/assets are included. Original memory offsets remain explicit
to support independent comparison with the isolated instruction oracle.
This is not hardware tracking, camera preprocessing, or calibrated gaze.
"""
import struct
import numpy as np

F = np.float32
PRESENCE_THRESHOLD = .4

class LipPostprocessor:
    def __init__(self):
        self.memory = bytearray(0x310)
        self.values = np.frombuffer(self.memory, dtype="<f4")
        # Process allocates and zeroes 60 outputs before every kernel call.
        self.output = np.zeros(60, dtype=np.float32)
        self.values[0x90//4:0x110//4] = F(.5)
        self.values[0x98//4] = F(.7)
        for offset in (0x12c,0x140,0x160):
            self.values[offset//4:offset//4+4] = F(.5)
        self.setf(0x170, 20.5)
        self.setf(0x174, .001)
        self.setf(0x304, .5)
        self.setf(0x308, .25)

    def getf(self, offset):
        return self.values[offset//4]

    def setf(self, offset, value):
        self.values[offset//4] = F(value)

    def geti(self, offset):
        return struct.unpack_from("<i", self.memory, offset)[0]

    def seti(self, offset, value):
        value = (int(value)+2**31) % 2**32 - 2**31
        struct.pack_into("<i", self.memory, offset, value)

    @property
    def expressions_active(self):
        return self.geti(0x114) > 25

    def _split(self, value, neutral, first, second):
        if neutral > value:
            self.output[first] = F(F(neutral-value)/neutral)
        else:
            self.output[second] = F(F(value-neutral)/F(F(1)-neutral))

    def step(self, raw):
        raw = np.asarray(raw, dtype=np.float32)
        if raw.shape != (30,) or not np.all(np.isfinite(raw)) or np.any(raw < 0):
            raise ValueError("Expected 30 finite nonnegative model outputs")
        out = self.output
        out.fill(0)
        if float(raw[0]) < PRESENCE_THRESHOLD:
            if self.memory[0x118] == 1:
                self.seti(0x110, self.geti(0x110)+1)
            self.memory[0x118] = 1
            self.seti(0x114,0)
            if self.geti(0x110) > 25:
                out[:41] = 0
                out[37] = raw[0]
                for offset in (0x12c,0x140,0x160):
                    self.values[offset//4:offset//4+4] = F(.5)
                self.values[0x178//4:0x178//4+33] = 0
                self.values[0x280//4:0x280//4+33] = 0
                self.values[0x90//4:0x110//4] = F(.5)
                self.setf(0x98,.7)
            return out.copy()
        if self.memory[0x118] == 0:
            self.seti(0x114,self.geti(0x114)+1)
        self.memory[0x118] = 0
        self.seti(0x110,0)
        if not self.expressions_active:
            return out.copy()
        for i, source in enumerate((1,5,6,2)):
            self.setf(0x11c+i*4,raw[source])
        if self.geti(0x114) > 150:
            self.seti(0x13c,self.geti(0x13c)+1)
            if self.geti(0x13c) > 12:
                for i in range(4):
                    current = self.getf(0x11c+i*4)
                    diff = abs(F(current-self.getf(0x12c+i*4)))
                    if float(diff) < .2 or (i==3 and float(diff) < .55 and float(current) < .9):
                        self.setf(0x150+i*4,current)
                        p = F(self.getf(0x160+i*4)+self.getf(0x174))
                        gain = F(p/F(p+self.getf(0x170)))
                        new = F(F(F(current-self.getf(0x140+i*4))*gain)+self.getf(0x140+i*4))
                        self.setf(0x140+i*4,new)
                        self.setf(0x160+i*4,F(F(F(1)-gain)*p))
                        self.setf(0x12c+i*4,new)
                self.seti(0x13c,0)
        out[:40] = 0
        self._split(raw[1],self.getf(0x12c),0,1)
        if raw[2] > self.getf(0x138):
            out[2] = F(raw[2]-self.getf(0x138))
        out[3:5] = raw[3:5]
        self._split(raw[5],self.getf(0x130),5,6)
        self._split(raw[6],self.getf(0x134),7,8)
        out[9:32] = raw[7:30]
        for i in range(32):
            peak = self.getf(0x90+i*4)
            if out[i] > peak:
                peak = out[i]
                self.setf(0x90+i*4,peak)
            if i <= 26 or float(peak) >= .502:
                out[i] = F(out[i]/peak)
        out[41] = out[26]
        if float(out[31]) > .4:
            out[26] = F(float(out[26])*1.5)
            out[27:31] = 0
        if out[30] > out[29]:
            out[29] = 0
        else:
            out[30] = 0
        if out[27] > out[28]:
            out[28] = 0
        else:
            out[27] = 0
        if float(out[30]) > .1:
            out[32] = F(float(out[30])+.2+float(out[27])*.2+float(out[28])*.2)
            out[26] = 1
        elif float(out[29]) > .2 and float(out[3]) < .6 and float(out[26]) > .2:
            out[32] = F(float(out[29])+.12+float(out[27])*.2+float(out[28])*.2)
            out[26] = 1
        elif float(out[27]) > .2 and float(out[3]) < .6 and float(out[26]) > .3:
            out[32] = F(float(out[29])*.2+float(out[27])+.12+float(out[30])*.2)
            out[26] = 1
        elif float(out[28]) > .2 and float(out[3]) < .6 and float(out[26]) > .3:
            out[32] = F(float(out[29])*.2+float(out[28])+.12+float(out[30])*.2)
            out[26] = 1
        elif float(out[26]) < .4:
            out[26] = F(out[26]/F(.4))
            out[32] = 0
        else:
            out[32] = F(F(out[26]-F(.4))/F(.6))
            out[26] = 1
        if float(out[3]) < .05:
            out[26:33] = 0
        for i in range(33):
            self.setf(0x1fc+i*4,out[i])
            p = F(self.getf(0x280+i*4)+self.getf(0x308))
            gain = F(p/F(p+self.getf(0x304)))
            previous = self.getf(0x178+i*4)
            filtered = F(F(F(out[i]-previous)*gain)+previous)
            self.setf(0x280+i*4,F(F(F(1)-gain)*p))
            self.setf(0x178+i*4,filtered)
            out[i] = filtered
        if float(out[32]) > .05:
            out[26] = 1
        out[33] = F(out[28]*out[29])
        out[34] = F(out[27]*out[29])
        out[35] = F(out[28]*out[30])
        out[36] = F(out[27]*out[30])
        return out.copy()
