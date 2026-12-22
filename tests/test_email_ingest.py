"""邮箱收件测试：163/网易要求的 IMAP ID（RFC 2971）与错误透出。"""
from __future__ import annotations

import pytest

from backend.config import settings
from backend.services import email_ingest


class FakeIMAP:
    def __init__(self, host="", port=0, timeout=None, select_ok=True, select_data=None, id_fail=False):
        self.host, self.port, self.timeout = host, port, timeout
        self.commands: list = []
        self.select_ok = select_ok
        self.select_data = select_data if select_data is not None else [b"INBOX selected"]
        self.id_fail = id_fail
        self.shutdown_called = False

    def login(self, user, password):
        self.commands.append(("login", user))
        return ("OK", [b"logged in"])

    def _new_tag(self):
        return b"TAG1"

    def send(self, data: bytes):
        self.commands.append(("send", data))
        assert isinstance(data, bytes)

    def _get_tagged_response(self, tag):
        self.commands.append(("get_tagged", tag))
        if self.id_fail:
            raise RuntimeError("ID not supported")
        return ("OK", [b"ID completed"])

    def select(self, mailbox="INBOX"):
        self.commands.append(("select", mailbox))
        if self.select_ok:
            return ("OK", [b"2"])
        return ("NO", list(self.select_data))

    def uid(self, command, *args):
        self.commands.append(("uid", command, *args))
        if command == "search":
            return ("OK", [b"11 12"])
        return ("OK", [None])

    def shutdown(self):
        self.shutdown_called = True

    def logout(self):
        self.commands.append(("logout",))


@pytest.fixture()
def fake_imap(monkeypatch):
    holder = {"fake": None, "kwargs": {}}

    def factory(host, port, timeout=None):
        f = FakeIMAP(host, port, timeout, **holder["kwargs"])
        holder["fake"] = f
        return f

    monkeypatch.setattr(settings, "EMAIL_SSL", False)
    monkeypatch.setattr(settings, "EMAIL_IMAP_HOST", "imap.example.com")
    monkeypatch.setattr(settings, "EMAIL_IMAP_PORT", 143)
    monkeypatch.setattr(settings, "EMAIL_USER", "u@example.com")
    monkeypatch.setattr(settings, "EMAIL_PASSWORD", "secret")
    monkeypatch.setattr(email_ingest.imaplib, "IMAP4", factory)
    return holder


def test_connect_sends_imap_id_between_login_and_select(fake_imap):
    m = email_ingest._connect()
    names = [c[0] for c in m.commands]
    assert names[:4] == ["login", "send", "get_tagged", "select"], names
    sent = m.commands[1][1]
    assert b" ID (" in sent and b'"name" "DocFlow"' in sent and b'"version"' in sent
    assert sent.endswith(b"\r\n")


def test_connect_survives_imap_id_failure(fake_imap):
    fake_imap["kwargs"] = {"id_fail": True}
    m = email_ingest._connect()
    assert ("select", "INBOX") in m.commands
    assert not m.shutdown_called


def test_connect_surfaces_server_select_error(fake_imap):
    fake_imap["kwargs"] = {"select_ok": False,
                           "select_data": [b"SELECT Unsafe Login. Please contact kefu@188.com"]}
    with pytest.raises(RuntimeError) as exc:
        email_ingest._connect()
    assert "Unsafe Login" in str(exc.value)
    assert "收件箱" in str(exc.value)


def test_connect_select_error_without_data(fake_imap):
    fake_imap["kwargs"] = {"select_ok": False, "select_data": [None]}
    with pytest.raises(RuntimeError) as exc:
        email_ingest._connect()
    assert "SELECT failed" in str(exc.value)


def test_test_connection_counts_unseen(fake_imap):
    result = email_ingest.test_connection()
    assert result == {"unseen": 2}
    f = fake_imap["fake"]
    # 先发 ID 再 SELECT，最后查询 UNSEEN
    names = [c[0] for c in f.commands]
    assert names.index("send") < names.index("select") < names.index("uid")
    assert ("logout",) in f.commands