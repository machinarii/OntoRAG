"""Only explicit master leases are inherited by a Gunicorn worker tree."""

import multiprocessing
import os

import pytest

from ontorag.configuration import FileLease
from ontorag.configuration_storage import ConfigurationError


def child_claim(path, pipe):
    lease = FileLease(path)
    try:
        lease.acquire()
        pipe.send("acquired")
    except ConfigurationError:
        pipe.send("refused")
    finally:
        lease.close()
        pipe.close()


@pytest.mark.skipif(os.name == "nt", reason="Gunicorn requires fork")
@pytest.mark.parametrize("inheritable", [True, False])
def test_prefork_claim_is_shared_only_when_explicit(tmp_path, inheritable):
    path = tmp_path / "claim.lock"
    master = FileLease(path, inherit=inheritable)
    master.acquire()
    ctx = multiprocessing.get_context("fork")
    recv, send = ctx.Pipe(duplex=False)
    process = ctx.Process(target=child_claim, args=(path, send))
    try:
        process.start()
        assert recv.poll(10)
        assert recv.recv() == ("acquired" if inheritable else "refused")
        process.join(10)
        assert process.exitcode == 0
        # The worker releasing its inherited fd cannot release the master's.
        with pytest.raises(ConfigurationError):
            FileLease(path, reuse=False).acquire()
    finally:
        if process.is_alive():
            process.terminate()
            process.join()
        master.close()
        recv.close()
        send.close()
    probe = FileLease(path, reuse=False)
    probe.acquire()
    probe.close()
