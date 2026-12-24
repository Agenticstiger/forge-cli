# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An engine call leaves the registry of known secrets as it found it.

A host runs the calls of several callers in one process. What one call learned must not reach the
next one, and what a call returns is masked while it still knows.
"""

from __future__ import annotations

import asyncio
import gc
import io
import logging
import subprocess
import sys
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Callable, Iterator, List

import pytest

from fluid_build import engine
from fluid_build.observability import secret_redactor as redactor

pytestmark = pytest.mark.unit

OF_THE_CALL = "plumorchard4471"  # pragma: allowlist secret
OF_THE_HOST = "tulipmeadow9920"  # pragma: allowlist secret


@pytest.fixture(autouse=True)
def _registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(redactor, "_known_secret_set", set())
    monkeypatch.setattr(redactor, "_known_secrets", ())
    monkeypatch.setattr(redactor, "_past_secrets", ())
    monkeypatch.setattr(redactor, "_warned", set())
    redactor.register_secret(OF_THE_HOST)
    yield


async def _run(body: Callable[[Any, Any], int], **more: Any) -> engine.StageResult:
    stage = SimpleNamespace(__name__="fluid_build.cli.test_stage", run=body)
    return await engine._run_sync_stage("test", stage, None, engine.StageResult, **more)


def _registers(_ns: Any = None, _log: Any = None) -> int:
    redactor.register_secret(OF_THE_CALL)
    return 0


class TestWhatACallReturnsIsMaskedFirst:
    def test_the_error_output_is(self) -> None:
        def body(_ns: Any, _log: Any) -> int:
            _registers()
            print(f"could not reach {OF_THE_CALL}", file=sys.stderr)
            logging.getLogger("fluid_build.cli.test_stage").error("tried %s", OF_THE_CALL)
            return 1

        result = asyncio.run(_run(body))
        assert OF_THE_CALL not in result.stderr
        assert result.stderr.count("***REDACTED***") == 2
        with pytest.raises(engine.EngineError) as caught:
            result.raise_for_status()
        assert OF_THE_CALL not in str(caught.value)

    def test_an_exception_and_its_cause_are(self) -> None:
        from fluid_build.cli._common import CLIError

        def body(_ns: Any, _log: Any) -> int:
            _registers()
            try:
                raise FileNotFoundError(2, "no such file", f"/tmp/{OF_THE_CALL}")
            except OSError as exc:
                context = {"error": f"tried {OF_THE_CALL}", "tries": [3, OF_THE_CALL]}
                raise CLIError(1, "it_failed", context) from exc

        with pytest.raises(CLIError) as caught:
            asyncio.run(_run(body))
        assert caught.value.event == "it_failed"
        assert caught.value.context["tries"][0] == 3
        assert OF_THE_CALL not in f"{caught.value.args} {caught.value.context}"
        cause = caught.value.__cause__
        assert isinstance(cause, FileNotFoundError) and cause.errno == 2
        assert OF_THE_CALL not in f"{cause} {cause.args} {cause.filename}"

    def test_a_report_that_cannot_be_read_is(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fluid_build.cli import validate

        def body(_ns: Any, _log: Any) -> int:
            _registers()
            print(f"not a report: {OF_THE_CALL}")
            return 0

        monkeypatch.setattr(validate, "run", body)
        result = asyncio.run(engine.validate("contract.fluid.yaml"))
        assert "report_parse_error" in result.artifacts
        assert OF_THE_CALL not in result.artifacts["report_raw_excerpt"]

    def test_what_a_failed_publish_says_is(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fluid_build.cli import publish

        async def fails(**_options: Any) -> Any:
            _registers()
            print(f"sent {OF_THE_CALL}", file=sys.stderr)
            raise RuntimeError(f"refused {OF_THE_CALL}")

        monkeypatch.setattr(publish, "publish_contract", fails)
        with _host_log() as lines:
            result = asyncio.run(engine.publish("contract.fluid.yaml", config=object()))
        assert result.exit_code == 2
        assert "refused ***REDACTED***" in result.stderr
        assert "publish failed" in lines.getvalue()
        assert OF_THE_CALL not in result.stderr + lines.getvalue()

    def test_what_a_publish_reports_is(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fluid_build.cli import publish

        async def answers(**_options: Any) -> Any:
            _registers()
            return SimpleNamespace(success=False, error=f"refused {OF_THE_CALL}", status=403)

        monkeypatch.setattr(publish, "publish_contract", answers)
        report = asyncio.run(engine.publish("c.yaml", config=object())).artifacts["publish"]
        assert (report.success, report.status) == (False, 403)
        assert report.error == "refused ***REDACTED***"

    def test_a_text_that_an_exception_builds_itself_is_in_a_publish_result(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fluid_build.cli import publish

        class Refused(Exception):
            __slots__ = ("payload",)

            def __str__(self) -> str:
                return f"refused {self.payload.detail}"

        async def fails(**_options: Any) -> Any:
            _registers()
            error = Refused()
            error.payload = SimpleNamespace(detail=OF_THE_CALL)
            raise error

        monkeypatch.setattr(publish, "publish_contract", fails)
        with _host_log() as lines:
            result = asyncio.run(engine.publish("contract.fluid.yaml", config=object()))
        assert "Refused: refused ***REDACTED***" in result.stderr
        assert OF_THE_CALL not in result.stderr + lines.getvalue()

    def test_an_event_that_is_a_sentence_is(self) -> None:
        from fluid_build.cli._common import CLIError

        def body(_ns: Any, _log: Any) -> int:
            _registers()
            raise CLIError(1, f"could not reach {OF_THE_CALL}")

        with pytest.raises(CLIError) as caught:
            asyncio.run(_run(body))
        said = f"{caught.value} {caught.value.event} {caught.value.message}"
        assert OF_THE_CALL not in said and "could not reach" in said

    def test_the_traceback_of_a_failed_publish_is_not_the_callers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fluid_build.cli import publish

        async def fails(**_options: Any) -> Any:
            raise RuntimeError("refused")

        monkeypatch.setattr(publish, "publish_contract", fails)
        monkeypatch.setattr(logging.getLogger("fluid.engine.publish"), "propagate", False)
        assert "Traceback" not in asyncio.run(engine.publish("c.yaml", config=object())).stderr

    @pytest.mark.parametrize("group", [None, 2, ["a"], "text"])
    def test_the_error_itself_always_arrives(self, group: Any) -> None:
        class Odd(RuntimeError):
            exceptions = group

        def body(_ns: Any, _log: Any) -> int:
            _registers()
            raise Odd(f"odd {OF_THE_CALL}")

        with pytest.raises(Odd, match=r"odd \*\*\*REDACTED"):
            asyncio.run(_run(body))

    def test_the_output_of_a_failed_program_is(self) -> None:
        def body(_ns: Any, _log: Any) -> int:
            _registers()
            said = f"no {OF_THE_CALL} \xfc".encode("latin-1")
            raise subprocess.CalledProcessError(3, ["tool", OF_THE_CALL], b"", said)

        with pytest.raises(subprocess.CalledProcessError) as caught:
            asyncio.run(_run(body))
        assert caught.value.returncode == 3
        assert caught.value.stderr == b"no ***REDACTED*** \xfc"
        assert caught.value.cmd == ["tool", "***REDACTED***"]

    def test_what_a_host_tells_things_apart_by_stays(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fluid_build.cli import publish
        from fluid_build.cli._common import CLIError

        def body(_ns: Any, _log: Any) -> int:
            redactor.register_secret("catalog", credential_key=True)
            raise CLIError(4, "catalog_unreachable", {"catalog": "x"})

        with pytest.raises(CLIError) as caught:
            asyncio.run(_run(body))
        assert (caught.value.exit_code, caught.value.event) == (4, "catalog_unreachable")
        assert str(caught.value) == "catalog_unreachable"

        async def answers(**_options: Any) -> Any:
            return SimpleNamespace(success=True, asset_id="BSA_suspicious_activity_reports")

        monkeypatch.setattr(publish, "publish_contract", answers)
        report = asyncio.run(engine.publish("c.yaml", config=object())).artifacts["publish"]
        assert report.asset_id == "BSA_suspicious_activity_reports"


@contextmanager
def _host_log() -> Iterator[io.StringIO]:
    """A log of the host, masked as forge masks one."""
    out = io.StringIO()
    handler = logging.StreamHandler(out)
    handler.addFilter(redactor.SecretRedactingFilter())
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        yield out
    finally:
        root.removeHandler(handler)


class TestTheHostKeepsItsOwn:
    def _line(self, text: str) -> str:
        out = io.StringIO()
        log = logging.Logger("host")
        log.addHandler(logging.StreamHandler(out))
        redactor.install_secret_redacting_filter(log)
        log.info(text)
        return out.getvalue()

    def _raises(self, _ns: Any, _log: Any) -> int:
        _registers()
        raise RuntimeError("the stage failed")

    @pytest.mark.parametrize("fails", [False, True])
    def test_its_later_log_lines_stay_masked(self, fails: bool) -> None:
        if fails:
            with pytest.raises(RuntimeError):
                asyncio.run(_run(self._raises))
        else:
            asyncio.run(_run(_registers))
        assert OF_THE_HOST not in self._line(f"host uses {OF_THE_HOST}")
        assert redactor._known_secrets == (OF_THE_HOST,)
        assert redactor._known_secret_set == {OF_THE_HOST}

    def test_a_line_written_after_a_call_holds_no_secret_of_it(self) -> None:
        asyncio.run(_run(_registers))
        assert OF_THE_CALL not in self._line(f"the call used {OF_THE_CALL}")

    def test_no_other_text_of_the_host_is_masked_for_a_past_call(self) -> None:
        """The host may hand it to a caller."""
        asyncio.run(_run(_registers))
        text = f"a text: {OF_THE_CALL}, {OF_THE_HOST}"
        assert redactor.redact_secret_text(text) == f"a text: {OF_THE_CALL}, ***REDACTED***"
        assert OF_THE_CALL not in self._line(text)

    def test_a_publish_on_a_loop_that_was_closed_leaves_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fluid_build.cli import publish

        async def never(**_options: Any) -> Any:
            _registers()
            await asyncio.Event().wait()

        monkeypatch.setattr(publish, "publish_contract", never)
        loop = asyncio.new_event_loop()
        task = loop.create_task(engine.publish("c.yaml", config=object()))
        loop.run_until_complete(asyncio.sleep(0.01))
        assert OF_THE_CALL in redactor._known_secrets
        loop.close()
        del task, loop
        gc.collect()
        assert redactor._call is None
        assert redactor._known_secrets == (OF_THE_HOST,)
        assert asyncio.run(_run(lambda _ns, _log: 0)).exit_code == 0

    def test_the_secrets_of_past_calls_are_bounded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(redactor, "_MAX_PAST_SECRETS", 3)
        for number in range(5):
            asyncio.run(
                _run(lambda _ns, _log, n=number: int(not redactor.register_secret(f"secret-{n}")))
            )
        assert redactor._past_secrets == ("secret-2", "secret-3", "secret-4")

        def many(_ns: Any, _log: Any) -> int:
            return redactor.register_secrets(f"another-{number}" for number in range(5)) - 5

        asyncio.run(_run(many))
        assert redactor._past_secrets == tuple(f"another-{number}" for number in range(5))

    def test_what_a_task_of_the_host_registers_during_a_publish_stays(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fluid_build.cli import publish

        started = asyncio.Event()

        async def slow(**_options: Any) -> Any:
            started.set()
            _registers()
            await asyncio.to_thread(redactor.register_secret, "of-a-worker-of-the-call")
            await asyncio.sleep(0.05)
            return SimpleNamespace(success=True)

        async def host() -> None:
            await asyncio.to_thread(str)  # a worker that ran before the call
            running = asyncio.ensure_future(engine.publish("c.yaml", config=object()))
            await started.wait()
            redactor.register_secret("daffodilhedge3307")
            await running

        monkeypatch.setattr(publish, "publish_contract", slow)
        asyncio.run(host())
        assert redactor._known_secret_set == {OF_THE_HOST, "daffodilhedge3307"}

    def test_a_worker_that_outlives_its_call_leaves_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fluid_build.cli import publish

        go_on, done = threading.Event(), threading.Event()
        said: List[str] = []

        def late() -> None:
            go_on.wait(20)
            _registers()
            said.append(self._line(f"late: {OF_THE_CALL}"))  # by the code of the ended call
            done.set()

        async def slow(**_options: Any) -> Any:
            await asyncio.to_thread(late)

        async def host() -> None:
            await engine.publish("c.yaml", config=object(), timeout=0.05)
            go_on.set()
            assert await asyncio.to_thread(done.wait, 20)

        monkeypatch.setattr(publish, "publish_contract", slow)
        asyncio.run(host())
        assert redactor._known_secrets == (OF_THE_HOST,)
        assert OF_THE_CALL not in self._line(f"later: {OF_THE_CALL}")
        assert said == ["late: ***REDACTED***\n"]

    def test_a_worker_with_the_number_of_a_host_thread_leaves_nothing(self) -> None:
        for _try in range(20):
            go_on = threading.Event()
            host = threading.Thread(target=go_on.wait, args=(20,))
            host.start()

            def body(_ns: Any, _log: Any, host: Any = host, go_on: Any = go_on) -> int:
                go_on.set()
                host.join(20)
                worker = threading.Thread(target=_registers)
                worker.start()
                worker.join(20)
                return 0

            asyncio.run(_run(body))
        assert redactor._known_secrets == (OF_THE_HOST,)

    def test_what_a_thread_of_the_host_registers_meanwhile_stays(self) -> None:
        during, done = threading.Event(), threading.Event()

        def host() -> None:
            during.wait(20)
            redactor.register_secret("daffodilhedge3307")
            redactor.register_secret(OF_THE_CALL)  # the host's as well
            done.set()

        thread = threading.Thread(target=host)
        thread.start()

        def body(_ns: Any, _log: Any) -> int:
            _registers()
            during.set()
            assert done.wait(20)
            redactor.register_secret("of-a-later-step-1")
            return 0

        asyncio.run(_run(body))
        thread.join(20)
        assert redactor._known_secret_set == {OF_THE_HOST, "daffodilhedge3307", OF_THE_CALL}

    def test_a_worker_of_the_stage_leaves_nothing(self) -> None:
        def body(_ns: Any, _log: Any) -> int:
            worker = threading.Thread(target=_registers)
            worker.start()
            worker.join(20)
            assert OF_THE_CALL in redactor._known_secrets
            return 0

        asyncio.run(_run(body))
        assert redactor._known_secrets == (OF_THE_HOST,)

    def test_a_warning_is_said_again_to_the_next_caller(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        def body(_ns: Any, _log: Any) -> int:
            redactor.register_secret("ab1")  # too short: it warns once
            return 0

        for _call in range(2):
            asyncio.run(_run(body))
        assert caplog.text.count("shorter than") == 2


class TestTwoCallsSeeNothingOfEachOther:
    def test_one_after_the_other(self) -> None:
        asyncio.run(_run(_registers))
        said: List[str] = []

        def second(_ns: Any, _log: Any) -> int:
            said.append(redactor.redact_secret_text(f"a text: {OF_THE_CALL}"))
            print(f"a text: {OF_THE_CALL}", file=sys.stderr)
            return 0

        result = asyncio.run(_run(second))
        assert said == [f"a text: {OF_THE_CALL}"]
        assert OF_THE_CALL in result.stderr

    def test_a_store_token_kept_for_the_process_is_known_in_each_call(self) -> None:
        from fluid_build.secrets import _vault
        from fluid_build.secrets.run import RunState

        state = RunState(keep_values=False)
        config: Any = SimpleNamespace(key="store")
        state.scratch[_vault._TOKENS] = {"store": OF_THE_CALL}

        def body(_ns: Any, _log: Any) -> int:
            print(_vault.token_for(None, config, state), file=sys.stderr)
            return 0

        for _call in range(2):
            assert OF_THE_CALL not in asyncio.run(_run(body)).stderr

    def test_started_at_the_same_time(self) -> None:
        seen: List[bool] = []

        def body(_ns: Any, _log: Any) -> int:
            seen.append(OF_THE_CALL in redactor._known_secrets)
            _registers()
            threading.Event().wait(0.05)  # the other one would run now
            return 0

        async def both() -> None:
            await asyncio.gather(*(_run(body) for _ in range(3)))

        asyncio.run(both())
        assert seen == [False, False, False]

    def test_when_the_next_one_starts_before_the_first_result_is_read(self) -> None:
        """The first call's loop is busy until the next one has registered its own secret."""
        written, registered, read = (threading.Event() for _ in range(3))

        def writes(_ns: Any, _log: Any) -> int:
            print(f"a text: {OF_THE_CALL}", file=sys.stderr)
            written.set()
            return 0

        def owner(_ns: Any, _log: Any) -> int:
            _registers()
            registered.set()
            read.wait(20)
            return 0

        async def first() -> engine.StageResult:
            running = asyncio.ensure_future(_run(writes))
            await asyncio.sleep(0)
            assert written.wait(20)
            other = threading.Thread(target=lambda: asyncio.run(_run(owner)))
            other.start()
            assert registered.wait(20)  # keeps this loop busy, on purpose
            result = await running
            read.set()
            other.join(20)
            return result

        assert asyncio.run(first()).stderr == f"a text: {OF_THE_CALL}\n"

    def test_after_a_call_that_was_given_up(self) -> None:
        """The awaiter leaves at its timeout; the next call waits until the stage has ended."""
        go_on = threading.Event()
        seen: List[bool] = []

        def slow(_ns: Any, _log: Any) -> int:
            _registers()
            return 0 if go_on.wait(20) else 1

        def second(_ns: Any, _log: Any) -> int:
            seen.append(OF_THE_CALL in redactor._known_secrets)
            return 0

        async def both() -> None:
            with pytest.raises(asyncio.TimeoutError):
                await _run(slow, timeout=0.05)
            asyncio.get_running_loop().call_later(0.05, go_on.set)
            await _run(second)

        asyncio.run(both())
        assert seen == [False]
