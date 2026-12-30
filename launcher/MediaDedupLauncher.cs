using System;
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;

namespace MediaDedupLauncher
{
    internal static class NativeWin32
    {
        public const uint JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000;
        public const int JobObjectExtendedLimitInformation = 9;
        public const int SW_RESTORE = 9;
        public const uint MB_ICONERROR = 0x00000010;

        [StructLayout(LayoutKind.Sequential)]
        public struct JOBOBJECT_BASIC_LIMIT_INFORMATION
        {
            public long PerProcessUserTimeLimit;
            public long PerJobUserTimeLimit;
            public uint LimitFlags;
            public UIntPtr MinimumWorkingSetSize;
            public UIntPtr MaximumWorkingSetSize;
            public uint ActiveProcessLimit;
            public UIntPtr Affinity;
            public uint PriorityClass;
            public uint SchedulingClass;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct IO_COUNTERS
        {
            public ulong ReadOperationCount;
            public ulong WriteOperationCount;
            public ulong OtherOperationCount;
            public ulong ReadTransferCount;
            public ulong WriteTransferCount;
            public ulong OtherTransferCount;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        {
            public JOBOBJECT_BASIC_LIMIT_INFORMATION BasicLimitInformation;
            public IO_COUNTERS IoInfo;
            public UIntPtr ProcessMemoryLimit;
            public UIntPtr JobMemoryLimit;
            public UIntPtr PeakProcessMemoryUsed;
            public UIntPtr PeakJobMemoryUsed;
        }

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern IntPtr CreateJobObject(IntPtr lpJobAttributes, string lpName);

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern bool SetInformationJobObject(
            IntPtr hJob,
            int JobObjectInfoClass,
            IntPtr lpJobObjectInfo,
            uint cbJobObjectInfoLength);

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern bool AssignProcessToJobObject(IntPtr hJob, IntPtr hProcess);

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern bool CloseHandle(IntPtr hObject);

        public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

        [DllImport("user32.dll")]
        public static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        public static extern int GetWindowText(IntPtr hWnd, StringBuilder lpString, int nMaxCount);

        [DllImport("user32.dll")]
        public static extern bool IsWindowVisible(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern bool IsIconic(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);

        [DllImport("user32.dll")]
        public static extern bool SetForegroundWindow(IntPtr hWnd);

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        public static extern int MessageBox(IntPtr hWnd, string text, string caption, uint type);
    }

    internal static class Program
    {
        private const string MutexName = @"Local\MediaDedupPortable_v2";

        [STAThread]
        private static int Main(string[] args)
        {
            bool headlessSelfTest = false;
            foreach (string a in args)
            {
                if (string.Equals(a, "--self-test", StringComparison.OrdinalIgnoreCase))
                    headlessSelfTest = true;
            }

            string baseDir = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\', '/');
            string dataDir = Path.Combine(baseDir, "data");
            Directory.CreateDirectory(dataDir);
            string lockPath = Path.Combine(dataDir, "runtime_lock.json");

            bool createdNew = false;
            using (Mutex mutex = new Mutex(true, MutexName, out createdNew))
            {
                if (!createdNew)
                {
                    FocusExistingInstance(lockPath);
                    return 0;
                }

                IntPtr hJob = CreateKillOnCloseJob();
                Process backendProc = null;
                Process uiProc = null;

                try
                {
                    string pythonExe = ResolvePythonExecutable(baseDir);
                    if (string.IsNullOrEmpty(pythonExe))
                    {
                        if (!headlessSelfTest)
                        {
                            NativeWin32.MessageBox(
                                IntPtr.Zero,
                                "Не найден встроенный интерпретатор runtime\\pythonw.exe.",
                                "Media-Dedup v2.0 Portable",
                                NativeWin32.MB_ICONERROR);
                        }
                        return 2;
                    }

                    // Remove stale lock file before starting fresh backend
                    TryDeleteFile(lockPath);

                    int myPid = Process.GetCurrentProcess().Id;
                    string idleArg = headlessSelfTest ? "0" : "45";
                    ProcessStartInfo psi = new ProcessStartInfo
                    {
                        FileName = pythonExe,
                        Arguments = string.Format(
                            "-m media_dedup.desktop_main --data-dir \"{0}\" --port 0 --parent-pid {1} --idle-timeout {2}",
                            dataDir, myPid, idleArg),
                        WorkingDirectory = baseDir,
                        UseShellExecute = false,
                        CreateNoWindow = true,
                        WindowStyle = ProcessWindowStyle.Hidden
                    };

                    backendProc = Process.Start(psi);
                    if (backendProc == null)
                        return 3;

                    if (hJob != IntPtr.Zero)
                        NativeWin32.AssignProcessToJobObject(hJob, backendProc.Handle);

                    int port;
                    string token;
                    if (!WaitForRuntimeLock(lockPath, backendProc, 20000, out port, out token))
                    {
                        if (!headlessSelfTest)
                        {
                            NativeWin32.MessageBox(
                                IntPtr.Zero,
                                "Локальный сервер Media-Dedup не ответил вовремя при запуске.",
                                "Media-Dedup v2.0 Portable",
                                NativeWin32.MB_ICONERROR);
                        }
                        return 4;
                    }

                    string appUrl = string.Format("http://127.0.0.1:{0}/", port);

                    if (headlessSelfTest)
                    {
                        SendLoopbackPost(port, "/api/app/shutdown", token);
                        backendProc.WaitForExit(5000);
                        return 0;
                    }

                    string uiProfileDir = Path.Combine(dataDir, "ui_window_profile");
                    Directory.CreateDirectory(uiProfileDir);
                    uiProc = LaunchAppWindow(appUrl, uiProfileDir);

                    if (uiProc != null)
                    {
                        Stopwatch sw = Stopwatch.StartNew();
                        uiProc.WaitForExit();
                        sw.Stop();

                        // If isolated `--user-data-dir` app window stayed alive while the user worked,
                        // its exit means the user clicked `✕` -> trigger graceful WAL checkpoint shutdown!
                        if (sw.ElapsedMilliseconds >= 2200)
                        {
                            SendLoopbackPost(port, "/api/app/shutdown", token);
                            backendProc.WaitForExit(4500);
                        }
                        else
                        {
                            // Fallback browser delegated to an existing browser process: wait for beacon/heartbeat exit
                            backendProc.WaitForExit();
                        }
                    }
                    else
                    {
                        backendProc.WaitForExit();
                    }

                    if (!backendProc.HasExited)
                    {
                        SendLoopbackPost(port, "/api/app/shutdown", token);
                        if (!backendProc.WaitForExit(3500))
                        {
                            try { backendProc.Kill(); } catch { }
                        }
                    }

                    CleanupTransientBrowserCaches(uiProfileDir);
                    return 0;
                }
                finally
                {
                    if (hJob != IntPtr.Zero)
                        NativeWin32.CloseHandle(hJob);
                }
            }
        }

        private static IntPtr CreateKillOnCloseJob()
        {
            IntPtr hJob = NativeWin32.CreateJobObject(IntPtr.Zero, null);
            if (hJob == IntPtr.Zero)
                return IntPtr.Zero;

            NativeWin32.JOBOBJECT_EXTENDED_LIMIT_INFORMATION info =
                new NativeWin32.JOBOBJECT_EXTENDED_LIMIT_INFORMATION();
            info.BasicLimitInformation.LimitFlags = NativeWin32.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;

            int len = Marshal.SizeOf(typeof(NativeWin32.JOBOBJECT_EXTENDED_LIMIT_INFORMATION));
            IntPtr ptr = Marshal.AllocHGlobal(len);
            try
            {
                Marshal.StructureToPtr(info, ptr, false);
                NativeWin32.SetInformationJobObject(
                    hJob,
                    NativeWin32.JobObjectExtendedLimitInformation,
                    ptr,
                    (uint)len);
            }
            finally
            {
                Marshal.FreeHGlobal(ptr);
            }
            return hJob;
        }

        private static string ResolvePythonExecutable(string baseDir)
        {
            string[] candidates = new string[]
            {
                Path.Combine(baseDir, "runtime", "pythonw.exe"),
                Path.Combine(baseDir, "runtime", "python.exe"),
                Path.Combine(baseDir, ".venv", "Scripts", "pythonw.exe"),
                Path.Combine(baseDir, ".venv", "Scripts", "python.exe")
            };
            foreach (string c in candidates)
            {
                if (File.Exists(c))
                    return c;
            }
            return null;
        }

        private static bool WaitForRuntimeLock(
            string lockPath, Process backendProc, int timeoutMs, out int port, out string token)
        {
            port = 0;
            token = "";
            Stopwatch sw = Stopwatch.StartNew();
            while (sw.ElapsedMilliseconds < timeoutMs)
            {
                if (backendProc.HasExited)
                    return false;

                if (File.Exists(lockPath))
                {
                    try
                    {
                        string json = File.ReadAllText(lockPath, Encoding.UTF8);
                        Match mp = Regex.Match(json, "\"port\"\\s*:\\s*(\\d+)");
                        Match mt = Regex.Match(json, "\"token\"\\s*:\\s*\"([^\"]+)\"");
                        if (mp.Success && mt.Success)
                        {
                            port = int.Parse(mp.Groups[1].Value);
                            token = mt.Groups[1].Value;
                            if (port > 0 && token.Length > 0)
                                return true;
                        }
                    }
                    catch { }
                }
                Thread.Sleep(60);
            }
            return false;
        }

        private static Process LaunchAppWindow(string url, string profileDir)
        {
            string[] browserPaths = new string[]
            {
                Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86), @"Microsoft\Edge\Application\msedge.exe"),
                Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), @"Microsoft\Edge\Application\msedge.exe"),
                Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), @"Google\Chrome\Application\chrome.exe"),
                Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86), @"Google\Chrome\Application\chrome.exe"),
                Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), @"Google\Chrome\Application\chrome.exe")
            };

            string flags = string.Format(
                "--app=\"{0}\" --user-data-dir=\"{1}\" --no-first-run --no-default-browser-check --disable-background-mode --disable-extensions --disable-sync --disk-cache-size=1 --media-cache-size=1 --window-size=1440,900",
                url, profileDir);

            foreach (string exe in browserPaths)
            {
                if (File.Exists(exe))
                {
                    try
                    {
                        ProcessStartInfo psi = new ProcessStartInfo
                        {
                            FileName = exe,
                            Arguments = flags,
                            UseShellExecute = false
                        };
                        return Process.Start(psi);
                    }
                    catch { }
                }
            }

            // Ultimate fallback: default system browser
            try
            {
                return Process.Start(new ProcessStartInfo
                {
                    FileName = url,
                    UseShellExecute = true
                });
            }
            catch
            {
                return null;
            }
        }

        private static void FocusExistingInstance(string lockPath)
        {
            if (File.Exists(lockPath))
            {
                try
                {
                    string json = File.ReadAllText(lockPath, Encoding.UTF8);
                    Match mp = Regex.Match(json, "\"port\"\\s*:\\s*(\\d+)");
                    Match mt = Regex.Match(json, "\"token\"\\s*:\\s*\"([^\"]+)\"");
                    if (mp.Success && mt.Success)
                    {
                        SendLoopbackPost(int.Parse(mp.Groups[1].Value), "/api/app/focus", mt.Groups[1].Value);
                    }
                }
                catch { }
            }

            NativeWin32.EnumWindows((hWnd, lParam) =>
            {
                if (!NativeWin32.IsWindowVisible(hWnd))
                    return true;
                StringBuilder sb = new StringBuilder(256);
                if (NativeWin32.GetWindowText(hWnd, sb, sb.Capacity) > 0)
                {
                    string title = sb.ToString();
                    if (title.IndexOf("Media-Dedup", StringComparison.OrdinalIgnoreCase) >= 0)
                    {
                        if (NativeWin32.IsIconic(hWnd))
                            NativeWin32.ShowWindow(hWnd, NativeWin32.SW_RESTORE);
                        NativeWin32.SetForegroundWindow(hWnd);
                        return false;
                    }
                }
                return true;
            }, IntPtr.Zero);
        }

        private static void SendLoopbackPost(int port, string route, string token)
        {
            try
            {
                HttpWebRequest req = (HttpWebRequest)WebRequest.Create(
                    string.Format("http://127.0.0.1:{0}{1}", port, route));
                req.Method = "POST";
                req.ContentType = "application/json";
                req.Headers["X-App-Token"] = token;
                req.Timeout = 3000;
                byte[] body = Encoding.UTF8.GetBytes("{}");
                req.ContentLength = body.Length;
                using (Stream s = req.GetRequestStream())
                {
                    s.Write(body, 0, body.Length);
                }
                using (HttpWebResponse resp = (HttpWebResponse)req.GetResponse()) { }
            }
            catch { }
        }

        private static void CleanupTransientBrowserCaches(string uiProfileDir)
        {
            string[] cacheFolders = new string[]
            {
                Path.Combine(uiProfileDir, "Default", "Cache"),
                Path.Combine(uiProfileDir, "Default", "Code Cache"),
                Path.Combine(uiProfileDir, "Default", "GPUCache"),
                Path.Combine(uiProfileDir, "GrShaderCache"),
                Path.Combine(uiProfileDir, "ShaderCache")
            };
            foreach (string d in cacheFolders)
            {
                try
                {
                    if (Directory.Exists(d))
                        Directory.Delete(d, true);
                }
                catch { }
            }
        }

        private static void TryDeleteFile(string path)
        {
            try
            {
                if (File.Exists(path))
                    File.Delete(path);
            }
            catch { }
        }
    }
}
