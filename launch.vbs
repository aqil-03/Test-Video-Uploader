' RTX Local launcher - double-click, or run from the desktop shortcut.
' If the server is already up it just opens the browser; otherwise it starts
' server.py hidden, waits for /api/health, then opens the page.

Option Explicit
Dim fso, sh, here, portFile, port, i, exe, p, hp

Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
here = fso.GetParentFolderName(WScript.ScriptFullName)
portFile = here & "\.server-port"
LogMsg "start here=" & here

Function Healthy(p)
  Healthy = False
  On Error Resume Next
  Dim x
  Set x = CreateObject("MSXML2.ServerXMLHTTP.6.0")
  x.setTimeouts 400, 400, 400, 400
  x.Open "GET", "http://127.0.0.1:" & p & "/api/health", False
  x.Send
  If Err.Number = 0 Then
    If x.Status = 200 Then
      If InStr(1, x.ResponseText, "Oppain", 1) > 0 Then Healthy = True
    End If
  End If
  Err.Clear
  On Error GoTo 0
End Function

Sub OpenApp(p)
  On Error Resume Next
  sh.Run "http://127.0.0.1:" & p & "/", 1, False
  Err.Clear
End Sub

Sub LogMsg(s)
  On Error Resume Next
  Dim lf
  Set lf = fso.OpenTextFile(here & "\launch.log", 8, True)
  lf.WriteLine Now & "  " & s
  lf.Close
  Err.Clear
End Sub

' 1) already running?
If fso.FileExists(portFile) Then
  port = Trim(fso.OpenTextFile(portFile, 1).ReadAll)
  If port <> "" Then
    If Healthy(port) Then
      OpenApp port
      WScript.Quit 0
    End If
  End If
End If
If Healthy("8787") Then
  OpenApp "8787"
  WScript.Quit 0
End If

' 2) locate Python (console build; the window is hidden by Run style 0)
exe = ""
Dim tmp, f
tmp = sh.ExpandEnvironmentStrings("%TEMP%") & "\rtx-local-python.txt"
On Error Resume Next
sh.Run "cmd /c where python.exe > """ & tmp & """ 2>nul", 0, True
If fso.FileExists(tmp) Then
  Set f = fso.OpenTextFile(tmp, 1)
  If Not f.AtEndOfStream Then exe = Trim(f.ReadLine)
  f.Close
  fso.DeleteFile tmp, True
End If
Err.Clear
On Error GoTo 0

LogMsg "exe=" & exe

If exe = "" Or Not fso.FileExists(exe) Then
  LogMsg "python not found"
  MsgBox "Python was not found on PATH." & vbCrLf & vbCrLf & _
         "Open run.bat once to see the error, or install Python 3.", _
         16, "RTX Local"
  WScript.Quit 1
End If

' 3) start hidden (window style 0)
If fso.FileExists(portFile) Then fso.DeleteFile portFile
sh.CurrentDirectory = here
Dim cmd
cmd = """" & exe & """ """ & here & "\server.py"" 8787"
LogMsg "starting: " & cmd
sh.Run cmd, 0, False

' 4) wait up to ~20 seconds
For i = 1 To 80
  WScript.Sleep 250
  If fso.FileExists(portFile) Then
    port = Trim(fso.OpenTextFile(portFile, 1).ReadAll)
    If port <> "" Then
      If Healthy(port) Then
        OpenApp port
        WScript.Quit 0
      End If
    End If
  End If
  If Healthy("8787") Then
    OpenApp "8787"
    WScript.Quit 0
  End If
Next

MsgBox "RTX Local did not start within 20 seconds." & vbCrLf & vbCrLf & _
       "Open run.bat to see the console error.", 16, "RTX Local"
WScript.Quit 1
