Function Healthy(p)
  Healthy = False
  On Error Resume Next
  Dim x
  Set x = CreateObject("MSXML2.ServerXMLHTTP.6.0")
  x.setProxy 3
  x.setTimeouts 1000, 1000, 1000, 1000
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
For Each p In Array("8787", "8000", "8080", "5173", "3000", "8081")
  WScript.Echo p & " -> " & Healthy(CStr(p))
Next
