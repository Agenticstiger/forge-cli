# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""forge's own files are written in place, never through a link to another place."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from fluid_build.util import own_files
from fluid_build.util.own_files import (
    OwnFileRefused,
    append_text,
    make_folder,
    write_bytes,
    write_text,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(os.name == "nt", reason="symbolic links need privileges on Windows"),
]


@pytest.fixture(params=["descriptors", "paths"])
def project(request, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A project folder to run in, and a folder beside it that is not the project's. Each test
    runs with directory descriptors and with the look-before-use walk of Windows."""
    if request.param == "paths":
        monkeypatch.setattr(own_files, "_DIR_FD", False)
    root = tmp_path / "garden"
    root.mkdir()
    outside = tmp_path / "shed"
    outside.mkdir()
    (outside / "notes.txt").write_text("seed list\n")
    monkeypatch.chdir(root)
    return root, outside


@pytest.fixture
def umask_022():
    old = os.umask(0o022)
    yield
    os.umask(old)


def test_a_new_file_gets_the_mode_open_gives_it_with_its_folders(project, umask_022) -> None:
    root, _ = project
    write_text("runtime/graph/beds.svg", "<svg/>")
    written = root / "runtime" / "graph" / "beds.svg"
    assert written.read_text() == "<svg/>"
    assert stat.S_IMODE(written.stat().st_mode) == 0o644
    assert sorted(os.listdir(written.parent)) == ["beds.svg"]


@pytest.mark.parametrize("umask", [0o002, 0o022, 0o077])
def test_a_new_file_gets_the_mode_open_gives_it_under_any_umask(project, umask: int) -> None:
    """Under any umask a new file gets what ``open()`` gives one in the same place, never an
    execute bit."""
    root, _ = project
    old = os.umask(umask)
    try:
        write_text("runtime/beds.txt", "rows")
        with open(root / "runtime" / "seeds.txt", "x"):  # what open() gives
            pass
    finally:
        os.umask(old)
    made = stat.S_IMODE((root / "runtime" / "beds.txt").stat().st_mode)
    assert made == stat.S_IMODE((root / "runtime" / "seeds.txt").stat().st_mode)
    assert made == 0o666 & ~umask


def test_a_private_new_file_is_owner_only(project, umask_022) -> None:
    root, _ = project
    write_text(".claude/settings.local.json", "{}", private=True)
    assert stat.S_IMODE((root / ".claude" / "settings.local.json").stat().st_mode) == 0o600


def test_an_existing_file_keeps_its_mode(project) -> None:
    root, _ = project
    script = root / "dags" / "beds.py"
    script.parent.mkdir()
    script.write_text("# old\n")
    script.chmod(0o755)
    write_text("dags/beds.py", "# new\n")
    assert script.read_text() == "# new\n"
    assert stat.S_IMODE(script.stat().st_mode) == 0o755


def test_an_atomic_write_replaces_the_file_and_keeps_its_mode(project) -> None:
    root, _ = project
    contract = root / "contract.fluid.yaml"
    contract.write_text("id: garden.beds\n")
    contract.chmod(0o644)
    before = contract.stat().st_ino
    write_text("contract.fluid.yaml", "id: garden.plots\n", private=True, atomic=True)
    assert contract.read_text() == "id: garden.plots\n"
    assert contract.stat().st_ino != before  # a new file renamed over the name
    assert stat.S_IMODE(contract.stat().st_mode) == 0o644


def test_an_existing_file_in_a_folder_that_cannot_be_written_is_written(project) -> None:
    root, _ = project
    report = root / "reports" / "plan.json"
    report.parent.mkdir()
    report.write_text("{}")
    report.parent.chmod(0o500)
    try:
        write_text("reports/plan.json", '{"actions": []}')
    finally:
        report.parent.chmod(0o700)
    assert report.read_text() == '{"actions": []}'


def test_a_file_with_a_second_name_is_replaced_not_written_in_place(project) -> None:
    root, outside = project
    os.link(outside / "notes.txt", root / "plan.json")
    write_text("plan.json", "{}")
    assert (outside / "notes.txt").read_text() == "seed list\n"
    assert (root / "plan.json").read_text() == "{}"


def test_a_device_the_operator_names_is_written(project) -> None:
    if not os.path.exists(os.devnull):
        pytest.skip("no null device")
    write_text(os.devnull, "{}")  # an absolute path outside the project, as named


_WRITE_TO_STANDARD_OUTPUT = (
    "import sys\n"
    "from fluid_build.util import own_files\n"
    "own_files._DIR_FD = own_files._DIR_FD and sys.argv[1] == 'descriptors'\n"
    "own_files.write_text('/dev/stdout', 'beds\\n')\n"
)


@pytest.mark.parametrize("walk", ["descriptors", "paths"])
@pytest.mark.parametrize("into", ["pipe", "file"])
def test_the_standard_output_the_operator_names_is_written(walk, into, tmp_path: Path) -> None:
    """``--out /dev/stdout`` writes to the standard output, whether it is a pipe or a file:
    the link the system keeps at that name is followed, never replaced."""
    if not os.path.exists("/dev/stdout"):
        pytest.skip("no /dev/stdout")
    command = [sys.executable, "-c", _WRITE_TO_STANDARD_OUTPUT, walk]
    if into == "pipe":
        done = subprocess.run(command, cwd=tmp_path, capture_output=True, check=False)
        written = done.stdout
    else:
        with open(tmp_path / "out.txt", "wb") as out:
            done = subprocess.run(
                command, cwd=tmp_path, stdout=out, stderr=subprocess.PIPE, check=False
            )
        written = (tmp_path / "out.txt").read_bytes()
    assert done.returncode == 0, done.stderr.decode()
    assert written == b"beds\n"


@pytest.fixture
def devices(project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A folder that stands for ``/dev`` (and its ``fd``): no other account may write it."""
    folder = (tmp_path / "devices").resolve()
    (folder / "fd").mkdir(parents=True)
    os.chmod(folder, 0o755)
    os.chmod(folder / "fd", 0o755)
    monkeypatch.setattr(own_files, "_DEVICE_FOLDERS", (str(folder), str(folder / "fd")))
    return folder


def test_a_link_in_the_device_folder_is_written_through(project, devices: Path) -> None:
    _, outside = project
    (devices / "stdout").symlink_to(outside / "notes.txt")
    write_text(devices / "stdout", "beds\n")
    assert (devices / "stdout").is_symlink()
    assert (outside / "notes.txt").read_text() == "beds\n"


def test_a_link_in_a_device_folder_others_may_write_is_replaced(project, devices: Path) -> None:
    """A shared folder under ``/dev`` (``/dev/shm``) is not the system's alone."""
    _, outside = project
    shared = devices / "shm"
    shared.mkdir()
    os.chmod(shared, 0o1777)
    (shared / "beds.json").symlink_to(outside / "notes.txt")
    write_text(shared / "beds.json", "{}")
    assert (outside / "notes.txt").read_text() == "seed list\n"
    assert not (shared / "beds.json").is_symlink()


def test_a_checkout_below_the_device_folder_keeps_the_link_rules(
    project, devices: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build that runs in a checkout under ``/dev/shm`` is not the system's: a link there
    is replaced at the name and refused on the way, as anywhere else."""
    _, outside = project
    os.makedirs(devices / "shm" / "build" / "runtime")
    os.chmod(devices / "shm", 0o1777)
    checkout = devices / "shm" / "build"
    (checkout / "runtime" / "report.html").symlink_to(outside / "notes.txt")
    write_text(checkout / "runtime" / "report.html", "<p>beds</p>")
    assert (outside / "notes.txt").read_text() == "seed list\n"
    assert not (checkout / "runtime" / "report.html").is_symlink()

    (checkout / "out").symlink_to(outside)
    monkeypatch.chdir(checkout)
    with pytest.raises(OwnFileRefused):
        write_text("out/apply_state.json", "{}")
    assert sorted(os.listdir(outside)) == ["notes.txt"]


def test_a_folder_link_to_a_folder_not_made_yet_is_made_by_the_walk(project) -> None:
    """``runtime -> build/runtime`` before ``build`` exists: the folder the link leads to,
    inside the project, is made one name at a time and the file is written there."""
    root, _ = project
    (root / "runtime").symlink_to(root / "build" / "runtime")
    write_text("runtime/graph/beds.svg", "<svg/>")
    assert (root / "build" / "runtime" / "graph" / "beds.svg").read_text() == "<svg/>"
    assert (root / "runtime").is_symlink()
    make_folder("runtime/plans/beds.json")
    assert (root / "build" / "runtime" / "plans").is_dir()


def test_folder_links_that_lead_to_each_other_are_refused(project) -> None:
    root, _ = project
    (root / "beds").symlink_to(root / "rows" / "east")
    (root / "rows").symlink_to(root / "beds" / "west")
    with pytest.raises(OSError):
        write_text("beds/plan.json", "{}")


def test_a_folder_is_made_as_a_write_reaches_it(project) -> None:
    root, _ = project
    make_folder("runtime/graph/beds.svg")
    assert (root / "runtime" / "graph").is_dir()
    assert sorted(os.listdir(root / "runtime" / "graph")) == []


def test_no_folder_is_made_where_a_folder_link_that_leads_outside_goes(project) -> None:
    root, outside = project
    (root / "runtime").symlink_to(outside)
    with pytest.raises(OwnFileRefused, match="leads outside"):
        make_folder("runtime/graph/beds.svg")
    assert sorted(os.listdir(outside)) == ["notes.txt"]


def test_a_link_loop_at_the_name_is_replaced(project) -> None:
    root, _ = project
    (root / "runtime").mkdir()
    (root / "runtime" / "a").symlink_to("b")
    (root / "runtime" / "b").symlink_to("a")
    write_text("runtime/a", "x")
    assert (root / "runtime" / "a").read_text() == "x"


def test_a_path_through_another_name_of_the_working_folder_is_still_walked(
    project, tmp_path: Path
) -> None:
    root, outside = project
    (root / "linkout").symlink_to(outside)
    alias = tmp_path / "alias"
    alias.symlink_to(root)
    with pytest.raises(OwnFileRefused):
        write_text(alias / "linkout" / "beds.json", "{}")
    assert sorted(os.listdir(outside)) == ["notes.txt"]


@pytest.mark.timeout(10)
def test_a_fifo_at_a_logs_name_is_refused_without_waiting(project) -> None:
    root, _ = project
    (root / "runtime" / "out").mkdir(parents=True)
    os.mkfifo(root / "runtime" / "out" / "apply_log.jsonl")
    with pytest.raises(OwnFileRefused):
        append_text("runtime/out/apply_log.jsonl", "{}\n")


def test_a_bare_file_name_is_written_in_the_working_folder(project) -> None:
    root, _ = project
    write_text("product.odcs.yaml", "apiVersion: v3\n")
    assert (root / "product.odcs.yaml").read_text() == "apiVersion: v3\n"


def test_a_link_at_the_name_is_replaced_not_written_through(project) -> None:
    root, outside = project
    (root / "runtime").mkdir()
    (root / "runtime" / "report.html").symlink_to(outside / "notes.txt")
    write_text("runtime/report.html", "<p>beds</p>")
    assert (outside / "notes.txt").read_text() == "seed list\n"
    report = root / "runtime" / "report.html"
    assert not report.is_symlink() and report.read_text() == "<p>beds</p>"


def test_a_link_to_a_file_in_the_same_folder_is_written_through(project) -> None:
    root, _ = project
    (root / "dags" / "shared").mkdir(parents=True)
    (root / "dags" / "beds.py").symlink_to(root / "dags" / "shared" / "beds_dag.py")
    write_text("dags/beds.py", "# beds\n")
    assert (root / "dags" / "beds.py").is_symlink()
    assert (root / "dags" / "shared" / "beds_dag.py").read_text() == "# beds\n"


def test_a_link_to_a_file_in_another_folder_of_the_project_is_replaced(project) -> None:
    root, _ = project
    (root / "contract.fluid.yaml").write_text("id: garden.beds\n")
    (root / "runtime").mkdir()
    (root / "runtime" / "plan.json").symlink_to(root / "contract.fluid.yaml")
    write_text("runtime/plan.json", "{}")
    assert (root / "contract.fluid.yaml").read_text() == "id: garden.beds\n"
    assert not (root / "runtime" / "plan.json").is_symlink()


def test_a_dangling_link_at_the_name_creates_nothing_outside(project) -> None:
    root, outside = project
    (root / "runtime").mkdir()
    (root / "runtime" / "report.html").symlink_to(outside / "new.txt")
    write_text("runtime/report.html", "<p>beds</p>")
    assert not (outside / "new.txt").exists()
    assert (root / "runtime" / "report.html").read_text() == "<p>beds</p>"


def test_a_folder_link_that_leads_outside_is_refused(project) -> None:
    root, outside = project
    (root / "runtime").symlink_to(outside)
    with pytest.raises(OwnFileRefused, match="leads outside"):
        write_text("runtime/report.html", "<p>beds</p>")
    assert sorted(os.listdir(outside)) == ["notes.txt"]


def test_a_deeper_folder_link_that_leads_outside_is_refused(project) -> None:
    root, outside = project
    (root / "runtime").mkdir()
    (root / "runtime" / "out").symlink_to(outside)
    with pytest.raises(OwnFileRefused):
        append_text("runtime/out/apply_log.jsonl", "{}\n")
    assert sorted(os.listdir(outside)) == ["notes.txt"]


def test_a_folder_link_that_stays_inside_is_followed(project) -> None:
    root, _ = project
    (root / "build").mkdir()
    (root / "runtime").symlink_to(root / "build")
    write_text("runtime/report.html", "<p>beds</p>")
    assert (root / "build" / "report.html").read_text() == "<p>beds</p>"


def test_a_path_outside_the_project_is_the_operators(project, tmp_path: Path) -> None:
    _, outside = project
    (tmp_path / "exports").symlink_to(outside)
    write_text(tmp_path / "exports" / "beds.json", "{}")  # the folder is followed as written
    assert (outside / "beds.json").read_text() == "{}"
    barn = tmp_path / "barn"
    barn.mkdir()
    (barn / "notes.txt").write_text("seed list\n")
    (outside / "plan.json").symlink_to(barn / "notes.txt")
    write_text(outside / "plan.json", "{}")  # a link to another folder is replaced
    assert (barn / "notes.txt").read_text() == "seed list\n"
    assert not (outside / "plan.json").is_symlink()


def test_a_root_can_be_named(project, tmp_path: Path) -> None:
    root, outside = project
    other = tmp_path / "orchard"
    other.mkdir()
    (other / "runtime").symlink_to(outside)
    with pytest.raises(OwnFileRefused):
        write_text(other / "runtime" / "report.html", "x", root=other)
    write_text("runtime/plan.json", "{}", root=other / "..")
    assert (tmp_path / "runtime" / "plan.json").read_text() == "{}"


def test_a_failed_write_leaves_no_file_behind(project) -> None:
    root, _ = project
    (root / "runtime" / "report.html").mkdir(parents=True)  # a folder where the file goes
    with pytest.raises(OSError):
        write_bytes("runtime/report.html", b"x")
    assert sorted(os.listdir(root / "runtime")) == ["report.html"]


@pytest.mark.parametrize("private", [False, True], ids=["umask", "private"])
def test_a_folder_swapped_for_a_link_after_it_is_opened_gets_nothing(
    project, monkeypatch: pytest.MonkeyPatch, private: bool
) -> None:
    """The new file is made and renamed through the descriptor of the folder that was opened,
    so a folder swapped for a link to another place meanwhile gets nothing written there."""
    root, outside = project
    if not own_files._DIR_FD:
        pytest.skip("the walk by path has no descriptor to hold")
    (root / "runtime").mkdir()
    open_folder = own_files._open_folder

    def open_then_swap(*args, **kwargs):
        fd = open_folder(*args, **kwargs)
        (root / "runtime").rename(root / "runtime.old")
        (root / "runtime").symlink_to(outside, target_is_directory=True)
        return fd

    monkeypatch.setattr(own_files, "_open_folder", open_then_swap)
    write_text("runtime/report.html", "harvest totals", private=private)
    assert sorted(os.listdir(outside)) == ["notes.txt"]
    assert (root / "runtime.old" / "report.html").read_text() == "harvest totals"


@pytest.mark.parametrize("private", [False, True], ids=["umask", "private"])
def test_the_file_made_beside_a_long_name_fits_where_the_name_fits(
    project, monkeypatch: pytest.MonkeyPatch, private: bool
) -> None:
    """The name of the new file made beside the target is cut by bytes, not letters: a name of
    255 bytes, the most most file systems take, gets a new file beside it of 255 bytes at most."""
    root, _ = project
    name = "花" * 85  # 255 bytes in UTF-8
    made: list = []
    real_open = os.open

    def recording_open(path, flags, *args, **kwargs):
        if flags & os.O_CREAT:
            made.append(os.path.basename(os.fsencode(path)))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(own_files.os, "open", recording_open)
    write_text(f"beds/{name}", "planted", private=private)
    assert made and all(len(new) <= 255 for new in made)
    assert (root / "beds" / name).read_text() == "planted"
    assert os.listdir(root / "beds") == [name]


def test_lines_are_appended_to_a_file_of_its_own(project) -> None:
    root, _ = project
    append_text("runtime/out/apply_log.jsonl", '{"a": 1}\n')
    append_text("runtime/out/apply_log.jsonl", '{"a": 2}\n')
    log = root / "runtime" / "out" / "apply_log.jsonl"
    assert log.read_text() == '{"a": 1}\n{"a": 2}\n'
    assert stat.S_IMODE(log.stat().st_mode) == 0o600


@pytest.mark.parametrize("dangling", [False, True], ids=["to-a-file", "dangling"])
def test_a_link_at_a_logs_name_is_refused(project, dangling: bool) -> None:
    root, outside = project
    (root / "runtime" / "out").mkdir(parents=True)
    target = outside / ("new.txt" if dangling else "notes.txt")
    (root / "runtime" / "out" / "apply_log.jsonl").symlink_to(target)
    with pytest.raises(OwnFileRefused, match="symbolic link"):
        append_text("runtime/out/apply_log.jsonl", "{}\n")
    assert sorted(os.listdir(outside)) == ["notes.txt"]
    assert (outside / "notes.txt").read_text() == "seed list\n"


def test_a_log_with_a_second_name_is_refused(project) -> None:
    root, outside = project
    (root / "runtime" / "out").mkdir(parents=True)
    os.link(outside / "notes.txt", root / "runtime" / "out" / "apply_log.jsonl")
    with pytest.raises(OwnFileRefused, match="one name"):
        append_text("runtime/out/apply_log.jsonl", "{}\n")
    assert (outside / "notes.txt").read_text() == "seed list\n"


# ── what a write would refuse, said before anything is made ────────────────

#: A layout of folders and links below the project, a path to write there, and the folder on
#: the way that a write refuses, or ``None`` when the write goes ahead.
_LAYOUTS = {
    "plain": ({}, "runtime/out/report.html", None),
    "missing": ({}, "beds/rows/report.html", None),
    "link-outside": ({"runtime": "@outside"}, "runtime/report.html", "runtime"),
    "deeper-link-outside": (
        {"runtime/out": "@outside"},
        "runtime/out/a/report.html",
        "runtime/out",
    ),
    "link-inside": ({"runtime": "build"}, "runtime/report.html", None),
    "link-inside-then-outside": (
        {"runtime": "build", "build/out": "@outside"},
        "runtime/out/report.html",
        "runtime/out",
    ),
    "link-at-the-name": ({"report.html": "@outside"}, "report.html", None),
}


def _lay_out(root: Path, outside: Path, layout: dict) -> None:
    (root / "build").mkdir(exist_ok=True)
    for rel, target in layout.items():
        place = root / rel
        place.parent.mkdir(parents=True, exist_ok=True)
        place.symlink_to(outside if target == "@outside" else root / target)


@pytest.mark.parametrize("case", sorted(_LAYOUTS))
def test_the_folder_link_a_write_refuses_is_refused_before_anything_is_made(
    project, case: str
) -> None:
    root, outside = project
    layout, path, refused = _LAYOUTS[case]
    _lay_out(root, outside, layout)
    before = sorted(str(p.relative_to(root)) for p in root.rglob("*"))

    if refused is None:
        own_files.check_folder(path)
    else:
        with pytest.raises(OwnFileRefused, match="leads outside") as raised:
            own_files.check_folder(path)
        assert raised.value.path == os.path.join(os.path.realpath(root), refused)

    assert sorted(str(p.relative_to(root)) for p in root.rglob("*")) == before
    if refused is None:
        make_folder(path)
    else:
        with pytest.raises(OwnFileRefused) as by_the_write:
            make_folder(path)
        assert str(by_the_write.value) == str(raised.value)
    assert sorted(os.listdir(outside)) == ["notes.txt"]


def test_a_path_outside_the_project_has_no_link_to_refuse(project, tmp_path: Path) -> None:
    _, outside = project
    (tmp_path / "exports").symlink_to(outside)
    own_files.check_folder(tmp_path / "exports" / "beds.json")


def test_a_link_through_another_name_of_the_working_folder_is_refused(
    project, tmp_path: Path
) -> None:
    root, outside = project
    (root / "linkout").symlink_to(outside)
    alias = tmp_path / "alias"
    alias.symlink_to(root)
    with pytest.raises(OwnFileRefused) as raised:
        own_files.check_folder(alias / "linkout" / "beds.json")
    assert raised.value.path == os.path.join(os.path.realpath(root), "linkout")


# ── a file a command edits in place ────────────────────────────────────────


def test_a_file_edited_in_place_is_reached_through_links_inside_the_project(project) -> None:
    root, _ = project
    (root / "products" / "beds").mkdir(parents=True)
    (root / "products" / "beds" / "contract.yaml").write_text("id: beds\n")
    (root / "contracts").mkdir()
    (root / "contracts" / "beds.yaml").symlink_to(root / "products" / "beds" / "contract.yaml")

    found = own_files.resolve_inside("contracts/beds.yaml")

    assert found == os.path.realpath(root / "products" / "beds" / "contract.yaml")


@pytest.mark.parametrize("link", ["at-the-name", "on-the-way"])
def test_a_file_edited_in_place_is_not_reached_through_a_link_leading_outside(
    project, link: str
) -> None:
    root, outside = project
    if link == "at-the-name":
        (root / "contract.yaml").symlink_to(outside / "notes.txt")
        path = "contract.yaml"
    else:
        (root / "products").symlink_to(outside)
        path = "products/notes.txt"

    with pytest.raises(OwnFileRefused, match="leads outside"):
        own_files.resolve_inside(path)


def test_a_file_edited_in_place_outside_the_project_is_the_operators(project) -> None:
    _, outside = project
    assert own_files.resolve_inside(outside / "notes.txt") == os.path.realpath(
        outside / "notes.txt"
    )
