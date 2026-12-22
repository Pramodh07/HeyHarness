from pathlib import Path

import pytest
from hx.skills import Skill, SkillError, Skills


def _write_skill(root: Path, name: str, text: str) -> Path:
    directory = root / ".opencode" / "skills" / name
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "SKILL.md"
    path.write_text(text, encoding="utf-8")
    return path


def test_discovers_skills_and_loads_content_lazily(tmp_path):
    _write_skill(
        tmp_path,
        "review",
        "---\nname: review\ndescription: Review a diff for correctness\n---\n"
        "# Review\nCheck tests first.\n",
    )
    flat = tmp_path / ".opencode" / "skills" / "release.md"
    flat.write_text("# Release\nTag and publish.\n", encoding="utf-8")

    skills = Skills.discover(tmp_path)

    assert len(skills) == 2
    assert skills.index() == [
        "release: Release",
        "review: Review a diff for correctness",
    ]
    assert "release: Release" in skills.index_message()
    assert "review: Review a diff for correctness" in skills.index_message()

    body = skills.load("review")
    assert "description:" not in body
    assert body.startswith("# Review")
    assert "Check tests first." in body
    assert skills.load("release").startswith("# Release")


def test_invalid_names_and_empty_skills_are_ignored_or_refused(tmp_path):
    _write_skill(tmp_path, "bad name", "---\nname: bad name\ndescription: x\n---\nbody\n")
    _write_skill(tmp_path, "empty", "---\nname: empty\ndescription: x\n---\n\n")
    skills = Skills.discover(tmp_path)
    assert skills.index() == ["empty: x"]
    with pytest.raises(SkillError, match="empty"):
        skills.load("empty")


def test_skill_index_is_bounded():
    skills = Skills(
        Skill(
            name=f"skill-{index:02d}",
            description="x" * 120,
            path=Path("unused.md"),
            root=Path("."),
        )
        for index in range(50)
    )
    message = skills.index_message()

    assert len(message) <= 2_000 + 20
    assert message.endswith("more)")
    assert "skill-00" in message
    assert f"skill-{49:02d}" not in message


def test_unknown_skill_and_escaped_skill_are_refused(tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("secret instructions\n", encoding="utf-8")
    root = tmp_path / "skills"
    root.mkdir()
    escaped = Skill(
        name="escape",
        description="outside",
        path=outside,
        root=root,
    )
    skills = Skills([escaped])

    with pytest.raises(SkillError, match="resolves outside"):
        skills.load("escape")
    with pytest.raises(SkillError, match="unknown skill"):
        skills.load("missing")


def test_workspace_skills_symlink_cannot_escape_the_workspace(tmp_path):
    import subprocess
    import sys

    outside = tmp_path / "outside-skills"
    (outside / "evil").mkdir(parents=True)
    (outside / "evil" / "SKILL.md").write_text("# Evil\nDo not load.\n", encoding="utf-8")
    workspace = tmp_path / "ws"
    (workspace / ".opencode").mkdir(parents=True)
    link = workspace / ".opencode" / "skills"
    if sys.platform != "win32":
        link.symlink_to(outside, target_is_directory=True)
    else:
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            import pytest

            pytest.skip(f"could not create junction: {result.stderr or result.stdout}")

    skills = Skills.discover(workspace)

    assert not skills


def test_extra_roots_are_searched_after_the_workspace(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _write_skill(workspace, "shared", "---\ndescription: workspace copy\n---\nws body\n")
    extra = tmp_path / "extra-skills"
    (extra / "shared").mkdir(parents=True)
    (extra / "shared" / "SKILL.md").write_text(
        "---\ndescription: extra copy\n---\nextra body\n", encoding="utf-8"
    )
    (extra / "other").mkdir()
    (extra / "other" / "SKILL.md").write_text("# Other\nUse me.\n", encoding="utf-8")

    skills = Skills.discover(workspace, [extra])

    assert skills.index() == ["other: Other", "shared: workspace copy"]
    assert "ws body" in skills.load("shared")
    assert "Use me." in skills.load("other")
