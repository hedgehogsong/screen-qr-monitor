Option Explicit

Dim shell, fso, appDir, userProfile, localAppData, candidates, candidate, pythonw, appScript

Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

appDir = fso.GetParentFolderName(WScript.ScriptFullName)
userProfile = shell.ExpandEnvironmentStrings("%USERPROFILE%")
localAppData = shell.ExpandEnvironmentStrings("%LOCALAPPDATA%")

candidates = Array( _
    userProfile & "\anaconda3\envs\qr_monitor\pythonw.exe", _
    userProfile & "\miniconda3\envs\qr_monitor\pythonw.exe", _
    "C:\ProgramData\anaconda3\envs\qr_monitor\pythonw.exe", _
    "C:\ProgramData\miniconda3\envs\qr_monitor\pythonw.exe", _
    localAppData & "\anaconda3\envs\qr_monitor\pythonw.exe", _
    localAppData & "\miniconda3\envs\qr_monitor\pythonw.exe", _
    "C:\anaconda3\envs\qr_monitor\pythonw.exe", _
    "D:\anaconda3\envs\qr_monitor\pythonw.exe" _
)

pythonw = ""
For Each candidate In candidates
    If fso.FileExists(candidate) Then
        pythonw = candidate
        Exit For
    End If
Next

If pythonw = "" Then
    MsgBox "Cannot find pythonw.exe for Conda environment 'qr_monitor'." & vbCrLf & _
           "Expected: " & userProfile & "\anaconda3\envs\qr_monitor\pythonw.exe", _
           vbCritical, "Screen QR Monitor"
    WScript.Quit 1
End If

appScript = fso.BuildPath(appDir, "app.py")
If Not fso.FileExists(appScript) Then
    MsgBox "Cannot find app.py in: " & appDir, vbCritical, "Screen QR Monitor"
    WScript.Quit 1
End If

shell.CurrentDirectory = appDir
shell.Run """" & pythonw & """ """ & appScript & """", 0, False
