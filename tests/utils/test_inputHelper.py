"""
tests/utils/test_inputHelper.py

测试 utils/inputHelper.py 的 syncInput()：readline() 替身路径和 POSIX 下管道上的 select 轮询路径
"""

import os
import sys
import time
import threading

import pytest

import utils.inputHelper
from utils.inputHelper import syncInput, _readStdinLine, interruptInput


_posixOnly = pytest.mark.skipif(sys.platform == "win32", reason="select 轮询路径只在 POSIX 走")




class _FakeStdin:
    """readline() 依次返回预置内容的 stdin 替身，没有 fileno()，走 readline() 回退路径"""

    def __init__(self, lines: list[str]):
        self._lines = iter(lines)

    def readline(self) -> str:
        return next(self._lines)


class _PipeStdin:
    """把管道读端包成 stdin：有 fileno()，走 _readStdinLine() 的 select 轮询路径"""

    encoding = "utf-8"

    def __init__(self, fd: int):
        self._fd = fd

    def fileno(self) -> int:
        return self._fd

    def readline(self):
        raise AssertionError("有 fileno() 的 stdin 不该退回 readline()")


@pytest.fixture
def pipeStdin(monkeypatch):
    """一对管道：读端包成 sys.stdin，写端返回给用例往里写；用完两头都关掉"""
    readFD, writeFD = os.pipe()
    monkeypatch.setattr("sys.stdin", _PipeStdin(readFD))
    yield writeFD
    os.close(readFD)
    os.close(writeFD)


def test_sync_input_strips_line_ending(monkeypatch):
    """正常一行去掉行尾换行"""
    monkeypatch.setattr("sys.stdin", _FakeStdin(["/llm status\r\n"]))
    assert syncInput("") == "/llm status"


def test_sync_input_empty_line_is_not_eof(monkeypatch):
    """用户敲的空行剥掉换行后也是空串，但不是 EOF"""
    monkeypatch.setattr("sys.stdin", _FakeStdin(["\n"]))
    assert syncInput("") == ""


def test_sync_input_eof_raises(monkeypatch):
    """stdin 关闭时读到空串，要抛 EOFError 让 consoleListener 走关机分支"""
    monkeypatch.setattr("sys.stdin", _FakeStdin([""]))
    with pytest.raises(EOFError):
        syncInput("")


def test_sync_input_shutdown_flag_skips_stdin(monkeypatch):
    """关机标志置位后不碰 stdin，直接返回空串"""
    monkeypatch.setattr("utils.inputHelper._shuttingDown", True)
    monkeypatch.setattr("sys.stdin", None)
    assert syncInput("") == ""


@_posixOnly
def test_read_stdin_line_from_pipe(pipeStdin):
    """管道里的一行连换行一起返回"""
    os.write(pipeStdin, "/llm status\n".encode())
    assert _readStdinLine() == "/llm status\n"


@_posixOnly
def test_read_stdin_line_multibyte(pipeStdin):
    """多字节字符跨多次 os.read 拼起来，整行再解码"""
    os.write(pipeStdin, "/send -t 表情包\n".encode())
    assert _readStdinLine() == "/send -t 表情包\n"


@_posixOnly
def test_read_stdin_line_waits_for_newline(pipeStdin):
    """没换行不返回：先写半行，另一线程里读着，补上换行后才拿到整行"""
    os.write(pipeStdin, b"/llm sta")
    result = []
    thread = threading.Thread(target=lambda: result.append(_readStdinLine()))
    thread.start()
    time.sleep(0.3)
    assert result == []
    os.write(pipeStdin, b"tus\n")
    thread.join(timeout=2)
    assert result == ["/llm status\n"]


@_posixOnly
def test_read_stdin_line_pipe_eof_returns_empty(monkeypatch):
    """写端关掉后读到 EOF 返回空串；syncInput 据此抛 EOFError"""
    readFD, writeFD = os.pipe()
    monkeypatch.setattr("sys.stdin", _PipeStdin(readFD))
    os.close(writeFD)
    try:
        assert _readStdinLine() == ""
        with pytest.raises(EOFError):
            syncInput("")
    finally:
        os.close(readFD)


@_posixOnly
def test_read_stdin_line_eof_returns_unterminated_tail(monkeypatch):
    """最后一行没有换行（printf '/help' 不带 \\n）：先交出这一行，下一次调用才是 EOF"""
    readFD, writeFD = os.pipe()
    monkeypatch.setattr("sys.stdin", _PipeStdin(readFD))
    os.write(writeFD, b"/help")
    os.close(writeFD)
    try:
        assert _readStdinLine() == "/help"
        assert _readStdinLine() == ""
    finally:
        os.close(readFD)


@_posixOnly
def test_sync_input_runs_unterminated_last_line(monkeypatch):
    """管道喂的最后一条命令没换行结尾也要执行到，不能被当成 EOF 直接关机"""
    readFD, writeFD = os.pipe()
    monkeypatch.setattr("sys.stdin", _PipeStdin(readFD))
    os.write(writeFD, b"/llm status")
    os.close(writeFD)
    try:
        assert syncInput("") == "/llm status"
        with pytest.raises(EOFError):
            syncInput("")
    finally:
        os.close(readFD)


@_posixOnly
def test_read_stdin_line_stops_on_shutdown_flag(pipeStdin, monkeypatch):
    """等待输入期间关机标志置位，一个轮询间隔内返回 None——远程关机靠这个唤醒读线程，
    且不能被当成 EOF（否则日志里会多一条「stdin 读到 EOF」）"""
    monkeypatch.setattr("utils.inputHelper._shuttingDown", False)
    result = []
    thread = threading.Thread(target=lambda: result.append(syncInput("")))
    thread.start()
    time.sleep(0.05)
    interruptInput()
    thread.join(timeout=2)
    assert not thread.is_alive()
    assert result == [""]


@_posixOnly
def test_read_stdin_line_interrupt_is_not_eof(pipeStdin, monkeypatch):
    """关机中断返回 None，和 EOF 的空串是两个值"""
    monkeypatch.setattr("utils.inputHelper._shuttingDown", True)
    assert _readStdinLine() is None


@_posixOnly
def test_interrupt_input_posix_only_sets_flag(monkeypatch):
    """POSIX 下 interruptInput 只置标志，不 close stdin（close 会卡在阻塞读线程持有的缓冲区锁上）"""

    class _NoCloseStdin:
        def fileno(self) -> int:
            return 0

        def close(self):
            raise AssertionError("POSIX 下不该 close stdin")

    monkeypatch.setattr("sys.stdin", _NoCloseStdin())
    monkeypatch.setattr("utils.inputHelper._shuttingDown", False)
    interruptInput()
    assert utils.inputHelper._shuttingDown is True
