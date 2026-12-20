from types import SimpleNamespace

from repohive_sandbox.docker import DockerSandboxDriver


class FakeStream:
    def __init__(self):
        self.written = b""
        self.closed = False

    async def write_in(self, data):
        self.written += data

    async def read_out(self):
        if getattr(self, "done", False):
            return None
        self.done = True
        return SimpleNamespace(stream=1, data=b"ok")

    async def close(self):
        self.closed = True


class FakeExec:
    def __init__(self, stream):
        self.stream = stream

    def start(self, timeout=None):
        return self.stream

    async def inspect(self):
        return {"ExitCode": 0}


class FakeContainer:
    def __init__(self):
        self.calls = []
        self.stream = FakeStream()

    async def put_archive(self, *args):
        raise AssertionError("put_archive fails on a read-only rootfs")

    async def exec(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs))
        return FakeExec(self.stream)


async def test_stdin_is_streamed_without_put_archive():
    driver = DockerSandboxDriver(images={})
    container = FakeContainer()
    driver.container = container
    result = await driver._command("git index-pack --stdin", b"PACKDATA", 30)
    assert result.returncode == 0 and result.stdout == b"ok"
    cmd, kwargs = container.calls[0]
    flat = " ".join(cmd)
    assert "head -c 8 > /tmp/input-" in flat
    assert kwargs["stdin"] is True
    assert container.stream.written == b"PACKDATA"
    assert container.stream.closed


async def test_no_stdin_when_no_data():
    driver = DockerSandboxDriver(images={})
    container = FakeContainer()
    driver.container = container
    await driver._command("true", b"", 30)
    cmd, kwargs = container.calls[0]
    assert "head -c" not in " ".join(cmd)
    assert kwargs["stdin"] is False
