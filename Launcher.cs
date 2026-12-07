// CNF Launcher stub (the real launcher is serve.py).
//
// Double-clicking this exe starts serve.py under pythonw.exe — no console window anywhere —
// and waits for it: this process lives exactly as long as the server does, and the server
// exits by itself shortly after its window is closed, so nothing lingers in the background.
// Any extra command-line arguments are passed through to serve.py verbatim.
//
// Build (framework csc, C# 5):  csc /target:winexe /win32icon:tile.ico /out:LarpLauncher.exe Launcher.cs
using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;

internal static class Program
{
    private static int Main(string[] args)
    {
        string dir = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
        // Bundled Python first (the release zip ships embeddable CPython in python\):
        // no separate Python install needed and no PATH luck involved.
        string python = null;
        string bundledW = Path.Combine(dir, "python", "pythonw.exe");
        string bundledC = Path.Combine(dir, "python", "python.exe");
        if (File.Exists(bundledW)) python = bundledW;
        else if (File.Exists(bundledC)) python = bundledC;
        if (python == null) python = FindPythonExe("pythonw.exe");
        if (python == null) python = FindPythonExe("python.exe"); // fallback still ties lifetimes via WaitForExit
        if (python == null) return 1;

        ProcessStartInfo psi = new ProcessStartInfo();
        psi.FileName = python;
        psi.WorkingDirectory = dir;
        psi.UseShellExecute = false;
        psi.CreateNoWindow = true;
        psi.Arguments = "-I serve.py" + (args.Length > 0 ? " " + string.Join(" ", args) : "");
        try
        {
            using (Process child = Process.Start(psi))
            {
                if (child == null) return 1;
                child.WaitForExit();
                return child.ExitCode;
            }
        }
        catch
        {
            return 1;
        }
    }

    private static string FindPythonExe(string name)
    {
        string pathEnv = Environment.GetEnvironmentVariable("PATH");
        if (!string.IsNullOrEmpty(pathEnv))
        {
            foreach (string part in pathEnv.Split(Path.PathSeparator))
            {
                if (string.IsNullOrEmpty(part)) continue;
                string candidate = Path.Combine(part.Trim('"'), name);
                if (File.Exists(candidate)) return candidate;
            }
        }
        string[] roots = {
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                         "Programs", "Python"),
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), "Python"),
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86), "Python")};
        foreach (string root in roots)
        {
            if (!Directory.Exists(root)) continue;
            string[] dirs = Directory.GetDirectories(root);
            Array.Sort(dirs);
            for (int i = dirs.Length - 1; i >= 0; i--)
            {
                string candidate = Path.Combine(dirs[i], name);
                if (File.Exists(candidate)) return candidate;
            }
        }
        return null;
    }
}
