import ctypes as C
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from sranipal_linux.openvr_ipd import query_openvr_ipd,DEFAULT_IPD_METERS

FAKE=r'''
#include <stdint.h>
#include <string.h>
static int init_error,interface_error,property_error,shutdowns,property_calls;
static float reading;
static float get_property(uint32_t device,int property,int *error) {
    property_calls++;
    if(device!=0 || property!=2003) { *error=999;return 0; }
    *error=property_error;return reading;
}
static void *table[24];
void configure(int i,int f,int p,float v) {
    init_error=i;interface_error=f;property_error=p;reading=v;shutdowns=0;property_calls=0;
    table[23]=(void*)get_property;
}
intptr_t VR_InitInternal(int *error,int type) { *error=type==3?init_error:777;return 1; }
void *VR_GetGenericInterface(const char *name,int *error) {
    if(strcmp(name,"FnTable:IVRSystem_026")) { *error=778;return 0; }
    *error=interface_error;return interface_error?0:table;
}
void VR_ShutdownInternal(void) { shutdowns++; }
int get_shutdowns(void) { return shutdowns; }
int get_property_calls(void) { return property_calls; }
'''

class OpenVRIPDTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cc=shutil.which('cc')
        if not cc:raise unittest.SkipTest('C compiler unavailable')
        cls.tmp=tempfile.TemporaryDirectory();cls.addClassCleanup(cls.tmp.cleanup)
        root=Path(cls.tmp.name);source=root/'fake.c';source.write_text(FAKE)
        cls.path=root/'fake.so'
        subprocess.run([cc,'-shared','-fPIC','-o',str(cls.path),str(source)],check=True,capture_output=True)
        cls.fake=C.CDLL(str(cls.path));cls.fake.configure.argtypes=[C.c_int,C.c_int,C.c_int,C.c_float]
        header=Path('/usr/include/openvr/openvr_capi.h')
        if header.exists():
            check=root/'layout.c'
            check.write_text('#include <stddef.h>\n#include <openvr/openvr_capi.h>\n'
                '_Static_assert(offsetof(struct VR_IVRSystem_FnTable,GetFloatTrackedDeviceProperty)==23*sizeof(void*),"OpenVR slot");\n')
            subprocess.run([cc,'-c',str(check),'-o',str(root/'layout.o')],check=True,capture_output=True)

    def query(self,init=0,interface=0,prop=0,value=.064):
        self.fake.configure(init,interface,prop,value)
        return query_openvr_ipd(str(self.path))

    def test_successful_query_uses_hmd_property_and_shuts_down(self):
        reading=self.query()
        self.assertTrue(reading.system_available);self.assertEqual(reading.property_error,0)
        self.assertAlmostEqual(reading.selected_meters(),.064)
        self.assertEqual((self.fake.get_property_calls(),self.fake.get_shutdowns()),(1,1))

    def test_runtime_or_interface_error_uses_fallback_with_correct_cleanup(self):
        reading=self.query(init=101)
        self.assertEqual((reading.init_error,reading.selected_meters()),(101,DEFAULT_IPD_METERS))
        self.assertEqual(self.fake.get_shutdowns(),0)
        reading=self.query(interface=105)
        self.assertEqual((reading.init_error,reading.selected_meters()),(105,DEFAULT_IPD_METERS))
        self.assertEqual(self.fake.get_shutdowns(),1)

    def test_property_error_is_preserved_and_uses_fallback(self):
        reading=self.query(prop=4)
        self.assertTrue(reading.system_available);self.assertEqual(reading.property_error,4)
        self.assertEqual(reading.selected_meters(),DEFAULT_IPD_METERS)
        self.assertEqual(self.fake.get_shutdowns(),1)
