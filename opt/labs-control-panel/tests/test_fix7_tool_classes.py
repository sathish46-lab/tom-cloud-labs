"""
Fix 7 test: tool classes.

pause_lab changes state (freezes container) → class must be "write", not "read".
Other tools re-checked: resume_lab=write, test_auto_login=write,
login_recon=read (primarily recon), probe_lab=write, lab_mcp_call=destructive.
"""

import sys
sys.path.insert(0, "/Users/sathish/Development/Dev_lab/opt/labs-control-panel")

from src.mcp.registry import TOOLS


def test_pause_lab_is_write():
    cls = TOOLS["pause_lab"].cls
    assert cls == "write", f"pause_lab cls should be 'write', got {cls!r}"
    print("PASS: pause_lab class = write")


def test_resume_lab_is_write():
    cls = TOOLS["resume_lab"].cls
    assert cls == "write", f"resume_lab cls should be 'write', got {cls!r}"
    print("PASS: resume_lab class = write")


def test_test_auto_login_is_write():
    cls = TOOLS["test_auto_login"].cls
    assert cls == "write", f"test_auto_login cls should be 'write', got {cls!r}"
    print("PASS: test_auto_login class = write")


def test_login_recon_is_read():
    cls = TOOLS["login_recon"].cls
    assert cls == "read", f"login_recon cls should be 'read', got {cls!r}"
    print("PASS: login_recon class = read")


def test_probe_lab_is_write():
    cls = TOOLS["lab_probe"].cls
    assert cls == "write", f"lab_probe cls should be 'write', got {cls!r}"
    print("PASS: lab_probe class = write")


def test_lab_mcp_call_is_destructive():
    cls = TOOLS["lab_mcp_call"].cls
    assert cls == "destructive", f"lab_mcp_call cls should be 'destructive', got {cls!r}"
    print("PASS: lab_mcp_call class = destructive")


if __name__ == "__main__":
    test_pause_lab_is_write()
    test_resume_lab_is_write()
    test_test_auto_login_is_write()
    test_login_recon_is_read()
    test_probe_lab_is_write()
    test_lab_mcp_call_is_destructive()
    print("\nAll Fix 7 tests passed.")
