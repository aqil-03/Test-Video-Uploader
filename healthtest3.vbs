On Error Resume Next
Dim x
Set x = CreateObject("MSXML2.ServerXMLHTTP.6.0")
WScript.Echo "created " & Err.Number
x.setProxy 3
WScript.Echo "proxy " & Err.Number & " " & Err.Description
x.setTimeouts 2000, 2000, 2000, 2000
WScript.Echo "timeouts " & Err.Number & " " & Err.Description
x.Open "GET", "http://127.0.0.1:8787/api/health", False
WScript.Echo "open " & Err.Number & " " & Err.Description
x.Send
WScript.Echo "send " & Err.Number & " " & Err.Description
WScript.Echo "status " & x.Status
WScript.Echo "text " & Left(x.ResponseText, 80)
