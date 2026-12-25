Set WshShell = CreateObject("WScript.Shell")
WshShell.CurrentDirectory = "C:\Users\Administrator\Documents\venue-ccs2-telemetry"
WshShell.Run """C:\Users\Administrator\AppData\Local\Python\pythoncore-3.14-64\pythonw.exe"" ""C:\Users\Administrator\Documents\venue-ccs2-telemetry\server.py""", 0, False
