"""남의 서버를 격리해 설치·실행하기 위한 작업 공간.

- 서버마다 작업 디렉터리 하나: src(체크아웃), home(임시 HOME), tmp, logs
- 환경 변수는 비우고 PATH·HOME·TMPDIR·로캘·패키지 캐시 위치만 넣는다. 이 머신의 토큰·키는 넘기지 않는다.
- macOS 에서는 sandbox-exec 로 감싼다: 그 서버의 작업 디렉터리와 시스템 임시 폴더(/private/var/folders) 밖 쓰기 금지,
  실제 HOME 내용 읽기 금지(uv 가 설치한 Python 인터프리터와 node 설치 경로만 예외, 파일 메타데이터 조회는 허용).
  시험 코드가 샌드박스 밖에서 다시 여는 src/.git 과 logs(설치 로그, 설치 표시)는 자기 것이라도 쓰지 못한다.
  그 밖에 서버가 쓸 수 있는 파일을 시험 코드가 읽을 때는 링크가 그 서버의 폴더 밖을 가리키면 읽지 않는다.
  다른 서버의 폴더와 _tools/ 를 읽는 것, 네트워크(패키지 설치와 기관 API 호출에 필요)는 막지 않는다.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from kmcpqa.manifest import ServerSpec

PLACEHOLDER = "KMCPQA_PLACEHOLDER_NOT_A_REAL_KEY"


def _which_dirs(*names: str) -> list[str]:
    dirs = []
    for n in names:
        p = shutil.which(n)
        if p and os.path.dirname(p) not in dirs:
            dirs.append(os.path.dirname(p))
    return dirs


def uv_python_dir() -> Path:
    return Path(os.environ.get("UV_PYTHON_INSTALL_DIR", Path.home() / ".local/share/uv/python"))


def node_prefix() -> Path | None:
    """node 설치 루트(bin 의 부모). nvm 처럼 HOME 아래에 있으면 읽기를 열어 줘야 node 가 돈다."""
    p = shutil.which("node")
    if not p:
        return None
    prefix = Path(os.path.realpath(p)).parent.parent
    home = Path(os.path.realpath(Path.home()))
    # ~/bin/node 처럼 HOME 바로 아래면 HOME 전체 읽기가 열리므로 예외를 두지 않는다.
    return None if prefix in (home, *home.parents) else prefix


def sandbox_profile(workspace: Path, real_home: Path, python_dir: Path,
                    extra_read: tuple[Path, ...] = ()) -> str:
    ws = os.path.realpath(workspace)
    reads = " ".join(f'(subpath "{os.path.realpath(p)}")' for p in (python_dir, *extra_read))
    return f"""(version 1)
(allow default)
(deny file-read* (subpath "{os.path.realpath(real_home)}"))
(allow file-read-metadata)
(allow file-read* {reads} (subpath "{ws}"))
(deny file-write*)
(allow file-write*
  (subpath "{ws}")
  (subpath "/private/var/folders")
  (literal "/dev/null") (literal "/dev/tty") (literal "/dev/dtracehelper")
  (regex #"^/dev/fd/"))
(deny file-write* (literal "{ws}") (literal "{ws}/src") (subpath "{ws}/src/.git") (subpath "{ws}/logs"))
"""


def is_inside(path: Path, root: Path) -> bool:
    """링크를 모두 푼 뒤에도 path 가 root 안에 있는가."""
    return path.resolve().is_relative_to(root.resolve())


@dataclass
class StepResult:
    argv: list[str]
    returncode: int | None
    seconds: float
    timed_out: bool


class Workspace:
    def __init__(self, root: Path, use_sandbox: bool | None = None):
        self.root = root
        self.use_sandbox = (sys.platform == "darwin" and shutil.which("sandbox-exec") is not None) \
            if use_sandbox is None else use_sandbox

    def dir(self, spec: ServerSpec) -> Path:
        return self.root / spec.id

    def src(self, spec: ServerSpec) -> Path:
        return self.dir(spec) / "src"

    def cwd(self, spec: ServerSpec) -> Path:
        return self.src(spec) / spec.subdir if spec.subdir else self.src(spec)

    def logs(self, spec: ServerSpec) -> Path:
        p = self.dir(spec) / "logs"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def installed_marker(self, spec: ServerSpec) -> Path:
        """설치가 끝났다는 표시(설치한 커밋을 적는다). 서버가 고치지 못하게 쓰기가 막힌 logs 에 둔다."""
        return self.logs(spec) / "installed"

    def installed_sha(self, spec: ServerSpec) -> str | None:
        marker = self.installed_marker(spec)
        return marker.read_text() if marker.exists() else None

    def read_text(self, spec: ServerSpec, path: Path) -> str:
        """서버가 쓸 수 있는 파일을 샌드박스 밖에서 읽는다.

        서버가 HOME 의 파일을 가리키는 링크를 두면 시험 코드가 대신 읽어 reports/ 로 옮기게 되므로 거부한다.
        """
        real = path.resolve()
        if not real.is_relative_to(self.dir(spec).resolve()):
            raise PermissionError(f"{path}: 링크가 서버의 작업 디렉터리 밖을 가리킨다")
        # 확인한 뒤에 링크로 바뀌어도 따라가지 않는다(macOS 의 O_NOFOLLOW_ANY 는 중간 경로의 링크까지 거부).
        fd = os.open(real, os.O_RDONLY | getattr(os, "O_NOFOLLOW_ANY", os.O_NOFOLLOW))
        with open(fd, encoding="utf-8") as f:
            return f.read()

    def env(self, spec: ServerSpec, key_mode: str = "placeholder") -> dict[str, str]:
        d = self.dir(spec)
        home, tmp = d / "home", d / "tmp"
        home.mkdir(parents=True, exist_ok=True)
        tmp.mkdir(parents=True, exist_ok=True)
        path = _which_dirs("node", "npm", "uv", "git") + ["/usr/bin", "/bin", "/usr/sbin", "/sbin"]
        env = {
            "PATH": ":".join(path),
            "HOME": str(home),
            "TMPDIR": str(tmp),
            "LANG": "en_US.UTF-8",
            "LC_ALL": "en_US.UTF-8",
            "npm_config_cache": str(d / "cache" / "npm"),
            "npm_config_update_notifier": "false",
            "UV_CACHE_DIR": str(d / "cache" / "uv"),
            "UV_PYTHON_INSTALL_DIR": str(uv_python_dir()),
            "UV_PYTHON_DOWNLOADS": "never",
            "PYTHONUNBUFFERED": "1",
            "NO_COLOR": "1",
        }
        if key_mode == "placeholder":
            env.update({k: PLACEHOLDER for k in spec.key_env})
        return env

    def wrap(self, spec: ServerSpec, argv: list[str]) -> list[str]:
        if not self.use_sandbox:
            return argv
        node = node_prefix()
        profile = sandbox_profile(self.dir(spec), Path.home(), uv_python_dir(),
                                  (self.root, node) if node else (self.root,))
        # 파일로 두면 서버가 고쳐 다음 실행의 제한을 풀 수 있어 인자로 넘긴다.
        return ["sandbox-exec", "-p", profile, *argv]

    async def fetch(self, spec: ServerSpec) -> str:
        """저장소를 받아 지정 커밋으로 맞춘다. git 은 샌드박스 밖에서 돈다(남의 코드를 실행하지 않음)."""
        src = self.src(spec)
        if not (src / ".git").exists():
            src.parent.mkdir(parents=True, exist_ok=True)
            await _run(["git", "clone", "-q", f"https://github.com/{spec.repo}", str(src)], None,
                       None, self.logs(spec) / "fetch.log", 600)
        # 고정 커밋이 이후 히스토리 재작성으로 브랜치에서 빠지면 clone 에 들어오지 않는다. 커밋 번호로 직접 받는다.
        await _run(["git", "-C", str(src), "fetch", "-q", "origin", spec.sha], None, None,
                   self.logs(spec) / "fetch.log", 300)
        await _run(["git", "-C", str(src), "checkout", "-q", "--detach", spec.sha], None, None,
                   self.logs(spec) / "fetch.log", 120)
        proc = await asyncio.create_subprocess_exec("git", "-C", str(src), "rev-parse", "HEAD",
                                                    stdout=asyncio.subprocess.PIPE)
        out, _ = await proc.communicate()
        return out.decode().strip()

    async def install(self, spec: ServerSpec, timeout_s: float = 900) -> list[StepResult]:
        results = []
        env = self.env(spec, key_mode="none")
        for step in spec.install:
            r = await _run(self.wrap(spec, step), self.cwd(spec), env,
                           self.logs(spec) / "install.log", timeout_s, label=step)
            results.append(r)
            if r.returncode != 0:
                break
        return results


async def _run(argv: list[str], cwd: Path | None, env: dict | None, log: Path, timeout_s: float,
               label: list[str] | None = None) -> StepResult:
    log.parent.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    with log.open("ab") as f:
        f.write(f"\n$ {' '.join(label or argv)}\n".encode())
        f.flush()
        proc = await asyncio.create_subprocess_exec(*argv, cwd=cwd, env=env, stdout=f, stderr=f,
                                                    stdin=asyncio.subprocess.DEVNULL)
        try:
            rc = await asyncio.wait_for(proc.wait(), timeout_s)
            timed_out = False
        except TimeoutError:
            proc.kill()
            await proc.wait()
            rc, timed_out = None, True
        f.write(f"[exit {rc}{' timeout' if timed_out else ''}]\n".encode())
    return StepResult(label or argv, rc, round(time.perf_counter() - started, 2), timed_out)
