"""起始状态：来源目录拍成快照，每次运行从快照里取出一份。"""

import os
import subprocess
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

import workflow_controller.exam.cli as cli
from workflow_controller.exam.settings import SettingsError, load_settings
from workflow_controller.exam.spec import StartingStateSpec
from workflow_controller.exam.starting_state import (
    STAGING_SUFFIX,
    CheckpointSource,
    DirectorySource,
    NoSnapshotError,
    SnapshotState,
    build_starting_state,
)


def _write(path: Path, text: str = "x\n", executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if executable:
        path.chmod(0o755)


@pytest.fixture
def source(tmp_path) -> Path:
    """一个仿照运行目录的来源目录：有要排除的、里层同名的、套着 git 仓的、可执行的和符号链接。"""
    run = tmp_path / "run-1"
    _write(run / "golden.py")
    _write(run / "op/tests/test_x.py", "assert 1\n")
    _write(run / ".opencode/state.json", "{}")
    _write(run / "kit/ttk/golden.py", "nested = True\n")
    _write(run / "kit/.git/HEAD", "ref: refs/heads/main\n")
    _write(run / "tools/run.sh", "echo hi\n", executable=True)
    (run / "link").symlink_to("tools")
    (run / "empty-dir").mkdir()
    return run


def _state(tmp_path: Path, source: Path, *exclude: str) -> SnapshotState:
    return build_starting_state(
        StartingStateSpec(DirectorySource(source), tmp_path / "snapshots/gen-golden", exclude)
    )


def test_without_a_snapshot_there_is_no_starting_state(tmp_path, source) -> None:
    state = _state(tmp_path, source, ".opencode")

    assert state.has_snapshot is False
    with pytest.raises(NoSnapshotError):
        _ = state.version
    with pytest.raises(NoSnapshotError):
        state.prepare(tmp_path / "work")
    assert not (tmp_path / "work").exists()


def test_taken_snapshot_gives_the_files_that_were_not_excluded(tmp_path, source) -> None:
    state = _state(tmp_path, source, ".opencode", "/golden.py")
    work = tmp_path / "work"

    taken = state.take()
    state.prepare(work)

    assert taken.version == state.version
    assert taken.version.startswith("snapshot:")
    assert (work / "op/tests/test_x.py").read_text(encoding="utf-8") == "assert 1\n"
    # 开头带 / 的排除只管最外层，里层的同名文件保留
    assert (work / "kit/ttk/golden.py").read_text(encoding="utf-8") == "nested = True\n"
    assert not (work / "golden.py").exists()
    assert not (work / ".opencode").exists()
    # 套着的 git 仓不进快照
    assert not (work / "kit/.git").exists()
    # 可执行和符号链接原样保留；空目录不进快照
    assert os.access(work / "tools/run.sh", os.X_OK)
    assert (work / "link").is_symlink()
    assert (work / "link/run.sh").is_file()
    assert not (work / "empty-dir").exists()
    assert sorted(path.name for path in work.iterdir()) == ["kit", "link", "op", "tools"]
    # 暂存目录用完就删
    assert not (tmp_path / f"snapshots/gen-golden{STAGING_SUFFIX}").exists()
    assert (tmp_path / "snapshots/gen-golden/.git").is_dir()


def test_version_follows_the_content_of_the_snapshot(tmp_path, source) -> None:
    state = _state(tmp_path, source, ".opencode")

    first = state.take()
    again = state.take()
    assert again.version == first.version
    _write(source / "op/tests/test_y.py")
    changed = state.take()
    assert changed.version != first.version
    # 改回原样，版本就回到原来的值
    (source / "op/tests/test_y.py").unlink()
    assert state.take().version == first.version


def test_prepare_does_not_overwrite_an_existing_directory(tmp_path, source) -> None:
    state = _state(tmp_path, source, ".opencode")
    state.take()
    (tmp_path / "work").mkdir()

    with pytest.raises(FileExistsError):
        state.prepare(tmp_path / "work")


def test_take_clears_what_an_earlier_take_left_behind(tmp_path, source) -> None:
    state = _state(tmp_path, source, ".opencode")
    leftover = tmp_path / f"snapshots/gen-golden{STAGING_SUFFIX}"
    _write(leftover / "stale.txt")
    _write(leftover / "locked/old.txt")
    (leftover / "locked").chmod(0o500)

    state.take()

    assert not leftover.exists()


def test_files_are_stored_exactly_as_they_are_even_with_a_global_git_filter(
    tmp_path, source, monkeypatch
) -> None:
    """这台机器的全局 git 设置里有一个会改文件内容的过滤器；快照仓不能用它。"""
    _write(source / "docs/figure.png", "not really a png\n")
    # 过滤器只对 .gitattributes 里声明了的路径生效（参考仓库自带这样的声明）
    _write(source / "docs/.gitattributes", "*.png filter=mangle\n")
    global_config = tmp_path / "gitconfig"
    global_config.write_text(
        '[filter "mangle"]\n\tclean = sed s/really/REPLACED/\n\tsmudge = cat\n\trequired = true\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    state = _state(tmp_path, source, ".opencode")

    state.take()
    state.prepare(tmp_path / "work")

    assert (tmp_path / "work/docs/figure.png").read_text(encoding="utf-8") == "not really a png\n"


def test_take_needs_the_source_directory(tmp_path) -> None:
    with pytest.raises(FileNotFoundError):
        _state(tmp_path, tmp_path / "missing", ".opencode").take()


def test_cli_snapshot_launch_and_status(settings_file) -> None:
    _write(settings_file.parent / "source/run-1/op/a.py")
    runner = CliRunner()
    args = ["--settings", str(settings_file)]

    before = runner.invoke(cli.exam, [*args, "status", "--node", "gen-golden"])
    assert "起始状态：还没有快照" in before.output

    first = runner.invoke(cli.exam, [*args, "snapshot", "--node", "gen-golden"])
    assert first.exit_code == 0, first.output
    assert "这是第一张快照" in first.output

    same = runner.invoke(cli.exam, [*args, "snapshot", "--node", "gen-golden"])
    assert "内容和上一张相同，节点表里已有的行还能用" in same.output

    _write(settings_file.parent / "source/run-1/op/b.py")
    changed = runner.invoke(cli.exam, [*args, "snapshot", "--node", "gen-golden"])
    assert "内容和上一张" in changed.output
    assert "不再用来出结论" in changed.output

    after = runner.invoke(cli.exam, [*args, "status", "--node", "gen-golden"])
    assert "起始状态：snapshot:" in after.output


def test_cli_launch_needs_a_snapshot(settings_file) -> None:
    result = CliRunner().invoke(
        cli.exam,
        [
            "--settings",
            str(settings_file),
            "launch",
            "--node",
            "gen-golden",
            "--condition",
            "no_card",
        ],
    )

    assert result.exit_code != 0
    assert "起始状态还没有快照" in result.output


def test_the_settings_need_the_place_to_keep_snapshots(settings_file) -> None:
    """缺了这一栏要说清楚是哪一份、缺什么，不往外冒程序错误。"""
    raw = yaml.safe_load(settings_file.read_text(encoding="utf-8"))
    del raw["starting_state"]["snapshot_root"]
    settings_file.write_text(yaml.safe_dump(raw), encoding="utf-8")

    with pytest.raises(SettingsError, match="snapshot_root") as caught:
        load_settings(settings_file)
    assert settings_file.name in str(caught.value)


def _kernel_snapshot(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    """一个内核快照插件留下的快照仓：一个提交，文件都在 working/ 下面。返回仓的位置和提交的编号。"""
    repo = tmp_path / "run-1/.workflow-controller/snapshots"
    (repo / "working").mkdir(parents=True)
    for name, text in files.items():
        _write(repo / "working" / name, text)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "s"],
        check=True,
    )
    ref = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    return repo, ref


def test_the_starting_state_can_come_from_a_checkpoint_of_a_real_run(tmp_path) -> None:
    """完整流程留下的检查点可以直接当起点；排除规则照样管用，取出来的临时文件用完就删。"""
    repo, ref = _kernel_snapshot(
        tmp_path, {"golden.py": "old\n", "kit/golden.py": "nested\n", "op/a.py": "a\n"}
    )
    state = build_starting_state(
        StartingStateSpec(
            CheckpointSource(repo, ref), tmp_path / "snapshots/gen-golden", ("/golden.py",)
        )
    )

    taken = state.take()
    state.prepare(tmp_path / "work")

    assert taken.version == state.version
    assert (tmp_path / "work/op/a.py").read_text(encoding="utf-8") == "a\n"
    assert (tmp_path / "work/kit/golden.py").read_text(encoding="utf-8") == "nested\n"
    assert not (tmp_path / "work/golden.py").exists()
    staging = tmp_path / f"snapshots/gen-golden{STAGING_SUFFIX}"
    assert not staging.exists()
    assert not staging.with_name(staging.name + ".unpacked").exists()


def test_a_checkpoint_that_cannot_be_restored_is_reported_not_silently_empty(tmp_path) -> None:
    repo, _ref = _kernel_snapshot(tmp_path, {"op/a.py": "a\n"})
    state = build_starting_state(
        StartingStateSpec(CheckpointSource(repo, "0" * 40), tmp_path / "snapshots/gen-golden", ())
    )

    with pytest.raises(FileNotFoundError, match="快照仓里没有这个检查点"):
        state.take()
    assert not (tmp_path / "snapshots/gen-golden.incoming").exists()


def _git(args: list[str], cwd: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _run_with_a_nested_repository(tmp_path: Path) -> tuple[Path, Path, str, Path]:
    """一次运行的目录：里面套着一个 git 仓；快照仓里有一张检查点，它把这个仓记成一个提交编号。

    返回：运行目录、快照仓、检查点的编号、这个套着的仓。
    """
    nested = tmp_path / "run/nested"
    (nested / "kit").mkdir(parents=True)
    _write(nested / "kit/a.txt", "first\n")
    _git(["init", "-q"], nested)
    _git(["add", "-A"], nested)
    _git(["commit", "-qm", "1"], nested)
    repo = tmp_path / "run/.workflow-controller/snapshots"
    (repo / "working").mkdir(parents=True)
    _write(repo / "working/top.txt")
    _git(["clone", "-q", str(nested), str(repo / "working/nested")], tmp_path)
    _git(["init", "-q"], repo)
    _git(["add", "-A"], repo)
    _git(["commit", "-qm", "s"], repo)
    ref = _git(["rev-parse", "HEAD"], repo)
    assert _git(["rev-parse", f"{ref}:working/nested"], repo) == _git(["rev-parse", "HEAD"], nested)
    # 拍完检查点以后，这次运行里的这个仓又往前走了一个提交
    _write(nested / "kit/a.txt", "second\n")
    _git(["commit", "-qam", "2"], nested)
    return tmp_path / "run", repo, ref, nested


def test_a_nested_repository_is_taken_from_the_run_at_the_commit_the_checkpoint_records(
    tmp_path,
) -> None:
    """运行目录里套着的 git 仓在检查点里只是一个提交编号：文件要从这次运行的目录里按这个编号取。"""
    _run, repo, ref, nested = _run_with_a_nested_repository(tmp_path)

    state = build_starting_state(
        StartingStateSpec(CheckpointSource(repo, ref), tmp_path / "snapshots/node", ())
    )
    state.take()
    state.prepare(tmp_path / "work")

    assert (tmp_path / "work/top.txt").read_text(encoding="utf-8") == "x\n"
    assert (tmp_path / "work/nested/kit/a.txt").read_text(encoding="utf-8") == "first\n"
    assert not (tmp_path / "work/nested/.git").exists()
    assert _git(["status", "--porcelain"], nested) == ""


def test_a_nested_repository_whose_commit_is_nowhere_is_reported(tmp_path) -> None:
    _run, repo, ref, _nested = _run_with_a_nested_repository(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "nested").mkdir(parents=True)
    _git(["init", "-q"], elsewhere / "nested")

    with pytest.raises(FileNotFoundError, match="找不到这个提交"):
        CheckpointSource(repo, ref, elsewhere).fill(tmp_path / "staging", ())
