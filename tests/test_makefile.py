"""The Makefile recipes that take a question from the command line (review v1, P2-04)."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

# what a shell or make would run, expand or cut if the question were part of the recipe text
QUESTION = (
    "a \"double\" 'single' $HOME $(touch {dir}/by-substitution) `touch {dir}/by-backticks`; "
    "touch {dir}/by-semicolon $(shell touch {dir}/by-make) #not-a-comment\nsecond line"
)


@pytest.mark.parametrize("target", ["ask", "agent-ask"])
def test_question_reaches_python_as_one_literal_argument(target: str, tmp_path: Path):
    # a stand-in for `uv` that stores its last argument: what Python would get as the question
    stub = tmp_path / "bin" / "uv"
    stub.parent.mkdir()
    stub.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "with open(os.environ['STUB_OUT'], 'w', encoding='utf-8') as f:\n"
        "    f.write(sys.argv[-1])\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    question = QUESTION.replace("{dir}", str(tmp_path))
    env = {
        **os.environ,
        # the stand-in and the system tools only: the real `uv` cannot be reached from here
        "PATH": f"{stub.parent}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "STUB_OUT": str(tmp_path / "argument.txt"),
    }
    env.pop("Q", None)

    done = subprocess.run(
        ["make", target, f"Q={question}"],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert done.returncode == 0, done.stderr
    assert (tmp_path / "argument.txt").read_text(encoding="utf-8") == question
    assert sorted(p.name for p in tmp_path.iterdir()) == ["argument.txt", "bin"]
