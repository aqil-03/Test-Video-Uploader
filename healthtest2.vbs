On Error Resume Next
Dim x
Set x = CreateObject("MSXML2.ServerXMLHTTP.6.0")
x.setProxy 3
x.setTimeouts 2000, 2000, 2000, 2000
x.Open "GET", "http://127.0.0.1:8787/api/health", False
x.Send
WScript.Echo "err=" & Err.Number & " desc=" & Err.Description
WScript.Echo "status=" & x.Status
WScript.Echo "text=" & Left(x.ResponseText, 120)
