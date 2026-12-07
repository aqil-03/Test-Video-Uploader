Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
tmp = sh.ExpandEnvironmentStrings("%TEMP%") & "\rtx-local-python.txt"
sh.Run "cmd /c where python.exe > """ & tmp & """ 2>nul", 0, True
WScript.Echo "exists=" & fso.FileExists(tmp)
If fso.FileExists(tmp) Then WScript.Echo fso.OpenTextFile(tmp,1).ReadAll
