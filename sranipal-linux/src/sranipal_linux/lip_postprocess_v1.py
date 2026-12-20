"""Experimental legacy lip numeric translation, independent of vendor DLLs."""
import numpy as np
from .lip_postprocess import LipPostprocessor,F,PRESENCE_THRESHOLD

class LipPostprocessorV1(LipPostprocessor):
    def __init__(self):
        super().__init__()
        self.setf(0x90,.7);self.setf(0x98,.5)
        # Original writes an extra float past its 27-float allocation. Keep a
        # private slot for emulation, but expose only the copied 27 values.
        self.output=np.zeros(28,dtype=np.float32)

    def step(self,raw):
        raw=np.asarray(raw,dtype=np.float32)
        if raw.shape!=(30,) or not np.all(np.isfinite(raw)) or np.any(raw<0):
            raise ValueError('Expected 30 finite nonnegative model outputs')
        out=self.output;out.fill(0)
        if float(raw[0])<PRESENCE_THRESHOLD:
            if self.memory[0x118]==1:self.seti(0x110,self.geti(0x110)+1)
            self.memory[0x118]=1;self.seti(0x114,0)
            if self.geti(0x110)>25:
                out[:27]=0;out[26]=raw[0]
                for offset in (0x12c,0x140,0x160):self.values[offset//4:offset//4+4]=F(.5)
                self.values[0x178//4:0x178//4+27]=0
                self.values[0x280//4:0x280//4+27]=0
                self.values[0x90//4:0x90//4+27]=F(.5);self.setf(0x90,.7)
            return out[:27].copy()
        if self.memory[0x118]==0:self.seti(0x114,self.geti(0x114)+1)
        self.memory[0x118]=0;self.seti(0x110,0)
        if not self.expressions_active:return out[:27].copy()
        for i,source in enumerate((1,5,6)):self.setf(0x11c+i*4,raw[source])
        if self.geti(0x114)>150:
            self.seti(0x13c,self.geti(0x13c)+1)
            if self.geti(0x13c)>12:
                for i in range(4):
                    current=self.getf(0x11c+i*4);diff=abs(F(current-self.getf(0x12c+i*4)))
                    if float(diff)<.2 or (i==3 and float(diff)<.55 and float(current)<.9):
                        self.setf(0x150+i*4,current)
                        p=F(self.getf(0x160+i*4)+self.getf(0x174));gain=F(p/F(p+self.getf(0x170)))
                        new=F(F(F(current-self.getf(0x140+i*4))*gain)+self.getf(0x140+i*4))
                        self.setf(0x140+i*4,new);self.setf(0x160+i*4,F(F(F(1)-gain)*p));self.setf(0x12c+i*4,new)
                self.seti(0x13c,0)
        self._split(raw[1],self.getf(0x12c),1,2)
        if raw[2]>self.getf(0x138):out[0]=F(raw[2]-self.getf(0x138))
        out[3:5]=raw[3:5]
        self._split(raw[5],self.getf(0x130),24,25)
        self._split(raw[6],self.getf(0x134),7,8)
        out[5]=F(F(raw[7]+raw[8])*F(.5));out[6]=raw[9]
        for dst,src in ((9,10),(10,11),(11,12),(12,13),(13,14),(14,15),(19,16),(22,17),(23,18),(20,19),(21,20),(16,21),(15,22),(17,23),(26,24)):
            out[dst]=raw[src]
        for src,a,b in ((10,22,23),(11,20,21)):
            if raw[src]>F(.05):
                adjustment=F(raw[src]*F(.7));out[a]=F(out[a]-adjustment);out[b]=F(out[b]-adjustment)
        for i in range(26):
            peak=self.getf(0x90+i*4)
            if out[i]>peak:peak=out[i];self.setf(0x90+i*4,peak)
            out[i]=F(out[i]/peak)
        for i in range(26):
            self.setf(0x1fc+i*4,out[i]);p=F(self.getf(0x280+i*4)+self.getf(0x308))
            gain=F(p/F(p+self.getf(0x304)));previous=self.getf(0x178+i*4)
            filtered=F(F(F(out[i]-previous)*gain)+previous)
            self.setf(0x280+i*4,F(F(F(1)-gain)*p));self.setf(0x178+i*4,filtered);out[i]=filtered
        out[27]=raw[0]
        return out[:27].copy()
