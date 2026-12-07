"""CLI 子命令（doctor / init）的离线单元测试。"""

from __future__ import annotations

import io
import pathlib
import shlex
import pytest

from magpie_videogen import cli


def test_run_doctor_passes_when_dependencies_present(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    monkeypatch.setenv("VIDEOGEN_MEDIA_ROOTS", str(media_dir))
    monkeypatch.setenv("VIDEOGEN_SERVICE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(cli, "_browser_executable", lambda: "/usr/bin/fake-chrome")
    monkeypatch.setattr(cli.shutil, "which", lambda _cmd: "/usr/bin/ffprobe")

    buf = io.StringIO()
    code = cli.run_doctor(stream=buf)
    output = buf.getvalue()

    assert code == 0
    assert "[OK  ] Chrome / Chromium" in output
    assert "[OK  ] VIDEOGEN_MEDIA_ROOTS" in output


def test_run_doctor_missing_browser_returns_nonzero(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    monkeypatch.setenv("VIDEOGEN_MEDIA_ROOTS", str(media_dir))
    monkeypatch.setenv("VIDEOGEN_SERVICE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(cli, "_browser_executable", lambda: None)
    monkeypatch.setattr(cli.shutil, "which", lambda _cmd: "/usr/bin/ffprobe")

    buf = io.StringIO()
    code = cli.run_doctor(stream=buf)
    output = buf.getvalue()

    assert code == 1
    assert "[MISS] Chrome / Chromium" in output


def test_run_init_creates_media_dir_and_prints_command(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    media_dir = tmp_path / "videogen-media"

    with pytest.raises(SystemExit) as exc:
        cli.main(["init", "--media-dir", str(media_dir)])

    assert exc.value.code == 0
    assert media_dir.is_dir()
    output = capsys.readouterr().out
    assert str(media_dir.resolve()) in output
    assert "magpie-videogen-service" in output


def test_run_init_quotes_posix_media_path(
    tmp_path: pathlib.Path,
) -> None:
    media_dir = tmp_path / "$literal 'quoted'"
    command = cli._media_root_environment(media_dir, powershell=False)
    assert shlex.split(command) == [
        f"VIDEOGEN_MEDIA_ROOTS={media_dir}",
    ]


def test_run_init_quotes_powershell_media_path(
    tmp_path: pathlib.Path,
) -> None:
    media_dir = tmp_path / "O'Brien $HOME"
    command = cli._media_root_environment(media_dir, powershell=True)
    expected = "$env:VIDEOGEN_MEDIA_ROOTS = '" + str(media_dir).replace("'", "''") + "'"
    assert command == expected


def test_help_uses_utf8_on_non_utf8_console(monkeypatch: pytest.MonkeyPatch) -> None:
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="cp1252")
    monkeypatch.setattr(cli.sys, "stdout", stream)
    monkeypatch.setattr(cli.sys, "stderr", stream)

    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])

    assert exc.value.code == 0
    stream.flush()
    assert "ModelScope VideoGen" in buffer.getvalue().decode("utf-8")
