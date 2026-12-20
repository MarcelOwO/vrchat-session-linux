using System;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Runtime.Loader;
using System.Security.Cryptography;

if (args.Length != 1) throw new ArgumentException("Expected path to original calibration Assembly-CSharp.dll");
var path=Path.GetFullPath(args[0]);var directory=Path.GetDirectoryName(path)!;
AssemblyLoadContext.Default.Resolving+=(context,name)=> {
    var candidate=Path.Combine(directory,name.Name+".dll");
    return File.Exists(candidate)?context.LoadFromAssemblyPath(candidate):null;
};
var assembly=AssemblyLoadContext.Default.LoadFromAssemblyPath(path);
void Check(string name,int size,params (string name,int offset)[] fields) {
    var type=assembly.GetType(name,true)!;
    if (Marshal.SizeOf(type)!=size) throw new Exception($"Unexpected size for {name}");
    foreach(var field in fields)
        if ((int)Marshal.OffsetOf(type,field.name)!=field.offset) throw new Exception($"Unexpected offset for {name}.{field.name}");
    Console.WriteLine($"PASS {name} size={size}");
}
Check("ViveSR.anipal.Eye.VerboseData",200,("left",0),("right",48),("combined",96),("tracking_improvements",152));
Check("ViveSR.anipal.Eye.EyeData",216,("no_user",0),("frame_sequence",4),("timestamp",8),("verbose_data",16));
Check("ViveSR.anipal.Eye.EyeData_v2",240,("no_user",0),("frame_sequence",4),("timestamp",8),("verbose_data",16),("expression_data",216));
Check("ViveSR.anipal.Eye.GazeRayParameter",8,("sensitive_factor",0));
Check("ViveSR.anipal.Eye.EyeParameter",8,("gaze_ray_parameter",0));
var calibration=assembly.GetType("ViveSR.anipal.Eye.Calibration.SRanipal_Eye_Calibration",true)!;
var command=calibration.GetNestedType("CommandType",BindingFlags.Public|BindingFlags.NonPublic)!;
foreach(var (name,value) in new[] {("CALIBRATION_SET_LENS",7),("CALIBRATION_START",8),
        ("CALIBRATION_CLEAR",9),("CALIBRATION_COLLECT_3D_DATA",10),
        ("CALIBRATION_COMPUTE_AND_APPLY",11),("CALIBRATION_STOP",12)}) {
    var member=command.GetField(name,BindingFlags.Static|BindingFlags.Public)!;
    if ((int)member.GetRawConstantValue()! != value) throw new Exception($"Unexpected calibration command {name}");
    Console.WriteLine($"PASS {name}={value}");
}
var firstpass=AssemblyLoadContext.Default.LoadFromAssemblyPath(Path.Combine(directory,"Assembly-CSharp-firstpass.dll"));
var property=firstpass.GetType("Valve.VR.ETrackedDeviceProperty",true)!;
var ipd=property.GetField("Prop_UserIpdMeters_Float",BindingFlags.Public|BindingFlags.Static)!;
if ((int)ipd.GetRawConstantValue()! != 2003) throw new Exception("Unexpected OpenVR IPD property");
var errors=firstpass.GetType("Valve.VR.ETrackedPropertyError",true)!;
if ((int)errors.GetField("TrackedProp_Success")!.GetRawConstantValue()! != 0)
    throw new Exception("Unexpected OpenVR property success value");
var utils=assembly.GetType("ViveSR.anipal.Eye.Calibration.SRanipal_SteamVRUtils",true)!;
var ipdMethod=utils.GetMethod("GetSystemIPD",BindingFlags.Static|BindingFlags.Public|BindingFlags.NonPublic)!;
var hash=Convert.ToHexString(SHA256.HashData(ipdMethod.GetMethodBody()!.GetILAsByteArray()!)).ToLowerInvariant();
if(hash!="a1ee9d45186e9f0b10fd52a42761467f86bc060a5b8be7f6448372c892cbd928")
    throw new Exception("Unexpected GetSystemIPD method body");
Console.WriteLine("PASS OpenVR IPD property and original method identity");
