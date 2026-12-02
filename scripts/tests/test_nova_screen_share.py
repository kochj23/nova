import sys, os; sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import nova_screen_share as s

IN_USE = "tcp4  0  0  192.168.1.6.5900   192.168.1.99.50778  ESTABLISHED\n"
LISTEN = "tcp4  0  0  *.5900   *.*  LISTEN\ntcp4  0  0  192.168.1.6.22  192.168.1.99.5900  ESTABLISHED\n"

def test_established_vnc_is_active():
    assert s.active(IN_USE)

def test_listener_or_remote_port_is_not_active():
    assert not s.active(LISTEN)
    assert not s.active("")
