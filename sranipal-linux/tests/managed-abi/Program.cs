using System.Reflection;
using System.Runtime.InteropServices;
using System.Runtime.Loader;
using System.Buffers.Binary;

if (!OperatingSystem.IsLinux()) throw new PlatformNotSupportedException("This harness verifies the Linux SRanipal bridge.");
if (args.Length < 2 || args.Length > 3)
    throw new ArgumentException("Usage: ManagedAbi <patched-module.dll> <VRCFaceTracking-app-directory> [--bridge | --frame-bridge]");
var modulePath = Path.GetFullPath(args[0]);
var appDirectory = Path.GetFullPath(args[1]);
AssemblyLoadContext.Default.Resolving += (_, name) => {
    var path = Path.Combine(appDirectory, name.Name + ".dll");
    return File.Exists(path) ? AssemblyLoadContext.Default.LoadFromAssemblyPath(path) : null;
};
var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(modulePath);
void Check(string name, int size, params (string name, int offset)[] fields) {
    var type = assembly.GetType(name, throwOnError: true)!;
    var actual = Marshal.SizeOf(type);
    if (actual != size) throw new Exception($"{name}: size {actual}, expected {size}");
    foreach (var field in fields) {
        var offset = (int)Marshal.OffsetOf(type, field.name);
        if (offset != field.offset)
            throw new Exception($"{name}.{field.name}: offset {offset}, expected {field.offset}");
    }
    Console.WriteLine($"PASS {name}: {actual} bytes");
}
Check("ViveSR.anipal.Eye.SingleEyeData", 48,
    ("eye_data_validata_bit_mask", 0), ("gaze_origin_mm", 8),
    ("gaze_direction_normalized", 20), ("pupil_diameter_mm", 32),
    ("eye_openness", 36), ("pupil_position_in_sensor_area", 40));
Check("ViveSR.anipal.Eye.CombinedEyeData", 56,
    ("eye_data", 0), ("convergence_distance_validity", 48), ("convergence_distance_mm", 52));
Check("ViveSR.anipal.Eye.VerboseData", 200,
    ("left", 0), ("right", 48), ("combined", 96), ("tracking_improvements", 152));
Check("ViveSR.anipal.Eye.EyeData_v2", 240,
    ("no_user", 0), ("frame_sequence", 4), ("timestamp", 8),
    ("verbose_data", 16), ("expression_data", 216));
Check("ViveSR.anipal.Lip.LipData_v2", 256,
    ("frame", 0), ("time", 4), ("image", 8), ("prediction_data", 16));
Console.WriteLine("Managed layout matches the x86_64 Linux shim contract.");

if (args.Length == 3) {
    bool testLoopback = args[2] == "--bridge";
    if (!testLoopback && args[2] != "--frame-bridge") throw new ArgumentException("Unknown option");
    var api = assembly.GetType("ViveSR.anipal.SRanipal_API", true)!;
    var initial = api.GetMethod("Initial", BindingFlags.NonPublic | BindingFlags.Static)!;
    var initRuntime = api.GetMethod("InitialRuntime")!;
    var releaseRuntime = api.GetMethod("ReleaseRuntime")!;
    var eyeApi = assembly.GetType("ViveSR.anipal.Eye.SRanipal_Eye_API", true)!;
    var lipApi = assembly.GetType("ViveSR.anipal.Lip.SRanipal_Lip_API", true)!;
    var emptyDirectory = Path.Combine(Path.GetTempPath(), "sranipal-abi-" + Guid.NewGuid());
    Directory.CreateDirectory(emptyDirectory);
    var previousHid = Environment.GetEnvironmentVariable("SRANIPAL_LINUX_HID_NODE");
    var previousDirectory = Environment.GetEnvironmentVariable("SRANIPAL_LINUX_FRAME_DIR");
    var previousWait = Environment.GetEnvironmentVariable("SRANIPAL_LINUX_WAIT_FOR_PRODUCER");
    Environment.SetEnvironmentVariable("SRANIPAL_LINUX_WAIT_FOR_PRODUCER",null);
    Environment.SetEnvironmentVariable("SRANIPAL_LINUX_FRAME_DIR", emptyDirectory);
    if (NativeClock.SetEnvironment("SRANIPAL_LINUX_FRAME_DIR",emptyDirectory,1)!=0) throw new Exception("setenv failed");
    try {
        if (NativeClock.SetEnvironment("SRANIPAL_LINUX_HID_NODE","frame",1)!=0) throw new Exception("setenv failed");
        initRuntime.Invoke(null, null);
        foreach (var kind in new[] { 2, 3 }) {
            int result = Convert.ToInt32(initial.Invoke(null, new object[] { kind, IntPtr.Zero }));
            if (result != 1023) throw new Exception($"Initial({kind}) returned {result}, expected DEVICE_NOT_FOUND=1023");
        }
        var eye = Activator.CreateInstance(assembly.GetType("ViveSR.anipal.Eye.EyeData_v2", true)!);
        var lip = Activator.CreateInstance(assembly.GetType("ViveSR.anipal.Lip.LipData_v2", true)!);
        if (Convert.ToInt32(eyeApi.GetMethod("GetEyeData_v2")!.Invoke(null, new[] { eye })) != -2)
            throw new Exception("GetEyeData_v2 did not return NOT_INITIAL");
        if (Convert.ToInt32(lipApi.GetMethod("GetLipData_v2")!.Invoke(null, new[] { lip })) != -2)
            throw new Exception("GetLipData_v2 did not return NOT_INITIAL");
        if ((bool)eyeApi.GetMethod("IsViveProEye")!.Invoke(null, null)!)
            throw new Exception("IsViveProEye reported hardware without a frame");
        releaseRuntime.Invoke(null, null);
        releaseRuntime.Invoke(null, null);
        initRuntime.Invoke(null, null);
        if (Convert.ToInt32(initial.Invoke(null, new object[] { 2, IntPtr.Zero })) != 1023)
            throw new Exception("Reinitialization failed");
        Console.WriteLine("PASS managed P/Invoke resolver, missing-frame errors, teardown and reinitialization.");

        // Exercise the module's real P/Invoke declarations with synthetic
        // producer frames. Values are not derived from a physical headset.
        void PutInt(byte[] value, int offset, int number) => BinaryPrimitives.WriteInt32LittleEndian(value.AsSpan(offset), number);
        void PutFloat(byte[] value, int offset, float number) => PutInt(value, offset, BitConverter.SingleToInt32Bits(number));
        string frameDirectory = emptyDirectory;
        void Publish(string name, int kind, byte[] body) {
            if (NativeClock.GetTime(1, out var ts) != 0) throw new Exception("clock_gettime failed");
            ulong ns = checked((ulong)ts.Seconds * 1_000_000_000UL + (ulong)ts.Nanoseconds);
            var packet = new byte[24 + body.Length];
            "SRLINUX1"u8.CopyTo(packet);
            PutInt(packet,8,kind);PutInt(packet,12,body.Length);
            BinaryPrimitives.WriteUInt64LittleEndian(packet.AsSpan(16),ns);
            body.CopyTo(packet,24);
            var temporary=Path.Combine(frameDirectory,Guid.NewGuid().ToString());
            File.WriteAllBytes(temporary,packet);File.Move(temporary,Path.Combine(frameDirectory,name+".frame"),true);
        }
        var eyeBytes=new byte[240];
        PutInt(eyeBytes,4,123);PutInt(eyeBytes,8,456);
        BinaryPrimitives.WriteUInt64LittleEndian(eyeBytes.AsSpan(16),31);
        PutFloat(eyeBytes,16+20,.25f);PutFloat(eyeBytes,16+36,.75f);PutFloat(eyeBytes,216,.2f);
        var lipBytes=new byte[248];PutInt(lipBytes,0,321);PutInt(lipBytes,4,654);PutFloat(lipBytes,8,.625f);
        // The VRCFaceTracking mapping combines SRanipal JawOpen (3) and MouthApeShape (4).
        PutFloat(lipBytes,8+3*4,.375f);PutFloat(lipBytes,8+4*4,.125f);
        Publish("eye",2,eyeBytes);Publish("lip",3,lipBytes);
        if (Convert.ToInt32(initial.Invoke(null,new object[] { 2,IntPtr.Zero }))!=0 ||
            Convert.ToInt32(initial.Invoke(null,new object[] { 3,IntPtr.Zero }))!=0)
            throw new Exception("Synthetic frames did not initialize the bridge");
        var eyeArgs=new[] { Activator.CreateInstance(assembly.GetType("ViveSR.anipal.Eye.EyeData_v2",true)!) };
        var lipArgs=new[] { Activator.CreateInstance(assembly.GetType("ViveSR.anipal.Lip.LipData_v2",true)!) };
        if (Convert.ToInt32(eyeApi.GetMethod("GetEyeData_v2")!.Invoke(null,eyeArgs))!=0 ||
            Convert.ToInt32(lipApi.GetMethod("GetLipData_v2")!.Invoke(null,lipArgs))!=0)
            throw new Exception("Module could not read synthetic frames");
        object Field(object obj,string name)=>obj.GetType().GetField(name)!.GetValue(obj)!;
        if ((int)Field(eyeArgs[0]!,"frame_sequence")!=123 || (int)Field(eyeArgs[0]!,"timestamp")!=456)
            throw new Exception("Eye metadata did not reach the managed module");
        var left=Field(Field(eyeArgs[0]!,"verbose_data"),"left");
        if (Math.Abs((float)Field(left,"eye_openness")-.75f)>1e-6f)
            throw new Exception("Eye openness did not reach the managed module");
        if ((int)Field(lipArgs[0]!,"frame")!=321 || (int)Field(lipArgs[0]!,"time")!=654)
            throw new Exception("Lip metadata did not reach the managed module");
        var lipPtr=Marshal.AllocHGlobal(256);
        try {
            Marshal.StructureToPtr(lipArgs[0]!,lipPtr,false);
            if (Math.Abs(BitConverter.Int32BitsToSingle(Marshal.ReadInt32(lipPtr,16))-.625f)>1e-6f)
                throw new Exception("Lip weight did not reach the managed module");
        } finally { Marshal.FreeHGlobal(lipPtr); }
        Console.WriteLine("PASS synthetic eye and lip data through the module's managed SRanipal imports.");
        var moduleType=assembly.GetType("SRanipalExtTrackingInterface.SRanipalExtTrackingInterface",true)!;
        var module=Activator.CreateInstance(moduleType)!;
        var loggerType=Assembly.Load("Microsoft.Extensions.Logging.Abstractions").GetType("Microsoft.Extensions.Logging.Abstractions.NullLogger",true)!;
        moduleType.GetField("Logger")!.SetValue(module,loggerType.GetProperty("Instance")!.GetValue(null));
        moduleType.GetField("isViveProEye",BindingFlags.NonPublic|BindingFlags.Static)!.SetValue(null,true);
        var updateEye=moduleType.GetMethod("UpdateEye",BindingFlags.NonPublic|BindingFlags.Instance)!;
        var updateMouth=moduleType.GetMethod("UpdateMouth",BindingFlags.NonPublic|BindingFlags.Instance)!;
        if (!(bool)updateEye.Invoke(module,null)! || !(bool)updateMouth.Invoke(module,null)!)
            throw new Exception("Module failed to update from synthetic frames");
        var unified=AppDomain.CurrentDomain.GetAssemblies().SelectMany(a=>a.GetTypes()).Single(t=>t.Name=="UnifiedTracking");
        var dataField=unified.GetField("Data",BindingFlags.Static|BindingFlags.Public)!;
        var udata=dataField.GetValue(null)!;
        var ueye=Field(udata,"Eye");var uleft=Field(ueye,"Left");
        if (Math.Abs((float)Field(uleft,"Openness")-.75f)>1e-6f)
            throw new Exception("Eye openness did not reach VRCFaceTracking unified data");
        var gaze=Field(uleft,"Gaze");
        if (Math.Abs((float)Field(gaze,"x")+.25f)>1e-6f)
            throw new Exception("Eye gaze did not reach VRCFaceTracking with the module's expected X conversion");
        var shapes=(Array)Field(udata,"Shapes");
        var expressionType=AppDomain.CurrentDomain.GetAssemblies().SelectMany(a=>a.GetTypes()).Single(t=>t.FullName=="VRCFaceTracking.Core.Params.Expressions.UnifiedExpressions");
        var jawRight=Convert.ToInt32(Enum.Parse(expressionType,"JawRight"));
        var jawOpen=Convert.ToInt32(Enum.Parse(expressionType,"JawOpen"));
        var mouthClosed=Convert.ToInt32(Enum.Parse(expressionType,"MouthClosed"));
        var wideLeft=Convert.ToInt32(Enum.Parse(expressionType,"EyeWideLeft"));
        if (Math.Abs((float)Field(shapes.GetValue(jawOpen)!,"Weight")-.5f)>1e-6f ||
            Math.Abs((float)Field(shapes.GetValue(mouthClosed)!,"Weight")-.125f)>1e-6f ||
            Math.Abs((float)Field(shapes.GetValue(jawRight)!,"Weight")-.625f)>1e-6f ||
            Math.Abs((float)Field(shapes.GetValue(wideLeft)!,"Weight")-.2f)>1e-6f)
            throw new Exception("Eye or lip expression did not reach VRCFaceTracking unified data");
        var eyeImage=unified.GetField("EyeImageData",BindingFlags.Static|BindingFlags.Public)!.GetValue(null)!;
        var lipImage=unified.GetField("LipImageData",BindingFlags.Static|BindingFlags.Public)!.GetValue(null)!;
        if ((bool)Field(eyeImage,"SupportsImage") || (bool)Field(lipImage,"SupportsImage"))
            throw new Exception("Module reported preview support when no image was published");
        var eyeWithPreview=new byte[240+20224];eyeBytes.CopyTo(eyeWithPreview,0);
        Array.Fill(eyeWithPreview,(byte)17,240+224,20000);
        var lipWithPreview=new byte[248+320000];lipBytes.CopyTo(lipWithPreview,0);
        Array.Fill(lipWithPreview,(byte)39,248,320000);
        Publish("eye",2,eyeWithPreview);Publish("lip",3,lipWithPreview);
        updateEye.Invoke(module,null);updateMouth.Invoke(module,null);
        eyeImage=unified.GetField("EyeImageData",BindingFlags.Static|BindingFlags.Public)!.GetValue(null)!;
        lipImage=unified.GetField("LipImageData",BindingFlags.Static|BindingFlags.Public)!.GetValue(null)!;
        if (!(bool)Field(eyeImage,"SupportsImage") || !(bool)Field(lipImage,"SupportsImage"))
            throw new Exception("Module did not enable published previews");
        var ep=(byte[])Field(eyeImage,"ImageData");var lp=(byte[])Field(lipImage,"ImageData");
        if (!ep.AsSpan(0,4).SequenceEqual(new byte[]{17,17,17,255}) ||
            !lp.AsSpan(0,4).SequenceEqual(new byte[]{39,39,39,255}))
            throw new Exception("Preview grayscale-to-RGBA conversion failed");
        Array.Fill(eyeWithPreview,(byte)41,240+224,20000);
        Array.Fill(lipWithPreview,(byte)83,248,320000);
        Publish("eye",2,eyeWithPreview);Publish("lip",3,lipWithPreview);
        if (!(bool)updateEye.Invoke(module,null)!) throw new Exception("Repeated eye metadata rejected");
        if (!(bool)updateMouth.Invoke(module,null)!) throw new Exception("Repeated facial metadata rejected");
        eyeImage=unified.GetField("EyeImageData",BindingFlags.Static|BindingFlags.Public)!.GetValue(null)!;
        lipImage=unified.GetField("LipImageData",BindingFlags.Static|BindingFlags.Public)!.GetValue(null)!;
        if (!(bool)Field(eyeImage,"SupportsImage") || ((byte[])Field(eyeImage,"ImageData"))[0]!=41 ||
            !(bool)Field(lipImage,"SupportsImage") ||
            ((byte[])Field(lipImage,"ImageData"))[0]!=83)
            throw new Exception("Module failed to select the matching preview");
        // A wearable publication has measured gaze but no image or predicted shapes.
        var measuredEye = new byte[240 + 200];
        eyeBytes.CopyTo(measuredEye, 0);
        PutFloat(measuredEye, 16 + 36, .375f);
        measuredEye.AsSpan(16, 200).CopyTo(measuredEye.AsSpan(240));
        Publish("eye", 2, measuredEye);
        if (!(bool)updateEye.Invoke(module, null)!) throw new Exception("Wearable eye data was rejected");
        var measuredData = unified.GetField("Data")!.GetValue(null)!;
        var measuredLeft = Field(Field(measuredData, "Eye"), "Left");
        var measuredShapes = (Array)Field(measuredData, "Shapes");
        eyeImage = unified.GetField("EyeImageData")!.GetValue(null)!;
        if ((float)Field(measuredLeft, "Openness") != .375f ||
            (float)Field(Field(measuredLeft, "Gaze"), "x") != -.25f ||
            (float)Field(measuredShapes.GetValue(wideLeft)!, "Weight") != 4294967296f ||
            (bool)Field(eyeImage, "SupportsImage"))
            throw new Exception("Wearable update lost measured fields or retained an unavailable eye expression or preview");
        Publish("lip",3,lipBytes);
        if (!(bool)updateMouth.Invoke(module,null)!) throw new Exception("Weights-only publication rejected");
        lipImage=unified.GetField("LipImageData",BindingFlags.Static|BindingFlags.Public)!.GetValue(null)!;
        if ((bool)Field(lipImage,"SupportsImage")) throw new Exception("Stale facial preview remained available");
        Publish("eye",2,eyeBytes);Publish("lip",3,lipBytes);
        BinaryPrimitives.WriteUInt64LittleEndian(eyeBytes.AsSpan(16),0);
        Publish("eye",2,eyeBytes);
        if (!(bool)updateEye.Invoke(module,null)!) throw new Exception("Invalid eye sample should still be delivered");
        udata=dataField.GetValue(null)!;uleft=Field(Field(udata,"Eye"),"Left");
        if ((float)Field(uleft,"Openness")!=4294967296f ||
            (float)Field(Field(uleft,"Gaze"),"x")!=4294967296f)
            throw new Exception("Invalid eye fields retained stale data");
        BinaryPrimitives.WriteUInt64LittleEndian(eyeBytes.AsSpan(16),31);
        Console.WriteLine("PASS module eye and mouth update methods accepted synthetic frames.");
        // Exercise the real module lifecycle, including a producer outage and
        // recovery. Force the private monotonic deadline rather than sleeping.
        File.Delete(Path.Combine(emptyDirectory,"eye.frame"));File.Delete(Path.Combine(emptyDirectory,"lip.frame"));
        Environment.SetEnvironmentVariable("SRANIPAL_LINUX_WAIT_FOR_PRODUCER","0");
        var missing=moduleType.GetMethod("Initialize")!.Invoke(module,new object[] {true,true})!;
        if ((bool)Field(missing,"Item1") || (bool)Field(missing,"Item2"))
            throw new Exception("Explicit opt-out claimed an unavailable producer during initialization");
        moduleType.GetMethod("Teardown")!.Invoke(module,null);
        Environment.SetEnvironmentVariable("SRANIPAL_LINUX_WAIT_FOR_PRODUCER",null);
        var waiting=moduleType.GetMethod("Initialize")!.Invoke(module,new object[] {true,false})!;
        if (!(bool)Field(waiting,"Item1") || (bool)Field(waiting,"Item2"))
            throw new Exception("Waiting mode did not claim only the requested eye channel");
        var earlyStatus=moduleType.GetField("Status")!;
        earlyStatus.SetValue(module,Enum.Parse(earlyStatus.FieldType,"Active"));
        var earlyRetry=moduleType.GetField("nextEyeRetry",BindingFlags.Instance|BindingFlags.NonPublic)!;
        if ((long)earlyRetry.GetValue(module)!<=0)
            throw new Exception("Missing initial producer did not schedule a retry");
        Publish("eye",2,eyeBytes);
        void FinishRetries() {
            foreach (var name in new[]{"eyeRetryTask","lipRetryTask"}) {
                var field=moduleType.GetField(name,BindingFlags.Instance|BindingFlags.NonPublic)!;
                if (field.GetValue(module) is Task pending && !pending.Wait(3000))
                    throw new Exception($"{name} did not finish");
            }
            moduleType.GetMethod("Update")!.Invoke(module,null);
        }
        earlyRetry.SetValue(module,-1L);moduleType.GetMethod("Update")!.Invoke(module,null);FinishRetries();
        if ((long)earlyRetry.GetValue(module)!=0)
            throw new Exception("Late producer did not initialize");
        moduleType.GetMethod("Update")!.Invoke(module,null);
        udata=dataField.GetValue(null)!;uleft=Field(Field(udata,"Eye"),"Left");
        if (Math.Abs((float)Field(uleft,"Openness")-.75f)>1e-6f)
            throw new Exception("Late producer frame did not reach unified data");
        moduleType.GetMethod("Teardown")!.Invoke(module,null);
        Environment.SetEnvironmentVariable("SRANIPAL_LINUX_WAIT_FOR_PRODUCER","0");
        File.Delete(Path.Combine(emptyDirectory,"eye.frame"));
        Publish("eye",2,eyeBytes);Publish("lip",3,lipBytes);
        var initialized=moduleType.GetMethod("Initialize")!.Invoke(module,new object[] {true,true})!;
        if (!(bool)Field(initialized,"Item1") || !(bool)Field(initialized,"Item2"))
            throw new Exception("Module initialization did not enable both synthetic producers");
        var statusField=moduleType.GetField("Status")!;
        statusField.SetValue(module,Enum.Parse(statusField.FieldType,"Active"));
        File.Delete(Path.Combine(emptyDirectory,"eye.frame"));
        var update=moduleType.GetMethod("Update")!;
        update.Invoke(module,null);
        var eyeRetry=moduleType.GetField("nextEyeRetry",BindingFlags.Instance|BindingFlags.NonPublic)!;
        var lipRetry=moduleType.GetField("nextLipRetry",BindingFlags.Instance|BindingFlags.NonPublic)!;
        udata=dataField.GetValue(null)!;uleft=Field(Field(udata,"Eye"),"Left");shapes=(Array)Field(udata,"Shapes");
        if ((float)Field(uleft,"Openness")!=4294967296f || (float)Field(shapes.GetValue(wideLeft)!,"Weight")!=4294967296f ||
            Math.Abs((float)Field(shapes.GetValue(jawRight)!,"Weight")-.625f)>1e-6f)
            throw new Exception("Eye outage did not invalidate only eye data");
        if ((long)eyeRetry.GetValue(module)!<=0 || (long)lipRetry.GetValue(module)!=0)
            throw new Exception("Eye outage scheduled incorrect retries");
        // The registered SDK can temporarily have no frame (DATA_NOT_FOUND).
        // A returning producer should reach unified data on the next poll.
        long future = System.Diagnostics.Stopwatch.GetTimestamp() + 5 * System.Diagnostics.Stopwatch.Frequency;
        eyeRetry.SetValue(module,future);
        File.Delete(Path.Combine(emptyDirectory,"lip.frame"));
        update.Invoke(module,null);
        lipRetry.SetValue(module,future);
        Publish("eye",2,eyeBytes);
        update.Invoke(module,null);
        udata=dataField.GetValue(null)!;uleft=Field(Field(udata,"Eye"),"Left");shapes=(Array)Field(udata,"Shapes");
        if ((long)eyeRetry.GetValue(module)!=0 || (long)lipRetry.GetValue(module)!=future ||
            (float)Field(uleft,"Openness")!=.75f || (float)Field(shapes.GetValue(jawRight)!,"Weight")!=4294967296f)
            throw new Exception("Returning gaze did not resume on the first poll before the reinitialization deadline");
        Publish("lip",3,lipBytes);
        update.Invoke(module,null);
        udata=dataField.GetValue(null)!;shapes=(Array)Field(udata,"Shapes");
        if ((long)lipRetry.GetValue(module)!=0 || (float)Field(shapes.GetValue(jawRight)!,"Weight")!=.625f)
            throw new Exception("Returning jaw did not resume on the first poll before the reinitialization deadline");
        Console.WriteLine("PASS eye and facial frames resume independently before the SDK retry deadline.");
        File.Delete(Path.Combine(emptyDirectory,"eye.frame"));
        File.Delete(Path.Combine(emptyDirectory,"lip.frame"));update.Invoke(module,null);
        udata=dataField.GetValue(null)!;shapes=(Array)Field(udata,"Shapes");
        if ((float)Field(shapes.GetValue(jawRight)!,"Weight")!=4294967296f || (long)lipRetry.GetValue(module)!<=0)
            throw new Exception("Lip outage did not invalidate lip data");
        eyeRetry.SetValue(module,-1L);lipRetry.SetValue(module,-1L);update.Invoke(module,null);FinishRetries();
        if ((long)eyeRetry.GetValue(module)!<=0 || (long)lipRetry.GetValue(module)!<=0)
            throw new Exception("Failed retry did not reschedule");
        Publish("eye",2,eyeBytes);Publish("lip",3,lipBytes);
        eyeRetry.SetValue(module,-1L);lipRetry.SetValue(module,-1L);update.Invoke(module,null);FinishRetries();
        if ((long)eyeRetry.GetValue(module)!=0 || (long)lipRetry.GetValue(module)!=0)
            throw new Exception("Fresh producers were not reinitialized");
        update.Invoke(module,null);
        moduleType.GetMethod("Teardown")!.Invoke(module,null);

        // Exercise the reciprocal order even in the frame-only harness.
        File.Delete(Path.Combine(emptyDirectory,"lip.frame"));
        Publish("eye",2,eyeBytes);
        Environment.SetEnvironmentVariable("SRANIPAL_LINUX_WAIT_FOR_PRODUCER",null);
        var earlyEye = moduleType.GetMethod("Initialize")!.Invoke(module,new object[]{true,true})!;
        if (!(bool)Field(earlyEye,"Item1") || !(bool)Field(earlyEye,"Item2"))
            throw new Exception("Waiting mode did not claim both channels");
        statusField.SetValue(module,Enum.Parse(statusField.FieldType,"Active"));
        update.Invoke(module,null);FinishRetries();update.Invoke(module,null);
        udata = dataField.GetValue(null)!;
        if ((float)Field(Field(Field(udata,"Eye"),"Left"),"Openness") != .75f ||
            (float)Field(((Array)Field(udata,"Shapes")).GetValue(jawRight)!,"Weight") != 4294967296f)
            throw new Exception("Gaze did not reach unified tracking before facial startup");
        Publish("lip",3,lipBytes);
        lipRetry.SetValue(module,-1L);
        update.Invoke(module,null);FinishRetries();update.Invoke(module,null);
        udata = dataField.GetValue(null)!;
        if ((float)Field(((Array)Field(udata,"Shapes")).GetValue(jawRight)!,"Weight") != .625f)
            throw new Exception("Facial tracking did not join the running eye producer");
        Console.WriteLine("PASS first eye publication and later facial recovery.");

        // Hold the eye retry in its TCP handshake. Existing frame-only lip
        // tracking must still deliver a new sample on the module update thread.
        if (testLoopback) {
            using var listener=new System.Net.Sockets.TcpListener(System.Net.IPAddress.Loopback,0);
            listener.Start();
            var port=((System.Net.IPEndPoint)listener.LocalEndpoint).Port;
            if (NativeClock.SetEnvironment("SRANIPAL_LINUX_MASTER_PORT",port.ToString(),1)!=0)
                throw new Exception("Could not configure stalled eye test peer");
            try {
                File.Delete(Path.Combine(emptyDirectory,"eye.frame"));
                update.Invoke(module,null);
                eyeRetry.SetValue(module,-1L);
                update.Invoke(module,null);
                var taskField=moduleType.GetField("eyeRetryTask",BindingFlags.Instance|BindingFlags.NonPublic)!;
                if (!SpinWait.SpinUntil(()=>listener.Pending(),1000) ||
                    taskField.GetValue(module) is not Task pendingEye || pendingEye.IsCompleted)
                    throw new Exception("Eye retry did not remain pending during the handshake");
                using (var peer=listener.AcceptTcpClient()) {
                    PutFloat(lipBytes,8,.375f);
                    Publish("lip",3,lipBytes);
                    update.Invoke(module,null);
                    udata=dataField.GetValue(null)!;
                    shapes=(Array)Field(udata,"Shapes");
                    uleft=Field(Field(udata,"Eye"),"Left");
                    if (Math.Abs((float)Field(shapes.GetValue(jawRight)!,"Weight")-.375f)>1e-6f ||
                        (float)Field(uleft,"Openness")!=4294967296f || pendingEye.IsCompleted)
                        throw new Exception("Facial output stalled during eye reinitialization");
                }
                FinishRetries();
                Console.WriteLine("PASS independent facial update during a pending eye handshake.");
            } finally {
                NativeClock.UnsetEnvironment("SRANIPAL_LINUX_MASTER_PORT");
                PutFloat(lipBytes,8,.625f);
            }
        }
        moduleType.GetMethod("Teardown")!.Invoke(module,null);
        Console.WriteLine("PASS module lifecycle and recovery from synthetic producer outage.");

        // The facial service can publish while systemd is still waiting for
        // the eye tracker. Hold that activation open until a jaw update arrives.
        File.Delete(Path.Combine(emptyDirectory,"eye.frame"));
        var activationStarted = Path.Combine(emptyDirectory,"eye-started");
        var releaseActivation = Path.Combine(emptyDirectory,"release-eye");
        var systemctl = Path.Combine(emptyDirectory,"systemctl");
        File.WriteAllText(systemctl, "#!/bin/sh\n" +
            "test \"$5\" = sranipal-linux-eye.service || exit 2\n" +
            "touch \"$SRANIPAL_LINUX_FRAME_DIR/eye-started\"\n" +
            "while [ ! -e \"$SRANIPAL_LINUX_FRAME_DIR/release-eye\" ]; do sleep 0.02; done\nexit 1\n");
        File.SetUnixFileMode(systemctl, UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute);
        string savedPath = Environment.GetEnvironmentVariable("PATH")!;
        if (NativeClock.SetEnvironment("PATH",emptyDirectory + Path.PathSeparator + savedPath,1)!=0 ||
            NativeClock.SetEnvironment("SRANIPAL_LINUX_AUTOSTART","both",1)!=0)
            throw new Exception("Could not select the simulated service manager");
        try {
            Publish("lip",3,lipBytes);
            var channels = moduleType.GetMethod("Initialize")!.Invoke(module,new object[]{true,true})!;
            if (!(bool)Field(channels,"Item1") || !(bool)Field(channels,"Item2") ||
                (long)eyeRetry.GetValue(module)! <= 0 || (long)lipRetry.GetValue(module)! <= 0)
                throw new Exception("Waiting mode did not schedule both requested channels");
            statusField.SetValue(module,Enum.Parse(statusField.FieldType,"Active"));
            bool JawArrives(float weight) => SpinWait.SpinUntil(() => {
                PutFloat(lipBytes,8,weight);
                Publish("lip",3,lipBytes);
                update.Invoke(module,null);
                var current = dataField.GetValue(null)!;
                var jaw = ((Array)Field(current,"Shapes")).GetValue(jawRight)!;
                return File.Exists(activationStarted) && Math.Abs((float)Field(jaw,"Weight")-weight)<1e-6f &&
                    (float)Field(Field(Field(current,"Eye"),"Left"),"Openness")==4294967296f;
            }, 2000);
            if (!JawArrives(.375f) || !JawArrives(.875f))
                throw new Exception("Changing jaw weights did not reach VRCFaceTracking during cold eye activation");
            var eyeTask = moduleType.GetField("eyeRetryTask",BindingFlags.Instance|BindingFlags.NonPublic)!;
            if (eyeTask.GetValue(module) is not Task pendingEye || pendingEye.IsCompleted)
                throw new Exception("Eye activation finished before the facial updates");
            Console.WriteLine("PASS changing facial output during cold eye activation.");
        } finally {
            File.WriteAllText(releaseActivation,"");
            moduleType.GetMethod("Teardown")!.Invoke(module,null);
            NativeClock.UnsetEnvironment("SRANIPAL_LINUX_AUTOSTART");
            NativeClock.SetEnvironment("PATH",savedPath,1);
            PutFloat(lipBytes,8,.625f);
        }

        if (Environment.GetEnvironmentVariable("SRANIPAL_TEST_ACTIVATION_DIRECTORY") is string activationDir) {
            if (NativeClock.SetEnvironment("SRANIPAL_LINUX_FRAME_DIR",activationDir,1)!=0 ||
                NativeClock.SetEnvironment("SRANIPAL_LINUX_AUTOSTART","both",1)!=0)
                throw new Exception("Could not configure combined service activation");
            var initialPause=Path.Combine(activationDir,"pause-lip");
            File.WriteAllText(initialPause,"");
            var eyePause=Path.Combine(activationDir,"pause-first-eye");
            File.WriteAllText(eyePause,"");
            try {
                var channels=moduleType.GetMethod("Initialize")!.Invoke(module,new object[]{true,true})!;
                if (!(bool)Field(channels,"Item1") || !(bool)Field(channels,"Item2") ||
                    (long)eyeRetry.GetValue(module)! <= 0 || (long)lipRetry.GetValue(module)! <= 0)
                    throw new Exception("Combined waiting mode did not schedule both channels");
                statusField.SetValue(module,Enum.Parse(statusField.FieldType,"Active"));
                if (!SpinWait.SpinUntil(()=>{
                    update.Invoke(module,null);
                    return (long)eyeRetry.GetValue(module)! == 0;
                },3000)) throw new Exception("Eye service did not initialize before the first frame");
                if (File.Exists(Path.Combine(activationDir,"eye.frame"))) throw new Exception("Eye fixture published too early");
                File.Delete(eyePause);
                if (!SpinWait.SpinUntil(()=>File.Exists(Path.Combine(activationDir,"eye.frame")),2000))
                    throw new Exception("Eye fixture did not publish the first frame");
                update.Invoke(module,null);
                udata=dataField.GetValue(null)!;
                uleft=Field(Field(udata,"Eye"),"Left");
                shapes=(Array)Field(udata,"Shapes");
                if (Math.Abs((float)Field(uleft,"Openness")-.8125f)>1e-6f ||
                    (float)Field(shapes.GetValue(jawRight)!,"Weight")!=4294967296f)
                    throw new Exception("First eye update was unavailable before any facial frame");
                var rightEye=Field(Field(udata,"Eye"),"Right");
                if ((float)Field(Field(uleft,"Gaze"),"x") != -.25f ||
                    (float)Field(Field(rightEye,"Gaze"),"x") != 4294967296f)
                    throw new Exception("First monocular frame did not preserve left gaze and invalidate right gaze");
                File.Delete(initialPause);
                if (!SpinWait.SpinUntil(()=>{
                    update.Invoke(module,null);
                    var current=(Array)Field(dataField.GetValue(null)!,"Shapes");
                    return Math.Abs((float)Field(current.GetValue(jawRight)!,"Weight")-.4375f)<1e-6f;
                },3000)) throw new Exception("Late initial facial frame did not reach unified data");
                Console.WriteLine("PASS eye updates before first facial frame during cold combined startup.");
                var pause=Path.Combine(activationDir,"pause-lip");
                File.WriteAllText(pause,"");
                if (!SpinWait.SpinUntil(()=>!File.Exists(Path.Combine(activationDir,"lip.frame")),2000))
                    throw new Exception("Fixture did not pause facial output");
                update.Invoke(module,null);
                lipRetry.SetValue(module,-1L);
                update.Invoke(module,null);
                var taskField=moduleType.GetField("lipRetryTask",BindingFlags.Instance|BindingFlags.NonPublic)!;
                if (taskField.GetValue(module) is not Task pendingLip || pendingLip.IsCompleted)
                    throw new Exception("Facial activation did not remain pending independently");
                File.WriteAllText(Path.Combine(activationDir,"change-eye"),"");
                if (!SpinWait.SpinUntil(()=>{
                    update.Invoke(module,null);
                    var current=dataField.GetValue(null)!;
                    var leftEye=Field(Field(current,"Eye"),"Left");
                    var expressions=(Array)Field(current,"Shapes");
                    return Math.Abs((float)Field(leftEye,"Openness")-.3125f)<1e-6f &&
                           (float)Field(expressions.GetValue(jawRight)!,"Weight")==4294967296f;
                },2000) || pendingLip.IsCompleted)
                    throw new Exception("Eye output stalled during facial activation");
                File.Delete(pause);
                if (!SpinWait.SpinUntil(()=>{
                    update.Invoke(module,null);
                    var currentShapes=(Array)Field(dataField.GetValue(null)!,"Shapes");
                    return Math.Abs((float)Field(currentShapes.GetValue(jawRight)!,"Weight")-.4375f)<1e-6f;
                },3000)) throw new Exception("Facial output did not recover from pending activation");
                Console.WriteLine("PASS independent eye updates during combined-mode facial reactivation.");
                Console.WriteLine("PASS cold combined activation through the managed SRanipal module.");
            } finally {
                moduleType.GetMethod("Teardown")!.Invoke(module,null);
                NativeClock.UnsetEnvironment("SRANIPAL_LINUX_AUTOSTART");
            }
        }

        if (Environment.GetEnvironmentVariable("SRANIPAL_TEST_SHARED_MASTER") is string master) {
            frameDirectory = Environment.GetEnvironmentVariable("SRANIPAL_TEST_SHARED_DIRECTORY")
                ?? throw new Exception("Missing shared host test directory");
            if (NativeClock.SetEnvironment("SRANIPAL_LINUX_FRAME_DIR",frameDirectory,1)!=0 ||
                NativeClock.SetEnvironment("SRANIPAL_LINUX_MASTER_PORT",master,1)!=0)
                throw new Exception("Could not select the hosted runtime");
            try {
                Publish("eye",2,eyeBytes);
                var channels=moduleType.GetMethod("Initialize")!.Invoke(module,new object[]{true,true})!;
                if (!(bool)Field(channels,"Item1") || !(bool)Field(channels,"Item2"))
                    throw new Exception("Shared host did not claim both requested channels");
                statusField.SetValue(module,Enum.Parse(statusField.FieldType,"Active"));
                Publish("lip",3,lipBytes);
                lipRetry.SetValue(module,-1L);
                update.Invoke(module,null);FinishRetries();
                update.Invoke(module,null);
                udata=dataField.GetValue(null)!;
                uleft=Field(Field(udata,"Eye"),"Left");
                shapes=(Array)Field(udata,"Shapes");
                if ((long)lipRetry.GetValue(module)!=0 ||
                    Math.Abs((float)Field(uleft,"Openness")-.75f)>1e-6f ||
                    Math.Abs((float)Field(shapes.GetValue(jawRight)!,"Weight")-.625f)>1e-6f)
                    throw new Exception("Shared-host eye and late facial frames failed to reach unified data");
                moduleType.GetMethod("Teardown")!.Invoke(module,null);
                moduleType.GetMethod("Initialize")!.Invoke(module,new object[]{true,false});
                update.Invoke(module,null);FinishRetries();
                if ((long)eyeRetry.GetValue(module)! != 0 ||
                    Convert.ToInt32(lipApi.GetMethod("GetLipData_v2")!.Invoke(null,lipArgs)) != -2)
                    throw new Exception("Eye-only initialization opened an unrequested facial module");
                moduleType.GetMethod("Teardown")!.Invoke(module,null);
                Publish("lip",3,lipBytes);
                moduleType.GetMethod("Initialize")!.Invoke(module,new object[]{false,true});
                update.Invoke(module,null);FinishRetries();
                if ((long)lipRetry.GetValue(module)! != 0 ||
                    Convert.ToInt32(eyeApi.GetMethod("GetEyeData_v2")!.Invoke(null,eyeArgs)) != -2)
                    throw new Exception("Facial-only initialization opened an unrequested eye module");
                Console.WriteLine("PASS shared-host eye, late facial startup, and requested-channel selection.");
            } finally {
                moduleType.GetMethod("Teardown")!.Invoke(module,null);
                NativeClock.UnsetEnvironment("SRANIPAL_LINUX_MASTER_PORT");
            }
        }
    } finally {
        releaseRuntime.Invoke(null, null);
        Environment.SetEnvironmentVariable("SRANIPAL_LINUX_WAIT_FOR_PRODUCER",previousWait);
        Environment.SetEnvironmentVariable("SRANIPAL_LINUX_FRAME_DIR", previousDirectory);
        if (previousHid is null) NativeClock.UnsetEnvironment("SRANIPAL_LINUX_HID_NODE");
        else NativeClock.SetEnvironment("SRANIPAL_LINUX_HID_NODE",previousHid,1);
        if (previousDirectory is null) NativeClock.UnsetEnvironment("SRANIPAL_LINUX_FRAME_DIR");
        else NativeClock.SetEnvironment("SRANIPAL_LINUX_FRAME_DIR",previousDirectory,1);
        Directory.Delete(emptyDirectory,recursive:true);
    }
}

internal static class NativeClock {
    [StructLayout(LayoutKind.Sequential)] internal struct Timespec { public long Seconds; public long Nanoseconds; }
    [DllImport("libc",EntryPoint="clock_gettime",SetLastError=true)] internal static extern int GetTime(int clockId,out Timespec value);
    [DllImport("libc",EntryPoint="setenv",SetLastError=true)] internal static extern int SetEnvironment(string name,string value,int overwrite);
    [DllImport("libc",EntryPoint="unsetenv",SetLastError=true)] internal static extern int UnsetEnvironment(string name);
}
