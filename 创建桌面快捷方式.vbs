Option Explicit

Dim shell, fso, appDir, userProfile, localAppData, candidates, candidate, pythonw
Dim desktopDir, lnkPath, shortcut, iconPath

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
    MsgBox "Cannot find pythonw.exe for Conda environment 'qr_monitor'.", vbCritical, "Create Shortcut"
    WScript.Quit 1
End If

desktopDir = shell.SpecialFolders("Desktop")
lnkPath = fso.BuildPath(desktopDir, "ScreenQRMonitor.lnk")

Set shortcut = shell.CreateShortcut(lnkPath)
shortcut.TargetPath = pythonw
shortcut.Arguments = """" & fso.BuildPath(appDir, "app.py") & """"
shortcut.WorkingDirectory = appDir
shortcut.WindowStyle = 1
shortcut.Description = "Real-time Screen QR Code Monitor"

iconPath = fso.BuildPath(appDir, "app.ico")
If fso.FileExists(iconPath) Then
    shortcut.IconLocation = iconPath & ",0"
End If

shortcut.Save

MsgBox "Desktop shortcut created:" & vbCrLf & lnkPath & vbCrLf & vbCrLf & _
       "Double-click it anytime to launch without any black console window.", _
       vbInformation, "Screen QR Monitor"
