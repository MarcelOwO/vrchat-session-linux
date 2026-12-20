"""Local one-attempt USB bookkeeping, independent of syscall submission."""
class UsbStartup:
    def __new__(cls,*,backend=None):
        if cls is UsbStartup:
            from .wire_backend import wire_backend
            if wire_backend(backend)=='rust':
                from .rust_usb import RustUsbStartup
                return object.__new__(RustUsbStartup)
        return object.__new__(cls)
    def __init__(self,*,backend=None):
        self.backend='python';self._query=0;self._probe=0;self._channels=[0]*12;self.closed=False
    def close(self):self.closed=True
    def _step(self,action,channel=0,option=0):
        if self.closed:raise RuntimeError('USB startup state is closed')
        error='USB operation already attempted or channel state disallows this operation'
        if action in (1,2):
            if self._query or any(self._channels):raise RuntimeError(error)
            if action==2:self._query=1
        elif action==3:
            if self._query!=1:raise RuntimeError(error)
            self._query=2
        elif action==4:
            if self._probe or any(self._channels):raise RuntimeError(error)
            self._probe=1
        elif action==5:
            if option not in (2,3):raise ValueError('Unknown clock method')
            if self._probe!=1:raise RuntimeError(error)
            self._probe=option
        elif action in (6,7,8):
            if type(channel) is not int or not 0<=channel<12:raise ValueError('Expected channel index 0..11')
            if option not in (0,1):raise ValueError('Unknown channel operation')
            expected=(2 if option else 3) if action==8 else (0 if option else 1)
            if self._channels[channel]!=expected:raise RuntimeError(error)
            if action==7:self._channels[channel]=2 if option else 3
            if action==8:self._channels[channel]=1 if option else 0
        elif action not in (0,9):raise ValueError('Unknown startup action')
        result=0
        if action==9:
            if 0 not in self._channels:raise RuntimeError('All local USB channel slots are in use or uncertain')
            result=self._channels.index(0)
        return (self._query,self._probe,sum(1<<i for i,v in enumerate(self._channels) if v==1),
                sum(1<<i for i,v in enumerate(self._channels) if v),result)
    def snapshot(self):return self._step(0)[:4]
    @property
    def has_open(self):return bool(self._step(0)[2])
    def query_check(self):self._step(1)
    def begin_query(self):self._step(2)
    def complete_query(self):self._step(3)
    def begin_probe(self):self._step(4)
    def complete_probe(self,method):
        if method not in ('legacy','ctrl1'):raise ValueError('Unknown clock method')
        self._step(5,option=2 if method=='legacy' else 3)
    def check_channel(self,channel,opening):self._step(6,channel,int(opening))
    def begin_channel(self,channel,opening):self._step(7,channel,int(opening))
    def complete_channel(self,channel,opening):self._step(8,channel,int(opening))
    def next_unused(self):return self._step(9)[4]
