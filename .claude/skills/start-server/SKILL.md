---
name: start-server
description: Start the Training Platform server (FastAPI + WHOOP poller) on http://localhost:8000 in its own PowerShell window that keeps running after the Claude app closes, unless it is already running.
disable-model-invocation: true
---

# Start the Training Platform server

1. **Check whether it is already running.** Run in PowerShell:
   `[bool](Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue)`
   If `True`, don't start a second copy. Tell the user it's already running at http://localhost:8000 and stop.

2. **Check the setup exists.** `.venv\Scripts\python.exe` and `.env` must both exist in the project root.
   If either is missing, tell the user which one and point them to the Setup section of README.md. Don't start the server.

3. **Start it in its own PowerShell window** so it keeps running after the Claude app closes.
   Don't use the Terminal panel (`mcp__terminal__run_in_terminal`) or `Start-Process`: the app's shells run inside a
   Windows job object, so anything they start is killed when the app closes. Starting it through WMI makes
   Windows create the process outside that job. Run this in the PowerShell tool exactly as written:

   ```powershell
   $cmd = @'
   powershell.exe -NoExit -Command "$Host.UI.RawUI.WindowTitle = 'Training Platform server'; & '.\.venv\Scripts\python.exe' -m uvicorn app.main:app --host 0.0.0.0 --port 8000"
   '@
   $r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $cmd.Trim(); CurrentDirectory = 'C:\Dev\Workout Platform' }
   "ReturnValue=$($r.ReturnValue) PID=$($r.ProcessId)"
   ```

   `ReturnValue=0` means the window opened. The server listens on the home network so the phone app can upload
   runs; other devices can only reach the key-protected `/api/samsung/` upload API, everything else is limited to this PC.

4. **Confirm it came up.** You can't read that window's output, so wait for the port instead (up to about 20 seconds):
   `$ok=$false; foreach ($i in 1..20) { if (Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue) { $ok=$true; break }; Start-Sleep 1 }; $ok`
   - If `True`, it worked.
   - If `False`, the server probably failed on startup. Tell the user to look at the **Training Platform server**
     window for the error (the window stays open because of `-NoExit`).

5. **Report briefly.** Say that the server is running in its own window titled **Training Platform server**, and give the status page, http://localhost:8000.
   Mention that it syncs WHOOP right away, then every `SYNC_INTERVAL_MINUTES`, and that it keeps running after the
   Claude app closes. To stop it, press Ctrl-C in that window or close the window.
