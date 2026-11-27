' Silent Windows launcher for Antigravity Sync Web UI (no black console window)
Set objShell = CreateObject("WScript.Shell")
Set objEnv = objShell.Environment("Process")
objEnv("PYTHONUTF8") = "1"
userProfile = objShell.ExpandEnvironmentStrings("%USERPROFILE%")
scriptPath = userProfile & "\.antigravity-sync\agy_sync.py"

' Prefer pythonw / pyw so no console window stays open
On Error Resume Next
rc = objShell.Run("pyw -3 """ & scriptPath & """ ui", 0, False)
If Err.Number <> 0 Then
    Err.Clear
    rc = objShell.Run("pythonw """ & scriptPath & """ ui", 0, False)
    If Err.Number <> 0 Then
        Err.Clear
        objShell.Run "cmd /c """ & userProfile & "\.antigravity-sync\agy-sync.bat"" ui", 1, False
    End If
End If
On Error GoTo 0
